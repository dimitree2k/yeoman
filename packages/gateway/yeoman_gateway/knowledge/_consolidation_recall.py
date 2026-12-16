"""Per-reader rendering of fact-id-only person digests."""
from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from yeoman_gateway.knowledge._history_identity import current_history_scope
from yeoman_gateway.knowledge.models import KnowledgeContext


def permitted(service: Any, row: Any, context: Any, decision: Any) -> bool:
    scope = current_history_scope(service._store)
    if scope is None or not decision.allowed:
        return False
    if context.owner and context.is_direct and not context.owner_lookup_person_ids:
        return False
    if row['superseded_by'] or row['revoked_at_ms'] or row['status'] not in ('assertion', 'confirmed', 'expired'):
        return False
    if row['valid_from_ms'] > context.now_ms or (row['valid_until_ms'] is not None and row['valid_until_ms'] <= context.now_ms):
        return False
    refs = service._statements.sources_of(row['statement_id'])
    if not refs:
        return False
    if context.owner and context.is_direct and getattr(service._retrieval, 'owner_lookup_all_chats', False):
        # Owner decision 2026-12-16: the owner's explicit DM lookup has no group or audience
        # restriction; provenance and attribution are still verified for every source.
        return service._retrieval._history_sources_permit(row['statement_id'], context, decision)
    meta = json.loads(row['meta_json'])
    audience = None
    chats = set()
    for ref, status in refs:
        if status != 'active' or not scope.sources.verify_source(ref):
            return False
        proof = scope.sources.evidence_audience(ref, basis='')
        if proof is None or proof.status == 'unknown':
            return False
        members = set(proof.members) if proof.status == 'known' else {ref.author_principal}
        audience = members if audience is None else audience & members
        chats.add(ref.chat_id)
    if context.owner and context.is_direct:
        # The existing owner gate compares proven identifier forms by temporal
        # identity, including PN/LID aliases, for every source independently.
        return service._retrieval._history_sources_permit(row['statement_id'], context, decision)
    if context.is_direct:
        if meta.get('basis') != 'self':
            return False
        viewer = scope.queries.principal_contact(context.principal_id, context.now_ms)
        if viewer is None or not any(scope.sources.author_contact(ref) == viewer for ref, _ in refs):
            return False
        for ref, _ in refs:
            proof = scope.sources.evidence_audience(ref, basis='')
            members = proof.members if proof.status == 'known' else {ref.author_principal}
            if not any(scope.queries.principal_contact(member, ref.occurred_at_ms) == viewer for member in members):
                return False
        return True
    if not audience or not set(decision.recipients) <= audience:
        return False
    # Source-chat membership and current membership were established by decide().
    return context.chat_id in chats and service._retrieval._history_sources_permit(row['statement_id'], context, decision)


def recall_digest(service: Any, query: Any, context: Any, *, max_chars: int | None = None) -> KnowledgeContext | None:
    if not query.person_ids or not service._store.has_table('knowledge_consolidation_state'):
        return None
    engine = service._retrieval
    decision = engine.decide(context)
    if not decision.allowed:
        return KnowledgeContext(reason=decision.reason)
    rows = service._store.query("SELECT n.meta_json FROM knowledge_consolidation_state c"
        " JOIN memory2_nodes n ON n.id=c.digest_statement_id"
        " WHERE EXISTS (SELECT 1 FROM json_each(n.meta_json,'$.fact_ids') f"
        " JOIN knowledge_statement_people p ON p.statement_id=f.value"
        " WHERE p.role='subject' AND p.status='active'"
        " AND p.person_id IN (SELECT value FROM json_each(?))) ORDER BY c.person_id",
        (json.dumps(query.person_ids),))
    ids = list(dict.fromkeys(statement_id for cache in rows
        for statement_id in json.loads(cache['meta_json']).get('fact_ids', [])))
    found = bool(rows)
    if not found:
        # An empty digest still demotes its legacy excerpts using its directory identity.
        for state in service._store.query('SELECT person_id FROM knowledge_consolidation_state WHERE digest_statement_id IS NOT NULL'):
            if service.people is not None:
                subjects = service.directory_subject_ids(int(state['person_id']), reader=service.person_reader(context))
                if set(subjects) & set(query.person_ids):
                    found = True
                    break
    if not found:
        return None
    selected = []
    candidates = service._store.query("SELECT s.*,n.content,n.meta_json,n.confidence FROM knowledge_statements s"
        " JOIN memory2_nodes n ON n.id=s.statement_id WHERE s.statement_id IN (SELECT value FROM json_each(?))"
        " ORDER BY n.confidence DESC,s.valid_from_ms DESC,s.statement_id", (json.dumps(ids),))
    for row in candidates:
        if permitted(service, row, context, decision):
            selected.append(row)
            if len(selected) >= query.limit * 8:
                break
    lines, refs, by_statement, used = [], [], [], []
    limit = min(12, query.limit)
    digest_rows = selected[:limit]
    extra_rows = matching_facts(selected[limit:], query.text, limit=query.limit - limit)
    ordered = [*digest_rows, *extra_rows]
    budget = 4000 if max_chars is None else max(0, max_chars)
    for index, row in enumerate(ordered):
        since = datetime.fromtimestamp(row['valid_from_ms'] / 1000, UTC).strftime('%Y-%m')
        line = ("Fact: " if index >= limit else "") + f"{row['content']} [since {since}]"
        if row['valid_until_ms'] is not None:
            until = datetime.fromtimestamp(row['valid_until_ms'] / 1000, UTC).strftime('%Y-%m')
            line += f' [until {until}]'
        if sum(len(s) + 1 for s in lines) + len(line) > budget:
            break
        # A fresh gate immediately before handing text out.
        if not permitted(service, row, context, decision):
            continue
        sources = tuple(ref for ref, _ in service._statements.sources_of(row['statement_id']))
        lines.append(line)
        used.append(row['statement_id'])
        refs.extend(sources)
        by_statement.append((row['statement_id'], sources))
    return KnowledgeContext(text='\n'.join(lines), statement_ids=tuple(used), source_refs=tuple(dict.fromkeys(refs)),
        source_refs_by_statement=tuple(by_statement), entry_texts=tuple(lines),
        identity_revision=service._store.identity_revision, acl_epoch=service._store.acl_epoch,
        context_revision=engine.context_revision(context, decision, tuple(used)),
        reason='ok' if used else 'empty', truncated=len(used) < len(selected))


