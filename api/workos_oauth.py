"""Sign in with WorkOS (AuthKit) as an extra option in local mode.

The browser goes to AuthKit; WorkOS returns a one-time code to /api/auth/workos/callback; the server exchanges it
with its API key, links or creates a local account, and starts the same cookie session as a password sign-in. Each
WorkOS user therefore has their own account and conversation history, alongside the demo accounts."""
import secrets
import uuid
from urllib.parse import urlencode

import httpx
import jwt

from api.errors import ApiError
from api.workos_auth import groups_for, jwks_client

STATE_COOKIE = "distrirag_oauth_state"
NO_PASSWORD = "!workos"  # never a valid scrypt hash, so password sign-in always fails for these accounts
# Job titles for WorkOS role slugs; any other slug becomes "Clinical pharmacist"-style text.
TITLES = {"admin": "Administrator", "knowledge-admin": "Knowledge administrator",
          "platform-operator": "Platform operator", "compliance-officer": "Compliance officer"}


def enabled(settings) -> bool:
    return (settings.auth_mode == "local" and bool(settings.workos_client_id)
            and bool(settings.workos_api_key.get_secret_value()))


def redirect_uri(settings, request) -> str:
    if settings.workos_redirect_uri:
        return settings.workos_redirect_uri
    return str(request.base_url).rstrip("/") + "/api/auth/workos/callback"


def authorize_url(settings, request, state: str) -> str:
    query = urlencode({"client_id": settings.workos_client_id, "redirect_uri": redirect_uri(settings, request),
                       "response_type": "code", "provider": "authkit", "state": state})
    return f"{settings.workos_api_url.rstrip('/')}/user_management/authorize?{query}"


def new_state() -> str:
    return secrets.token_urlsafe(32)


async def exchange(settings, code: str, guard=None, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    url = f"{settings.workos_api_url.rstrip('/')}/user_management/authenticate"
    if guard:
        try:
            guard.check(url)
        except Exception as error:
            raise ApiError(503, "identity_provider_blocked",
                           "WorkOS sign-in is not reachable: add api.workos.com to ALLOWED_HOSTS.") from error
    body = {"client_id": settings.workos_client_id, "client_secret": settings.workos_api_key.get_secret_value(),
            "grant_type": "authorization_code", "code": code}
    try:
        async with httpx.AsyncClient(timeout=10, transport=transport) as client:
            response = await client.post(url, json=body)
    except httpx.HTTPError as error:
        raise ApiError(502, "workos_unavailable", "WorkOS did not respond. Try again.") from error
    if response.status_code >= 400:
        raise ApiError(401, "workos_rejected", "WorkOS did not accept this sign-in. Try again.")
    data = response.json()
    if not isinstance(data.get("user"), dict) or not data["user"].get("id") or not data["user"].get("email"):
        raise ApiError(502, "workos_unavailable", "WorkOS returned an unexpected response.")
    return data


def role_title(claims: dict) -> str:
    """A job title from the WorkOS role slug: "org-clinical-pharmacist" -> "Clinical pharmacist"."""
    roles = [claims["role"]] if isinstance(claims.get("role"), str) else []
    roles += [r for r in claims.get("roles") or [] if isinstance(r, str)]
    slug = next((r.removeprefix("org-") for r in roles if r.removeprefix("org-") != "member"), "")
    return TITLES.get(slug) or (slug.replace("-", " ").capitalize() if slug else "Staff member")


def token_claims(settings, access_token: str | None) -> dict | None:
    """Role claims from the access token WorkOS just issued, verified. None when they cannot be read."""
    if not access_token:
        return None
    url = f"{settings.workos_api_url.rstrip('/')}/sso/jwks/{settings.workos_client_id}"
    try:
        key = jwks_client(url).get_signing_key_from_jwt(access_token).key
        return jwt.decode(access_token, key, algorithms=["RS256"], options={"verify_aud": False})
    except Exception:
        return None


async def link_account(conn, settings, data: dict, known: set[str]) -> str:
    """The local account for this WorkOS user: found by WorkOS ID, linked by verified email, or created."""
    user = data["user"]
    email = str(user["email"]).strip().lower()
    name = " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p) or email
    claims = token_claims(settings, data.get("access_token"))
    # None: the role could not be read this time, so existing groups are kept rather than reset.
    mapped = sorted(groups_for(claims, settings.workos_role_groups, known)) if claims is not None else None
    title = role_title(claims) if claims is not None else "Staff member"
    row = await (await conn.execute("SELECT user_id, disabled_at FROM user_accounts WHERE workos_user_id=%s",
                                    (user["id"],))).fetchone()
    if row is None:
        existing = await (await conn.execute(
            "SELECT user_id, disabled_at, is_demo, workos_user_id FROM user_accounts WHERE email=%s",
            (email,))).fetchone()
        if existing is not None:
            if existing[2] or existing[3] or not user.get("email_verified"):
                raise ApiError(409, "account_exists",
                               "An account with this email already exists. Sign in with its password instead.")
            await conn.execute("UPDATE user_accounts SET workos_user_id=%s WHERE user_id=%s", (user["id"], existing[0]))
            row = existing[:2]
        else:
            uid = str(uuid.uuid4())
            await conn.execute(
                "INSERT INTO user_accounts(user_id,email,display_name,role_name,groups,password_hash,workos_user_id) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (uid, email, name, title, mapped or ["all-staff"], NO_PASSWORD, user["id"]))
            return uid
    if row[1] is not None:
        raise ApiError(403, "account_disabled", "This account is disabled. Contact your administrator.")
    # The WorkOS role decides a linked account's groups, so a role changed or removed in WorkOS applies here at the
    # next sign-in (a demotion included).
    if mapped is not None:
        await conn.execute("UPDATE user_accounts SET groups=%s, role_name=%s WHERE user_id=%s",
                           (mapped, title, row[0]))
    return row[0]
