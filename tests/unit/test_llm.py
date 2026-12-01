"""Covers: DP-2, RL-10, CP-4."""
import asyncio
import json

import httpx
import pytest

from common.llm import ProviderInfo, ProviderUnavailable, load_providers
from common.llm.fake import FakeLLM, NoLLM
from common.llm.openai_compat import OpenAICompatible

INFO = ProviderInfo(name="t", kind="openai_compatible", base_url="https://llm.test/v1", model="m",
                    api_key_env="", external=True, baa_signed=False, retains_data=True, region="us")


def test_load_providers_registry():
    providers = load_providers("config/providers.yaml")
    assert providers["gemini-vertex"].external and providers["gemini-vertex"].retains_data
    assert providers["gemini-vertex"].kind == "gemini_vertex"
    assert not providers["local-ollama"].external


async def test_fake_llm_streams_tokens():
    tokens = [t async for t in FakeLLM().stream([{"role": "user", "content": "Passages:\n[1] Hand v2\nWash."}])]
    assert len(tokens) > 1 and "[1]" in "".join(tokens)


async def test_no_llm_raises():
    with pytest.raises(ProviderUnavailable):
        async for _ in NoLLM().stream([]):
            pass


async def test_openai_compat_streams():
    def handler(request):
        body = "".join(f"data: {json.dumps({'choices': [{'delta': {'content': t}}]})}\n\n" for t in ["Hi", " there"])
        return httpx.Response(200, text=body + "data: [DONE]\n\n")
    llm = OpenAICompatible(INFO, transport=httpx.MockTransport(handler))
    assert "".join([t async for t in llm.stream([{"role": "user", "content": "x"}])]) == "Hi there"


async def test_openai_compat_retries_then_raises():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503)
    llm = OpenAICompatible(INFO, transport=httpx.MockTransport(handler), backoff=0)
    with pytest.raises(ProviderUnavailable):
        async for _ in llm.stream([{"role": "user", "content": "x"}]):
            pass
    assert len(calls) == 3


GEMINI = ProviderInfo(name="gemini-vertex", kind="gemini_vertex", base_url="https://aiplatform.googleapis.com",
                      model="gemini-3-flash-preview", api_key_env="", external=True, baa_signed=False,
                      retains_data=True, region="global")


def sse(*texts, thought=None):
    parts = ([{"text": thought, "thought": True}] if thought else []) + [{"text": t} for t in texts]
    return "".join(f"data: {json.dumps({'candidates': [{'content': {'role': 'model', 'parts': [p]}}]})}\r\n\r\n"
                   for p in parts)


async def test_gemini_streams_text_and_sends_key_in_a_header_not_the_url():
    from common.llm.gemini import GeminiVertex
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, text=sse("Rub for ", "20 seconds [1].", thought="planning"))

    llm = GeminiVertex(GEMINI, transport=httpx.MockTransport(handler), api_key="AQ.test-key-0123456789abcdef")
    messages = [{"role": "system", "content": "Cite passages."}, {"role": "user", "content": "Hand hygiene?"}]
    assert "".join([t async for t in llm.stream(messages)]) == "Rub for 20 seconds [1]."
    request = seen[0]
    assert str(request.url) == ("https://aiplatform.googleapis.com/v1/publishers/google/models/"
                                "gemini-3-flash-preview:streamGenerateContent?alt=sse")
    assert request.headers["x-goog-api-key"] == "AQ.test-key-0123456789abcdef"
    assert "AQ.test" not in str(request.url)
    body = json.loads(request.content)
    assert body["systemInstruction"] == {"parts": [{"text": "Cite passages."}]}
    assert body["contents"] == [{"role": "user", "parts": [{"text": "Hand hygiene?"}]}]
    assert body["generationConfig"]["maxOutputTokens"] >= 1500
    assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}


async def test_gemini_uses_the_project_location_when_configured():
    from common.llm.gemini import GeminiVertex
    urls = []

    def handler(request):
        urls.append(str(request.url))
        return httpx.Response(200, text=sse("ok"))

    llm = GeminiVertex(GEMINI, transport=httpx.MockTransport(handler), api_key="k" * 30,
                       project="546713797853", location="global")
    [t async for t in llm.stream([{"role": "user", "content": "x"}])]
    assert urls == ["https://aiplatform.googleapis.com/v1/projects/546713797853/locations/global/publishers/google/"
                    "models/gemini-3-flash-preview:streamGenerateContent?alt=sse"]


def test_gemini_merges_consecutive_turns_and_maps_assistant_to_model():
    from common.llm.gemini import to_gemini
    body = to_gemini([{"role": "user", "content": "a"}, {"role": "user", "content": "b"},
                      {"role": "assistant", "content": "c"}], 600)
    assert body["contents"] == [{"role": "user", "parts": [{"text": "a"}, {"text": "b"}]},
                                {"role": "model", "parts": [{"text": "c"}]}]
    assert "systemInstruction" not in body


async def test_gemini_without_a_key_or_with_a_bad_model_never_reaches_transport():
    from dataclasses import replace

    from common.llm.gemini import GeminiVertex

    def handler(request):
        raise AssertionError("must not be sent")

    for llm in (GeminiVertex(GEMINI, transport=httpx.MockTransport(handler), api_key=""),
                GeminiVertex(replace(GEMINI, model="../evil"), transport=httpx.MockTransport(handler),
                             api_key="k" * 30),
                GeminiVertex(replace(GEMINI, base_url="https://evil.test"), transport=httpx.MockTransport(handler),
                             api_key="k" * 30)):
        with pytest.raises(ProviderUnavailable):
            [t async for t in llm.stream([{"role": "user", "content": "x"}])]


