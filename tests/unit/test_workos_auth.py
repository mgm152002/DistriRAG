"""WorkOS AuthKit access tokens: signature, issuer, expiry and role-to-group mapping."""
import time
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from api import workos_auth
from api.errors import ApiError
from common.config import Settings
from common.egress import EgressGuard

CLIENT = "client_test123"
KNOWN = {"all-staff", "clinical", "physicians", "nursing", "pharmacy", "doc-admins", "compliance", "operators"}
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def fake_jwks(monkeypatch):
    urls = []

    def client(url):
        urls.append(url)
        return SimpleNamespace(get_signing_key_from_jwt=lambda token: SimpleNamespace(key=KEY.public_key()))

    monkeypatch.setattr(workos_auth, "jwks_client", client)
    workos_auth._names.clear()
    return urls


def settings(**overrides):
    return Settings(_env_file=None, auth_mode="oidc", workos_client_id=CLIENT, **overrides)


def token(key=KEY, **claims):
    body = {"sub": "user_01ABC", "sid": "session_1", "iss": f"https://api.workos.com/user_management/{CLIENT}",
            "exp": int(time.time()) + 300, **claims}
    return jwt.encode(body, key, algorithm="RS256")


def test_a_valid_token_becomes_a_user_with_mapped_groups(fake_jwks):
    user = workos_auth.workos_user(token(role="admin"), settings(), KNOWN)
    assert user.user_id == "user_01ABC"
    assert user.groups == {"all-staff", "doc-admins", "compliance", "operators"}
    assert user.roles == ("doc-admins", "compliance", "operators")
    assert fake_jwks == [f"https://api.workos.com/sso/jwks/{CLIENT}"]


def test_role_slugs_that_name_groups_grant_them_and_unknown_roles_grant_nothing_extra():
    user = workos_auth.workos_user(token(roles=["physicians", "clinical", "superuser"]), settings(), KNOWN)
    assert user.groups == {"all-staff", "physicians", "clinical"} and user.roles == ()
    member = workos_auth.workos_user(token(role="member"), settings(), KNOWN)
    assert member.groups == {"all-staff"}


@pytest.mark.parametrize(("role", "groups"), [
    ("attending-physician", {"clinical", "physicians"}),
    ("org-registered-nurse", {"clinical", "nursing"}),
    ("org-clinical-pharmacist", {"clinical", "pharmacy"}),
    ("org-knowledge-admin", {"doc-admins"}),
    ("org-compliance-officer", {"compliance"}),
    ("org-platform-operator", {"operators"}),
    ("org-admin", {"doc-admins", "compliance", "operators"}),
    ("member", set()),
])
def test_default_roles_mirror_the_demo_personas_with_or_without_the_org_prefix(role, groups):
    assert workos_auth.workos_user(token(role=role), settings(), KNOWN).groups == {"all-staff"} | groups


def test_role_mapping_is_configurable():
    s = settings(workos_role_groups={"nurse": ["clinical", "nursing"]})
    assert workos_auth.workos_user(token(role="nurse"), s, KNOWN).groups == {"all-staff", "clinical", "nursing"}


@pytest.mark.parametrize("bad", [
    lambda: token(key=OTHER),
    lambda: token(exp=int(time.time()) - 10),
    lambda: token(iss="https://evil.example"),
    lambda: token(iss="https://api.workos.com/user_management/client_someone_else"),
    lambda: "not-a-jwt",
])
def test_forged_expired_or_foreign_tokens_are_rejected(bad):
    with pytest.raises(ApiError) as caught:
        workos_auth.workos_user(bad(), settings(), KNOWN)
    assert caught.value.status == 401


def test_an_egress_policy_without_workos_is_reported_not_treated_as_a_bad_token():
    with pytest.raises(ApiError) as caught:
        workos_auth.workos_user(token(), settings(), KNOWN, EgressGuard(["localhost"]))
    assert caught.value.status == 503 and "ALLOWED_HOSTS" in str(caught.value.detail)
    assert workos_auth.workos_user(token(), settings(), KNOWN, EgressGuard(["api.workos.com"])).user_id == "user_01ABC"


def test_display_name_lookup_is_optional_and_failures_do_not_block_sign_in(monkeypatch):
    calls = []

    def get(url, headers, timeout):
        calls.append((url, headers["Authorization"]))
        return SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: {"first_name": "Priya", "last_name": "Rao", "email": "p@x.test"})

    monkeypatch.setattr(workos_auth.httpx, "get", get)
    assert workos_auth.workos_user(token(), settings(), KNOWN).display_name == ""  # no API key: no lookup
    assert calls == []
    s = settings(workos_api_key="sk_test_123")
    assert workos_auth.workos_user(token(), s, KNOWN).display_name == "Priya Rao"
    assert workos_auth.workos_user(token(), s, KNOWN).display_name == "Priya Rao"  # cached
    assert calls == [("https://api.workos.com/user_management/users/user_01ABC", "Bearer sk_test_123")]

    def broken(*args, **kwargs):
        raise RuntimeError("down")

    monkeypatch.setattr(workos_auth.httpx, "get", broken)
    workos_auth._names.clear()
    assert workos_auth.workos_user(token(), s, KNOWN).display_name == ""


async def test_auth_config_publishes_only_the_public_client_settings():
    from api.routes.authentication import config

    s = settings(workos_api_key="sk_test_secret", workos_redirect_uri="https://app.test/callback")
    body = await config(SimpleNamespace(settings=s))
    assert body["workos"] == {"client_id": CLIENT, "redirect_uri": "https://app.test/callback", "dev_mode": True}
    assert "sk_test_secret" not in str(body)
    local = await config(SimpleNamespace(settings=Settings(_env_file=None, auth_mode="local", workos_client_id=CLIENT)))
    assert local["workos"] is None
