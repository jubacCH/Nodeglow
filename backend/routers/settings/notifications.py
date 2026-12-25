"""Notification settings: channel config, digest schedule, test, history."""
from services.host_state import iso
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db, get_setting, set_setting
from services.tenant_keys import encrypt_secret
from ratelimit import rate_limit
from services.audit import log_action

from ._helpers import is_operator, log, require_admin

PUBLIC_URL_OPERATOR_ONLY = ("The public URL is an installation setting; only an installation "
                            "operator can change it.")

router = APIRouter()

EXTRA_CHANNELS = ("teams", "slack", "ntfy", "pagerduty", "opsgenie", "jsm")
# Secrets of the Teams/Slack/ntfy and on-call channels, stored under the tenant's data
# key (services.tenant_keys) like
# smtp_password. Teams Workflows and Slack webhook URLs carry their own
# credential, so they count as secrets and are never sent back to the UI.
EXTRA_SECRET_KEYS = ("teams_webhook_url", "slack_webhook_url", "ntfy_token",
                     "pagerduty_routing_key", "opsgenie_api_key", "jsm_api_key")
# Form fields of the on-call channels (PagerDuty, Opsgenie, Jira Service
# Management). Read from the form by name: a field that was not sent keeps
# its stored value, like the Teams/Slack/ntfy fields.
ONCALL_FORM_KEYS = (
    "pagerduty_enabled", "pagerduty_routing_key", "pagerduty_routing_key_clear",
    "notify_pagerduty_min_severity",
    "opsgenie_enabled", "opsgenie_region", "opsgenie_api_key", "opsgenie_api_key_clear",
    "notify_opsgenie_min_severity",
    "jsm_enabled", "jsm_api_key", "jsm_api_key_clear", "notify_jsm_min_severity",
)


def _validate_extra_channels(*, public_url, teams_webhook_url, slack_webhook_url,
                             ntfy_server_url, ntfy_topic, opsgenie_region=None) -> str | None:
    """Return an error message for an unusable value, else None."""
    from notification_channels import NTFY_TOPIC_RE, OPSGENIE_BASES
    from notifications import _is_safe_url

    if public_url and public_url.strip():
        if not public_url.strip().lower().startswith(("http://", "https://")):
            return "Public URL must start with http:// or https://"
    for label, url in (("Teams webhook URL", teams_webhook_url),
                       ("Slack webhook URL", slack_webhook_url),
                       ("ntfy server URL", ntfy_server_url)):
        if url and url.strip() and not _is_safe_url(url.strip()):
            return f"{label} is not allowed"
    if ntfy_topic and ntfy_topic.strip() and not NTFY_TOPIC_RE.match(ntfy_topic.strip()):
        return "ntfy topic may only contain letters, digits, '-' and '_' (max 64)"
    if opsgenie_region and opsgenie_region.strip().lower() not in OPSGENIE_BASES:
        return "Opsgenie region must be one of: " + ", ".join(sorted(OPSGENIE_BASES))
    return None


async def _save_extra_channels(db: AsyncSession, valid_severities: set[str],
                               values: dict[str, str | None]) -> None:
    from notification_channels import DEFAULT_NTFY_SERVER

    def given(key: str) -> bool:
        return values.get(key) is not None

    if given("public_url"):
        await set_setting(db, "public_url", values["public_url"].strip().rstrip("/"))
    for ch in EXTRA_CHANNELS:
        if given(f"{ch}_enabled"):
            await set_setting(db, f"{ch}_enabled",
                              "1" if values[f"{ch}_enabled"] in ("1", "on", "true") else "0")
        sev_key = f"notify_{ch}_min_severity"
        if given(sev_key):
            sev = values[sev_key].strip()
            await set_setting(db, sev_key, sev if sev in valid_severities else "all")
    if given("ntfy_server_url"):
        await set_setting(db, "ntfy_server_url",
                          values["ntfy_server_url"].strip().rstrip("/") or DEFAULT_NTFY_SERVER)
    if given("ntfy_topic"):
        await set_setting(db, "ntfy_topic", values["ntfy_topic"].strip())
    if given("opsgenie_region") and values["opsgenie_region"].strip():
        await set_setting(db, "opsgenie_region", values["opsgenie_region"].strip().lower())
    for key in EXTRA_SECRET_KEYS:
        if values.get(f"{key}_clear") == "1":
            await set_setting(db, key, "")
        elif given(key) and values[key].strip():
            await set_setting(db, key, await encrypt_secret(db, values[key].strip()))



