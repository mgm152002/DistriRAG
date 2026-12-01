"""Resolve persisted chat preferences without mutating an in-flight request's provider."""
import asyncio
import hashlib
from dataclasses import replace

from common.config import validate_compliance
from common.llm.fake import NoLLM
from common.llm.gemini import MODELS, PROVIDER, GeminiVertex, endpoint, is_vertex_host, require_model
from common.llm.network import VertexNetworkGuard
from common.llm.preferences import PROVIDERS, ChatPreferences


async def preferences(state) -> dict:
    return await asyncio.to_thread(ChatPreferences(state.settings.chat_settings_path).read)


def effective_provider(state, saved: dict) -> str:
    """The administrator's saved choice wins; otherwise the deployment's LLM_PROVIDER, else Gemini."""
    if saved.get("provider") in PROVIDERS:
        return saved["provider"]
    if state.settings.llm_provider in PROVIDERS:
        return state.settings.llm_provider
    return PROVIDER


def active_model(state, saved: dict) -> str:
    if effective_provider(state, saved) == "local-proxy":
        from common.llm.proxy import proxy_info
        return proxy_info(state, saved).model
    return saved["model"] if saved.get("enabled") else state.settings.vertex_model


def vertex_url(state, model: str) -> str:
    s = state.settings
    return endpoint(state.providers[PROVIDER].base_url, s.vertex_project, s.vertex_location, model)


def check_configuration(state, model: str, allow_network_override: bool = False) -> None:
    require_model(model)
    settings = state.settings.model_copy(update={"llm_provider": PROVIDER})
    validate_compliance(settings, state.providers)
    info = state.providers[PROVIDER]
    if (not info.base_url.startswith("https://") or not is_vertex_host(info.base_url[8:].split("/")[0])
            or info.kind != "gemini_vertex" or not info.external):
        raise ValueError("Gemini must use the official Vertex AI HTTPS endpoint.")
    if state.guard and not allow_network_override:
        state.guard.check(vertex_url(state, model))


def vertex_key(state, saved: dict) -> str:
    return saved.get("api_key") or state.settings.vertex_api_key.get_secret_value()


async def resolve_llm(state):
    if state.settings.deployment_profile == "airgapped":
        return state.llm
    saved = await preferences(state)
    if saved.get("network_access") is False:
        return NoLLM() if state.llm.info.external else state.llm
    if effective_provider(state, saved) == "local-proxy":
        from common.llm.proxy import resolve_proxy
        return resolve_proxy(state, saved)
    # Without an explicit choice, a deployment on another provider keeps its startup client.
    if (not saved.get("enabled") and not saved.get("provider")
            and state.settings.llm_provider != PROVIDER):
        return state.llm
    model = active_model(state, saved)
    check_configuration(state, model, allow_network_override=saved.get("network_access") is True)
    key = vertex_key(state, saved)
    s = state.settings
    fingerprint = (model, s.vertex_project, s.vertex_location, hashlib.sha256(key.encode()).hexdigest())
    current = state.extras.get("vertex_client")
    if current and current[0] == fingerprint:
        return current[1]
    info = replace(state.providers[PROVIDER], model=model)
    guard = VertexNetworkGuard(s.chat_settings_path, state.guard)
    limit = min(s.llm_max_concurrency, info.max_concurrency)
    llm = GeminiVertex(info, guard=guard, limit=limit, api_key=key,
                       project=s.vertex_project, location=s.vertex_location)
    # Model/key changes share one admission cap with requests already in flight.
    if "vertex_semaphore" not in state.extras:
        state.extras["vertex_semaphore"] = asyncio.Semaphore(limit)
    llm.semaphore = state.extras["vertex_semaphore"]
    state.extras["vertex_client"] = (fingerprint, llm)
    return llm


def gemini_models(state) -> list[dict]:
    """The supported Gemini models, plus the deployment's configured default if it is not one of them."""
    models = [dict(model) for model in MODELS]
    if state.settings.vertex_model not in {model["id"] for model in models}:
        models.insert(0, {"id": state.settings.vertex_model, "name": state.settings.vertex_model})
    return models


async def model_catalog(state, provider: str | None = None) -> tuple[list[dict], str | None]:
    saved = await preferences(state)
    if (provider or effective_provider(state, saved)) == "local-proxy":
        from common.llm.proxy import proxy_catalog
        return await proxy_catalog(state, saved)
    models = gemini_models(state)
    if state.settings.deployment_profile == "airgapped":
        return models, "Gemini is disabled in the air-gapped deployment."
    if saved.get("network_access") is False:
        return models, "Network access is off. Local search remains available."
    return models, None
