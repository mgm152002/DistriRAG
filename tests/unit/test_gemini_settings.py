"""Gemini (Vertex AI) model policy and server-side settings, runnable without external services."""
import json
import stat
import tempfile
import unittest
from pathlib import Path

KEY = "AQ.Ab8" + "x" * 40
FLASH, PRO = "gemini-3-flash-preview", "gemini-3.1-pro-preview"


class ModelPolicyTests(unittest.TestCase):
    def test_only_gemini_model_ids_are_allowed(self):
        from common.llm.gemini import require_model
        self.assertEqual(require_model(FLASH), FLASH)
        for model in ("openrouter/free", "vendor/model:free", "gemini-3/../../x", "https://evil/gemini", "", "gpt-4o"):
            with self.subTest(model=model), self.assertRaises(ValueError):
                require_model(model)

    def test_only_official_vertex_hosts_are_recognised(self):
        from common.llm.gemini import is_vertex_host
        for host in ("aiplatform.googleapis.com", "us-central1-aiplatform.googleapis.com"):
            self.assertTrue(is_vertex_host(host), host)
        for host in ("evil.com", "aiplatform.googleapis.com.evil.com", "x.aiplatform.googleapis.com", None):
            self.assertFalse(is_vertex_host(host), host)


class ServerSettingsTests(unittest.TestCase):
    def test_network_access_setting_persists_without_losing_key(self):
        from common.llm.preferences import ChatPreferences
        with tempfile.TemporaryDirectory() as directory:
            store = ChatPreferences(Path(directory) / "chat.json")
            store.save(FLASH, KEY)
            store.save(FLASH, network_access=False)
            self.assertFalse(store.public()["network_access"])
            self.assertEqual(store.read()["api_key"], KEY)
            store.save(PRO)
            self.assertFalse(store.public()["network_access"])

    def test_saved_settings_survive_a_new_store_and_hide_the_key(self):
        from common.llm.preferences import ChatPreferences
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private" / "chat.json"
            ChatPreferences(path).save(FLASH, KEY)
            again = ChatPreferences(path)
            self.assertEqual(again.read()["api_key"], KEY)
            self.assertNotIn(KEY, json.dumps(again.public()))
            self.assertTrue(again.public()["key_configured"])
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)

    def test_model_change_preserves_existing_key(self):
        from common.llm.preferences import ChatPreferences
        with tempfile.TemporaryDirectory() as directory:
            store = ChatPreferences(Path(directory) / "chat.json")
            store.save(FLASH, KEY)
            store.save(PRO)
            self.assertEqual(store.read()["api_key"], KEY)
            self.assertEqual(store.public()["model"], PRO)

    def test_invalid_model_or_key_does_not_replace_settings(self):
        from common.llm.preferences import ChatPreferences
        with tempfile.TemporaryDirectory() as directory:
            store = ChatPreferences(Path(directory) / "chat.json")
            store.save(FLASH, KEY)
            original = store.read()
            for model, key in (("vendor/paid", None), (FLASH, "short"), (FLASH, "has space " + "x" * 30)):
                with self.assertRaises(ValueError):
                    store.save(model, key)
                self.assertEqual(store.read(), original)

    def test_retired_openrouter_settings_are_migrated_and_their_key_dropped(self):
        from common.llm.gemini import DEFAULT_MODEL
        from common.llm.preferences import ChatPreferences
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "chat.json"
            path.write_text(json.dumps({"model": "openrouter/free", "enabled": True, "provider": "openrouter-free",
                                        "api_key": "sk-or-v1-" + "x" * 64, "network_access": True,
                                        "local_proxy": {"model": "gpt-6-luna"}}))
            data = ChatPreferences(path).read()
            self.assertEqual(data, {"model": DEFAULT_MODEL, "enabled": False, "network_access": True,
                                    "local_proxy": {"model": "gpt-6-luna"}})


class NetworkAccessTests(unittest.TestCase):
    URL = "https://aiplatform.googleapis.com/v1/publishers/google/models/gemini-3-flash-preview:streamGenerateContent"

    def test_disabling_network_blocks_a_previously_created_guard(self):
        from common.egress import EgressBlocked, EgressGuard
        from common.llm.network import VertexNetworkGuard
        from common.llm.preferences import ChatPreferences
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "chat.json"
            store = ChatPreferences(path)
            store.save(FLASH, network_access=True)
            guard = VertexNetworkGuard(str(path), EgressGuard(["localhost"]))
            guard.check(self.URL)
            store.save(FLASH, network_access=False)
            with self.assertRaises(EgressBlocked):
                guard.check(self.URL)

    def test_airgapped_or_unapproved_hosts_are_always_blocked(self):
        from common.egress import EgressBlocked
        from common.llm.network import VertexNetworkGuard
        from common.llm.preferences import ChatPreferences
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "chat.json"
            ChatPreferences(path).save(FLASH, network_access=True)
            with self.assertRaises(EgressBlocked):
                VertexNetworkGuard(str(path), airgapped=True).check(self.URL)
            for url in ("https://example.com", self.URL.replace("https", "http"),
                        "https://user:pw@aiplatform.googleapis.com/v1", "https://openrouter.ai/api/v1/models"):
                with self.assertRaises(EgressBlocked):
                    VertexNetworkGuard(str(path)).check(url)


if __name__ == "__main__":
    unittest.main()