@router.post("/notifications/save")
@rate_limit(max_requests=10, window_seconds=60)
async def save_notifications(
    request: Request,
    notify_enabled:      str = Form("0"),
    notify_grace_minutes: str = Form("5"),
    correlation_min_failures: str = Form("3"),
    correlation_min_cycles:   str = Form("2"),
    telegram_bot_token:  str = Form(""),
    telegram_chat_id:    str = Form(""),
    discord_webhook_url: str = Form(""),
    webhook_url:         str = Form(""),
    webhook_secret:      str = Form(""),
    smtp_host:           str = Form(""),
    smtp_port:           str = Form("587"),
    smtp_user:           str = Form(""),
    smtp_password:       str = Form(""),
    smtp_from:           str = Form(""),
    smtp_to:             str = Form(""),
    notify_telegram_min_severity: str = Form("all"),
    notify_discord_min_severity:  str = Form("all"),
    notify_webhook_min_severity:  str = Form("all"),
    notify_email_min_severity:    str = Form("all"),
    # Teams / Slack / ntfy and the public URL. None = field not sent, keep the
    # stored value (older clients don't know these fields). Secret fields
    # left blank keep their stored value; *_clear="1" removes it.
    public_url:                str | None = Form(None),
    teams_enabled:             str | None = Form(None),
    teams_webhook_url:         str | None = Form(None),
    teams_webhook_url_clear:   str | None = Form(None),
    notify_teams_min_severity: str | None = Form(None),
    slack_enabled:             str | None = Form(None),
    slack_webhook_url:         str | None = Form(None),
    slack_webhook_url_clear:   str | None = Form(None),
    notify_slack_min_severity: str | None = Form(None),
    ntfy_enabled:              str | None = Form(None),
    ntfy_server_url:           str | None = Form(None),
    ntfy_topic:                str | None = Form(None),
    ntfy_token:                str | None = Form(None),
    ntfy_token_clear:          str | None = Form(None),
    notify_ntfy_min_severity:  str | None = Form(None),
    db: AsyncSession = Depends(get_db),
):
    if err := require_admin(request):
        return err
    form = await request.form()
    oncall = {k: (str(form[k]) if k in form else None) for k in ONCALL_FORM_KEYS}
    # The public URL is the installation's (sign-in redirects and alert links
    # of every tenant). The form sends it back unchanged; only an operator
    # may actually change it.
    if public_url is not None and not is_operator(request):
        current_url = ((await get_setting(db, "public_url", "")) or "").strip().rstrip("/")
        if public_url.strip().rstrip("/") != current_url:
            return JSONResponse({"ok": False, "error": PUBLIC_URL_OPERATOR_ONLY,
                                 "message": PUBLIC_URL_OPERATOR_ONLY,
                                 "code": "operator_required"}, status_code=403)
        public_url = None
    extra_error = _validate_extra_channels(
        public_url=public_url, teams_webhook_url=teams_webhook_url,
        slack_webhook_url=slack_webhook_url, ntfy_server_url=ntfy_server_url,
        ntfy_topic=ntfy_topic, opsgenie_region=oncall["opsgenie_region"],
    )
    if extra_error:
        return JSONResponse({"ok": False, "message": extra_error}, status_code=400)
    await set_setting(db, "notify_enabled", "1" if notify_enabled == "on" else "0")
    try:
        grace_val = str(max(0, int(notify_grace_minutes.strip() or "5")))
    except (ValueError, TypeError):
        grace_val = "5"
    await set_setting(db, "notify_grace_minutes", grace_val)

    try:
        min_fail = str(max(1, min(10, int(correlation_min_failures.strip() or "3"))))
    except (ValueError, TypeError):
        min_fail = "3"
    await set_setting(db, "correlation_min_failures", min_fail)
    try:
        min_cyc = str(max(1, min(10, int(correlation_min_cycles.strip() or "2"))))
    except (ValueError, TypeError):
        min_cyc = "2"
    await set_setting(db, "correlation_min_cycles", min_cyc)

    await set_setting(db, "telegram_chat_id", telegram_chat_id.strip())
    # Legacy channel secrets: encrypted at rest, blank keeps, <key>_clear removes.
    for key, val in (
        ("telegram_bot_token", telegram_bot_token),
        ("discord_webhook_url", discord_webhook_url),
        ("webhook_url", webhook_url),
        ("webhook_secret", webhook_secret),
    ):
        if form.get(f"{key}_clear") == "1":
            await set_setting(db, key, "")
        elif val.strip():
            await set_setting(db, key, await encrypt_secret(db, val.strip()))
    await set_setting(db, "smtp_host", smtp_host.strip())
    await set_setting(db, "smtp_port", smtp_port.strip() or "587")
    await set_setting(db, "smtp_user", smtp_user.strip())
    await set_setting(db, "smtp_from", smtp_from.strip())
    await set_setting(db, "smtp_to", smtp_to.strip())
    if smtp_password.strip():
        await set_setting(db, "smtp_password", await encrypt_secret(db, smtp_password.strip()))

    valid_severities = {"all", "warning", "error", "critical"}
    for key, val in [
        ("notify_telegram_min_severity", notify_telegram_min_severity),
        ("notify_discord_min_severity", notify_discord_min_severity),
        ("notify_webhook_min_severity", notify_webhook_min_severity),
        ("notify_email_min_severity", notify_email_min_severity),
    ]:
        await set_setting(db, key, val.strip() if val.strip() in valid_severities else "all")

    await _save_extra_channels(db, valid_severities, {
        "public_url": public_url,
        "teams_enabled": teams_enabled,
        "teams_webhook_url": teams_webhook_url,
        "teams_webhook_url_clear": teams_webhook_url_clear,
        "notify_teams_min_severity": notify_teams_min_severity,
        "slack_enabled": slack_enabled,
        "slack_webhook_url": slack_webhook_url,
        "slack_webhook_url_clear": slack_webhook_url_clear,
        "notify_slack_min_severity": notify_slack_min_severity,
        "ntfy_enabled": ntfy_enabled,
        "ntfy_server_url": ntfy_server_url,
        "ntfy_topic": ntfy_topic,
        "ntfy_token": ntfy_token,
        "ntfy_token_clear": ntfy_token_clear,
        "notify_ntfy_min_severity": notify_ntfy_min_severity,
        **oncall,
    })

    await db.commit()
    accept = request.headers.get("accept", "")
    if "application/json" in accept:
        return JSONResponse({"ok": True})
    return RedirectResponse(url="/settings?saved=1&tab=notifications", status_code=303)


