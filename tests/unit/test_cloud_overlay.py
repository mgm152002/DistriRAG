"""The HTTPS overlay: the app sits behind Caddy only, and trusts Caddy's forwarded scheme.

Without the forwarded scheme the app sees http while browsers send an https Origin, so the same-origin check
rejected every sign-in and sign-out once the deployment moved to HTTPS."""
import pathlib

import yaml

OVERLAY = pathlib.Path(__file__).resolve().parents[2] / "deploy" / "cloud" / "docker-compose.cloud.yml"


class ComposeLoader(yaml.SafeLoader):
    pass


ComposeLoader.add_constructor("!reset", lambda loader, node: loader.construct_sequence(node))


def test_app_trusts_forwarded_headers_and_is_reachable_only_through_caddy():
    app = yaml.load(OVERLAY.read_text(), Loader=ComposeLoader)["services"]["app"]  # noqa: S506 - SafeLoader subclass
    assert app["environment"]["FORWARDED_ALLOW_IPS"] == "*"
    assert not app.get("ports")  # `!reset []`: only Caddy is published, so no client can spoof the headers
    assert app["env_file"][0]["path"] == ".env.cloud"


def test_origin_check_accepts_https_when_the_proxy_says_so():
    from starlette.requests import Request

    from api.local_auth import validate_origin

    scope = {"type": "http", "method": "POST", "path": "/api/auth/logout", "scheme": "https", "server": ("h", 443),
             "headers": [(b"host", b"35.184.233.38.sslip.io"), (b"origin", b"https://35.184.233.38.sslip.io")]}
    validate_origin(Request(scope))
