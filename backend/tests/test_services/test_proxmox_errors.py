"""Proxmox VE errors name the cause, not the raw HTTP exception.

Status lines and bodies as Proxmox VE 9.3 sends them.
"""
import httpx
import pytest

from integrations import proxmox
from integrations.proxmox import ProxmoxIntegration

CONFIG = {"host": "https://pve.example.com:8006", "token_id": "audit@pve!ng",
          "token_secret": "s3cret-value", "verify_ssl": False}


def _serve(monkeypatch, handler):
    monkeypatch.setattr(proxmox, "safe_async_client",
                        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def _collect(monkeypatch, handler) -> str:
    _serve(monkeypatch, handler)
    result = await ProxmoxIntegration(CONFIG).collect()
    assert not result.success
    assert "s3cret-value" not in result.error
    assert "developer.mozilla.org" not in result.error
    return result.error


async def test_a_wrong_token_is_named(monkeypatch):
    error = await _collect(monkeypatch, lambda req: httpx.Response(
        401, extensions={"reason_phrase": b"Authentication failed!"}))
    assert "rejected the API token" in error
    assert "user@realm!tokenname" in error


async def test_a_missing_privilege_names_it_and_the_role_that_is_enough(monkeypatch):
    def handler(req):
        if req.url.path.endswith("/cluster/status"):
            return httpx.Response(
                403, json={"data": None, "message": "Permission check failed (/, Sys.Audit)\n"},
                extensions={"reason_phrase": b"Permission check failed (/, Sys.Audit)"})
        return httpx.Response(200, json={"data": []})

    error = await _collect(monkeypatch, handler)
    assert "Sys.Audit on /" in error
    assert "PVEAuditor" in error
    assert "privilege separation" in error


async def test_other_http_errors_keep_status_and_reason(monkeypatch):
    error = await _collect(monkeypatch, lambda req: httpx.Response(
        500, extensions={"reason_phrase": b"proxy loop detected"}))
    assert "HTTP 500" in error
    assert "proxy loop detected" in error


@pytest.mark.parametrize("reason, expected", [
    ("Permission check failed (/, Sys.Audit)", "Sys.Audit on /"),
    ("Permission check failed (/vms/100, VM.Audit)", "VM.Audit on /vms/100"),
    ("Permission check failed", "Permission check failed"),
])
def test_the_privilege_is_read_from_the_reason(reason, expected):
    assert expected in proxmox._forbidden_text("/cluster/status", reason)


@pytest.mark.parametrize("exc, expected", [
    (httpx.ConnectTimeout(""), "timed out"),
    (httpx.ReadTimeout(""), "timed out"),
    (httpx.ConnectError(""), "Connection to Proxmox"),
    (httpx.RemoteProtocolError(""), "Connection to Proxmox"),
])
async def test_a_stopped_node_is_named_not_an_empty_error(monkeypatch, exc, expected):
    """A stopped node fails with httpx exceptions that carry no message."""
    def handler(req):
        raise exc

    error = await _collect(monkeypatch, handler)
    assert expected in error
    assert "pve.example.com:8006" in error


async def test_a_certificate_error_keeps_its_text(monkeypatch):
    def handler(req):
        raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")

    assert "certificate verify failed" in await _collect(monkeypatch, handler)


@pytest.mark.parametrize("body", ["forbidden", ["forbidden"], None])
def test_a_forbidden_body_that_is_no_object_keeps_the_status_line(body):
    resp = httpx.Response(403, json=body, extensions={"reason_phrase": b"Forbidden"})
    with pytest.raises(ValueError, match=r"lacks Forbidden"):
        proxmox._check(resp, "/cluster/status")
