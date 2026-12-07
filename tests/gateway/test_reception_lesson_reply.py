"""Owner answers a lesson proposal DM by quote-replying /accept or /reject."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from yeoman_gateway.adapters.policy_engine import EnginePolicyAdapter
from yeoman_gateway.core.models import InboundEvent
from yeoman_gateway.policy.engine import PolicyEngine
from yeoman_gateway.policy.loader import save_policy
from yeoman_gateway.policy.schema import PolicyConfig
from yeoman_gateway.reception.lessons import (
    LessonProposer,
    LessonService,
    answer_owner_reply,
    lessons_path,
)
from yeoman_gateway.reception.store import SentimentStore

CHAT = "120363000000000081@g.us"
OWNER = "owner@s.whatsapp.net"
BASE_MS = 1_700_000_000_000


def _items(change: str) -> list[dict[str, Any]]:
    return [
        {
            "situation": "Situation",
            "effect": "Wirkung",
            "change": change,
            "evidence_ids": ["e1", "e2"],
        }
    ]


def _proposer(store: SentimentStore, tmp_path: Path, send_owner: Any) -> LessonProposer:
    return LessonProposer(
        store=store,
        history=object(),
        workspace=tmp_path / "workspace",
        runtime_home=tmp_path,
        client_factory=lambda: object(),
        send_owner=send_owner,
    )


@pytest.mark.asyncio
async def test_owner_dm_links_sent_message_and_says_how_to_answer(tmp_path: Path) -> None:
    store = SentimentStore(tmp_path / "ops" / "sentiment.db")
    sent: list[str] = []
    try:
        proposal = store.create_lesson_proposal(
            chat_id=CHAT, created_ms=BASE_MS, items=_items("x"), diff_text="+x"
        )

        async def send_owner(text: str) -> dict[str, Any]:
            sent.append(text)
            return {"provider_message_id": "OWNER-DM-1"}

        await _proposer(store, tmp_path, send_owner)._notify_owner(
            CHAT, proposal.id, "+x", title="Lektionsvorschlag"
        )
        assert "/accept" in sent[0] and "/reject" in sent[0] and proposal.id in sent[0]
        linked = store.lesson_proposal_for_message("OWNER-DM-1")
        assert linked is not None and linked.id == proposal.id
        assert store.lesson_proposal_for_message("OTHER") is None
    finally:
        store.close()


@pytest.mark.asyncio
async def test_owner_dm_without_receipt_links_nothing(tmp_path: Path) -> None:
    store = SentimentStore(tmp_path / "ops" / "sentiment.db")
    try:
        proposal = store.create_lesson_proposal(
            chat_id=CHAT, created_ms=BASE_MS, items=_items("x"), diff_text="+x"
        )

        async def send_owner(_text: str) -> None:
            return None

        await _proposer(store, tmp_path, send_owner)._notify_owner(
            CHAT, proposal.id, "+x", title="Lektionsvorschlag"
        )
        assert store.lesson_proposal(proposal.id).status == "open"
    finally:
        store.close()


def test_answer_owner_reply_accepts_rejects_and_refuses_other_messages(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    workspace = runtime / "workspace"
    store = SentimentStore(tmp_path / "ops" / "sentiment.db")
    try:
        service = LessonService(
            store=store, workspace=workspace, runtime_home=runtime, git_enabled=False
        )
        first = store.create_lesson_proposal(
            chat_id=CHAT, created_ms=BASE_MS, items=_items("angenommen"), diff_text="+a"
        )
        store.link_lesson_proposal_message(first.id, "DM-1", created_ms=BASE_MS)

        unknown = answer_owner_reply(
            service, store, quoted_message_id="SOMETHING-ELSE", action="accept"
        )
        assert "kein Lektionsvorschlag" in unknown
        assert store.lesson_proposal(first.id).status == "open"

        accepted = answer_owner_reply(service, store, quoted_message_id="DM-1", action="accept")
        assert accepted.startswith("Angenommen") and "v1" in accepted
        assert "angenommen" in lessons_path(workspace, CHAT).read_text(encoding="utf-8")
        again = answer_owner_reply(service, store, quoted_message_id="DM-1", action="reject")
        assert "schon angenommen" in again
        assert store.lesson_proposal(first.id).status == "accepted"

        second = store.create_lesson_proposal(
            chat_id=CHAT, created_ms=BASE_MS + 1, items=_items("nein"), diff_text="+n"
        )
        store.link_lesson_proposal_message(second.id, "DM-2", created_ms=BASE_MS + 1)
        rejected = answer_owner_reply(service, store, quoted_message_id="DM-2", action="reject")
        assert rejected.startswith("Abgelehnt")
        assert store.lesson_proposal(second.id).status == "rejected"
        assert "nein" not in lessons_path(workspace, CHAT).read_text(encoding="utf-8")

        third = store.create_lesson_proposal(
            chat_id=CHAT, created_ms=BASE_MS + 2, items=_items("alt"), diff_text="+o"
        )
        store.link_lesson_proposal_message(third.id, "DM-3", created_ms=BASE_MS + 2)
        store.create_lesson_proposal(
            chat_id=CHAT, created_ms=BASE_MS + 3, items=_items("neu"), diff_text="+n"
        )
        stale = answer_owner_reply(service, store, quoted_message_id="DM-3", action="accept")
        assert "ersetzt" in stale
    finally:
        store.close()


def _adapter(tmp_path: Path) -> EnginePolicyAdapter:
    path = tmp_path / "policy.json"
    policy = PolicyConfig.model_validate(
        {
            "defaults": {"allowedTools": {"mode": "allowlist", "tools": ["message"]}},
            "owners": {"whatsapp": [OWNER]},
            "channels": {"whatsapp": {"default": {"whoCanTalk": {"mode": "everyone"}}}},
        }
    )
    save_policy(policy, path)
    engine = PolicyEngine(policy, workspace=tmp_path, apply_channels={"whatsapp"})
    return EnginePolicyAdapter(
        engine=engine, known_tools={"message"}, policy_path=path, workspace=tmp_path
    )


def _dm(content: str, *, sender: str = OWNER, quoted: str | None = "DM-1",
        is_group: bool = False) -> InboundEvent:
    return InboundEvent(
        channel="whatsapp",
        chat_id=CHAT if is_group else sender,
        sender_id=sender,
        content=content,
        is_group=is_group,
        reply_to_message_id=quoted,
    )


def test_owner_quote_reply_routes_to_lesson_handler(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path)
    calls: list[tuple[str, str]] = []

    def handler(quoted: str, action: str) -> str:
        calls.append((quoted, action))
        return f"ok {action}"

    adapter.set_lesson_reply_handler(handler)

    result = adapter.route_admin_command(_dm("/reject"))
    assert result is not None and result.status == "handled"
    assert result.response == "ok reject"
    assert adapter.route_admin_command(_dm(" /accept ")).response == "ok accept"
    assert calls == [("DM-1", "reject"), ("DM-1", "accept")]

    no_quote = adapter.route_admin_command(_dm("/accept", quoted=None))
    assert no_quote is not None and no_quote.outcome == "invalid"
    with_args = adapter.route_admin_command(_dm("/accept lp-1"))
    assert with_args is not None and with_args.outcome == "invalid"
    assert len(calls) == 2


def test_lesson_reply_is_owner_dm_only(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path)
    calls: list[tuple[str, str]] = []
    adapter.set_lesson_reply_handler(lambda quoted, action: calls.append((quoted, action)) or "")

    stranger = adapter.route_admin_command(_dm("/accept", sender="x@s.whatsapp.net"))
    assert stranger is None or not stranger.intercepts_normal_flow
    in_group = adapter.route_admin_command(_dm("/accept", is_group=True))
    assert in_group is None or in_group.outcome != "applied"
    assert calls == []


def test_lesson_reply_without_handler_says_unavailable(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path)
    result = adapter.route_admin_command(_dm("/accept"))
    assert result is not None and result.outcome == "unavailable"


def test_version_two_store_gains_the_message_link_table(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "ops" / "sentiment.db"
    path.parent.mkdir(parents=True)
    store = SentimentStore(path)
    store._db()
    store.close()
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE lesson_proposal_messages")
        db.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
    reopened = SentimentStore(path)
    try:
        proposal = reopened.create_lesson_proposal(
            chat_id=CHAT, created_ms=BASE_MS, items=_items("x"), diff_text="+x"
        )
        reopened.link_lesson_proposal_message(proposal.id, "DM-9", created_ms=BASE_MS)
        assert reopened.lesson_proposal_for_message("DM-9").id == proposal.id
    finally:
        reopened.close()
