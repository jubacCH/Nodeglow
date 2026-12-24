"""Backups read from vzdump task logs, and a token that may not see the files."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from integrations import proxmox
from integrations.proxmox import ProxmoxAPI, parse_backup_log
from models.backup import BackupHistory, BackupJob
from services import backup_monitor as bk

CET = timezone(timedelta(hours=1))
NODE = [{"type": "node", "node": "pve1", "status": "online"}]
UPID = "UPID:pve1:0001:0002:6B2AD6C0:vzdump::root@pam:"
LOG = """\
INFO: starting new backup job: vzdump --all 1 --mode snapshot
INFO: Starting Backup of VM 101 (lxc)
INFO: Backup started at 2026-12-22 21:00:00
INFO: archive file size: 1.50GB
INFO: Finished Backup of VM 101 (00:00:51)
INFO: Backup finished at 2026-12-22 21:00:51
INFO: Starting Backup of VM 105 (lxc)
INFO: Backup started at 2026-12-22 21:00:51
ERROR: rsync: [receiver] chown failed: Permission denied (13)
ERROR: Backup of VM 105 failed - command 'rsync' failed: exit code 23
INFO: Failed at 2026-12-22 21:01:54
INFO: Starting Backup of VM 107 (qemu)
INFO: Backup started at 2026-12-23 00:30:00
""".splitlines()


@pytest.fixture(autouse=True)
def _empty_cache():
    proxmox._backup_log_cache.clear()
    yield
    proxmox._backup_log_cache.clear()


def _api(monkeypatch, *, privileges=(), files=(), log=LOG, tasks_fail=False, token="t"):
    api = ProxmoxAPI("https://pve.example.com:8006", token, "s")
    calls = []

    async def get(path):
        calls.append(path)
        if path.endswith("/storage"):
            return [{"storage": "nfs", "content": "backup"}]
        if "/content" in path:
            return list(files)
        if path.startswith("/access/permissions"):
            return {"/storage/nfs": dict.fromkeys(privileges, 1)}
        if path.endswith("/time"):
            return {"time": 1000, "localtime": 4600, "timezone": "No/Such_Zone"}
        if "/log" in path:
            return [{"n": i, "t": line} for i, line in enumerate(log)]
        if "typefilter=vzdump" in path:
            if tasks_fail:
                raise RuntimeError("timeout")
            return [{"upid": UPID, "id": "", "endtime": 1, "status": "OK"},
                    {"upid": UPID + "single", "id": "101", "endtime": 1, "status": "OK"}]
        raise AssertionError(path)

    monkeypatch.setattr(api, "get", get)
    return api, calls


def test_a_log_names_every_guest_with_its_result_in_utc():
    ok, failed, interrupted = parse_backup_log(LOG, CET)
    assert ok == {"vmid": 101, "start": "2026-12-22 20:00:00", "size_bytes": int(1.5 * 1024 ** 3),
                  "status": "ok", "error": None, "duration_sec": 51}
    assert (failed["vmid"], failed["status"]) == (105, "failed")
    assert failed["error"] == "command 'rsync' failed: exit code 23"
    assert (interrupted["vmid"], interrupted["start"], interrupted["error"]) == (
        107, "2026-12-22 23:30:00", "interrupted")


def test_a_cut_off_log_does_not_report_an_interrupted_backup():
    assert [r["vmid"] for r in parse_backup_log(LOG, CET, complete=False)] == [101, 105]


async def test_a_finished_log_is_read_once_and_single_guest_tasks_not_at_all(monkeypatch):
    from services.tenancy import tenant_scope

    api, calls = _api(monkeypatch)
    with tenant_scope(1):  # integrations are collected in their tenant's scope
        first = await api.fetch_backup_runs(NODE)
        assert first == await api.fetch_backup_runs(NODE)
    assert {r["vmid"]: r["status"] for r in first} == {101: "ok", 105: "failed", 107: "failed"}
    assert len([c for c in calls if "/log" in c]) == 1


async def test_without_a_tenant_a_log_is_read_but_not_cached(monkeypatch):
    api, calls = _api(monkeypatch)
    await api.fetch_backup_runs(NODE)
    await api.fetch_backup_runs(NODE)
    assert len([c for c in calls if "/log" in c]) == 2
    assert not proxmox._backup_log_cache


async def test_a_cached_log_is_not_shared_between_tenants_or_tokens(monkeypatch):
    """Two tenants (or two tokens) pointing at the same Proxmox each read the
    log with their own token: what one token may read says nothing about
    another."""
    from services.tenancy import tenant_scope

    def log_reads(calls):
        return len([c for c in calls if "/log" in c])

    with tenant_scope(1):
        api, calls = _api(monkeypatch)
        await api.fetch_backup_runs(NODE)
        await api.fetch_backup_runs(NODE)
        assert log_reads(calls) == 1
        other_token, calls = _api(monkeypatch, token="other")
        await other_token.fetch_backup_runs(NODE)
        assert log_reads(calls) == 1
    with tenant_scope(2):
        api, calls = _api(monkeypatch)
        await api.fetch_backup_runs(NODE)
        assert log_reads(calls) == 1


async def test_hidden_backup_files_are_named_and_an_empty_storage_is_not(monkeypatch):
    api, _ = _api(monkeypatch, privileges=["Datastore.Audit"])
    assert await api.fetch_backup_data(NODE) == {}
    assert api.unavailable == {"backup files on nfs (hidden from this API token)"}

    api, _ = _api(monkeypatch, privileges=["Datastore.AllocateSpace"])
    assert await api.fetch_backup_data(NODE) == {}
    assert api.unavailable == set()


async def test_unreadable_logs_are_named(monkeypatch):
    api, _ = _api(monkeypatch, tasks_fail=True)
    assert await api.fetch_backup_runs(NODE) == []
    assert api.unavailable == {"backup logs (pve1)"}


def _data(**extra):
    return {"nodes": [{"name": "pve1", "online": True}], "vms": [],
            "containers": [{"id": 101, "name": "a"}, {"id": 105, "name": "b"}], **extra}


async def test_runs_from_a_log_update_the_jobs_and_match_their_file(db):
    runs = parse_backup_log(LOG, CET)
    stats = await bk.sync_proxmox_backups(db, 1, _data(backup_runs=runs))
    assert stats["history_added"] == 2  # guest 107 is not in the cluster
    jobs = {j.target_vmid: j for j in (await db.execute(select(BackupJob))).scalars()}
    assert jobs[101].last_status == "ok" and jobs[101].last_duration_sec == 51
    assert jobs[105].last_status == "failed" and "rsync" in jobs[105].last_error

    # The same backup, now seen as a file too: no second entry, exact size.
    ctime = int(datetime(2026, 12, 22, 20, tzinfo=timezone.utc).timestamp())
    files = {"nfs": [{"vmid": 101, "ctime": ctime, "size": 1610000000, "volid": "x"}]}
    await bk.sync_proxmox_backups(db, 1, _data(backup_runs=runs, backups=files))
    assert jobs[101].last_size_bytes == 1610000000
    assert len((await db.execute(select(BackupHistory))).scalars().all()) == 2


@pytest.mark.parametrize("unread, issues", [(True, {"source_unread"}), (False, {"overdue"})])
async def test_jobs_are_not_overdue_while_the_token_hides_the_backups(db, unread, issues):
    from models.integration import IntegrationConfig, Snapshot

    now = datetime.utcnow()
    cfg = IntegrationConfig(type="proxmox", name="pve", config_json="{}")
    db.add(cfg)
    await db.flush()
    # One guest was backed up by hand since; that task is always visible.
    for i, hours in enumerate((80, 80.5, 81, 20)):
        db.add(BackupJob(name=f"j{i}", source_type="proxmox", source_config_id=cfg.id, target_name=f"g{i}",
                         target_vmid=100 + i, last_status="ok", last_run_at=now - timedelta(hours=hours),
                         expected_frequency_hours=24, enabled=True))
    db.add(Snapshot(entity_type="proxmox", entity_id=cfg.id, ok=True, timestamp=now,
                    data_json=json.dumps({"backups": {}, "backups_unread": unread})))
    await db.flush()
    found = await bk.check_backup_compliance(db)
    assert len(found) == 3 and {f["issue"] for f in found} == issues
