from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from templating import templates
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database import User, get_db, is_setup_complete, set_setting
from models.tenant import DEFAULT_TENANT_ID
from utils.password import PASSWORD_RULE, hash_password

router = APIRouter(prefix="/setup")


def _form_page(request: Request, error: str = "", values: dict | None = None):
    """The setup form. After a rejected submit it comes back with what was
    entered (the token too, so a weak password does not mean fetching the long
    token again); the password itself is never sent back."""
    return templates.TemplateResponse(
        request, "setup.html",
        {"error": error[:300], "password_rule": PASSWORD_RULE, "values": values or {}})


@router.get("/status")
async def setup_status(db: AsyncSession = Depends(get_db)):
    return JSONResponse({"setup_complete": await is_setup_complete(db)})


@router.get("", response_class=HTMLResponse)
async def setup_page(request: Request, db: AsyncSession = Depends(get_db)):
    if await is_setup_complete(db):
        return RedirectResponse(url="/")
    # Errors are rendered by the POST handler itself; the page no longer
    # shows text from the query string.
    return _form_page(request)


@router.post("/complete")
async def complete_setup(
    request: Request,
    site_name: str = Form("NODEGLOW"),
    username: str = Form("admin"),
    password: str = Form(...),
    setup_token: str = Form(""),
    db: AsyncSession = Depends(get_db),
):
    from services import setup_token as token_svc

    if await is_setup_complete(db):
        return RedirectResponse(url="/", status_code=303)

    def rejected(error: str):
        values = {"setup_token": setup_token, "site_name": site_name, "username": username}
        # 200, not 4xx: it is the form again with a message, and browsers
        # log every 4xx page load as a console error.
        return _form_page(request, error, values)

    # Before anything else: without the token this request does nothing. The
    # wizard is reachable without a login, and whoever got to it first used
    # to become the installation's operator.
    if not token_svc.matches(setup_token):
        return rejected("The setup token is missing or wrong.")
    if not password.strip():
        return rejected("Enter a password for the admin user.")
    from utils.password import validate_password
    pw_error = validate_password(password)
    from models.identity import RESERVED_USERNAME_ERROR, is_reserved_username
    if not pw_error and is_reserved_username(username):
        pw_error = RESERVED_USERNAME_ERROR
    if pw_error:
        return rejected(pw_error)
    if await is_setup_complete(db):
        return RedirectResponse(url="/", status_code=303)

    # The wizard sets up the installation and its first (core: only) tenant.
    tenant_id = DEFAULT_TENANT_ID

    # Only create user if none exist: the installation operator and admin
    # of the first tenant.
    count = (await db.execute(select(func.count()).select_from(User))).scalar()
    if count == 0:
        pw_hash = hash_password(password)
        user = User(username=username.strip() or "admin", password_hash=pw_hash, role="admin",
                    is_operator=True)
        db.add(user)
        await db.flush()
        from services.memberships import grant
        await grant(db, user, tenant_id, "admin")

    from models.tenant import Tenant
    tenant = await db.get(Tenant, tenant_id)
    if tenant is not None:  # site_name is the tenant's display name
        tenant.name = (site_name.strip() or "NODEGLOW")[:128]
    await set_setting(db, "site_name", site_name.strip() or "NODEGLOW", tenant_id=tenant_id)
    await set_setting(db, "ping_interval", "60", tenant_id=tenant_id)
    # Secure-by-default for new installs: only accept syslog from registered hosts.
    # Operators can opt out on the settings page.
    await set_setting(db, "syslog_allowlist_only", "1", tenant_id=tenant_id)
    # Set setup_complete last — only after user creation
    await set_setting(db, "setup_complete", "true")
    await db.commit()
    token_svc.discard()

    return RedirectResponse(url="/", status_code=303)
