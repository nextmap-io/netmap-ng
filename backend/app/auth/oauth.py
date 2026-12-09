import logging

from authlib.integrations.starlette_client import OAuth, OAuthError
from starlette.requests import Request
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse

from app.config import Settings, get_settings

logger = logging.getLogger("netmap.auth")
router = APIRouter(prefix="/auth", tags=["auth"])
oauth = OAuth()


def setup_oauth(settings: Settings):
    if not settings.oauth_client_id:
        if settings.auth_disabled:
            logger.warning(
                "AUTH_DISABLED=true — all endpoints are unauthenticated. "
                "Do NOT use this in production."
            )
        else:
            logger.warning(
                "OAUTH_CLIENT_ID not set and AUTH_DISABLED is false. "
                "All API requests will return 401. Set AUTH_DISABLED=true for local dev."
            )
        return
    # Build server_metadata_url from authorize_url if it's an Entra ID URL
    server_metadata = None
    if "login.microsoftonline.com" in settings.oauth_authorize_url:
        # Extract tenant from the authorize URL
        parts = settings.oauth_authorize_url.split("/")
        tenant_idx = parts.index("login.microsoftonline.com") + 1
        if tenant_idx < len(parts):
            tenant = parts[tenant_idx]
            server_metadata = f"https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration"
            logger.info("Using Entra ID OIDC discovery: %s", server_metadata)

    oauth.register(
        name="provider",
        client_id=settings.oauth_client_id,
        client_secret=settings.oauth_client_secret,
        server_metadata_url=server_metadata,
        authorize_url=settings.oauth_authorize_url if not server_metadata else None,
        access_token_url=settings.oauth_token_url if not server_metadata else None,
        userinfo_endpoint=settings.oauth_userinfo_url,
        client_kwargs={"scope": settings.oauth_scopes},
    )


async def get_current_user(request: Request):
    """Extract user from session. Requires explicit AUTH_DISABLED=true to skip."""
    settings = get_settings()
    if settings.auth_disabled and not settings.oauth_client_id:
        return {
            "sub": "local",
            "name": "Local User",
            "email": "local@localhost",
            "roles": [],
        }
    if not settings.oauth_client_id:
        raise HTTPException(status_code=401, detail="Authentication not configured")
    user = request.session.get("user")
    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return user


async def get_optional_user(request: Request):
    """Like get_current_user but returns None instead of 401."""
    settings = get_settings()
    if settings.auth_disabled and not settings.oauth_client_id:
        return {
            "sub": "local",
            "name": "Local User",
            "email": "local@localhost",
            "roles": [],
        }
    user = request.session.get("user")
    return user  # None if not logged in


@router.get("/login")
async def login(request: Request):
    settings = get_settings()
    if not settings.oauth_client_id:
        return RedirectResponse(url="/")
    redirect_uri = f"{settings.app_base_url}/auth/callback"
    return await oauth.provider.authorize_redirect(request, redirect_uri)


_LOGIN_RETRY_KEY = "login_retry"
_SESSION_COOKIE = "session"  # SessionMiddleware's default cookie name

_LOGIN_FAILED_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Sign-in failed</title></head>
<body style="font-family:sans-serif;max-width:32rem;margin:4rem auto">
<h1>Sign-in failed</h1>
<p>The identity provider's response could not be verified (an expired or
already used sign-in link, or blocked cookies).</p>
<p><a href="/auth/login">Sign in again</a></p>
</body></html>"""


@router.get("/callback")
async def callback(request: Request):
    logger.info("OAuth callback - session keys: %s", list(request.session.keys()))
    try:
        token = await oauth.provider.authorize_access_token(request)
    except OAuthError as e:
        # Stale/replayed callback, state mismatch (two tabs, back button),
        # denied consent... Not a server error: retry the login once, and if
        # it fails again (or the session cookie is not coming back, which
        # would make every retry fail) show a page instead of looping.
        logger.warning(
            "OAuth callback rejected: %s",
            (e.error or type(e).__name__)[:200],
        )
        can_retry = (
            _SESSION_COOKIE in request.cookies
            and _LOGIN_RETRY_KEY not in request.session
        )
        if can_retry:
            request.session[_LOGIN_RETRY_KEY] = True
            return RedirectResponse(url="/auth/login", status_code=302)
        request.session.pop(_LOGIN_RETRY_KEY, None)
        return HTMLResponse(_LOGIN_FAILED_PAGE, status_code=400)
    except Exception as e:
        # IdP unreachable, invalid token response...: a real server error.
        logger.error(
            "OAuth callback error: %s - session has %d keys", e, len(request.session)
        )
        raise
    request.session.pop(_LOGIN_RETRY_KEY, None)
    userinfo = token.get("userinfo")
    if not userinfo:
        userinfo = await oauth.provider.userinfo(token=token)

    # Authlib's "userinfo" holds the verified ID token claims, roles included.
    settings = get_settings()
    roles = _extract_roles(userinfo, settings.oauth_roles_claim)

    subject = str(userinfo.get("sub") or "").strip()
    email = str(
        userinfo.get("email") or userinfo.get("preferred_username") or ""
    ).strip()
    if not subject or not email:
        logger.warning("OAuth identity is missing a subject or email")
        raise HTTPException(
            401, "Identity provider response is missing required claims"
        )

    request.session["user"] = {
        "sub": subject,
        "name": userinfo.get("name", ""),
        "email": email,
        "roles": roles,
    }
    return RedirectResponse(url="/")


@router.post("/logout")
async def logout(request: Request):
    request.session.clear()
    # 303 so the browser follows the redirect with a GET.
    return RedirectResponse(url="/", status_code=303)


@router.get("/me")
async def me(user=Depends(get_current_user)):
    settings = get_settings()
    return {
        **user,
        "is_editor": _has_role(user, settings.oauth_editor_role),
        "is_admin": _is_admin(user, settings.oauth_admin_role),
    }


def _extract_roles(data: dict, claim_path: str) -> list[str]:
    """Extract roles from token claims using dot-notation path.
    Supports: 'roles', 'realm_access.roles', 'resource_access.client.roles'
    """
    obj = data
    for key in claim_path.split("."):
        if isinstance(obj, dict):
            obj = obj.get(key)  # type: ignore[assignment]
        else:
            return []
    if isinstance(obj, list):
        return [str(r) for r in obj]
    if isinstance(obj, str):
        return [obj]
    return []


def _has_role(user: dict, role: str) -> bool:
    """Check if user has a specific role. Empty role = everyone has it."""
    if not role:
        return True
    return role in user.get("roles", [])


def _is_admin(user: dict, role: str) -> bool:
    """Admin is never implied: an empty admin role means nobody is admin."""
    return bool(role) and role in user.get("roles", [])
