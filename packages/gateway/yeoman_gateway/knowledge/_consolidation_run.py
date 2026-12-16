"""One-person consolidation transaction and resumable durable job execution."""
from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from yeoman_gateway.knowledge._consolidation import (
    VERSION,
    ActiveFact,
    Candidate,
    Evidence,
    Unparseable,
    Weights,
    confidence,
    merge_outcome,
    validate_candidates,
)
from yeoman_gateway.knowledge.models import (
    KnowledgeError,
    PersonLinkCandidate,
    StatementCandidate,
    TrustedCaptureContext,
)


@dataclass
class ConsolidationReport:
    persons: int = 0
    inserted: int = 0
    corroborated: int = 0
    superseded: int = 0
    unclear: int = 0
    digests: int = 0
    failures: int = 0
    unparseable: int = 0
    calls: int = 0
    tokens: int = 0
    runtime_ms: int = 0
    dropped: Counter[str] = field(default_factory=Counter)
    failed_three_times: int = 0
    mode: str = 'off'
    message_cap: int = 0
    person_cap: int = 0
    token_budget: int | None = None
    runtime_budget_seconds: float | None = None
    weights_version: str = 'consolidation/1'

    @classmethod
    def for_settings(cls, settings: Any) -> ConsolidationReport:
        return cls(mode=settings.mode, message_cap=settings.messages_per_run,
            person_cap=getattr(settings, 'persons_per_night', 0),
            token_budget=getattr(settings, 'token_budget', None),
            runtime_budget_seconds=getattr(settings, 'runtime_budget_seconds', None),
            weights_version=settings.consolidation_weights_version)

    def line(self) -> str:
        data = asdict(self)
        data['dropped'] = dict(self.dropped)
        data['unparseable_rate'] = self.unparseable / self.calls if self.calls else 0
        data['alert_unparseable'] = data['unparseable_rate'] > .05
        data['alert_failed_jobs_three_times'] = self.failed_three_times > 0
        return 'knowledge_consolidation ' + json.dumps(data, sort_keys=True)


