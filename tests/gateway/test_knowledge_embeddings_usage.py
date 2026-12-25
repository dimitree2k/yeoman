from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from loguru import logger
from yeoman_gateway.knowledge._embeddings import KnowledgeEmbedder


@pytest.mark.asyncio
async def test_embedding_call_logs_input_count_and_provider_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    import litellm

    async def fake_embedding(**kwargs: Any) -> Any:
        return SimpleNamespace(
            data=[{"index": 0, "embedding": [0.1]}, {"index": 1, "embedding": [0.2]}],
            usage=SimpleNamespace(prompt_tokens=17, total_tokens=17),
        )

    monkeypatch.setattr(litellm, "aembedding", fake_embedding)
    records: list[str] = []
    sink = logger.add(lambda message: records.append(message.record["message"]), level="INFO")
    embedder = KnowledgeEmbedder.__new__(KnowledgeEmbedder)
    embedder.model = "openai/embed-test"
    embedder.route = "memory.embed"
    embedder._requested_dimension = None
    embedder._provider = SimpleNamespace(
        _resolve_model=lambda model: model,
        api_key=None,
        api_base=None,
        extra_headers={},
    )
    try:
        result = await embedder.embed_batch(["first", "second"])
    finally:
        logger.remove(sink)

    assert result == [[0.1], [0.2]]
    assert len(records) == 1
    assert records[0].startswith("embedding_call route=memory.embed model=openai/embed-test ")
    assert "input_count=2 tokens=17 latency_ms=" in records[0]


@pytest.mark.asyncio
async def test_malformed_embedding_indices_still_log_completed_provider_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import litellm

    async def fake_embedding(**kwargs: Any) -> Any:
        return SimpleNamespace(
            data=[{"index": 1, "embedding": [0.1]}],
            usage={"prompt_tokens": 9},
        )

    monkeypatch.setattr(litellm, "aembedding", fake_embedding)
    records: list[str] = []
    sink = logger.add(lambda message: records.append(message.record["message"]), level="INFO")
    embedder = KnowledgeEmbedder.__new__(KnowledgeEmbedder)
    embedder.model = "openai/embed-test"
    embedder.route = "memory.embed"
    embedder._requested_dimension = None
    embedder._provider = SimpleNamespace(
        _resolve_model=lambda model: model,
        api_key=None,
        api_base=None,
        extra_headers={},
    )
    try:
        with pytest.raises(ValueError, match="embedding_response_invalid"):
            await embedder.embed_batch(["first"])
    finally:
        logger.remove(sink)

    assert len(records) == 1
    assert "input_count=1 tokens=9 latency_ms=" in records[0]
