"""Bounded structured model call; no provider call runs inside a DB transaction."""
from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from typing import Any

from yeoman_gateway.knowledge._capture_worker import StatementExtractor
from yeoman_gateway.knowledge._consolidation import EXTRACTION_PROMPT, parse_response


class ConsolidationExtractor:
    def __init__(self, config: Any, *, provider: Any = None):
        route = config.knowledge.consolidation.route
        if route not in config.models.routes:
            route = 'memory.capture.extract'
        self.client = StatementExtractor(config=config, route_key=route, provider=provider)
        self.timeout_seconds = config.knowledge.consolidation.runtime_budget_seconds
        self.call_token_budget: int | None = None
        self.tokens = 0
        self.calls = 0

    def __call__(self, batch: Any, active: list[dict[str, Any]]):
        client = self.client
        evidence = []
        for item in batch.evidence:
            values = asdict(item)
            # Audience is never model input or model authority.
            values.pop('audience')
            values['mentions'] = sorted(values['mentions'])
            evidence.append(values)
        payload = {'person_id': batch.person_id, 'messages': evidence,
                   'context_only': batch.context, 'active_facts': active}
        encoded = json.dumps(payload, ensure_ascii=False)
        max_tokens = client._max_tokens
        if self.call_token_budget is not None:
            # UTF-8 bytes conservatively bound ordinary input tokenization; leave chat
            # framing overhead before reserving any completion budget.
            available = self.call_token_budget - len(encoded.encode()) - len(EXTRACTION_PROMPT.encode()) - 64
            if available < 1:
                raise ValueError('consolidation_token_budget_exhausted')
            max_tokens = min(max_tokens, available)
        response = asyncio.run(client._provider.chat(
            messages=[{'role': 'system', 'content': EXTRACTION_PROMPT},
                      {'role': 'user', 'content': encoded}],
            tools=None, model=client._model, max_tokens=max_tokens,
            response_format={"type": "json_object"},
            temperature=client._temperature, reasoning=client._reasoning,
            timeout_seconds=self.timeout_seconds,
        ))
        self.calls += 1
        usage = getattr(response, 'usage', None) or {}
        self.tokens += int(usage.get('total_tokens', 0))
        return parse_response(str(getattr(response, 'content', '') or ''))