def revalidate_digest(service: Any, result: KnowledgeContext, context: Any, *, max_chars: int | None = None) -> KnowledgeContext | None:
    if not result.statement_ids:
        return None
    rows = service._store.query("SELECT s.*,n.content,n.meta_json,n.confidence FROM knowledge_statements s"
        " JOIN memory2_nodes n ON n.id=s.statement_id WHERE s.statement_id IN (SELECT value FROM json_each(?))"
        " AND s.extractor_version='consolidate/1'", (json.dumps(result.statement_ids),))
    if len(rows) != len(result.statement_ids):
        return None
    if getattr(service, 'consolidation_mode', 'off') != 'on':
        return KnowledgeContext(reason='consolidation_disabled')
    engine = service._retrieval
    decision = engine.decide(context)
    revision = engine.context_revision(context, decision, result.statement_ids)
    if not decision.allowed or result.context_revision != revision:
        return KnowledgeContext(reason='stale_context')
    by_id = {row['statement_id']: row for row in rows}
    ids, lines, refs, by_statement = [], [], [], []
    budget = 4000 if max_chars is None else max(0, max_chars)
    for index, statement_id in enumerate(result.statement_ids[:20]):
        row = by_id[statement_id]
        if not permitted(service, row, context, decision):
            continue
        since = datetime.fromtimestamp(row['valid_from_ms'] / 1000, UTC).strftime('%Y-%m')
        line = ("Fact: " if index >= 12 else "") + f"{row['content']} [since {since}]"
        if row['valid_until_ms'] is not None:
            until = datetime.fromtimestamp(row['valid_until_ms'] / 1000, UTC).strftime('%Y-%m')
            line += f' [until {until}]'
        if sum(len(s) + 1 for s in lines) + len(line) > budget:
            break
        sources = tuple(ref for ref, _ in service._statements.sources_of(statement_id))
        ids.append(statement_id)
        lines.append(line)
        refs.extend(sources)
        by_statement.append((statement_id, sources))
    return KnowledgeContext(text='\n'.join(lines), statement_ids=tuple(ids), entry_texts=tuple(lines),
        source_refs=tuple(dict.fromkeys(refs)), source_refs_by_statement=tuple(by_statement),
        identity_revision=service._store.identity_revision, acl_epoch=service._store.acl_epoch,
        context_revision=engine.context_revision(context, decision, tuple(ids)), reason='ok' if ids else 'empty')


def matching_facts(rows: list[Any], text: str, *, limit: int) -> list[Any]:
    """Existing lexical retrieval semantics on an already authorized, bounded set.

    This disposable index never changes legacy BM25 statistics or the read-only copy.
    It makes no judgement about the meaning/category/identity of a fact.
    """
    if not rows or limit <= 0 or not text.strip():
        return []
    tokens = ''.join(c if c.isalnum() else ' ' for c in text).split()[:16]
    if not tokens:
        return []
    connection = sqlite3.connect(':memory:')
    try:
        connection.execute('CREATE VIRTUAL TABLE facts USING fts5(id UNINDEXED, content)')
        connection.executemany('INSERT INTO facts VALUES (?,?)',
            [(row['statement_id'], row['content']) for row in rows])
        query = ' OR '.join('"' + token + '"' for token in tokens)
        ids = [row[0] for row in connection.execute(
            'SELECT id FROM facts WHERE facts MATCH ? ORDER BY bm25(facts),id LIMIT ?', (query, limit))]
        lookup = {row['statement_id']: row for row in rows}
        return [lookup[statement_id] for statement_id in ids]
    finally:
        connection.close()
