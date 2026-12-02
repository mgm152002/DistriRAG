"""WorkOS AuthKit access tokens (AUTH_MODE=oidc with WORKOS_CLIENT_ID set).

The browser signs in with AuthKit and sends its access token as a bearer token. The token is verified against the
client's JWKS; its role(s) map to DistriRAG groups. Every signed-in user is in `all-staff`."""
import time
from functools import lru_cache

import httpx
import jwt
from jwt import PyJWKClient

from api.errors import ApiError
from common.models import User

ROLE_GROUPS = ("doc-admins", "compliance", "operators")
NAME_TTL = 600.0
_names: dict[str, tuple[float, str]] = {}


@lru_cache(maxsize=4)
def jwks_client(url: str) -> PyJWKClient:
    return PyJWKClient(url, cache_keys=True, lifespan=3600)


def issuers(api_url: str, client_id: str) -> list[str]:
    base = api_url.rstrip("/")
    return [base, f"{base}/", f"{base}/user_management/{client_id}"]


def groups_for(claims: dict, role_groups: dict[str, list[str]], known: set[str]) -> frozenset[str]:
    roles = list(claims.get("roles") or [])
    if isinstance(claims.get("role"), str):
        roles.append(claims["role"])
    groups = {"all-staff"}
    for role in roles:
        if not isinstance(role, str):
            continue
        role = role.removeprefix("org-")  # WorkOS's prefix for organization-scoped roles
        groups.update(role_groups.get(role, []))
        if role in known:
            groups.add(role)
    return frozenset(group for group in groups if group in known)


def display_name(settings, user_id: str, guard=None) -> str:
    key = settings.workos_api_key.get_secret_value()
    if not key:
        return ""
    cached = _names.get(user_id)
    if cached and time.monotonic() - cached[0] < NAME_TTL:
        return cached[1]
    url = f"{settings.workos_api_url.rstrip('/')}/user_management/users/{user_id}"
    name = ""
    try:
        if guard:
            guard.check(url)
        response = httpx.get(url, headers={"Authorization": f"Bearer {key}"}, timeout=5)
        response.raise_for_status()
        data = response.json()
        parts = (data.get("first_name"), data.get("last_name"))
        name = " ".join(part for part in parts if part) or data.get("email", "")
    except Exception:  # the name is cosmetic: sign-in must not depend on it
        name = ""
    _names[user_id] = (time.monotonic(), name)
    return name


def workos_user(token: str, settings, known: set[str], guard=None) -> User:
    client_id = settings.workos_client_id
    url = f"{settings.workos_api_url.rstrip('/')}/sso/jwks/{client_id}"
    if guard:
        try:
            guard.check(url)
        except Exception as error:
            raise ApiError(503, "identity_provider_blocked",
                           "WorkOS sign-in is not reachable: add api.workos.com to ALLOWED_HOSTS.") from error
    try:
        key = jwks_client(url).get_signing_key_from_jwt(token).key
        claims = jwt.decode(token, key, algorithms=["RS256"], options={"verify_aud": False, "require": ["exp", "sub"]})
    except Exception as error:
        raise ApiError(401, "invalid_token", "Your sign-in has expired or is invalid. Sign in again.") from error
    if claims.get("iss") not in issuers(settings.workos_api_url, client_id):
        raise ApiError(401, "invalid_token", "The sign-in token was issued for another application.")
    groups = groups_for(claims, settings.workos_role_groups, known)
    return User(user_id=claims["sub"], groups=groups, display_name=display_name(settings, claims["sub"], guard),
                roles=tuple(group for group in ROLE_GROUPS if group in groups))
