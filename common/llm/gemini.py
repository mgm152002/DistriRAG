"""Gemini on Google Cloud Vertex AI, authenticated with a Vertex AI API key (express mode).

Vertex's OpenAI-compatible endpoint accepts only OAuth tokens, so this streams the native
`streamGenerateContent` API instead and translates OpenAI-style chat messages to Gemini contents.
"""
import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncIterator
from urllib.parse import urlparse

import httpx

from common.llm import ProviderInfo, ProviderUnavailable

PROVIDER = "gemini-vertex"
DEFAULT_MODEL = "gemini-3-flash-preview"
# Models confirmed to answer through a Vertex AI API key on the global endpoint.
MODELS = (
    {"id": "gemini-3-flash-preview", "name": "Gemini 3 Flash (preview)"},
    {"id": "gemini-3.1-pro-preview", "name": "Gemini 3.1 Pro (preview)"},
)
MODEL_ID = re.compile(r"gemini-[a-z0-9.-]{1,80}")
RETRYABLE = {429, 500, 502, 503, 504}
# Gemini 3 models think before answering; keep that short and leave room for the answer itself.
MIN_TOKENS = 1500
log = logging.getLogger(__name__)


def require_model(model: str) -> str:
    if not MODEL_ID.fullmatch(model or ""):
        raise ValueError("Choose a Gemini model available on Vertex AI.")
    return model


def valid_api_key(key: str) -> bool:
    return 20 <= len(key) <= 512 and not any(character.isspace() for character in key)


def is_vertex_host(host: str | None) -> bool:
    """The global Vertex AI host or a regional one such as us-central1-aiplatform.googleapis.com."""
    return bool(host and re.fullmatch(r"([a-z0-9-]+-)?aiplatform\.googleapis\.com", host))


def endpoint(base_url: str, project: str, location: str, model: str) -> str:
    """Express mode (`publishers/...`) without a project; the project's location when one is configured."""
    base = base_url.rstrip("/")
    path = f"projects/{project}/locations/{location}/" if project else ""
    return f"{base}/v1/{path}publishers/google/models/{require_model(model)}:streamGenerateContent?alt=sse"


def to_gemini(messages: list[dict], max_tokens: int) -> dict:
    system = [str(m.get("content") or "") for m in messages if m.get("role") == "system"]
    contents: list[dict] = []
    for message in messages:
        if message.get("role") == "system":
            continue
        role = "model" if message.get("role") == "assistant" else "user"
        text = str(message.get("content") or "")
        if contents and contents[-1]["role"] == role:  # Gemini expects alternating turns
            contents[-1]["parts"].append({"text": text})
        else:
            contents.append({"role": role, "parts": [{"text": text}]})
    body: dict = {"contents": contents,
                  "generationConfig": {"maxOutputTokens": max(max_tokens, MIN_TOKENS), "temperature": 0.1,
                                       "thinkingConfig": {"thinkingLevel": "low"}}}
    if system:
        body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system)}]}
    return body


class GeminiVertex:
    def __init__(self, info: ProviderInfo, guard=None, limit: int = 4, project: str = "", location: str = "global",
                 transport: httpx.AsyncBaseTransport | None = None, timeout: float = 60.0,
                 retries: int = 2, backoff: float = 1.0, api_key: str | None = None) -> None:
        self.info = info
        self.guard = guard
        self.semaphore = asyncio.Semaphore(limit)
        self.project, self.location = project, location or "global"
        self.transport = transport
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self._api_key = api_key

    def _key(self) -> str:
        return self._api_key if self._api_key is not None else os.environ.get(self.info.api_key_env, "")

    async def stream(self, messages: list[dict], max_tokens: int = 600) -> AsyncIterator[str]:
        try:
            url = endpoint(self.info.base_url, self.project, self.location, self.info.model)
        except ValueError as error:
            raise ProviderUnavailable(str(error)) from error
        if not is_vertex_host(urlparse(url).hostname) or urlparse(url).scheme != "https":
            raise ProviderUnavailable("Gemini must use the official Vertex AI HTTPS endpoint.")
        if self.guard:
            self.guard.check(url)
        key = self._key()
        if not key:
            raise ProviderUnavailable("Configure a Vertex AI API key in Settings.")
        headers = {"Content-Type": "application/json", "x-goog-api-key": key}
        body = to_gemini(messages, max_tokens)

        async def check_request(request):
            if self.guard:
                self.guard.check(str(request.url))

        async with self.semaphore:
            for attempt in range(self.retries + 1):
                answered = False
                try:
                    async with httpx.AsyncClient(transport=self.transport, timeout=self.timeout,
                                                 event_hooks={"request": [check_request]}) as client, \
                            client.stream("POST", url, headers=headers, json=body) as response:
                        if response.status_code >= 400:
                            raise ProviderUnavailable(f"{self.info.name} returned {response.status_code}",
                                                      status_code=response.status_code)
                        async for line in response.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            payload = json.loads(line[5:].strip() or "{}")
                            if payload.get("error"):
                                code = payload["error"].get("code")
                                raise ProviderUnavailable(f"{self.info.name} returned a stream error",
                                                          status_code=code if isinstance(code, int) else None)
                            for candidate in payload.get("candidates", []):
                                for part in candidate.get("content", {}).get("parts", []):
                                    text = part.get("text")
                                    if text and not part.get("thought"):
                                        answered = True
                                        yield text
                        if not answered:  # nothing was yielded, so asking again is safe
                            raise ProviderUnavailable(f"{self.info.name} returned an empty answer")
                        return
                except (ProviderUnavailable, httpx.HTTPError) as error:
                    status = getattr(error, "status_code", None)
                    # Once text has escaped this generator, retrying would splice two different answers together.
                    if answered or attempt == self.retries or (status is not None and status not in RETRYABLE):
                        raise ProviderUnavailable(str(error), status_code=status) from error
                    log.warning("Gemini request failed; retrying", extra={"status_code": status})
                    await asyncio.sleep(self.backoff * 2**attempt)