async def test_gemini_retries_rate_limits_but_not_permission_errors():
    from common.llm.gemini import GeminiVertex
    replies = iter([httpx.Response(429), httpx.Response(200, text=sse("ok"))])
    llm = GeminiVertex(GEMINI, transport=httpx.MockTransport(lambda r: next(replies)), api_key="k" * 30, backoff=0)
    assert "".join([t async for t in llm.stream([{"role": "user", "content": "x"}])]) == "ok"

    calls = []

    def forbidden(request):
        calls.append(1)
        return httpx.Response(403, json={"error": {"code": 403, "message": "billing"}})

    llm = GeminiVertex(GEMINI, transport=httpx.MockTransport(forbidden), api_key="k" * 30, backoff=0)
    with pytest.raises(ProviderUnavailable) as caught:
        [t async for t in llm.stream([{"role": "user", "content": "x"}])]
    assert caught.value.status_code == 403 and len(calls) == 1


async def test_gemini_thinking_only_answer_is_retried_then_reported_unavailable():
    from common.llm.gemini import GeminiVertex
    llm = GeminiVertex(GEMINI, transport=httpx.MockTransport(lambda r: httpx.Response(200, text=sse(thought="hm"))),
                       api_key="k" * 30, retries=1, backoff=0)
    with pytest.raises(ProviderUnavailable):
        [t async for t in llm.stream([{"role": "user", "content": "x"}])]


async def test_network_disabled_while_waiting_prevents_http_dispatch(tmp_path):
    from common.egress import EgressBlocked
    from common.llm.gemini import GeminiVertex
    from common.llm.network import VertexNetworkGuard
    from common.llm.preferences import ChatPreferences

    path = tmp_path / "chat.json"
    preferences = ChatPreferences(path)
    preferences.save("gemini-3-flash-preview", network_access=True)

    def handler(request):
        raise AssertionError("Network-disabled requests must not reach the transport")

    llm = GeminiVertex(GEMINI, guard=VertexNetworkGuard(str(path)), transport=httpx.MockTransport(handler),
                       api_key="k" * 30, limit=1)
    await llm.semaphore.acquire()

    async def generate():
        return [token async for token in llm.stream([{"role": "user", "content": "x"}])]

    task = asyncio.create_task(generate())
    await asyncio.sleep(0)
    preferences.save("gemini-3-flash-preview", network_access=False)
    llm.semaphore.release()
    with pytest.raises(EgressBlocked):
        await task


def test_fake_llm_quotes_first_real_sentence():
    from common.llm.fake import cited_answer
    text = cited_answer([{"role": "system", "content": "Passages:\n[1] Sepsis v2 — Purpose, p.1\n1. Purpose\n"
                                                      "Early recognition of sepsis saves lives. More."}])
    assert text.endswith("Early recognition of sepsis saves lives [1].") and not text.startswith("1")


# ---- empty answers from reasoning models (1 in 6 live questions came back blank) -------------------------------

EMPTY = 'data: {"choices":[{"delta":{"reasoning":"thinking..."}}]}\n\ndata: [DONE]\n\n'
ANSWER = 'data: {"choices":[{"delta":{"content":"Rub for 20 seconds [1]."}}]}\n\ndata: [DONE]\n\n'


async def test_an_empty_answer_is_retried_and_the_next_one_is_used():
    replies = iter([EMPTY, ANSWER])
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, text=next(replies))

    llm = OpenAICompatible(INFO, transport=httpx.MockTransport(handler), retries=2, backoff=0)
    assert "".join([t async for t in llm.stream([])]) == "Rub for 20 seconds [1]."
    assert len(calls) == 2


async def test_answers_that_stay_empty_are_reported_as_unavailable_not_returned_as_nothing():
    llm = OpenAICompatible(INFO, transport=httpx.MockTransport(lambda r: httpx.Response(200, text=EMPTY)),
                           retries=1, backoff=0)
    with pytest.raises(ProviderUnavailable):
        [t async for t in llm.stream([])]


async def test_provider_http_status_is_preserved_without_retrying_invalid_credentials():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(401)

    llm = OpenAICompatible(INFO, transport=httpx.MockTransport(handler), backoff=0)
    with pytest.raises(ProviderUnavailable) as caught:
        [t async for t in llm.stream([])]
    assert len(requests) == 1
    assert caught.value.status_code == 401


async def test_usage_only_stream_events_do_not_discard_a_valid_answer():
    response = ANSWER.replace("data: [DONE]", 'data: {"choices":[],"usage":{"total_tokens":25}}\n\ndata: [DONE]')
    llm = OpenAICompatible(INFO, transport=httpx.MockTransport(lambda r: httpx.Response(200, text=response)))
    assert "".join([t async for t in llm.stream([])]) == "Rub for 20 seconds [1]."


async def test_a_partial_answer_is_not_spliced_with_a_retried_answer():
    calls = []

    def handler(request):
        calls.append(request)
        text = 'data: {"choices":[{"delta":{"content":"Partial answer"}}]}\n\n'
        return httpx.Response(200, text=text + 'data: {"error":{"code":503}}\n\n')

    llm = OpenAICompatible(INFO, transport=httpx.MockTransport(handler), backoff=0)
    tokens = []
    with pytest.raises(ProviderUnavailable) as caught:
        async for token in llm.stream([]):
            tokens.append(token)
    assert tokens == ["Partial answer"] and len(calls) == 1
    assert caught.value.status_code == 503
