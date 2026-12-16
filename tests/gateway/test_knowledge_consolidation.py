"""Synthetic tests for the consolidate/1 deterministic gates."""
from dataclasses import replace

import pytest
from yeoman_gateway.knowledge._consolidation import (
    DAY_MS,
    ActiveFact,
    Candidate,
    Evidence,
    Unparseable,
    Weights,
    confidence,
    merge_outcome,
    narrowest_audience,
    parse_response,
    validate_candidates,
)


def candidate(**changes):
    fields = dict(subject="person", attribute="holds", attribute_key="holdings",
                  value="Synthetic asset", polarity="holds", as_of=DAY_MS,
                  time_precision="exact", basis="self", source_message_ids=["m"],
                  excerpt="Synthetic asset", category="holdings", refused=False, relation="new")
    fields.update(changes)
    return Candidate(**fields)


def evidence(**changes):
    fields = dict(message_id="m", sent_ms=DAY_MS, text="I hold Synthetic asset",
                  person_id="person", sender_basis="native_identifier", chat_id="group",
                  audience=frozenset({"owner", "person"}))
    fields.update(changes)
    return Evidence(**fields)


@pytest.mark.parametrize("raw", ["", "garbage", "null", "[]", '{"candidates": null}',
                                  '{"candidates": [], "extra": 1}'])
def test_unparseable_is_failure(raw):
    with pytest.raises(Unparseable):
        parse_response(raw)


def test_empty_extraction_is_success():
    assert parse_response('{"candidates": []}') == ()


def test_one_malformed_candidate_drops_only_that_item():
    import json
    good = {"subject": "1", "attribute": "lives in", "attribute_key": "home_city", "value": "Synthetic City",
            "polarity": "holds", "as_of": DAY_MS, "time_precision": "day", "basis": "self",
            "source_message_ids": ["m"], "excerpt": "I live in Synthetic City", "category": "default",
            "refused": False, "relation": "new"}
    parsed = parse_response(json.dumps({"candidates": [good, {}, dict(good, excerpt="x" * 201)]}))
    assert len(parsed) == 1 and parsed[0].value == "Synthetic City"
    assert parsed.invalid == 2
    assert parse_response('{"candidates": [{}]}').invalid == 1


@pytest.mark.parametrize("change,reason", [
    ({"source_message_ids": ["unknown"]}, "unknown_source"),
    ({"subject": "other"}, "wrong_subject"),
    ({"excerpt": "fabricated"}, "excerpt_not_substring"),
    ({"as_of": 123}, "time_not_from_source"),
    ({"refused": True}, "refused_class"),
    ({"basis": "reported"}, "unproven_mention"),
])
def test_validation_drops(change, reason):
    accepted, dropped = validate_candidates((candidate(**change),), person_id="person",
                                            evidence=(evidence(),))
    assert accepted == ()
    assert dropped == {reason: 1}


@pytest.mark.parametrize("change,reason", [
    ({"sender_basis": "push_name"}, "unverified_self"),
    ({"person_id": "other"}, "unverified_self"),
    ({"extractor_version": "tool_evidence-v1"}, "world_fact"),
])
def test_source_validation(change, reason):
    accepted, dropped = validate_candidates((candidate(),), person_id="person",
                                            evidence=(evidence(**change),))
    assert not accepted
    assert dropped == {reason: 1}


def test_duplicate_and_reported():
    c = candidate(basis="reported")
    accepted, dropped = validate_candidates((c, c), person_id="person",
                                           evidence=(evidence(mentions=frozenset({"person"})),))
    assert accepted == (c,)
    assert dropped == {"duplicate": 1}


@pytest.mark.parametrize("change,active,expected", [
    ({}, (), ("insert", None)),
    ({}, (ActiveFact("old", "holdings", "Synthetic asset", "holds"),), ("corroborate", "old")),
    ({"value": "New", "relation": "contradicts", "target_statement_id": "old"},
     (ActiveFact("old", "holdings", "Synthetic asset", "holds"),), ("supersede", "old")),
    ({"value": "New", "relation": "unclear", "target_statement_id": "old"},
     (ActiveFact("old", "holdings", "Synthetic asset", "holds"),), ("unclear", "old")),
    ({"value": "New", "relation": "contradicts", "basis": "reported", "target_statement_id": "old"},
     (ActiveFact("old", "holdings", "Synthetic asset", "holds"),), ("unclear", "old")),
    ({"value": "New", "relation": "contradicts", "target_statement_id": "invented"},
     (ActiveFact("old", "holdings", "Synthetic asset", "holds"),), ("unclear", None)),
])
def test_merge(change, active, expected):
    assert merge_outcome(candidate(**change), active) == expected


@pytest.mark.parametrize("category,days", [("default", 180), ("holdings", 60),
                                            ("plans", 60), ("stable_personal", 1095)])
def test_decay(category, days):
    c = candidate(category=category)
    assert confidence(c, (evidence(),), now_ms=c.as_of + days * DAY_MS) == pytest.approx(.375)


def test_corroboration_caps_and_penalties():
    c = candidate()
    sources = tuple(evidence(message_id=str(i), sent_ms=i * DAY_MS) for i in range(20))
    assert confidence(c, sources, now_ms=c.as_of) == pytest.approx(.95)
    assert confidence(c, (evidence(), evidence()), now_ms=c.as_of) == .75
    assert confidence(c, sources, now_ms=c.as_of, unclear=True) == .25
    assert confidence(c, sources, now_ms=c.as_of, contradictions=2) == pytest.approx(.55)
    assert confidence(candidate(basis="reported"), (evidence(),), now_ms=c.as_of) < .75


def test_version_fails_closed():
    with pytest.raises(ValueError):
        Weights(version="future")


def test_audience_intersection_and_unknown():
    a = evidence()
    b = replace(a, audience=frozenset({"person", "stranger"}))
    assert narrowest_audience((a, b)) == frozenset({"person"})
    assert narrowest_audience((a, replace(b, audience=None))) is None
    assert narrowest_audience(()) is None
    assert narrowest_audience((a, replace(b, audience=frozenset()))) == frozenset()
