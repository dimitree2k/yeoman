"""Relationship memory: decayed tone lines, remembered moments, callbacks and guardrails."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from yeoman_gateway.history.queries import HistoryQueries
from yeoman_gateway.reception.labeler import day_window
from yeoman_gateway.reception.moments import (
    DAY_MS,
    GROUP_CAREFUL_LINE,
    PERSON_SPACING_MS,
    MomentRow,
    MomentsExtractor,
    MomentsReader,
    MomentStore,
    build_moment_batches,
    choose_moments,
    group_is_careful,
    moment_score,
    parse_moments,
    render_moments_block,
)
from yeoman_gateway.reception.stance import (
    StanceBounds,
    StanceCounts,
    StanceNotesReader,
    decay_weight,
    tone_for,
)
from yeoman_gateway.reception.store import LabelRow

from tests.gateway.history_test_helpers import ProjectedHistory

CHAT = "120363000000000001@g.us"
BASE = 1_700_000_000
NOW = (BASE + 10 * 86_400) * 1000
PHONE = "491510000001"
OTHER = "491510000002"


def _label(
    stance: str,
    *,
    signals: tuple[str, ...] = (),
    confidence: float = 0.9,
    labeled_at_ms: int = NOW,
) -> LabelRow:
    return LabelRow(
        chat_id=CHAT, iso_week="2026-W01", arvid_message_id="a", message_id="m",
        responds_to_arvid="yes", stance=stance, signals=signals, confidence=confidence,
        model="synthetic", prompt_version="v", labeled_at_ms=labeled_at_ms,
    )


def _counts(*labels: tuple[str, int], signals: tuple[str, ...] = ()) -> StanceCounts:
    """Labels as (stance, age in days), one per distinct day."""
    counts = StanceCounts(person_id="p", person_name="Person")
    for index, (stance, age_days) in enumerate(labels):
        counts.add(
            _label(stance, signals=signals if index == 0 else ()),
            sent_ms=NOW - age_days * DAY_MS,
            day=f"d{index}",
            weight=decay_weight(age_days * DAY_MS),
        )
    return counts


def _moment(
    kind: str,
    *,
    ident: str = "x",
    source_days_ago: float = 1,
    seen_days: int = 1,
    last_seen_days_ago: float | None = None,
    offers: int = 0,
    last_offered_ms: int = 0,
    strength: float = 0.9,
) -> MomentRow:
    source = NOW - int(source_days_ago * DAY_MS)
    seen = NOW - int((last_seen_days_ago if last_seen_days_ago is not None else source_days_ago) * DAY_MS)
    return MomentRow(
        id=ident, chat_id=CHAT, person_id="p", kind=kind, summary=f"{kind} summary",
        source_message_id="m", source_ms=source, strength=strength, created_ms=source,
        last_seen_ms=seen, last_seen_day="", seen_days=seen_days, offers=offers,
        last_offered_ms=last_offered_ms, status="active",
    )


# -- A: tone ---------------------------------------------------------------------------


def test_tone_sassy_for_someone_rude_and_careful_after_a_remove_request() -> None:
    bounds = StanceBounds()
    rude = _counts(("hostile", 1), ("annoyed", 2), ("hostile", 3), ("neutral", 4))
    assert tone_for(rude, bounds) == "sassy"
    wants_him_gone = _counts(
        ("hostile", 1), ("hostile", 2), ("hostile", 3), signals=("asks_to_remove_or_mute",)
    )
    assert tone_for(wants_him_gone, bounds) == "careful"


def test_tone_forgives_old_friction_once_newer_replies_are_friendly() -> None:
    bounds = StanceBounds()
    # Rude a month ago, playful this week: decay lets the new behaviour win.
    counts = _counts(
        ("hostile", 28), ("hostile", 27), ("hostile", 26),
        ("playful", 2), ("playful", 1), ("playful", 0),
    )
    assert tone_for(counts, bounds) == "playful"


def test_neutral_people_get_no_tone() -> None:
    bounds = StanceBounds()
    assert tone_for(_counts(("neutral", 1), ("neutral", 2), ("neutral", 3)), bounds) == ""
    # Below the evidence minimum nothing is said at all.
    assert tone_for(_counts(("hostile", 1), ("hostile", 1)), bounds) == ""


# -- B: scoring and choice ---------------------------------------------------------------


def test_theme_needs_several_days_and_fades_after_it_stops() -> None:
    assert moment_score(_moment("theme", seen_days=2), now_ms=NOW) == 0.0
    fresh = moment_score(_moment("theme", seen_days=6, last_seen_days_ago=1), now_ms=NOW)
    stale = moment_score(_moment("theme", seen_days=6, last_seen_days_ago=60), now_ms=NOW)
    assert fresh > 0.5 > stale


def test_choose_offers_one_episode_and_one_theme_with_forgiveness_and_spacing() -> None:
    friction = _moment("friction", ident="f", source_days_ago=30)
    theme = _moment("theme", ident="t", seen_days=5, last_seen_days_ago=2)
    chosen = choose_moments([friction, theme], now_ms=NOW)
    assert [item.id for item in chosen] == ["f", "t"]

    warm_later = _moment("warm", ident="w", source_days_ago=3)
    forgiven = choose_moments([friction, warm_later], now_ms=NOW)
    assert [item.id for item in forgiven] == ["w"]

    recently_offered = _moment(
        "friction", ident="f2", last_offered_ms=NOW - PERSON_SPACING_MS // 2
    )
    assert choose_moments([recently_offered, theme], now_ms=NOW) == ()
    used_up = _moment("friction", ident="f3", offers=3)
    assert choose_moments([used_up], now_ms=NOW) == ()


def test_group_careful_after_a_confident_mute_request_only() -> None:
    mute = _label("hostile", signals=("asks_to_remove_or_mute",), labeled_at_ms=NOW - DAY_MS)
    unsure = _label("hostile", signals=("asks_to_remove_or_mute",), confidence=0.5)
    old = _label(
        "hostile", signals=("asks_to_remove_or_mute",), labeled_at_ms=NOW - 20 * DAY_MS
    )
    assert group_is_careful([mute], now_ms=NOW)
    assert not group_is_careful([unsure, old, _label("hostile")], now_ms=NOW)


def test_render_never_shows_ids_and_ends_with_the_guardrail() -> None:
    block = render_moments_block("Daniel", [_moment("friction"), _moment("theme", seen_days=4)])
    assert block.startswith("[What Arvid remembers about Daniel")
    assert "brushed Arvid off" in block and "running theme (seen on 4 days)" in block
    assert "never the opinion" in block and "answer in full" in block


# -- B: store ---------------------------------------------------------------------------


def test_store_dedupes_counts_theme_days_and_retires_after_offers(tmp_path: Path) -> None:
    store = MomentStore(tmp_path / "moments.db")
    try:
        args = dict(
            chat_id=CHAT, person_id="p", kind="theme", summary="keeps posting news",
            source_message_id="m1", source_ms=NOW, strength=0.7, day="2026-01-01", now_ms=NOW,
        )
        assert store.add_moment(**args)
        assert not store.add_moment(**args)
        (theme,) = store.moments(chat_id=CHAT, person_id="p")
        assert store.reinforce(theme.id, seen_ms=NOW + 1, day="2026-01-01")
        assert store.reinforce(theme.id, seen_ms=NOW + DAY_MS, day="2026-01-02")
        assert store.moments(chat_id=CHAT)[0].seen_days == 2

        store.add_moment(**{**args, "kind": "friction", "source_message_id": "m2"})
        friction = store.moments(chat_id=CHAT, kinds=("friction",))[0]
        for _ in range(3):
            store.mark_offered(friction.id, now_ms=NOW)
        assert store.moments(chat_id=CHAT, kinds=("friction",)) == ()
        assert (tmp_path / "moments.db").stat().st_mode & 0o777 == 0o600
    finally:
        store.close()


# -- B: extraction -------------------------------------------------------------------------


def _rows() -> list[dict[str, Any]]:
    day = day_window(NOW)
    return [
        {"message_id": "h1", "sent_ms": day.start_ms + 1000, "direction": "in",
         "current_text": "Diskutiert nicht mit dem Bot, +49 151 0000001"},
        {"message_id": "h2", "sent_ms": day.start_ms + 2000, "direction": "out",
         "current_text": "Ich bin trotzdem da."},
        {"message_id": "h3", "sent_ms": day.start_ms + 3000, "direction": "in",
         "current_text": "Schon wieder neue Sanktionen gegen Russland"},
    ]


def test_batches_are_opaque_and_list_known_themes() -> None:
    known = _moment("theme", ident="real-theme")
    (batch,) = build_moment_batches(
        day=day_window(NOW), rows=_rows(), person_of={"h1": "personA", "h3": "personB"},
        themes={"personB": [known]},
    )
    encoded = json.dumps(batch.payload)
    assert "personA" not in encoded and "real-theme" not in encoded
    assert "0000001" not in encoded
    assert [item["from"] for item in batch.payload["messages"]] == ["p1", "Arvid", "p2"]
    assert batch.payload["known_themes"] == {"p2": [{"theme_id": "t1", "theme": "theme summary"}]}


def test_parse_keeps_only_valid_own_messages_and_clean_summaries() -> None:
    (batch,) = build_moment_batches(
        day=day_window(NOW), rows=_rows(), person_of={"h1": "personA", "h3": "personB"},
        themes={"personB": [_moment("theme", ident="real-theme")]},
    )
    raw = json.dumps({
        "moments": [
            {"person": "p1", "kind": "friction", "message_id": "m1", "strength": 0.9, "toward": "arvid",
             "summary": "told the group not to discuss things with the bot"},
            # Rudeness toward another member is not about Arvid: dropped.
            {"person": "p2", "kind": "friction", "message_id": "m3", "strength": 0.9,
             "toward": "member", "summary": "mocked another member"},
            # A theme the model marks sensitive is never kept.
            {"person": "p2", "kind": "theme", "message_id": "m3", "strength": 0.9,
             "toward": "topic", "sensitive": True, "summary": "keeps posting about a religion"},
            # Someone else's message as evidence: dropped.
            {"person": "p1", "kind": "theme", "message_id": "m3", "strength": 0.5, "toward": "topic", "sensitive": False,
             "summary": "posts about sanctions"},
            # A summary leaking an opaque reference: dropped.
            {"person": "p2", "kind": "warm", "message_id": "m3", "strength": 0.5, "toward": "arvid",
             "summary": "agreed with p1"},
            # Arvid's own message is never a person's evidence.
            {"person": "p2", "kind": "warm", "message_id": "m2", "strength": 0.5, "toward": "arvid",
             "summary": "was nice"},
        ],
        "reinforced": [{"theme_id": "t1", "message_id": "m3"}, {"theme_id": "t9", "message_id": "m3"}],
    })
    parsed = parse_moments(raw, batch)
    assert parsed is not None
    items, repeats = parsed
    assert [(item.person_id, item.kind, item.message_id) for item in items] == [
        ("personA", "friction", "h1")
    ]
    assert [repeat.moment_id for repeat in repeats] == ["real-theme"]
    assert parse_moments("not json", batch) is None


class _Route:
    structured_output = "json_schema_strict"
    model = "synthetic"

    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer
        self.calls: list[list[dict[str, str]]] = []

    async def chat_with_usage(self, messages: list[dict[str, str]], **_: Any) -> Any:
        self.calls.append(messages)
        return SimpleNamespace(content=json.dumps(self.answer), finish_reason="stop")


def _history(tmp_path: Path) -> ProjectedHistory:
    history = ProjectedHistory(tmp_path / "history")
    history.add_group(
        chat_id=CHAT,
        participants=[f"{PHONE}@s.whatsapp.net", f"{OTHER}@s.whatsapp.net"],
        timestamp=BASE,
    )
    history.add_contact(identifiers=[f"{PHONE}@s.whatsapp.net"], name="Daniel", timestamp=BASE)
    history.add_contact(identifiers=[f"{OTHER}@s.whatsapp.net"], name="Richi", timestamp=BASE)
    day = day_window(NOW)
    history.add_message(
        chat_id=CHAT, message_id="n1", text="Diskutiert nicht mit dem Bot",
        timestamp=(day.start_ms + 60_000) / 1000, sender_id=f"{PHONE}@s.whatsapp.net",
    )
    history.add_message(
        chat_id=CHAT, message_id="n2", text="Russland mal wieder",
        timestamp=(day.start_ms + 120_000) / 1000, sender_id=f"{OTHER}@s.whatsapp.net",
    )
    return history


async def test_extractor_stores_moments_once_per_day_and_reader_offers_them(
    tmp_path: Path,
) -> None:
    history = _history(tmp_path)
    store = MomentStore(tmp_path / "moments.db")
    route = _Route({
        "moments": [
            {"person": "p1", "kind": "friction", "message_id": "m1", "strength": 0.9, "toward": "arvid",
             "summary": "told the group not to discuss things with the bot"},
        ],
        "reinforced": [],
    })
    try:
        extractor = MomentsExtractor(store=store, history=history, client_factory=lambda: route)
        day = day_window(NOW)
        outcome = await extractor.extract_day(CHAT, day)
        assert outcome.state == "done" and outcome.added == 1
        again = await extractor.extract_day(CHAT, day)
        assert again.reason == "already_scanned" and len(route.calls) == 1
        assert "Diskutiert" in route.calls[0][1]["content"]
        assert PHONE not in route.calls[0][1]["content"]

        class Facade:
            def stance_notes(self, **_: Any) -> list[Any]:
                return []

        labels: list[LabelRow] = []
        reader = StanceNotesReader(
            knowledge=Facade(),
            tuning=lambda channel, chat: True,
            moments=MomentsReader(store=store, labels=lambda chat: labels),
        )
        later = NOW + DAY_MS
        async with history.turn() as snapshot:
            uninvited = reader.block_for_principals(
                "whatsapp", CHAT, [f"{PHONE}@s.whatsapp.net"], now_ms=later, snapshot=snapshot,
            )
            addressed = reader.block_for_principals(
                "whatsapp", CHAT, [f"{PHONE}@s.whatsapp.net"], now_ms=later,
                snapshot=snapshot, target=f"{PHONE}@s.whatsapp.net",
            )
            # The same person right after: one callback per day.
            repeat = reader.block_for_principals(
                "whatsapp", CHAT, [f"{PHONE}@s.whatsapp.net"], now_ms=later + 60_000,
                snapshot=snapshot, target=f"{PHONE}@s.whatsapp.net",
            )
            labels.append(
                _label("hostile", signals=("asks_to_remove_or_mute",), labeled_at_ms=later)
            )
            careful = reader.block_for_principals(
                "whatsapp", CHAT, [f"{PHONE}@s.whatsapp.net"], now_ms=later + 2 * DAY_MS,
                snapshot=snapshot, target=f"{PHONE}@s.whatsapp.net",
            )
        assert uninvited == ""
        assert "What Arvid remembers about Daniel" in addressed
        assert "not to discuss things with the bot" in addressed
        assert repeat == ""
        assert GROUP_CAREFUL_LINE in careful and "remembers" not in careful
    finally:
        store.close()
        history.close()


async def test_extractor_reads_person_ids_from_history(tmp_path: Path) -> None:
    history = _history(tmp_path)
    store = MomentStore(tmp_path / "moments.db")
    try:
        extractor = MomentsExtractor(
            store=store, history=history,
            client_factory=lambda: _Route({"moments": [], "reinforced": []}),
        )
        rows, people = await extractor._read(CHAT, day_window(NOW))
        async with history.turn() as snapshot:
            expected = HistoryQueries(snapshot).principal_contact(
                f"{PHONE}@s.whatsapp.net", NOW
            )
        assert len(rows) == 2 and len(set(people.values())) == 2
        assert expected in set(people.values())
    finally:
        store.close()
        history.close()


def test_prompt_names_json_for_providers_that_only_take_json_object() -> None:
    # DeepSeek rejects response_format json_object unless the prompt says "json".
    from yeoman_gateway.reception.moments import MOMENTS_SYSTEM_PROMPT

    assert "json" in MOMENTS_SYSTEM_PROMPT.lower()
    assert '"moments"' in MOMENTS_SYSTEM_PROMPT and '"reinforced"' in MOMENTS_SYSTEM_PROMPT


# -- cross-chat memory (owner opt-in per contact) ------------------------------------------


def test_tone_from_moments_ignores_offer_caps_and_prefers_recent_warmth() -> None:
    from yeoman_gateway.reception.moments import tone_from_moments

    rude = [_moment("friction", ident=f"f{i}", offers=3) for i in range(2)]
    assert tone_from_moments(rude, now_ms=NOW) == "sassy"
    kind = [_moment("warm", ident=f"w{i}") for i in range(2)]
    assert tone_from_moments([rude[0], *kind], now_ms=NOW) == "warm"
    assert tone_from_moments([_moment("friction", strength=0.4)], now_ms=NOW) == ""


async def test_cross_chat_memory_needs_opt_in_and_callbacks_stay_in_the_dm(
    tmp_path: Path,
) -> None:
    history = _history(tmp_path)
    store = MomentStore(tmp_path / "moments.db")
    try:
        async with history.turn() as snapshot:
            person = HistoryQueries(snapshot).principal_contact(f"{PHONE}@s.whatsapp.net", NOW)
        assert person
        for index in range(3):
            store.add_moment(
                chat_id=CHAT, person_id=str(person), kind="friction",
                summary="told the group not to discuss things with the bot",
                source_message_id=f"src{index}", source_ms=NOW - index * DAY_MS,
                strength=0.8, day="d", now_ms=NOW,
            )

        class Facade:
            def stance_notes(self, **_: Any) -> list[Any]:
                return []

        reader = StanceNotesReader(
            knowledge=Facade(),
            tuning=lambda channel, chat: False,
            moments=MomentsReader(store=store),
        )
        dm = f"{PHONE}@s.whatsapp.net"
        other_group = "120363999999999999@g.us"
        later = NOW + DAY_MS
        async with history.turn() as snapshot:
            off = reader.cross_chat_block("whatsapp", dm, dm, now_ms=later, snapshot=snapshot)
            store.set_everywhere([str(person)], on=True, label="Daniel", now_ms=NOW)
            group = reader.cross_chat_block(
                "whatsapp", other_group, dm, now_ms=later, snapshot=snapshot
            )
            direct = reader.cross_chat_block("whatsapp", dm, dm, now_ms=later, snapshot=snapshot)
            telegram = reader.cross_chat_block("telegram", dm, dm, now_ms=later, snapshot=snapshot)
        assert off == "" and telegram == ""
        # Another group: only the tone travels, nothing that was said.
        assert "brushes Arvid off" in group
        assert "discuss things with the bot" not in group
        assert "never mention another group" in group
        # The person's own DM: their own past behaviour may come back.
        assert "discuss things with the bot" in direct
        assert store.set_everywhere([str(person)], on=False, now_ms=NOW) == 1
        assert store.everywhere() == {}
    finally:
        store.close()
        history.close()


def test_directory_matches_finds_owner_names_and_follows_merges(tmp_path: Path) -> None:
    from yeoman_gateway.people import open_people_db
    from yeoman_gateway.reception.moments import directory_matches

    conn = open_people_db(tmp_path / "people.db")
    try:
        for person in (1, 2, 3):
            conn.execute(
                "INSERT INTO persons(id, level, created_ms) VALUES (?, 'contact', 0)", (person,)
            )
        conn.execute("UPDATE persons SET merged_into=1 WHERE id=2")
        conn.execute(
            "INSERT INTO person_names(person_id, name, kind, source) VALUES "
            "(1, 'DS', 'push_name', 'observed'), (1, 'Daniel Schweriner', 'nickname', 'owner'), "
            "(3, 'Daniel', 'nickname', 'owner')"
        )
        conn.execute(
            "INSERT INTO person_ids(person_id, kind, value, source) VALUES "
            "(1, 'history_contact', 'c-1', 'observed'), (2, 'history_contact', 'c-2', 'observed')"
        )
        assert directory_matches(conn, "daniel  schweriner") == {1: ("c-1", "c-2")}
        assert directory_matches(conn, "Nobody") == {}
    finally:
        conn.close()


def test_sensitive_themes_are_kept_only_where_the_owner_allows_them() -> None:
    (batch,) = build_moment_batches(
        day=day_window(NOW), rows=_rows(), person_of={"h1": "personA", "h3": "personB"},
        themes={},
    )
    raw = json.dumps({
        "moments": [
            {"person": "p2", "kind": "theme", "message_id": "m3", "strength": 0.8,
             "toward": "topic", "sensitive": True, "summary": "keeps posting about migration"},
        ],
        "reinforced": [],
    })
    default = parse_moments(raw, batch)
    opened = parse_moments(raw, batch, allow_sensitive=True)
    assert default is not None and default[0] == []
    assert opened is not None and [item.summary for item in opened[0]] == [
        "keeps posting about migration"
    ]
