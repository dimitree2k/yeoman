"""Read-only bounded person evidence from a leased history snapshot."""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any

from yeoman_gateway.knowledge._consolidation import Evidence
from yeoman_gateway.knowledge._history_sources import _proof
from yeoman_gateway.people.bridges import history_person
from yeoman_gateway.people.resolver import ReaderContext


@dataclass(frozen=True)
class PersonBatch:
    person_id: str
    evidence: tuple[Evidence, ...]
    context: tuple[dict[str, Any], ...]
    watermark: tuple[int, str]
    fingerprints: tuple[tuple[str, str], ...] = ()
    # Set when select() stopped at its time limit: the last (sent_ms, message_id) it read.
    scanned_to: tuple[int, str] | None = None


CANDIDATE_PAGE_SIZE = 5000
# Identifier/contact candidates plus exact native mentions. Name matching is identity
# matching only (an exact full field), never semantic classification.
_CANDIDATE = (
    "deleted=0 AND direction='in' AND sent_ms IS NOT NULL AND time_certainty IN ('native','provider_timestamp')"
    " AND (sent_ms>? OR (sent_ms=? AND message_id>?))"
    " AND (sender_identifier IN (SELECT value FROM json_each(?))"
    " OR sender_contact_id IN (SELECT value FROM json_each(?)) OR mentions_json IS NOT NULL"
    " OR EXISTS (SELECT 1 FROM json_each(?) WHERE instr(lower(current_text),lower(value))>0))"
)


def _candidate_parameters(person: Any, after: tuple[int, str]) -> tuple[Any, ...]:
    return (after[0], after[0], after[1], json.dumps([i.value for i in person.identifiers]),
            json.dumps([i.value for i in person.contact_intervals]), json.dumps(person.names))


def evidence_fingerprint(row: dict[str, Any]) -> str:
    fields = ('message_id', 'channel', 'chat_id', 'sender_contact_id', 'sender_identifier',
              'sender_basis', 'direction', 'sent_ms', 'time_certainty', 'current_text',
              'media_json', 'mentions_json', 'reply_to_native_id', 'provenance', 'deleted')
    return hashlib.sha256(json.dumps({key: row.get(key) for key in fields}, sort_keys=True).encode()).hexdigest()


def _active(binding: Any, row: dict[str, Any]) -> bool:
    return (binding.valid_from_ms is None or binding.valid_from_ms <= row['sent_ms']) and (
        binding.valid_until_ms is None or row['sent_ms'] < binding.valid_until_ms)


def _text(row: dict[str, Any]) -> str:
    text = row.get('current_text') or ''
    media = json.loads(row.get('media_json') or '{}')
    for key in ('transcript', 'description', 'ocr_text'):
        derived = media.get(key)
        if isinstance(derived, dict) and isinstance(derived.get('text'), str):
            text += f"\n[derived {key}] " + derived['text']
        elif isinstance(derived, str) and derived:
            text += f"\n[derived {key}] " + derived
    return text


