"""Set-based, keyset-paged discovery; no history query per directory person."""
from __future__ import annotations

import json
from typing import Any

from yeoman_gateway.people.bridges import _segments, _visible
from yeoman_gateway.people.identifiers import identifier_from_history
from yeoman_gateway.people.resolver import _active

PAGE_SIZE = 5000


def binding_rows(index: Any, evidence: Any, check=lambda: None) -> list[tuple]:
    """The temporal history_person bridge, with contact reverse maps built once.

    Material only: callers may compute this outside the history operation lock.
    Hidden, ambiguous, redirected and explicitly interval-limited links retain
    the bridge's attribution rules. Names never grant discovery eligibility.
    """
    keys_by_contact: dict[str, set] = {}
    aliases: dict[str, list] = {}
    for contact in evidence.contacts:
        check()
        terminal = evidence.terminal(contact)
        aliases.setdefault(terminal, []).append(contact)
        keys_by_contact.setdefault(terminal, set()).update(
            (r['kind'], r['value']) for r in evidence.by_contact.get(contact, ()))
    result = set()
    for terminal in sorted(index.terminal_ids):
        check()
        visible = _visible(index, terminal)
        contacts = set()
        for row in visible:
            if row['kind'] not in ('phone', 'wa_lid'):
                continue
            kind = 'pn_jid' if row['kind'] == 'phone' else 'lid'
            value = row['value'] + ('@s.whatsapp.net' if kind == 'pn_jid' else '@lid')
            contacts.update(evidence.terminal(r['contact_id'])
                            for r in evidence.identifiers.get((kind, value), ()))
        keys = set().union(*(keys_by_contact.get(c, set()) for c in contacts))
        bindings, owners = {}, {}
        for kind, value in sorted(keys):
            check()
            history_rows = evidence.identifiers[(kind, value)]
            mapped = identifier_from_history(kind, value)
            if mapped is None:
                continue
            rows = index.identifier_rows.get((mapped.kind, mapped.value), ())
            if not rows:
                continue
            for lo, hi, at in _segments((*rows, *history_rows)):
                people = index.matches(mapped.kind, mapped.value, at)
                contact = evidence.owner(value, at)
                if len(people) != 1 or contact is None:
                    continue
                person = next(iter(people))
                bindings.setdefault(person, []).append((contact, value, lo, hi))
                owners.setdefault(contact, set()).add(person)
        links = tuple(r for r in visible if r['kind'] == 'history_contact'
                      and evidence.terminal(r['value']) is not None)
        for contact, value, start, end in bindings.get(terminal, ()):
            for lo, hi, at in _segments(links, start=start, end=end):
                if any(_active(link, at) and terminal not in owners.get(evidence.terminal(link['value']), ())
                       for link in links):
                    continue
                matching = [link for link in links if evidence.terminal(link['value']) == contact]
                if matching and not any(_active(link, at) for link in matching):
                    continue
                result.add((str(terminal), 'id', value, lo, hi))
                if owners.get(contact) == {terminal}:
                    for alias in aliases.get(contact, ()):
                        result.add((str(terminal), 'contact', alias, lo, hi))
    return list(result)