class PersonConsolidator:
    def __init__(self, service: Any, *, inputs: Any, sources: Any, extractor: Any,
                 settings: Any, now_ms: int | None = None):
        self.service, self.store = service, service._store
        from yeoman_gateway.knowledge._history_sources import HistoryKnowledgeSources
        self.inputs, self.sources, self.extractor = inputs, sources, extractor
        if isinstance(sources, HistoryKnowledgeSources):
            self.sources = HistoryKnowledgeSources(sources.queries, sources.compatibility, sources.ledger,
                                                   sources.legacy_authority, allow_unknown=True)
        self.settings = settings
        self.now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        self.weights = Weights(version=settings.consolidation_weights_version,
            default_days=settings.default_half_life_days, holdings_days=settings.holdings_half_life_days,
            plans_days=settings.plans_half_life_days, stable_personal_days=settings.stable_personal_half_life_days)
        self.store.ensure_consolidation_schema()

    def watermark(self, person: str) -> tuple[int, str]:
        row = self.store.query_one('SELECT * FROM knowledge_consolidation_state WHERE person_id=?', (person,))
        return (int(row['watermark_sent_ms']), row['watermark_message_id']) if row else (0, '')

    def active(self, person: str) -> list[dict[str, Any]]:
        rows = self.store.query("SELECT n.id,n.meta_json FROM memory2_nodes n JOIN knowledge_statements s"
            " ON s.statement_id=n.id WHERE s.extractor_version=? AND s.superseded_by IS NULL"
            " AND s.revoked_at_ms IS NULL AND s.status IN ('assertion','confirmed','expired')"
            " AND json_extract(n.meta_json,'$.directory_person_id')=?", (VERSION, person))
        return [dict(json.loads(row['meta_json']), statement_id=row['id']) for row in rows]

    def run(self, person: str, *, dry_run: bool = False) -> ConsolidationReport:
        report = ConsolidationReport.for_settings(self.settings)
        started = time.monotonic()
        if self.settings.mode == 'off':
            return report
        after = self.watermark(person)
        batch = self.inputs.select(person, after=after, cap=self.settings.messages_per_run)
        if not batch.evidence:
            # Reweight/digest even without new evidence, e.g. changed weight version.
            if not dry_run:
                with self.store.transaction():
                    self.rebuild(person)
                    self.store.execute('UPDATE knowledge_consolidation_state SET last_run_ms=? WHERE person_id=?', (self.now_ms, person))
            return report
        if dry_run:
            report.persons = 1
            return report
        job_id = 'consolidate:' + hashlib.sha256(json.dumps([person, after, batch.watermark]).encode()).hexdigest()
        with self.store.transaction():
            self.store.execute("INSERT OR IGNORE INTO knowledge_jobs VALUES (?,?,?,'person_consolidation',?,?,'queued',NULL,0,?,?,?)",
                (job_id, self.service.workspace_id, person, '[]',
                 VERSION, self.now_ms, self.now_ms, self.now_ms))
            self.store.execute("UPDATE knowledge_jobs SET state='running',attempts=attempts+1,updated_ms=? WHERE job_id=?",
                               (self.now_ms, job_id))
        try:
            active = self.active(person)
            for attempt in range(2):
                report.calls += 1
                previous_tokens = int(getattr(self.extractor, 'tokens', 0))
                if hasattr(self.extractor, 'call_token_budget') and getattr(self.settings, 'token_budget', None) is not None:
                    self.extractor.call_token_budget = self.settings.token_budget - report.tokens
                try:
                    candidates = self.extractor(batch, active)
                    break
                except Unparseable:
                    report.unparseable += 1
                    if attempt:
                        raise
                    # The reduced prefix advances only its own watermark; remainder resumes.
                    size = max(1, len(batch.evidence) // 2)
                    prefix = batch.evidence[:size]
                    batch = replace(batch, evidence=prefix, watermark=(prefix[-1].sent_ms, prefix[-1].message_id))
                    with self.store.transaction():
                        self.store.execute('UPDATE knowledge_jobs SET attempts=attempts+1 WHERE job_id=?', (job_id,))
                finally:
                    report.tokens += max(0, int(getattr(self.extractor, 'tokens', 0)) - previous_tokens)
            accepted, dropped = validate_candidates(candidates, person_id=person, evidence=batch.evidence)
            report.dropped.update(dropped)
            if getattr(candidates, 'invalid', 0):
                report.dropped['invalid_candidate'] += candidates.invalid
            with self.store.transaction():
                if self.watermark(person) != after:
                    raise KnowledgeError('concurrent_consolidation', 'checkpoint changed')
                # Revalidate against the current snapshot before any publication.
                for e in batch.evidence:
                    row = self.inputs.queries.message(e.message_id)
                    from yeoman_gateway.knowledge._consolidation_inputs import (
                        _text,
                        evidence_fingerprint,
                    )
                    expected = dict(batch.fingerprints).get(e.message_id)
                    if row is None or row['deleted'] or _text(row) != e.text or (expected is not None and evidence_fingerprint(row) != expected):
                        raise KnowledgeError('source_changed', 'consolidation evidence changed')
                with self.service.history_scope(self.inputs.queries, self.sources):
                    for candidate in accepted:
                        self.persist(candidate, batch, report)
                self.rebuild(person)
                digest_id = self.digest_id(person)
                self.store.execute("INSERT INTO knowledge_consolidation_state VALUES (?,?,?,?,1,?,NULL)"
                    " ON CONFLICT(person_id) DO UPDATE SET watermark_sent_ms=excluded.watermark_sent_ms,"
                    " watermark_message_id=excluded.watermark_message_id,digest_statement_id=excluded.digest_statement_id,"
                    " runs=runs+1,last_run_ms=excluded.last_run_ms,last_error=NULL",
                    (person, *batch.watermark, digest_id, self.now_ms))
                issued = [record.source for e in batch.evidence
                          if (record := self.sources.ledger.current(e.message_id)) is not None]
                self.store.execute("UPDATE knowledge_jobs SET state='done',reason='ok',updated_ms=?,sources_json=? WHERE job_id=?",
                    (self.now_ms, json.dumps([asdict(ref) for ref in issued]), job_id))
            report.persons = report.digests = 1
        except Exception as exc:
            report.failures += 1
            # No exception content, person names, or model output in operational state.
            reason = 'unparseable' if isinstance(exc, Unparseable) else 'consolidation_failed'
            with self.store.transaction():
                self.store.execute("UPDATE knowledge_jobs SET state='failed',reason=?,updated_ms=? WHERE job_id=?",
                                   (reason, self.now_ms, job_id))
                report.failed_three_times = int((self.store.scalar('SELECT attempts FROM knowledge_jobs WHERE job_id=?', (job_id,)) or 0) >= 3)
                self.store.execute("INSERT INTO knowledge_consolidation_state(person_id,last_error) VALUES (?,?)"
                                   " ON CONFLICT(person_id) DO UPDATE SET last_error=excluded.last_error", (person, reason))
            report.inserted = report.corroborated = report.superseded = report.unclear = 0
        report.runtime_ms = int((time.monotonic() - started) * 1000)
        return report

    def persist(self, candidate: Candidate, batch: Any, report: ConsolidationReport) -> None:
        engine = self.service._statements
        evidence = tuple(e for e in batch.evidence if e.message_id in candidate.source_message_ids)
        refs = tuple(self.sources.issue(e.message_id) for e in evidence)
        context = TrustedCaptureContext('consolidation', self.service.policy_revision, VERSION, refs)
        self.service._policy.require_capture(context)
        engine._verify_sources(refs, context)
        active = tuple(ActiveFact(f['statement_id'], f['attribute_key'], f['value'], f['polarity']) for f in self.active(batch.person_id))
        outcome, target = merge_outcome(candidate, active)
        if outcome == 'supersede':
            old = self.store.query_one('SELECT valid_from_ms FROM knowledge_statements WHERE statement_id=?', (target,))
            if old and candidate.as_of <= old['valid_from_ms']:
                outcome = 'unclear'
        if outcome == 'corroborate':
            statement_id = target
            engine._insert_sources(statement_id, refs, ts=self.now_ms)
            # The normal reader checks all sources again, so adding a narrower source
            # can only restrict visibility. Update the stored SQL audience as well.
            all_refs = tuple(r for r, status in engine.sources_of(statement_id) if status == "active")
            audience, visibility, group_rule, snapshot, allowed = engine._resolve_audience(all_refs, context)
            shell = self.store.query_one('SELECT * FROM knowledge_statements WHERE statement_id=?', (statement_id,))
            self.store.execute('DELETE FROM memory2_fact_principals WHERE fact_id=?', (statement_id,))
            engine._insert_fact_shell(statement_id=statement_id, scope_key=shell['scope_key'],
                author_principal=shell['author_principal'], status=shell['status'], visibility=visibility,
                group_rule=group_rule, snapshot_id=snapshot, valid_from_ms=shell['valid_from_ms'],
                valid_until_ms=shell['valid_until_ms'], extractor_version=VERSION, audience=audience,
                allowed=allowed, sources=refs, ts=self.now_ms)
            self.store.execute('DELETE FROM knowledge_statement_principals WHERE statement_id=?', (statement_id,))
            for principal in audience:
                self.store.execute("INSERT INTO knowledge_statement_principals VALUES (?,?,'audience')", (statement_id, principal))
            self.store.execute('UPDATE knowledge_statements SET visibility_scope=?,group_rule=?,updated_ms=?,revision=revision+1 WHERE statement_id=?',
                               (visibility, group_rule, self.now_ms, statement_id))
            row = self.store.query_one('SELECT meta_json FROM memory2_nodes WHERE id=?', (statement_id,))
            meta = json.loads(row['meta_json'])
            meta['as_of'] = max(meta['as_of'], candidate.as_of)
            if candidate.basis == 'self':
                meta['basis'] = 'self'
            meta.setdefault('excerpts', {}).update({e.message_id: candidate.excerpt for e in evidence})
            meta['judge_only'] = meta.get('judge_only', False) or any(e.audience is None for e in evidence)
            self.store.execute('UPDATE memory2_nodes SET meta_json=? WHERE id=?', (json.dumps(meta), statement_id))
            report.corroborated += 1
        else:
            subjects = self.service.directory_subject_ids(int(batch.person_id), reader=self.inputs.reader)
            links = tuple(PersonLinkCandidate(subject, 'subject', refs[0], 'extracted') for subject in subjects
                          if self.service._identity.get_person(subject) is not None)
            if not links:
                raise KnowledgeError('unresolved', 'no history subject')
            result = engine.capture(StatementCandidate(
                content=f'{candidate.attribute}: {candidate.value} ({candidate.polarity})', sources=refs,
                people=links, extractor_version=VERSION, confidence=confidence(candidate, evidence, now_ms=self.now_ms,
                weights=self.weights, unclear=outcome == 'unclear'), time_basis='source_time', time_precision=candidate.time_precision,
            ), context=context)
            statement_id = result.statement_ids[0]
            meta = {**candidate.model_dump(), 'directory_person_id': batch.person_id, 'weights_version': self.weights.version,
                    'unclear': outcome == 'unclear', 'contradicts': target if outcome == 'unclear' else None,
                    'judge_only': any(e.audience is None for e in evidence),
                    'excerpts': {e.message_id: candidate.excerpt for e in evidence}}
            self.store.execute('UPDATE memory2_nodes SET meta_json=? WHERE id=?', (json.dumps(meta), statement_id))
            # Keep the legacy FTS corpus byte-equivalent in off/shadow. Digest recall
            # reads by fact id; consolidated text never changes legacy BM25 statistics.
            self.store.execute('DELETE FROM memory2_nodes_fts WHERE entry_id=?', (statement_id,))
            self.store.execute("UPDATE knowledge_statements SET valid_from_ms=?,time_basis='source_time',time_precision=? WHERE statement_id=?",
                               (candidate.as_of, candidate.time_precision, statement_id))
            if outcome == 'supersede':
                self.store.execute("UPDATE knowledge_statements SET status='superseded',valid_until_ms=?,superseded_by=?,"
                    "supersession_reason='state_change',updated_ms=?,revision=revision+1 WHERE statement_id=?",
                    (candidate.as_of, statement_id, self.now_ms, target))
                self.store.execute("UPDATE memory2_facts SET assertion_status='superseded',valid_until_ms=?,superseded_by=?,updated_ms=? WHERE fact_id=?",
                    (candidate.as_of, statement_id, self.now_ms, target))
                report.superseded += 1
            elif outcome == 'unclear':
                report.unclear += 1
            else:
                report.inserted += 1

    def digest_id(self, person: str) -> str:
        return 'person-digest:' + hashlib.sha256((self.service.workspace_id + ':' + person).encode()).hexdigest()

    def rebuild(self, person: str) -> None:
        engine = self.service._statements
        facts = self.active(person)
        for meta in facts:
            candidate = Candidate.model_validate({k: meta[k] for k in Candidate.model_fields})
            refs = tuple(r for r, status in engine.sources_of(meta['statement_id']) if status == 'active')
            evidence = tuple(Evidence(r.event_id, r.occurred_at_ms, '', '', '', r.chat_id, None) for r in refs)
            score = confidence(candidate, evidence, now_ms=self.now_ms, weights=self.weights,
                               unclear=meta.get('unclear', False), contradictions=sum(f.get('contradicts') == meta['statement_id'] for f in facts))
            meta['weights_version'] = self.weights.version
            self.store.execute('UPDATE memory2_nodes SET confidence=?,meta_json=? WHERE id=?',
                               (score, json.dumps(meta), meta['statement_id']))
        ids = [row['id'] for row in self.store.query("SELECT n.id FROM memory2_nodes n JOIN knowledge_statements s ON s.statement_id=n.id"
            " WHERE s.extractor_version=? AND s.superseded_by IS NULL AND s.revoked_at_ms IS NULL"
            " AND s.status IN ('assertion','confirmed','expired') AND json_extract(n.meta_json,'$.directory_person_id')=?"
            " ORDER BY n.confidence DESC,s.valid_from_ms DESC,n.id", (VERSION, person))]
        digest_id = self.digest_id(person)
        self.store.execute("INSERT INTO memory2_nodes(id,workspace_id,scope_type,scope_key,sector,kind,content,content_norm,content_hash,salience,confidence,source,meta_json,created_at,updated_at)"
            " VALUES (?,?,'person',?,'semantic','person_digest','','',?,0,0,'consolidation',?,?,?)"
            " ON CONFLICT(id) DO UPDATE SET meta_json=excluded.meta_json,updated_at=excluded.updated_at",
            (digest_id, self.service.workspace_id, person, digest_id, json.dumps({'fact_ids': ids}), str(self.now_ms), str(self.now_ms)))