@router.post("/digest/save")
@rate_limit(max_requests=10, window_seconds=60)
async def save_digest_settings(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    if err := require_admin(request):
        return err
    body = await request.json()
    digest_enabled = "1" if body.get("digest_enabled") else "0"
    digest_day = str(max(0, min(6, int(body.get("digest_day", 0)))))
    digest_hour = str(max(0, min(23, int(body.get("digest_hour", 9)))))

    await set_setting(db, "digest_enabled", digest_enabled)
    await set_setting(db, "digest_day", digest_day)
    await set_setting(db, "digest_hour", digest_hour)

    # No reschedule: the digest job ticks hourly and decides per tenant
    # (its day and hour in its time zone) when it runs.

    await log_action(db, request, "digest.settings.update")
    await db.commit()
    return JSONResponse({"ok": True})


@router.post("/notifications/test")
@rate_limit(max_requests=10, window_seconds=60)
async def test_notification(request: Request, db: AsyncSession = Depends(get_db)):
    if err := require_admin(request):
        return err
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        body = await request.json()
        channel = body.get("channel", "")
    else:
        form = await request.form()
        channel = form.get("channel", "")
    from notifications import (
        _send_telegram, _send_discord, _send_webhook, _send_email,
        _build_html_email, _log_notification, failure_text,
    )
    from database import get_setting
    from notification_channels import ChannelError, ChannelSecrets
    from services.tenant_keys import tenant_cipher
    from services.self_check import TEST_NOTIFICATION_TITLE
    revealed: list[str] = []   # never part of an answer or the history
    try:
        cipher = await tenant_cipher(db)
        secrets = ChannelSecrets(cipher.reveal)

        def reveal(value: str) -> str:
            plain = secrets.get(channel, value)
            if channel in secrets.errors:
                raise ChannelError(secrets.errors[channel])
            revealed.append(plain)
            return plain

        if channel == "telegram":
            token = reveal(await get_setting(db, "telegram_bot_token", ""))
            chat  = await get_setting(db, "telegram_chat_id", "")
            await _send_telegram(token, chat, "<b>Nodeglow Test</b>\nNotifications are working ✓")
        elif channel == "discord":
            url = reveal(await get_setting(db, "discord_webhook_url", ""))
            await _send_discord(url, "Nodeglow Test", "Notifications are working ✓", 0x3498db)
        elif channel == "webhook":
            url    = reveal(await get_setting(db, "webhook_url", ""))
            secret = reveal(await get_setting(db, "webhook_secret", ""))
            await _send_webhook(url, secret, "Nodeglow Test", "Notifications are working", "info")
        elif channel == "email":
            host  = await get_setting(db, "smtp_host", "")
            port  = int(await get_setting(db, "smtp_port", "587"))
            user  = await get_setting(db, "smtp_user", "")
            pw    = reveal(await get_setting(db, "smtp_password", ""))
            frm   = await get_setting(db, "smtp_from", "") or user
            to    = await get_setting(db, "smtp_to", "")
            html  = _build_html_email("Nodeglow Test", "Notifications are working ✓", "info")
            await _send_email(host, port, user, pw, frm, to,
                              "[Nodeglow] Test", "Nodeglow Test\nNotifications are working ✓", html)
        elif channel in EXTRA_CHANNELS:
            from notification_channels import build_link, load_config, make_send
            cfg = await load_config(db, get_setting, cipher.decrypt, secrets)
            if channel in secrets.errors:   # only the tested channel's own secret counts
                raise ChannelError(secrets.errors[channel])
            await make_send(cfg, channel, "Nodeglow Test", "Notifications are working ✓",
                            "info", build_link(cfg.public_url, None), link_path="/test")
        else:
            return JSONResponse({"ok": False, "message": "Unknown channel"}, status_code=400)
        await _log_notification(channel, TEST_NOTIFICATION_TITLE, "Manual test", "info", "sent")
        # The test ignores the global switch; say so, or a working test
        # reads as working alerting while nothing is sent.
        if await get_setting(db, "notify_enabled", "0") != "1":
            return JSONResponse({
                "ok": True, "notify_off": True,
                "message": "Test notification sent, but alerts are not sent: "
                           "Send notifications is off.",
            })
        return JSONResponse({"ok": True, "notify_off": False, "message": "Test notification sent"})
    except Exception as e:
        reason = failure_text(e, *revealed)
        log.error("Test notification failed: %s", reason)
        await _log_notification(channel, TEST_NOTIFICATION_TITLE, "Manual test", "info", "failed", reason)
        if isinstance(e, ChannelError):
            # Already names the channel.
            return JSONResponse({"ok": False, "message": reason}, status_code=500)
        return JSONResponse({"ok": False, "message": f"{channel}: {reason}"}, status_code=500)


@router.get("/notifications/history")
async def notification_history(db: AsyncSession = Depends(get_db)):
    """Return last 50 notification log entries."""
    from models.notification import NotificationLog
    result = await db.execute(
        select(NotificationLog)
        .order_by(NotificationLog.timestamp.desc())
        .limit(50)
    )
    logs = result.scalars().all()
    return JSONResponse([
        {
            "id": n.id,
            "timestamp": iso(n.timestamp),
            "channel": n.channel,
            "title": n.title,
            "severity": n.severity,
            "status": n.status,
            "error": n.error,
        }
        for n in logs
    ])
