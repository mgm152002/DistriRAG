"""OpenAI-compatible chat streaming: CLIProxyAPI, Azure OpenAI, vLLM."""
import asyncio
import json
import os
from collections.abc import AsyncIterator

import httpx

from common.llm import ProviderInfo, ProviderUnavailable

RETRYABLE = {429, 500, 502, 503, 504}


class OpenAICompatible:
    def __init__(self, info: ProviderInfo, guard=None, limit: int = 4,
                 transport: httpx.AsyncBaseTransport | None = None, timeout: float = 30.0,
                 retries: int = 2, backoff: float = 1.0, api_key: str | None = None) -> None:
        self.info = info
        self.guard = guard
        self.semaphore = asyncio.Semaphore(limit)
        self.transport = transport
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self._api_key = api_key

    def _headers(self) -> dict[str, str]:
        key = self._api_key if self._api_key is not None else os.environ.get(self.info.api_key_env, "")
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
            headers["api-key"] = key
        return headers

    async def stream(self, messages: list[dict], max_tokens: int = 600) -> AsyncIterator[str]:
        url = self.info.base_url.rstrip("/") + "/chat/completions"
        if self.guard:
            self.guard.check(url)
        body: dict = {"model": self.info.model, "messages": messages, "stream": True,
                      "max_tokens": max_tokens, "temperature": 0.1}

        async def check_request(request):
            if self.guard:
                self.guard.check(str(request.url))

        async with self.semaphore:
            for attempt in range(self.retries + 1):
                answered = False
                try:
                    async with httpx.AsyncClient(transport=self.transport, timeout=self.timeout,
                                                 event_hooks={"request": [check_request]}) as client, \
                            client.stream("POST", url, headers=self._headers(), json=body) as response:
                        if response.status_code >= 400:
                            raise ProviderUnavailable(f"{self.info.name} returned {response.status_code}",
                                                      status_code=response.status_code)
                        async for line in response.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            data = line[5:].strip()
                            if data == "[DONE]":
                                break
                            payload = json.loads(data)
                            if payload.get("error"):
                                code = payload["error"].get("code")
                                raise ProviderUnavailable(f"{self.info.name} returned a stream error",
                                                          status_code=code if isinstance(code, int) else None)
                            for choice in payload.get("choices", []):
                                delta = choice.get("delta", {}).get("content")
                                if delta:
                                    answered = True
                                    yield delta
                        if not answered:  # nothing was yielded, so asking again is safe
                            raise ProviderUnavailable(f"{self.info.name} returned an empty answer")
                        return
                except (ProviderUnavailable, httpx.HTTPError) as error:
                    status = getattr(error, "status_code", None)
                    # Once text has escaped this generator, retrying would splice two different answers together.
                    if answered or attempt == self.retries or (status is not None and status not in RETRYABLE | {404}):
                        raise ProviderUnavailable(str(error), status_code=status) from error
                    await asyncio.sleep(self.backoff * 2**attempt)
