"""Call-time network switch for the official Vertex AI endpoint only."""
from urllib.parse import urlparse

from common.egress import EgressBlocked
from common.llm.gemini import is_vertex_host
from common.llm.preferences import ChatPreferences


class VertexNetworkGuard:
    def __init__(self, path: str, base_guard=None, airgapped: bool = False) -> None:
        self.path, self.base_guard, self.airgapped = path, base_guard, airgapped

    def check(self, url: str) -> None:
        saved = ChatPreferences(self.path).read()
        parsed = urlparse(url)
        if self.airgapped or saved.get("network_access") is False:
            raise EgressBlocked("External AI network access is disabled in Settings.")
        if (parsed.scheme != "https" or not is_vertex_host(parsed.hostname) or parsed.port not in (None, 443)
                or parsed.username or parsed.password):
            raise EgressBlocked("The network setting permits only the official Vertex AI HTTPS endpoint.")
        # An administrator's explicit switch permits this one host; it cannot expand
        # access to other providers or override an air-gapped deployment.
        if saved.get("network_access") is True:
            return
        if self.base_guard:
            self.base_guard.check(url)
