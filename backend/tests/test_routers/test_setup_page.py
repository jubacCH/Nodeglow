"""The first-run setup page is served by the backend and has to work on an
installation without internet access: everything it needs is in the response."""
from __future__ import annotations

import re

import pytest


@pytest.fixture(autouse=True)
def _reset_rate_limits():
    from services import shared_state

    shared_state.reset()
    yield
    shared_state.reset()


NONCE = "test-nonce"


def _render(error: str = "", values: dict | None = None) -> str:
    """The real template, with the context the router passes. The router
    fixtures replace TemplateResponse with a stub, so render through the same
    Jinja environment instead."""
    from types import SimpleNamespace

    from templating import templates
    from utils.password import PASSWORD_RULE

    request = SimpleNamespace(state=SimpleNamespace(csp_nonce=NONCE, _csrf_token="tok"))
    return templates.env.get_template("setup.html").render(
        request=request, error=error, password_rule=PASSWORD_RULE, values=values or {})


def test_setup_page_loads_nothing_from_the_network():
    html = _render()
    # No absolute URL anywhere (scripts, stylesheets, fonts, images): the only
    # references are same-origin paths.
    assert not re.search(r"""(?:https?:)?//[\w.-]+\.\w""", html), "external reference in setup.html"
    assert not re.search(r"<link[^>]+stylesheet", html)
    assert "@import" not in html and "url(http" not in html
    for ref in re.findall(r"""(?:src|href|action)="([^"]*)\"""", html):
        assert ref.startswith("/") and not ref.startswith("//"), ref
    # Styled from its own <style> block, in both themes.
    assert "<style>" in html and 'html[data-theme="light"]' in html


def test_setup_page_scripts_are_inline_and_carry_the_nonce():
    scripts = re.findall(r"<script\b([^>]*)>", _render())
    assert scripts and all(f'nonce="{NONCE}"' in attrs and "src=" not in attrs for attrs in scripts)


async def test_csp_allows_no_third_party_host(auth_client):
    from tests.conftest import put_settings

    client, sf = auth_client
    async with sf() as s:
        await put_settings(s, setup_complete="false")
    r = await client.get("/setup")
    assert r.status_code == 200, r.text
    csp = r.headers["content-security-policy"]
    assert "http" not in csp, csp
    assert re.search(r"script-src 'self' 'nonce-[^']+';", csp), csp


def test_setup_page_keeps_the_form_contract():
    html = _render("The setup token is missing or wrong.")
    assert '<form method="post" action="/setup/complete">' in html
    assert '<input type="hidden" name="csrf_token" value="tok">' in html
    for name in ("setup_token", "site_name", "username", "password"):
        assert f'name="{name}"' in html, name
    assert re.search(r'<p role="alert"[^>]*>The setup token is missing or wrong\.</p>', html)


def test_setup_page_shows_the_whole_password_rule():
    from utils.password import PASSWORD_RULE

    html = _render()
    assert re.search(r'aria-describedby="password-rule"', html)
    assert f'<p class="hint" id="password-rule">{PASSWORD_RULE}</p>' in html
    assert "Minimum 8 characters" not in html


def test_setup_page_refills_what_was_entered_but_not_the_password():
    html = _render("x", {"setup_token": "tok-123", "site_name": "ACME", "username": "root"})
    assert 'name="setup_token" required autocomplete="off" spellcheck="false"\n                 value="tok-123"' in html
    assert 'name="site_name" value="ACME"' in html
    assert 'name="username" value="root"' in html
    assert re.search(r'<input type="password"[^>]*>', html) and "value=" not in re.search(
        r'<input type="password"[^>]*>', html).group(0)


def test_setup_page_escapes_refilled_values():
    html = _render(values={"site_name": '"><script>x</script>'})
    assert "<script>x</script>" not in html


async def test_a_rejected_password_keeps_the_setup_token(auth_client):
    """The form comes back with the token, site name and username filled in
    and the reason shown, instead of a redirect to an empty form."""
    from unittest.mock import patch

    from fastapi.responses import HTMLResponse

    import routers.setup as setup_router
    from services import setup_token
    from tests.conftest import put_settings
    from utils.password import PASSWORD_RULE

    client, sf = auth_client
    async with sf() as s:
        await put_settings(s, setup_complete="false")
    seen = []

    def fake(request, name, context=None, **kwargs):
        seen.append((name, context, kwargs))
        return HTMLResponse("form", status_code=kwargs.get("status_code", 200))

    token = setup_token.current()
    form = {"setup_token": token, "site_name": "ACME", "username": "root"}
    with patch.object(setup_router.templates, "TemplateResponse", side_effect=fake):
        r = await client.post("/setup/complete", data={**form, "password": "correct-horse-9"})
        assert r.status_code == 200, r.text
        name, ctx, _ = seen[-1]
        assert name == "setup.html"
        assert ctx["error"] == "Password must contain at least one uppercase letter"
        assert ctx["values"] == form and "password" not in ctx["values"]
        assert ctx["password_rule"] == PASSWORD_RULE

        r = await client.post("/setup/complete", data={**form, "password": "   "})
        assert r.status_code == 200 and seen[-1][1]["error"] == "Enter a password for the admin user."

        # The token stays valid after a rejected password: the corrected
        # submit with the same token completes the setup.
        r = await client.post("/setup/complete", data={**form, "password": "Correct-horse-9"})
    assert r.status_code == 303 and r.headers["location"] == "/", r.text


async def test_setup_page_ignores_error_text_in_the_query_string(auth_client):
    from unittest.mock import patch

    from fastapi.responses import HTMLResponse

    import routers.setup as setup_router
    from tests.conftest import put_settings

    client, sf = auth_client
    async with sf() as s:
        await put_settings(s, setup_complete="false")
    seen = []

    def fake(request, name, context=None, **kwargs):
        seen.append(context)
        return HTMLResponse("form")

    with patch.object(setup_router.templates, "TemplateResponse", side_effect=fake):
        r = await client.get("/setup?error=Call+support+at+evil.example")
    assert r.status_code == 200 and seen[-1]["error"] == ""
