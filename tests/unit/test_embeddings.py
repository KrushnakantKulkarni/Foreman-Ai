import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from app.llm import embeddings
from app.core.budget import paid_stage
from tests.integration.test_budget_http import funded_chat


@pytest.fixture(autouse=True)
def document_attempt(monkeypatch, funded_chat):
    dispatch = embeddings.embed_texts

    async def embed(*args, **kwargs):
        with paid_stage(funded_chat, uuid4(), "document"):
            return await dispatch(*args, **kwargs)

    monkeypatch.setattr(embeddings, "embed_texts", embed)


def vector(value=1):
    return [value] + [0] * 1535


def item(index, values=None):
    return {"index": index, "embedding": vector() if values is None else values}


def reply(data, usage=None, model=embeddings.MODEL):
    payload = {"data": data, "usage": usage}
    if model is not None:
        payload["model"] = model
    return SimpleNamespace(http_response=Mock(json=Mock(return_value=payload)))


@pytest.fixture
def sdk(monkeypatch):
    client = SimpleNamespace(embeddings=SimpleNamespace(create=AsyncMock()), close=AsyncMock())
    client.embeddings.with_raw_response = client.embeddings
    factory = Mock(return_value=client)
    monkeypatch.setattr(embeddings, "AsyncOpenAI", factory)
    return client, factory


async def test_order_usage_and_fixed_contract(sdk):
    client, factory = sdk
    client.embeddings.create.side_effect = [
        reply([item(1, vector(2)), item(0)], {"prompt_tokens": 9, "total_tokens": 9}),
        reply([item(0)]),
    ]
    usage = []
    first = await embeddings.embed_texts(["a", "b"], api_key="test", usage=usage)
    second = await embeddings.embed_texts(["query"], api_key="test", usage=usage)
    assert [v[0] for v in first] == [1, 2] and len(second[0]) == 1536
    assert usage == [embeddings.BatchUsage(9, 9)]
    factory.assert_called_with(api_key="test", timeout=10, max_retries=0)
    client.embeddings.create.assert_awaited_with(
        input=["query"], model="text-embedding-3-small", dimensions=1536, encoding_format="float",
    )
    assert client.close.await_count == 2


async def test_usage_evidence_survives_invalid_vectors(sdk):
    client, _ = sdk
    client.embeddings.create.return_value = reply(
        [item(0, vector(0))], {"prompt_tokens": True, "total_tokens": 11},
    )
    usage = []
    with pytest.raises(embeddings.EmbeddingError, match="invalid_embedding_response"):
        await embeddings.embed_texts(["query"], api_key="test", usage=usage)
    assert usage == [embeddings.BatchUsage(None, 11)]


@pytest.mark.parametrize("data", [
    [], [item(0), item(0)], [item(0), item(2)], [item(0), item(-1)],
    [item(0), item(True)], [item(0), item(None)],
    [item(0), item(1, [1])], [item(0), item(1, vector(False))],
    [item(0), item(1, vector("1"))], [item(0), item(1, vector(float("nan")))],
    [item(0), item(1, vector(float("inf")))], [item(0), item(1, vector(0))],
    [item(0), item(1, vector(1e40))], [item(0), item(1, vector(1e-50))],
])
async def test_invalid_provider_results_close_resources(sdk, data):
    client, _ = sdk
    client.embeddings.create.return_value = reply(data)
    with pytest.raises(embeddings.EmbeddingError, match="invalid_embedding_response"):
        await embeddings.embed_texts(["a", "b"], api_key="test")
    client.embeddings.create.assert_awaited_once()
    client.close.assert_awaited_once()


async def test_batch_bounds(sdk):
    client, factory = sdk

    async def respond(*, input, **kwargs):
        assert 0 < len(input) <= 64
        return reply([item(i) for i in range(len(input))], {"prompt_tokens": len(input)})

    client.embeddings.create.side_effect = respond
    for count, key in [(0, "test"), (1025, "test"), (1, None)]:
        with pytest.raises(embeddings.EmbeddingError):
            await embeddings.embed_texts(["a"] * count, api_key=key)
    factory.assert_not_called()
    assert len(await embeddings.embed_texts(["a"] * 1024, api_key="test")) == 1024
    assert client.embeddings.create.await_count == 16
    client.close.assert_awaited_once()


