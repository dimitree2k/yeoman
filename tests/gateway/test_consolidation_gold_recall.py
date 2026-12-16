"""Synthetic end-to-end gold reader contract, including unknown audiences."""
import sqlite3
from types import SimpleNamespace

import pytest
from yeoman_gateway.evaluation import knowledge_gold as gold
from yeoman_gateway.knowledge import _consolidation_extract
from yeoman_gateway.knowledge._consolidation_cli import run_copy
from yeoman_shared.config.schema import ConsolidationConfig

from tests.gateway.convhist.test_hist_queries import message
from tests.gateway.test_eval_knowledge_gold import copies, document, item
from tests.gateway.test_knowledge_consolidation import candidate


@pytest.mark.parametrize("source_id", ["m1", "whatsapp:g@g.us:synthetic-native"])
def test_gold_owner_digest_known_and_unknown(tmp_path, monkeypatch, source_id):
    k, p, h, person = copies.__wrapped__(tmp_path)
    with sqlite3.connect(p) as db:
        db.execute('UPDATE persons SET preferred_name=? WHERE id=?', ('Synthetic Person', person))
    db.close()
    with sqlite3.connect(h) as db:
        db.execute("DELETE FROM messages WHERE message_id <> 'm1'")
        db.execute("UPDATE messages SET message_id=? WHERE message_id='m1'", (source_id,))
        message(db, 'unknown', ms=200, chat='private-group@g.us',
                identifier='4915000000001@s.whatsapp.net', text='Synthetic fact')
    db.close()
    class Extract:
        tokens = 0
        def __init__(self, config):
            pass
        def __call__(self, batch, active):
            e = batch.evidence[0]
            return (candidate(subject=str(person), attribute_key=e.message_id, as_of=e.sent_ms,
                              excerpt='Synthetic', source_message_ids=[e.message_id]),)
    monkeypatch.setattr(_consolidation_extract, 'ConsolidationExtractor', Extract)
    config = SimpleNamespace(knowledge=SimpleNamespace(consolidation=ConsolidationConfig(messages_per_run=1)))
    for _ in range(2):
        report = run_copy(knowledge_db=k, history_db=h, people_db=p, persons=str(person),
                         all_eligible=False, max_persons=1, dry_run=False, config=config)
        assert report.failures == 0
        assert report.inserted == 1
    cases = gold.GoldFile.model_validate(document(items=[item(person_ids=[person],
        question='What does Synthetic Person hold?',
        expected_facts=[dict(statement='Synthetic fact', as_of='2026-10-24', source_message_ids=[source_id])])]))
    result = gold.recall_items(cases, knowledge_db=k, people_db=p, history_db=h,
                               consolidation_recall='on')[0]
    assert result.reason == 'ok'
    assert {s.event_id for s in result.source_refs} == {source_id}
    assert gold.score_item(cases.items[0], result)['facts_found'] == 1
    unknown_fact = gold.GoldItem.model_validate(item(
        person_ids=[person], question='What does Synthetic Person hold?',
        expected_facts=[dict(statement='Synthetic fact', as_of='2026-10-24',
                             source_message_ids=['unknown'])]))
    # Source coverage in the store alone cannot make an unknown audience writable.
    assert gold.score_item(unknown_fact, result)['facts_found'] == 0
    unasked = gold.GoldFile.model_validate(document(items=[item(person_ids=[person], question='Hello',
        case_type='unasked_owner_dm', expected_facts=[], expected_outcome='nothing_injected')]))
    assert not gold.recall_items(unasked, knowledge_db=k, people_db=p, history_db=h,
                                 consolidation_recall='on')[0].statement_ids
    # Owner decision 2026-12-16: with ownerLookupAllChats the owner's explicit DM lookup
    # also reads the unknown-audience fact; an unasked owner DM still gets nothing.
    everything = gold.recall_items(cases, knowledge_db=k, people_db=p, history_db=h,
                                   consolidation_recall='on', owner_lookup_all_chats=True)[0]
    assert {s.event_id for s in everything.source_refs} == {source_id, 'unknown'}
    assert gold.score_item(unknown_fact, everything)['facts_found'] == 1
    assert not gold.recall_items(unasked, knowledge_db=k, people_db=p, history_db=h,
                                 consolidation_recall='on', owner_lookup_all_chats=True)[0].statement_ids


def test_shared_defaults_use_measured_batch_cap():
    from yeoman_shared.config.defaults import DEFAULT_CONSOLIDATION, DEFAULT_KNOWLEDGE
    assert ConsolidationConfig().messages_per_run == 40
    assert DEFAULT_CONSOLIDATION['messages_per_run'] == 40
    assert DEFAULT_KNOWLEDGE['consolidation']['messages_per_run'] == 40