# The page uses sqlite_autoindex_messages_1. Each equality join gets an automatic
# covering index on the materialized page, including identifier-only messages.
# DISTINCT deduplicates overlapping/contact+identifier bindings before COUNT.
DISCOVERY_SQL = """
WITH page AS MATERIALIZED (
  SELECT message_id,sent_ms,sender_identifier,sender_contact_id,sender_basis,
         channel,direction,time_certainty,deleted FROM messages_current
  WHERE message_id > :cursor ORDER BY message_id LIMIT :size
), bindings AS MATERIALIZED (
  SELECT json_extract(value,'$[0]') pid,json_extract(value,'$[1]') kind,
         json_extract(value,'$[2]') identifier,json_extract(value,'$[3]') start,
         json_extract(value,'$[4]') end FROM json_each(:bindings)
), watermarks AS MATERIALIZED (
  SELECT key pid,json_extract(value,'$[0]') ms,json_extract(value,'$[1]') mid
  FROM json_each(:watermarks)
), matched AS MATERIALIZED (
  SELECT b.pid,m.message_id,m.sent_ms FROM bindings b JOIN page m ON m.sender_identifier=b.identifier
  WHERE b.kind='id' AND (b.start IS NULL OR b.start<=m.sent_ms) AND (b.end IS NULL OR m.sent_ms<b.end)
    AND m.channel='whatsapp' AND m.direction='in' AND m.deleted=0
    AND m.sender_basis IN ('native_identifier','owner_attested')
    AND m.sent_ms IS NOT NULL AND m.time_certainty IN ('native','provider_timestamp')
  UNION
  SELECT b.pid,m.message_id,m.sent_ms FROM bindings b JOIN page m ON m.sender_contact_id=b.identifier
  WHERE b.kind='contact' AND (b.start IS NULL OR b.start<=m.sent_ms) AND (b.end IS NULL OR m.sent_ms<b.end)
    AND m.channel='whatsapp' AND m.direction='in' AND m.deleted=0
    AND m.sender_basis IN ('native_identifier','owner_attested')
    AND m.sent_ms IS NOT NULL AND m.time_certainty IN ('native','provider_timestamp')
), counts AS (
  SELECT m.pid,COUNT(*) verified_count,
    MIN(CASE WHEN (m.sent_ms,m.message_id)>(coalesce(w.ms,0),coalesce(w.mid,'')) THEN m.sent_ms END) first_ms
  FROM matched m LEFT JOIN watermarks w ON w.pid=m.pid GROUP BY m.pid
)
SELECT c.pid,c.verified_count,c.first_ms,MIN(m.message_id) first_id,NULL scanned_until
FROM counts c LEFT JOIN matched m ON m.pid=c.pid AND m.sent_ms=c.first_ms
LEFT JOIN watermarks w ON w.pid=c.pid
WHERE m.message_id IS NULL OR (m.sent_ms,m.message_id)>(coalesce(w.ms,0),coalesce(w.mid,''))
GROUP BY c.pid
UNION ALL SELECT NULL,0,NULL,NULL,MAX(message_id) FROM page
"""


def discovery_page(queries: Any, bindings: str, watermarks: str, cursor: str) -> tuple[list, str | None]:
    rows = queries._rows(DISCOVERY_SQL, {'bindings': bindings, 'watermarks': watermarks,
                                       'cursor': cursor, 'size': PAGE_SIZE})
    return rows[:-1], rows[-1]['scanned_until']


def states(store: Any) -> dict[str, Any]:
    return {r['person_id']: dict(r) for r in store.query('SELECT * FROM knowledge_consolidation_state')} if store.has_table('knowledge_consolidation_state') else {}


def watermark_json(state: dict) -> str:
    return json.dumps({pid: [r['watermark_sent_ms'], r['watermark_message_id']] for pid, r in state.items()})


def merge_page(totals: dict, rows: list) -> None:
    for row in rows:
        count, first = totals.get(row['pid'], (0, None))
        new = (row['first_ms'], row['first_id']) if row['first_ms'] is not None else None
        totals[row['pid']] = (count + row['verified_count'], min(first, new) if first and new else first or new)


def candidates(totals: dict, state: dict, *, limit: int, all_eligible: bool = True) -> tuple[str, ...]:
    ordered = []
    for pid in totals.keys() | state.keys():
        count, first = totals.get(pid, (0, None))
        saved = state.get(pid)
        if first is not None and (saved is not None or not all_eligible or count >= 20):
            ordered.append(((0, *first), pid))
        elif first is None and saved and saved['digest_statement_id']:
            ordered.append(((1, saved['last_run_ms'], saved['watermark_message_id']), pid))
    return tuple(pid for _, pid in sorted(ordered)[:limit])