@pytest.mark.parametrize("invalid", [None, 123, "", " \t\n", "é" * 1001])
async def test_invalid_input_never_allocates_provider(sdk, invalid):
    client, factory = sdk
    with pytest.raises(embeddings.EmbeddingError, match="invalid_embedding_input"):
        await embeddings.embed_texts(["valid", invalid], api_key="test")
    factory.assert_not_called()
    client.embeddings.create.assert_not_awaited()


async def test_exact_input_character_limit(sdk):
    text = "é" * 1000
    sdk[0].embeddings.create.return_value = reply([item(0)])
    assert (await embeddings.embed_texts([text], api_key="test"))[0][0] == 1
    assert sdk[0].embeddings.create.await_args.kwargs["input"] == [text]


@pytest.mark.parametrize("model", [None, 5, "", ["text-embedding-3-small"], "text-embedding-3-large"])
async def test_requires_provider_reported_model(sdk, model):
    client, _ = sdk
    client.embeddings.create.return_value = reply([item(0)], model=model)
    with pytest.raises(embeddings.EmbeddingError, match="invalid_embedding_response"):
        await embeddings.embed_texts(["valid"], api_key="test")
    client.embeddings.create.assert_awaited_once()
    client.close.assert_awaited_once()


async def test_passed_deadline_bounds_later_batch(sdk):
    client, _ = sdk
    second_batch = asyncio.Event()

    async def response(*, input, **kwargs):
        if len(input) == 1:
            second_batch.set()
            await asyncio.Future()
        return reply([item(i) for i in range(len(input))], {"prompt_tokens": len(input)})

    client.embeddings.create.side_effect = response
    deadline = asyncio.get_running_loop().time() + 0.5
    task = asyncio.create_task(embeddings.embed_texts(["a"] * 65, api_key="test", deadline=deadline))
    await asyncio.wait_for(second_batch.wait(), 1)
    with pytest.raises(embeddings.EmbeddingTimeout):
        await asyncio.wait_for(task, 2)
    assert client.embeddings.create.await_count == 2
    client.close.assert_awaited_once()


async def test_expired_deadline_never_allocates_provider(sdk):
    with pytest.raises(embeddings.EmbeddingTimeout):
        await embeddings.embed_texts(["valid"], api_key="test", deadline=asyncio.get_running_loop().time())
    sdk[1].assert_not_called()


@pytest.mark.parametrize("limit", ["BATCH_TIMEOUT", "OPERATION_TIMEOUT"])
async def test_deadline_does_not_retry(sdk, monkeypatch, limit):
    client, _ = sdk
    monkeypatch.setattr(embeddings, limit, 0.5)

    async def wait(**kwargs):
        await asyncio.Future()

    client.embeddings.create.side_effect = wait
    with pytest.raises(embeddings.EmbeddingTimeout, match="embedding_timeout"):
        await asyncio.wait_for(embeddings.embed_texts(["a"], api_key="test"), 3)
    client.embeddings.create.assert_awaited_once()
    client.close.assert_awaited_once()


@pytest.mark.parametrize("status,code", [(500, "embedding_provider_unavailable"), (200, "invalid_embedding_response")])
async def test_sdk_http_errors_and_json_booleans_are_rejected(monkeypatch, status, code):
    factory = embeddings.AsyncOpenAI
    requests = []

    def respond(request):
        requests.append(request)
        payload = {"error": {"message": "private provider text"}} if status == 500 else {
            "data": [item(0, vector(True))], "model": embeddings.MODEL,
        }
        return httpx.Response(status, json=payload)

    def sdk(**kwargs):
        return factory(**kwargs, http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))

    monkeypatch.setattr(embeddings, "AsyncOpenAI", sdk)
    with pytest.raises(embeddings.EmbeddingError, match=f"^{code}$"):
        await embeddings.embed_texts(["a"], api_key="test")
    assert len(requests) == 1