class ConsolidationInputs:
    def __init__(self, queries: Any, directory: Any, *, now_ms: int):
        self.queries = queries
        self.directory = directory
        # Internal recognition scope only. This never grants a recall/read context.
        self.reader = ReaderContext(directory, 'whatsapp', '', '', now_ms, 'owner_dm', queries.snapshot)

    def persons(self) -> tuple[int, ...]:
        index = self.directory._index()
        return tuple(sorted(pid for pid in index.persons if index.terminal(pid) == pid))

    def verified_count(self, person_id: str) -> int:
        person = history_person(int(person_id), self.reader)
        identifiers = [(i.value, i.valid_from_ms, i.valid_until_ms) for i in person.identifiers]
        contacts = [(i.value, i.valid_from_ms, i.valid_until_ms) for i in person.contact_intervals]
        rows = self.queries._rows("""WITH bindings(value,start,end,kind) AS (
            SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]'),json_extract(value,'$[2]'),'id' FROM json_each(?)
            UNION ALL SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]'),json_extract(value,'$[2]'),'contact' FROM json_each(?))
            SELECT COUNT(*) AS count FROM messages_current m WHERE channel='whatsapp' AND deleted=0
            AND direction='in' AND sender_basis IN ('native_identifier','owner_attested')
            AND sent_ms IS NOT NULL AND time_certainty IN ('native','provider_timestamp')
            AND EXISTS (SELECT 1 FROM bindings b WHERE
              ((b.kind='id' AND b.value=m.sender_identifier) OR (b.kind='contact' AND b.value=m.sender_contact_id))
              AND (b.start IS NULL OR b.start<=m.sent_ms) AND (b.end IS NULL OR m.sent_ms<b.end))""",
            (json.dumps(identifiers), json.dumps(contacts)))
        return int(rows[0]['count'])

    def first_new(self, person_id: str, *, after: tuple[int, str]) -> PersonBatch:
        return self.select(person_id, after=after, cap=1, include_context=False)

    def candidate_page(self, person_id: str, *, after: tuple[int, str], cursor: str = '',
                       size: int = CANDIDATE_PAGE_SIZE) -> tuple[list[tuple[int, str]], str | None]:
        """Candidate (sent_ms, message_id) keys from one message-ID slice, and the next cursor.

        History has no global time index, so a time-ordered LIMIT reads all of it.
        Slicing the primary key bounds each call whatever the size of the history.
        """
        person = history_person(int(person_id), self.reader)
        end = self.queries._rows(
            "SELECT message_id FROM messages WHERE message_id>? ORDER BY message_id LIMIT 1 OFFSET ?",
            (cursor, size - 1))
        until = end[0]['message_id'] if end else None
        # Unary plus keeps the planner on the primary-key slice.
        rows = self.queries._rows(
            "SELECT sent_ms,message_id FROM messages_current WHERE message_id>?"
            + (" AND message_id<=?" if until is not None else "")
            + " AND +channel='whatsapp' AND " + _CANDIDATE,
            (cursor, *(() if until is None else (until,)), *_candidate_parameters(person, after)))
        return [(row['sent_ms'], row['message_id']) for row in rows], until

    def select(self, person_id: str, *, after: tuple[int, str] = (0, ''), cap: int = 100, include_context: bool = True,
               message_ids: tuple[str, ...] | None = None, stop_at: float | None = None) -> PersonBatch:
        """Verified evidence after the watermark, or only from candidate_page() message IDs.

        With ``stop_at`` (a ``time.monotonic()`` value) it stops before the next message
        once that time has passed, after reading at least one, and says where it stopped.
        """
        if not 1 <= cap <= 500:
            raise ValueError('message cap must be 1..500')
        person = history_person(int(person_id), self.reader)
        contacts = tuple(i.value for i in person.contact_intervals)
        # mention() answers with a strong phone identifier, so it can only match a
        # contact value that is one. Skipping it otherwise changes no result and saves
        # a group roster computation per tagged message.
        mention_matchable = bool(contacts) and bool(self.queries._rows(
            "SELECT 1 FROM identifier_history WHERE channel='whatsapp' AND kind='pn_jid'"
            " AND strength='strong' AND value IN (SELECT value FROM json_each(?)) LIMIT 1",
            (json.dumps(contacts),)))
        def scan():
            if message_ids is not None:
                yield from self.queries._rows(
                    "SELECT * FROM messages_current WHERE message_id IN (SELECT value FROM json_each(?))"
                    " AND +channel='whatsapp' AND deleted=0 ORDER BY sent_ms,message_id",
                    (json.dumps(message_ids),))
                return
            cursor = after
            while True:
                rows = self.queries._rows(
                    "SELECT * FROM messages_current WHERE channel='whatsapp' AND " + _CANDIDATE
                    + " ORDER BY sent_ms,message_id LIMIT 500", _candidate_parameters(person, cursor))
                yield from rows
                if len(rows) < 500:
                    return
                cursor = (rows[-1]['sent_ms'], rows[-1]['message_id'])
        rows = scan()
        evidence = []
        fingerprints = []
        context: dict[str, dict[str, Any]] = {}
        scanned_to = None
        last_key = None
        for row in rows:
            if stop_at is not None and last_key is not None and time.monotonic() >= stop_at:
                scanned_to = last_key
                break
            last_key = (row['sent_ms'], row['message_id'])
            authored = row['sender_basis'] in ('native_identifier', 'owner_attested') and (
                any(i.value == row['sender_identifier'] and _active(i, row) for i in person.identifiers)
                or any(i.value == row['sender_contact_id'] and _active(i, row) for i in person.contact_intervals))
            mentions = json.loads(row.get('mentions_json') or '[]') if mention_matchable else []
            mentioned = any(isinstance(v, str) and self.queries.mention(
                v, chat_id=row['chat_id'], at_ms=row['sent_ms']) in contacts for v in mentions)
            text = (row.get('current_text') or '').casefold()
            for name in person.names:
                name = name.casefold().strip()
                start = text.find(name) if name else -1
                while start >= 0:
                    end = start + len(name)
                    if (start == 0 or not text[start - 1].isalnum()) and (end == len(text) or not text[end].isalnum()):
                        mentioned = True
                        break
                    start = text.find(name, start + 1)
            if not authored and not mentioned:
                continue
            proof = _proof(self.queries, row['message_id'], allow_unknown=True)
            if proof is None:
                continue
            _, author, _, audience = proof
            evidence.append(Evidence(
                row['message_id'], row['sent_ms'], _text(row), str(person_id) if authored else '',
                row['sender_basis'], row['chat_id'],
                audience.members if audience.status == 'known' else frozenset({author}) if audience.status == 'author_only' else None,
                frozenset({str(person_id)}) if mentioned else frozenset(),
            ))
            fingerprints.append((row['message_id'], evidence_fingerprint(row)))
            if include_context and row.get('native_message_id'):
                neighbours = self.queries.reply_window(chat_id=row['chat_id'], native_id=row['native_message_id'], before=2, after=2)
                for neighbour in neighbours:
                    context[neighbour['message_id']] = {'message_id': neighbour['message_id'], 'chat_id': neighbour['chat_id'],
                        'sent_ms': neighbour['sent_ms'], 'text': _text(neighbour), 'context_only': True}
            if include_context and row.get('reply_to_native_id'):
                reply = self.queries.native_message(chat_id=row['chat_id'], native_id=row['reply_to_native_id'])
                if reply:
                    context[reply['message_id']] = {'message_id': reply['message_id'], 'chat_id': reply['chat_id'],
                        'sent_ms': reply['sent_ms'], 'text': _text(reply), 'context_only': True}
            if len(evidence) == cap:
                break
        watermark = (evidence[-1].sent_ms, evidence[-1].message_id) if evidence else after
        return PersonBatch(str(person_id), tuple(evidence), tuple(context.values()), watermark, tuple(fingerprints),
                           scanned_to)
