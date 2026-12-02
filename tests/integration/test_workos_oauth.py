"""Sign in with WorkOS beside password and demo sign-in: state check, account linking, separate sessions and chats."""
from urllib.parse import parse_qs, urlparse

import pytest

from api import workos_oauth
from api.local_auth import seed_demo_accounts
from tests.integration.api_client import build_state, client
from tests.integration.factories import scalar

WORKOS_USER = {"id": "user_01WORKOS", "email": "Jordan@Example.test", "email_verified": True,
               "first_name": "Jordan", "last_name": "Kim"}


@pytest.fixture
async def oauth(pool, tmp_path, monkeypatch):
    state = build_state(pool, None, tmp_path, auth_mode="local", demo_accounts_enabled=True,
                        workos_client_id="client_test", workos_api_key="sk_test_key",
                        workos_redirect_uri="http://test/api/auth/workos/callback")
    await seed_demo_accounts(state)
    exchanged = []

    async def exchange(settings, code, guard=None, transport=None):
        exchanged.append(code)
        return {"user": dict(state.extras.get("workos_user", WORKOS_USER)), "access_token": None}

    monkeypatch.setattr(workos_oauth, "exchange", exchange)
    async with client(state) as api:
        yield api, state, exchanged


async def start(api) -> str:
    response = await api.get("/api/auth/workos/start")
    assert response.status_code == 302
    location = urlparse(response.headers["location"])
    query = parse_qs(location.query)
    assert location.netloc == "api.workos.com" and location.path == "/user_management/authorize"
    assert query["client_id"] == ["client_test"] and query["provider"] == ["authkit"]
    assert query["redirect_uri"] == ["http://test/api/auth/workos/callback"]
    return query["state"][0]


async def test_config_offers_workos_beside_demo_accounts(oauth):
    api, _, _ = oauth
    config = (await api.get("/api/auth/config")).json()
    assert config["mode"] == "local" and config["demo_accounts"]
    assert config["oauth"] == [{"id": "workos", "label": "WorkOS", "start": "/api/auth/workos/start"}]
    assert "sk_test_key" not in str(config)


async def test_workos_sign_in_creates_an_account_with_its_own_session(oauth, pool):
    api, _, exchanged = oauth
    state = await start(api)
    response = await api.get(f"/api/auth/workos/callback?code=abc&state={state}")
    assert response.status_code == 303 and response.headers["location"] == "/"
    assert exchanged == ["abc"]
    me = (await api.get("/api/me")).json()
    assert me["name"] == "Jordan Kim" and me["email"] == "jordan@example.test" and me["groups"] == ["all-staff"]
    assert await scalar(pool, "SELECT workos_user_id FROM user_accounts WHERE email='jordan@example.test'") == \
        "user_01WORKOS"
    # The account has no password: password sign-in must fail.
    failed = await api.post("/api/auth/login", json={"email": "jordan@example.test", "password": "!workos"})
    assert failed.status_code == 401
    # Signing in again reuses the same account.
    await api.post("/api/auth/logout")
    state = await start(api)
    await api.get(f"/api/auth/workos/callback?code=def&state={state}")
    assert (await api.get("/api/me")).json()["user_id"] == me["user_id"]
    assert await scalar(pool, "SELECT count(*) FROM user_accounts WHERE workos_user_id='user_01WORKOS'") == 1


async def test_a_wrong_or_missing_state_is_refused_without_calling_workos(oauth):
    api, _, exchanged = oauth
    await start(api)
    for query in ("code=abc&state=forged", "code=abc"):
        response = await api.get(f"/api/auth/workos/callback?{query}")
        assert response.status_code == 303 and response.headers["location"] == "/login?error=oauth_state"
    cancelled = await api.get("/api/auth/workos/callback?error=access_denied")
    assert cancelled.headers["location"] == "/login?error=oauth_cancelled"
    assert exchanged == [] and (await api.get("/api/me")).status_code == 401


async def test_demo_and_password_accounts_cannot_be_taken_over_by_email(oauth):
    api, state, _ = oauth
    state.extras["workos_user"] = {**WORKOS_USER, "id": "user_02", "email": "alex@distrirag.demo"}
    response = await api.get(f"/api/auth/workos/callback?code=abc&state={await start(api)}")
    assert response.headers["location"] == "/login?error=account_exists"
    await api.post("/api/auth/register", json={"name": "Pat Lee", "email": "pat@example.test",
                                               "password": "a strong password here"})
    await api.post("/api/auth/logout")
    state.extras["workos_user"] = {**WORKOS_USER, "id": "user_03", "email": "pat@example.test", "email_verified": False}
    response = await api.get(f"/api/auth/workos/callback?code=abc&state={await start(api)}")
    assert response.headers["location"] == "/login?error=account_exists"
    state.extras["workos_user"] = {**WORKOS_USER, "id": "user_03", "email": "pat@example.test"}
    response = await api.get(f"/api/auth/workos/callback?code=abc&state={await start(api)}")
    assert response.headers["location"] == "/"
    assert (await api.get("/api/me")).json()["name"] == "Pat Lee"  # linked to the verified, existing account


async def test_each_account_sees_only_its_own_chats(oauth, pool):
    api, _, _ = oauth
    await api.get(f"/api/auth/workos/callback?code=abc&state={await start(api)}")
    async with api.stream("POST", "/api/chat", json={"message": "What is the hand hygiene policy?"}) as response:
        assert response.status_code == 200
        [line async for line in response.aiter_lines()]
    workos_chats = (await api.get("/api/conversations")).json()
    assert len(workos_chats) == 1
    await api.post("/api/auth/logout")
    assert (await api.post("/api/auth/demo/alex")).status_code == 200
    assert (await api.get("/api/conversations")).json() == []


async def test_the_workos_role_sets_groups_at_each_sign_in_including_demotion(oauth, monkeypatch):
    api, state, _ = oauth
    claims = {"current": {"role": "org-admin"}}
    monkeypatch.setattr(workos_oauth, "token_claims", lambda settings, token: claims["current"])

    async def sign_in():
        await api.post("/api/auth/logout")
        await api.get(f"/api/auth/workos/callback?code=abc&state={await start(api)}")
        return (await api.get("/api/me")).json()["groups"]

    assert await sign_in() == ["all-staff", "compliance", "doc-admins", "operators"]
    me = (await api.get("/api/me")).json()
    assert me["role"] == "Administrator" and me["is_workos"] is True
    claims["current"] = {"role": "org-registered-nurse"}
    assert await sign_in() == ["all-staff", "clinical", "nursing"]
    assert (await api.get("/api/me")).json()["role"] == "Registered nurse"
    claims["current"] = {"role": "member"}
    assert await sign_in() == ["all-staff"]
    assert (await api.get("/api/me")).json()["role"] == "Staff member"
    claims["current"] = {"role": "attending-physician"}
    assert await sign_in() == ["all-staff", "clinical", "physicians"]
    claims["current"] = None  # role unreadable this time: keep what the account had
    assert await sign_in() == ["all-staff", "clinical", "physicians"]
