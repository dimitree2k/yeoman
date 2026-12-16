"""Private retrieval engine: the one read gate for person knowledge.

Order of a read (never reordered):

1. re-validate the trusted read context against Policy and current chat membership,
2. gate statement status, validity, revocation, source chat and audience in SQL,
3. resolve person filters through original ids plus active redirects,
4. rank only the permitted candidates,
5. attach sources/revisions,
6. re-check right before the text is handed out.

Forbidden text never reaches a provider or an embedding boundary: the candidate set is
filtered first.  A denied read returns an empty context with a reason code, never a
partially redacted prompt.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from dataclasses import dataclass, replace
from typing import Any

from yeoman_gateway.history.ids import classify
from yeoman_gateway.knowledge import _reasons
from yeoman_gateway.knowledge._person_identity import IdentityEngine
from yeoman_gateway.knowledge._statements import StatementEngine
from yeoman_gateway.knowledge._store import KnowledgeStore
from yeoman_gateway.knowledge.models import (
    KnowledgeContext,
    KnowledgeError,
    PersonProfile,
    PersonProfileView,
    PersonResolution,
    RecallQuery,
    SourceRef,
    TrustedReadContext,
    ValidationError,
)

MAX_CONTEXT_CHARS = 4000

#: Hard bound on the spellings one owner may be attributed under. One person carries a
#: handful of identifiers and every identifier contributes a fixed set of spellings, so
#: this only guards against a pathological identity record, it is not a tuning knob.
MAX_OWNER_AUTHOR_FORMS = 64


def principal_spellings(principal: str) -> tuple[str, ...]:
    """Every exact spelling one identifier may already be stored under as an author.

    The archive records the same number as ``4711``, ``+4711``, ``4711@s.whatsapp.net``,
    ``4711@lid`` and behind a ``whatsapp:`` qualifier. Only those four dimensions vary:
    the number itself is never altered, shortened or compared by prefix, so this is
    canonicalisation of one identifier and never identity matching between two.
    """
    token = str(principal or "").strip()
    if not token:
        return ()
    channel, separator, value = token.partition(":")
    if separator and not value.strip():
        return ()
    if separator and channel != "whatsapp":
        # Every other channel stores exactly one spelling of its principals.
        return (token,)
    ident = classify(value or token)
    if ident is None or ident.kind not in ("pn_jid", "lid", "numeric"):
        return (token,)
    bare = ident.value.removesuffix("@s.whatsapp.net").removesuffix("@lid")
    if not bare.isdigit():
        return (token,)
    forms = (bare, f"+{bare}", f"{bare}@s.whatsapp.net", f"{bare}@lid")
    return tuple(dict.fromkeys((*forms, *(f"whatsapp:{form}" for form in forms))))


def _identity_forms(principal: str, channel: str) -> tuple[str, ...]:
    """Channel-qualified spellings to ask the identity layer about.

    A number without a suffix may be a phone jid or a LID, so both readings are offered;
    which one is real is decided by the archive binding, never by this list.
    """
    token = str(principal or "").strip()
    value = token.partition(":")[2] if ":" in token else token
    value = value.strip()
    if not value:
        return ()
    if "@" not in value:
        return (f"{channel}:{value}", f"{channel}:{value}@lid")
    return (f"{channel}:{value}",)


#: The four reasons live in :mod:`yeoman_gateway.knowledge._reasons` so the writers and
#: the readers share one vocabulary without an import cycle.
SUPERSESSION_STATE_CHANGE: str = _reasons.SUPERSESSION_STATE_CHANGE
SUPERSESSION_CORRECTION: str = _reasons.SUPERSESSION_CORRECTION
SUPERSESSION_QUALITY_REJECTED: str = _reasons.SUPERSESSION_QUALITY_REJECTED
SUPERSESSION_UNKNOWN: str = _reasons.SUPERSESSION_UNKNOWN

#: The one read contract.  Every public reader resolves to exactly one of these views,
#: so profile, recall, roster, FTS/hybrid and model context can never disagree about a
#: status.  See the design table in §7.5.
STATEMENT_VIEWS: tuple[str, ...] = (
    "current",
    "historic",
    "correction_audit",
    "diagnosis",
)

#: A single-row predicate: true exactly when a statement contributes to a *current*
#: value.  Used as the final post-filter on rows a reader already selected.
CURRENT_STATEMENT_SQL: str = (
    "s.status IN ('assertion','confirmed','expired')"
    " AND s.revoked_at_ms IS NULL"
    " AND s.superseded_by IS NULL"
)

#: A single-row predicate for the historical view, bound to two parameters
#: (``at_ms``, ``at_ms``).  It asks one question - "does the proven period contain this
#: instant?" - and the period is half-open ``[start, end)``: reading exactly at its start
#: shows the value, reading at its end does not.  A period with an unknown start is never
#: a proof of the past, so ``valid_from_ms > 0`` is part of the condition.
HISTORIC_STATEMENT_SQL: str = (
    "s.status = 'superseded'"
    " AND s.superseded_by IS NULL"
    " AND s.supersession_reason = 'state_change'"
    " AND s.revoked_at_ms IS NULL"
    " AND s.valid_from_ms > 0"
    " AND s.valid_from_ms < ?"
    " AND (s.valid_until_ms IS NULL OR s.valid_until_ms > ?)"
)

#: ``revoked`` never appears, in any view: not even a diagnosis path lifts a source
#: revocation.  Everything else a diagnosis may see, because it is the audit surface.
DIAGNOSIS_STATEMENT_SQL: str = "s.status <> 'revoked' AND s.revoked_at_ms IS NULL"


# Migrated legacy group-notes batches are verbatim chat excerpts ("[group_notes_batch]
# [<sender>] text [<sender>] text ..."). Reconciliation linked each whole excerpt as
# ``speaker`` to the sender of its *last* line, while about half of the lines were said
# by others (measured 2026-10-18: 6,380 of 14,233). Their speaker link therefore does not
# make an excerpt that person's statement; topic search still finds them, and history
# holds every line as a native message with its real author.
_BATCH_EXCERPT_IDS_SQL = (
    "SELECT n.id FROM memory2_nodes n WHERE ltrim(n.content) LIKE '[group_notes_batch]%'"
)


def _person_statement_clause(placeholders: str, role_sql: str) -> str:
    """Statements linked to one of the given people through an *active* role.

    Only an active role links a statement to a person: a withheld cutover row must not
    make a statement discoverable through a person filter.  The subquery is
    uncorrelated on purpose: as a per-statement ``EXISTS`` SQLite looked the link up
    through the status index and rescanned every active link for every statement, which
    took seconds on the live store and blocked the event loop.
    """
    return (
        "s.statement_id IN (SELECT kp.statement_id FROM knowledge_statement_people kp"
        f" WHERE kp.person_id IN ({placeholders}) AND kp.status = 'active'{role_sql}"
        f" AND NOT (kp.role = 'speaker' AND kp.statement_id IN ({_BATCH_EXCERPT_IDS_SQL})))"
    )


def statement_visibility_clause(
    view: str, *, at_ms: int = 0
) -> tuple[str, tuple[Any, ...]]:
    """The shared status/reason predicate for one read view, plus its bound parameters.

    Returns a SQL fragment over the alias ``s`` and the parameters it needs, so a reader
    can splice it into its own candidate query instead of re-deriving the rules.
    """
    if view not in STATEMENT_VIEWS:
        raise ValidationError(f"unknown statement view: {view!r}")
    if view == "current":
        return CURRENT_STATEMENT_SQL, ()
    if view == "historic":
        return HISTORIC_STATEMENT_SQL, (int(at_ms), int(at_ms))
    if view == "correction_audit":
        return (
            "s.status = 'superseded' AND s.superseded_by IS NULL"
            " AND s.supersession_reason = 'correction'"
            " AND s.revoked_at_ms IS NULL",
            (),
        )
    return DIAGNOSIS_STATEMENT_SQL, ()


def row_is_visible(view: str, row: Any, *, at_ms: int = 0) -> bool:
    """Python twin of :func:`statement_visibility_clause`, for already-loaded rows.

    Both spellings exist on purpose: SQL reduces the candidate set, and this check
    decides the final answer on the row that is actually about to be handed out.
    """
    if view not in STATEMENT_VIEWS:
        raise ValidationError(f"unknown statement view: {view!r}")
    status = str(row["status"] or "")
    revoked = row["revoked_at_ms"] is not None
    superseded_by = row["superseded_by"] is not None
    if revoked or status == "revoked":
        return False
    if view == "diagnosis":
        return True
    if status in ("assertion", "confirmed", "expired"):
        return not superseded_by
    if status != "superseded" or superseded_by:
        return False
    reason = str(row["supersession_reason"] or SUPERSESSION_UNKNOWN)
    if view == "current":
        return False
    if view == "correction_audit":
        return reason == SUPERSESSION_CORRECTION
    # Historical: only a proven state change, and only inside its proven period.
    if reason != SUPERSESSION_STATE_CHANGE:
        return False
    start = int(row["valid_from_ms"] or 0)
    if start <= 0 or start >= int(at_ms):
        return False
    until = row["valid_until_ms"]
    return until is None or int(until) > int(at_ms)


def now_ms() -> int:
    return int(time.time() * 1000)


@dataclass(frozen=True, slots=True)
class ReadDecision:
    """Result of validating a read context before any content is touched."""

    allowed: bool
    reason: str
    members: frozenset[str] | None
    recipients: tuple[str, ...]
    membership_revision: str | None


@dataclass(frozen=True, slots=True)
class CandidateRows:
    statement_ids: tuple[str, ...]
    denied: int


class RetrievalEngine:
    """Recall and profile projection over permitted statements."""

    def __init__(
        self,
        store: KnowledgeStore,
        *,
        identity: IdentityEngine,
        statements: StatementEngine,
        policy: Any,
        workspace_id: str,
    ) -> None:
        self._store = store
        self._identity = identity
        self._statements = statements
        self._policy = policy
        self.workspace_id = str(workspace_id)
        from yeoman_gateway.knowledge._embedding_index import EmbeddingIndex
        self._embedding_index = EmbeddingIndex(owner=store)
        self._embedding_failure_logged = False
        self.consolidation_mode: str = "off"
        #: Owner DM lookups across chats the owner is not a member of (config).
        self.owner_lookup_all_chats: bool = False

    # ── context validation ───────────────────────────────────────────────────

    def decide(self, context: TrustedReadContext) -> ReadDecision:
        """Validate the trusted context.  A failure here means *no* content at all."""
        if not isinstance(context, TrustedReadContext):
            raise ValidationError("read context must be a TrustedReadContext")
        revision = self._policy.current_policy_revision()
        if int(context.policy_revision) != int(revision):
            return ReadDecision(False, "stale_policy_revision", None, (), None)

        membership = self._policy.membership(context)
        members = None if membership is None else frozenset(membership.members)
        membership_revision = None if membership is None else str(membership.revision)

        if members is None:
            return ReadDecision(False, "membership_unknown", None, (), None)
        if context.principal_id not in members:
            return ReadDecision(False, "reader_not_a_member", members, (), membership_revision)

        if context.principal_id not in (context.recipient_principals or frozenset()):
            return ReadDecision(
                False, "reader_not_in_target_audience", members, (), membership_revision
            )

        recipients = tuple(sorted(context.recipient_principals or frozenset()))
        missing = sorted(set(recipients) - members)
        if missing:
            return ReadDecision(
                False, "recipient_not_a_member", members, recipients, membership_revision
            )
        if not recipients:
            return ReadDecision(False, "no_verified_recipient", members, (), membership_revision)
        return ReadDecision(True, "ok", members, recipients, membership_revision)

    def _acl_principals(self, decision: ReadDecision) -> tuple[str, ...]:
        """Every verified human recipient must be inside the statement audience."""
        return tuple(sorted(set(decision.recipients)))

    # ── candidate selection ──────────────────────────────────────────────────

    def _read_time_ms(self, context: TrustedReadContext, view: str) -> int:
        """The instant a view is evaluated at.

        A historical read is evaluated *at* the requested instant, so a statement whose
        proven period contains that instant stays visible even though it has since been
        replaced.  Every other view is evaluated now.
        """
        if view == "historic":
            return int(context.now_ms)
        return int(context.now_ms)

    def _gate_clause(
        self,
        context: TrustedReadContext,
        decision: ReadDecision,
        *,
        view: str = "current",
        group_wide: bool = False,
        as_of_ms: int | None = None,
    ) -> tuple[str, list[Any]]:
        """SQL candidate filter: status, validity, revocation, source chat, audience.

        The statement must belong to the requested chat scope and *every* verified
        recipient must be named in its audience.  Role edges never widen this: a
        participant is not a reader.  The status/reason rules come from the one shared
        contract in :func:`statement_visibility_clause`; nothing here re-derives them.

        An owner scope read (see :meth:`_owner_scope`) keeps that audience rule and only
        widens *whose* name satisfies it: the owner's own material is readable under any
        spelling the archive may have stored, and a shared statement still has to name
        the owner.  Another author's ``author_only`` statement is never admitted.
        """
        recipients = self._acl_principals(decision)
        at_ms = self._read_time_ms(context, view)
        visibility, visibility_params = statement_visibility_clause(view, at_ms=at_ms)
        clauses = [
            "s.workspace_id = ?",
            f"({visibility})",
            "(s.valid_until_ms IS NULL OR s.valid_until_ms > ?)",
            "(s.valid_from_ms <= ?)",
        ]
        # Consolidated person facts have their own digest reader. Keeping them out
        # of this candidate window also preserves world/tool-fact queries in on mode.
        clauses.append("s.extractor_version <> 'consolidate/1'")
        params: list[Any] = [
            self.workspace_id,
            *visibility_params,
            at_ms,
            at_ms,
        ]
        owner_scope = self._owner_scope(context) and not group_wide
        author_principals = (
            self._owner_author_principals(context)
            if owner_scope
            else (str(context.principal_id),)
        )
        explicit_targets = bool(
            context.owner_lookup_person_ids or context.owner_lookup_chat_ids
        )
        if owner_scope and explicit_targets:
            target_clauses: list[str] = []
            target_params: list[Any] = []
            if context.owner_lookup_person_ids:
                person_clause, person_params = self._person_filter_clause(
                    context.owner_lookup_person_ids, ()
                )
                if person_clause:
                    target_clauses.append(person_clause)
                    target_params.extend(person_params)
            if context.owner_lookup_chat_ids:
                target_clauses.append(
                    "s.source_channel = 'whatsapp' AND s.source_chat_id IN ("
                    + ",".join("?" for _ in context.owner_lookup_chat_ids) + ")"
                )
                target_params.extend(context.owner_lookup_chat_ids)
            # The current chat stays available; explicit targets are a narrow extra scope.
            clauses.append(
                "(s.scope_key = ? OR (" + " AND ".join(target_clauses) + "))"
            )
            params.extend((context.scope_key(), *target_params))
        else:
            clauses.append("s.scope_key = ?")
            params.append(context.scope_key())
        author_placeholders = ",".join("?" for _ in author_principals)
        # Group-wide reads cannot inherit the triggering author's author-only right.
        if group_wide:
            clauses.append("s.visibility_scope <> 'author_only'")
        else:
            clauses.append(
                "((s.visibility_scope = 'author_only'"
                f" AND s.author_principal IN ({author_placeholders}))"
                " OR (s.visibility_scope <> 'author_only'))"
            )
            params.extend(author_principals)
        placeholders = ",".join("?" for _ in recipients)
        audience_match = (
            "(SELECT COUNT(DISTINCT p.principal_id)"
            " FROM knowledge_statement_principals p"
            f" WHERE p.statement_id = s.statement_id AND p.role = 'audience'"
            f" AND p.principal_id IN ({placeholders})) = ?"
        )
        owner_audience_match = (
            "(EXISTS (SELECT 1 FROM knowledge_statement_principals p"
            " WHERE p.statement_id = s.statement_id AND p.role = 'audience'"
            f" AND p.principal_id IN ({author_placeholders})))"
        )
        if recipients and group_wide:
            clauses.append("s.visibility_scope <> 'author_only' AND " + audience_match)
            params.extend(recipients)
            params.append(len(recipients))
        elif owner_scope:
            # A shared statement still has to name the owner - by any proven spelling,
            # because stored principal strings differ across phone and LID identifiers.
            clauses.append(
                "(s.visibility_scope = 'author_only' OR " + owner_audience_match + ")"
            )
            params.extend(author_principals)
        elif recipients:
            clauses.append(
                "((s.visibility_scope <> 'author_only' AND " + audience_match + ")"
                " OR (s.visibility_scope = 'author_only' AND s.author_principal IN ("
                + author_placeholders + ")))"
            )
            params.extend(recipients)
            params.append(len(recipients))
            params.extend(author_principals)
        else:
            clauses.append(
                "((s.visibility_scope <> 'author_only' AND " + audience_match + ")"
                " OR (s.visibility_scope = 'author_only' AND 0))"
            )
            params.append("__no_recipient__")
            params.append(0)
        as_of_sql, as_of_params = self._as_of_clause(as_of_ms)
        if as_of_sql:
            clauses.append(as_of_sql)
            params.extend(as_of_params)
        return " AND ".join(clauses), params

    def _as_of_clause(self, as_of_ms: int | None) -> tuple[str, list[Any]]:
        """SQL that hides anything not yet true at ``as_of_ms``.

        A statement must not have been created, corrected or sourced after the instant.
        Source time comes from the append-only ledger joined through the statement's
        own source rows; a legacy store without a ledger falls back to the recorded
        source timestamp.  ``None`` returns no clause, keeping live reads unchanged.
        """
        if as_of_ms is None:
            return "", []
        at_ms = int(as_of_ms)
        clauses = [
            "s.created_ms <= ?",
            "s.updated_ms <= ?",
            "s.valid_from_ms <= ?",
        ]
        params: list[Any] = [at_ms, at_ms, at_ms]
        if self._store.has_table("knowledge_history_sources"):
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM knowledge_statement_sources src"
                " LEFT JOIN knowledge_history_sources h"
                " ON h.event_id = src.event_id AND h.revision = src.revision"
                " WHERE src.statement_id = s.statement_id"
                " AND COALESCE(json_extract(h.source_json, '$.occurred_at_ms'),"
                " src.occurred_at_ms) > ?)"
            )
        else:
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM knowledge_statement_sources src"
                " WHERE src.statement_id = s.statement_id AND src.occurred_at_ms > ?)"
            )
        params.append(at_ms)
        return " AND ".join(clauses), params

    def _owner_scope(self, context: TrustedReadContext) -> bool:
        """Whether this read may reach the owner's own material in every spelling.

        The answer is a property of the trusted context - a proven owner reading a direct
        chat, for somebody who asked or for the owner directly - and is never derived from
        request text.  ``decide`` re-validates the same context against Policy and the
        archive before any clause is built, so an owner scope here always rests on an
        owner-direct-chat proof.  A proactive draft is not somebody asking, and keeps the
        narrow reader rules.
        """
        return bool(
            context.owner and context.is_direct
            and context.purpose in ("reply", "admin")
        )

    def _owner_author_principals(self, context: TrustedReadContext) -> tuple[str, ...]:
        """The bounded set of spellings the owner's own statements may be stored under.

        Tier 1 is syntactic (:func:`principal_spellings`).  Tier 2 is proof-based: the
        person behind any of those spellings is resolved through the identity layer and
        only that person's *active* bindings on the same channel add their spellings.  An
        identity nobody proves contributes nothing beyond tier 1.
        """
        seeds = sorted({str(context.principal_id), *(context.recipient_principals or ())})
        forms: set[str] = set()
        for seed in seeds:
            forms.update(principal_spellings(seed))
        for value in self._owner_binding_values(seeds, str(context.channel)):
            forms.update(principal_spellings(value))
        return tuple(sorted(forms))[:MAX_OWNER_AUTHOR_FORMS]

    def _owner_binding_values(
        self, principals: tuple[str, ...], channel: str
    ) -> tuple[str, ...]:
        """Active identifier values the people behind ``principals`` prove, same channel.

        A bare number is stored as both a phone jid and a LID, so both readings are
        offered to the identity layer and the archive binding decides which is real. When
        the principals prove more than one person the identity is contradictory and
        nothing is added: an unproven identity never widens the set.
        """
        if channel != "whatsapp":
            return ()
        from yeoman_gateway.history.live import HistoryPaused
        from yeoman_gateway.knowledge._history_identity import current_history_scope

        scope = current_history_scope(self._store)
        if scope is None:
            return ()
        people: set[str] = set()
        try:
            for principal in principals:
                proved = {
                    person
                    for person in (
                        scope.identity.person_id_for_principal(form)
                        for form in _identity_forms(principal, channel)
                    )
                    if person
                }
                if len(proved) > 1:
                    return ()
                people |= proved
            if len(people) != 1:
                return ()
            person = people.pop()
            values: list[str] = []
            for binding in scope.identity.active_bindings_of(person):
                value = str(binding.identifier.value)
                if str(binding.identifier.channel) == channel and value not in values:
                    values.append(value)
        except (HistoryPaused, KnowledgeError):
            # An unavailable identity layer proves nothing; tier 1 stands alone.
            return ()
        return tuple(values)

    def _person_filter_clause(
        self, person_ids: tuple[str, ...], roles: tuple[str, ...]
    ) -> tuple[str, list[Any]]:
        """Person filter through *original* ids plus active redirects."""
        if not person_ids:
            return "", []
        from yeoman_gateway.knowledge._history_identity import current_history_scope
        scope = current_history_scope(self._store)
        if scope is not None:
            originals = {member for person in person_ids for member in scope.identity.merged_member_ids(person)}
            values = sorted(originals)
            placeholders = ",".join("?" for _ in values)
            role_sql = ""
            params: list[Any] = list(values)
            if roles:
                role_sql = " AND kp.role IN (" + ",".join("?" for _ in roles) + ")"
                params.extend(roles)
            return _person_statement_clause(placeholders, role_sql), params
        originals: set[str] = set()
        for person_id in person_ids:
            originals.add(str(person_id))
            row = self._store.query_one(
                "SELECT source_id FROM knowledge_identity_redirects"
                " WHERE target_id = ? AND active = 1",
                (str(person_id),),
            )
            if row is not None:
                originals.add(str(row["source_id"]))
        # A redirect chain may be longer than one hop.
        for _ in range(8):
            placeholders = ",".join("?" for _ in originals)
            rows = self._store.query(
                "SELECT source_id FROM knowledge_identity_redirects"
                f" WHERE target_id IN ({placeholders}) AND active = 1",
                tuple(sorted(originals)),
            )
            grown = {str(row["source_id"]) for row in rows} - originals
            if not grown:
                break
            originals |= grown
        values = sorted(originals)
        placeholders = ",".join("?" for _ in values)
        role_sql = ""
        params: list[Any] = list(values)
        if roles:
            role_placeholders = ",".join("?" for _ in roles)
            role_sql = f" AND kp.role IN ({role_placeholders})"
            params.extend(roles)
        return _person_statement_clause(placeholders, role_sql), params

    def candidates(
        self,
        query: RecallQuery,
        *,
        context: TrustedReadContext,
        view: str = "current",
        group_wide: bool = False,
        require_match: bool = False,
    ) -> tuple[CandidateRows, ReadDecision]:
        decision = self.decide(context)
        if not decision.allowed:
            return CandidateRows((), 0), decision
        clauses, params = self._gate_clause(
            context, decision, view=view, group_wide=group_wide, as_of_ms=query.as_of_ms
        )
        person_clause, person_params = self._person_filter_clause(query.person_ids, query.roles)
        if person_clause:
            clauses = f"{clauses} AND {person_clause}"
            params.extend(person_params)
        rows = self._store.query(
            f"SELECT s.statement_id, s.content_hash FROM knowledge_statements s"
            f" WHERE {clauses} ORDER BY s.created_ms DESC, s.statement_id DESC LIMIT ?",
            (*params, int(query.limit) * 8),
        )
        statement_ids = [str(row["statement_id"]) for row in rows
                         if self._history_sources_permit(str(row["statement_id"]), context, decision)]
        denied = self._denied_count(context, decision, query, clauses=clauses, params=params)
        if not statement_ids:
            return CandidateRows((), denied), decision

        ranked = self._rank(query.text, statement_ids, require_match=require_match)
        return CandidateRows(tuple(ranked[: query.limit]), denied), decision

    def _history_sources_permit(self, statement_id: str, context: TrustedReadContext,
                                decision: ReadDecision) -> bool:
        from yeoman_gateway.knowledge._history_identity import current_history_scope
        scope = current_history_scope(self._store)
        owner_scope = self._owner_scope(context)
        if scope is None:
            return not owner_scope
        sources = self._statements.sources_of(statement_id)
        if owner_scope:
            from yeoman_gateway.knowledge._history_sources import is_legacy_node

            def permits_owner_lookup(source: SourceRef, status: str) -> bool:
                if source.channel != "whatsapp":
                    return False
                if getattr(self, "owner_lookup_all_chats", False):
                    # Owner decision 2026-12-16: an explicit owner-DM lookup has no group
                    # restriction - any archived chat, member or not, audience proven or not.
                    return status == "active" and scope.sources.verify_source_any_audience(source)
                if not scope.sources.verify_source(source):
                    return False
                audience = scope.sources.evidence_audience(source, basis="")
                # A legacy row the cutover never reconciled keeps its author-only shape: no
                # audience was ever proven for it, so it is closed to every reader, its own
                # author included. Owner scope may open it, but only through the author-only,
                # same-chat proof below - never through a proven shared audience.
                unreconciled_legacy = (
                    status == "unknown" and is_legacy_node(source.event_id)
                    and audience is not None and audience.status == "author_only"
                )
                if status != "active" and not unreconciled_legacy:
                    return False
                # Owner lookup requires source-time and current proof for the same contact.
                current = scope.queries.members(chat_id=source.chat_id, at_ms=context.now_ms)
                viewer_contact = scope.queries.principal_contact(context.principal_id, context.now_ms)
                if scope.queries.is_owner_direct_chat(
                    context.principal_id, source.chat_id, context.now_ms,
                    is_owner=context.owner, channel=context.channel,
                ):
                    if audience is not None and audience.status == "known":
                        same_chat_principals = {
                            principal for principal in audience.members
                            if viewer_contact and scope.queries.principal_contact(
                                principal, context.now_ms
                            ) == viewer_contact
                        }
                    elif audience is not None and audience.status == "author_only":
                        same_chat_principals = (
                            {source.author_principal}
                            if viewer_contact and scope.queries.principal_contact(
                                source.author_principal, context.now_ms
                            ) == viewer_contact else set()
                        )
                    else:
                        same_chat_principals = set()
                    # The proof runs over the same spellings the read authorizes: a stored
                    # author string without a channel qualifier still names one identifier.
                    return any(
                        scope.sources.permits_principal(source, spelling, now_ms=context.now_ms)
                        for principal in same_chat_principals
                        for spelling in principal_spellings(principal)
                    )

                # Cross-chat rights require both source-time audience and current roster proof.
                audience_contacts = (
                    {principal for principal in audience.members
                     if scope.queries.principal_contact(principal, context.now_ms) == viewer_contact}
                    if audience is not None and audience.status == "known" and viewer_contact else set()
                )
                current_contacts = (
                    {principal for principal in current.members
                     if scope.queries.principal_contact(principal, context.now_ms) == viewer_contact}
                    if current.status == "known" and viewer_contact else set()
                )
                return bool(
                    audience is not None and audience.status == "known"
                    and any(scope.sources.permits_principal(
                        source, principal, now_ms=context.now_ms
                    ) for principal in audience_contacts)
                    and current_contacts
                )

            return bool(sources) and all(
                permits_owner_lookup(source, status) for source, status in sources
            )
        return bool(sources) and all(
            status == 'active' and scope.sources.verify_source(source)
            and (source.channel != 'whatsapp' or all(scope.sources.permits_principal(source, principal, now_ms=context.now_ms)
                    for principal in decision.recipients))
            for source, status in sources)

    def _denied_count(
        self,
        context: TrustedReadContext,
        decision: ReadDecision,
        query: RecallQuery,
        *,
        clauses: str,
        params: list[Any],
    ) -> int:
        """Statements in scope that this reader may not see.

        Only an explicitly owner-authorized caller receives this number; a normal reader
        learns nothing about how much was withheld.
        """
        if not context.owner:
            return 0
        permitted = int(
            self._store.scalar(
                f"SELECT COUNT(*) FROM knowledge_statements s WHERE {clauses}",
                tuple(params),
            )
            or 0
        )
        person_clause, person_params = self._person_filter_clause(query.person_ids, query.roles)
        visibility, visibility_params = statement_visibility_clause("current")
        sql = (
            "SELECT COUNT(*) FROM knowledge_statements s"
            f" WHERE s.workspace_id = ? AND s.scope_key = ? AND ({visibility})"
            " AND (s.valid_until_ms IS NULL OR s.valid_until_ms > ?)"
        )
        bound: list[Any] = [
            self.workspace_id,
            context.scope_key(),
            *visibility_params,
            int(context.now_ms),
        ]
        if person_clause:
            sql += f" AND {person_clause}"
            bound.extend(person_params)
        total = int(self._store.scalar(sql, tuple(bound)) or 0)
        return max(0, total - permitted)

    def _rank(
        self, text: str, statement_ids: list[str], *, require_match: bool = False
    ) -> list[str]:
        """Rank permitted candidates only.  Never touch a row that failed the gate."""
        if not statement_ids:
            return []
        if not text.strip():
            return [] if require_match else list(statement_ids)
        placeholders = ",".join("?" for _ in statement_ids)
        tokens = re.findall(r"[0-9A-Za-z_]{2,}", text.lower())[:16]
        scores: dict[str, float] = {item: 0.0 for item in statement_ids}
        if tokens:
            match_query = " OR ".join(tokens)
            try:
                rows = self._store.query(
                    "SELECT n.id AS id, bm25(memory2_nodes_fts) AS score"
                    " FROM memory2_nodes_fts"
                    " JOIN memory2_nodes n ON n.id = memory2_nodes_fts.entry_id"
                    f" WHERE memory2_nodes_fts MATCH ? AND n.id IN ({placeholders})",
                    (match_query, *statement_ids),
                )
                for row in rows:
                    raw = float(row["score"] if row["score"] is not None else 0.0)
                    scores[str(row["id"])] = 1.0 / (1.0 + max(0.0, raw))
            except Exception:
                rows = self._store.query(
                    "SELECT n.id AS id, n.content_norm AS content FROM memory2_nodes n"
                    f" WHERE n.id IN ({placeholders})",
                    tuple(statement_ids),
                )
                for row in rows:
                    content = str(row["content"] or "").lower()
                    overlap = sum(1 for token in tokens if token in content)
                    scores[str(row["id"])] = overlap / max(1, len(tokens))
        ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        if require_match:
            ordered = [item for item in ordered if item[1] > 0]
        return [item for item, _score in ordered]

    # ── public read operations ───────────────────────────────────────────────

    def recall(
        self,
        query: RecallQuery,
        *,
        context: TrustedReadContext,
        view: str = "current",
        max_chars: int | None = None,
        max_entries: int | None = None,
        group_wide: bool = False,
        require_match: bool = False,
    ) -> KnowledgeContext:
        rows, decision = self.candidates(
            query,
            context=context,
            view=view,
            group_wide=group_wide,
            require_match=require_match,
        )
        if not decision.allowed:
            return KnowledgeContext(
                text="",
                statement_ids=(),
                source_refs=(),
                identity_revision=self._store.identity_revision,
                acl_epoch=self._store.acl_epoch,
                context_revision=self.context_revision(
                    context, decision, (), group_wide=group_wide
                ),
                reason=decision.reason,
            )
        allowed_ids = self._recheck_ids(
            rows.statement_ids,
            context,
            decision,
            view=view,
            group_wide=group_wide,
            as_of_ms=query.as_of_ms,
        )
        text, rendered_ids, source_refs, source_refs_by_statement, entry_texts = self._render(
            allowed_ids,
            context,
            decision,
            view=view,
            max_chars=max_chars,
            max_entries=max_entries,
        )
        revision = self.context_revision(
            context, decision, rendered_ids, group_wide=group_wide
        )
        return KnowledgeContext(
            text=text,
            statement_ids=rendered_ids,
            source_refs=source_refs,
            source_refs_by_statement=source_refs_by_statement,
            identity_revision=self._store.identity_revision,
            acl_epoch=self._store.acl_epoch,
            context_revision=revision,
            reason="ok" if allowed_ids else "empty",
            denied_count=rows.denied,
            entry_texts=entry_texts,
            truncated=len(rendered_ids) < len(allowed_ids),
        )

    def recall_hybrid(
        self,
        query: RecallQuery,
        *,
        context: TrustedReadContext,
        embedder: Any | None = None,
        preprocessing_version: str | None = None,
        max_chars: int | None = None,
        group_wide: bool = False,
        require_match: bool = False,
    ) -> KnowledgeContext:
        """Merge exact/FTS and vector candidates by statement identity, then gate again.

        The lexical path is the base: it is produced first and never depends on a
        provider.  Vector candidates only ever *add* ids, are filtered by the same SQL
        gate, and are dropped silently when the provider fails - an outage costs recall,
        never a lexically findable statement.  Immediately before rendering, every merged
        id is re-checked against current rights and revocation.
        """
        lexical = self.recall(query, context=context, max_chars=max_chars,
                              group_wide=group_wide, require_match=require_match)
        decision = self.decide(context)
        if not decision.allowed:
            return lexical
        merged = list(lexical.statement_ids)
        try:
            vector_ids = self._vector_candidates(
                query, context=context, embedder=embedder,
                preprocessing_version=preprocessing_version, group_wide=group_wide,
            )
        except Exception:
            if not self._embedding_failure_logged:
                from loguru import logger
                logger.warning("knowledge embeddings reason=search_failed")
                self._embedding_failure_logged = True
            vector_ids = ()
        if not vector_ids:
            return lexical
        for statement_id in vector_ids:
            if len(merged) >= query.limit:
                break
            if statement_id not in merged:
                merged.append(statement_id)
        allowed_ids = self._recheck_ids(
            tuple(merged), context, decision, group_wide=group_wide,
            as_of_ms=query.as_of_ms,
        )
        text, rendered_ids, source_refs, source_refs_by_statement, entry_texts = self._render(
            allowed_ids, context, decision, max_chars=max_chars
        )
        return KnowledgeContext(
            text=text,
            statement_ids=rendered_ids,
            source_refs=source_refs,
            source_refs_by_statement=source_refs_by_statement,
            identity_revision=self._store.identity_revision,
            acl_epoch=self._store.acl_epoch,
            context_revision=self.context_revision(context, decision, rendered_ids, group_wide=group_wide),
            reason="ok" if allowed_ids else "empty",
            denied_count=lexical.denied_count,
            entry_texts=entry_texts,
            truncated=lexical.truncated or len(rendered_ids) < len(allowed_ids),
        )

    def _vector_candidates(
        self,
        query: RecallQuery,
        *,
        context: TrustedReadContext,
        embedder: Any | None,
        preprocessing_version: str | None = None,
        group_wide: bool = False,
    ) -> tuple[str, ...]:
        """Statement ids whose embedding section is nearest, or nothing at all.

        The lookup goes through the store's own guarded search, which binds the dimension
        to the query vector's length and the model and preprocessing version to the
        caller's, and re-checks provenance and revocation immediately before the row is
        returned.  Every failure mode - no provider, no index, a provider error, a version
        mismatch, a retired row - resolves to "no extra candidates" rather than an error,
        which is what keeps FTS usable when embeddings are not.
        """
        if embedder is None or not query.text.strip():
            return ()
        if not getattr(embedder, "vector_cache_ready", True):
            return ()
        if not self._store.has_table("memory2_embedding_index"):
            return ()
        try:
            vector = embedder.embed(query.text)
        except Exception:
            return ()
        if not vector:
            return ()
        from yeoman_gateway.knowledge._embedding_index import (
            EMBEDDING_PREPROCESSING_VERSION,
        )

        decision = self.decide(context)
        clause, params = self._gate_clause(
            context, decision, group_wide=group_wide, as_of_ms=query.as_of_ms
        )
        person_clause, person_params = self._person_filter_clause(query.person_ids, query.roles)
        allowed = {str(row[0]) for row in self._store.query(
            f"SELECT s.statement_id FROM knowledge_statements s WHERE {clause}"
            + (f" AND {person_clause}" if person_clause else ""),
            (*params, *person_params),
        )}
        rows = self._embedding_index.search_embedding_index(
            workspace_id=self.workspace_id,
            query_vector=list(vector),
            scope_keys=[],
            allowed_node_ids=allowed,
            limit=64,
            model_id=str(getattr(embedder, "model", "") or "") or None,
            preprocessing_version=preprocessing_version or EMBEDDING_PREPROCESSING_VERSION,
        )
        return tuple(str(row["node_id"]) for row in rows)

    def profile(
        self, person_id: str, *, context: TrustedReadContext, view: str = "current"
    ) -> PersonProfile:
        """Profile projection: person plus the statements this reader may see."""
        decision = self.decide(context)
        canonical = self._identity.canonical_id(person_id)
        person = self._identity.get_person(canonical)
        resolution = PersonResolution(
            status="resolved" if person is not None else "unresolved",
            person_id=None if person is None else canonical,
            display_name=(
                None
                if person is None
                else self._identity.display_name(
                    canonical, context=context, for_group=not context.is_direct
                )
            ),
            identity_revision=self._store.identity_revision,
            reason="profile" if person is not None else "unknown_person",
        )
        if person is None or not decision.allowed:
            return PersonProfile(
                person=resolution,
                context=KnowledgeContext(
                    reason=decision.reason if not decision.allowed else "empty",
                    identity_revision=self._store.identity_revision,
                    acl_epoch=self._store.acl_epoch,
                ),
            )
        result = self.recall(
            RecallQuery(person_ids=(canonical,), limit=20), context=context, view=view
        )
        return PersonProfile(person=resolution, context=result)

    #: Bounds of the profile card.  Both are *entry* bounds: a value is either listed in
    #: full or not listed at all, and a cut is reported as ``truncated``.
    MAX_PROFILE_STATEMENTS: int = 20
    MAX_PROFILE_VALUES_PER_KEY: int = 5

    def person_profile(
        self,
        person_id: str,
        *,
        context: TrustedReadContext | None,
        view: str = "current",
        history_at_ms: int | None = None,
    ) -> PersonProfileView:
        """Build the deterministic person card for one authorized reader.

        Nothing is persisted and no model is called.  Without a trusted read context the
        answer is empty - a profile is not a public document.  Conflicts stay visible
        without leaking a name the reader may not see, and a bounded selection is marked
        instead of silently shortened.
        """
        if context is None:
            return PersonProfileView(reason="no_read_context")
        checked = context if history_at_ms is None else replace(
            context, now_ms=int(history_at_ms)
        )
        decision = self.decide(checked)
        canonical = self._identity.canonical_id(person_id)
        person = self._identity.get_person(canonical)
        if person is None:
            return PersonProfileView(
                person_id=None,
                identity_revision=self._store.identity_revision,
                acl_epoch=self._store.acl_epoch,
                reason="unknown_person",
            )
        if not decision.allowed:
            return PersonProfileView(
                person_id=canonical,
                identity_revision=self._store.identity_revision,
                acl_epoch=self._store.acl_epoch,
                reason=decision.reason,
            )

        effective_view = view
        if history_at_ms is not None:
            effective_view = "historic"
        recall = self.recall(
            RecallQuery(person_ids=(canonical,), limit=self.MAX_PROFILE_STATEMENTS + 1),
            context=checked,
            view=effective_view,
            max_chars=sys.maxsize,
            max_entries=self.MAX_PROFILE_STATEMENTS,
        )
        attributes, attribute_truncated = self._profile_attributes(
            recall.statement_ids, canonical
        )
        aliases = tuple(
            item.name
            for item in self._identity.address_aliases_of(
                canonical, scope_key=checked.scope_key()
            )
        )
        endpoints = self._profile_endpoints(canonical, checked)
        lines = self._profile_lines(
            display_name=self._identity.display_name(
                canonical, context=checked, for_group=not checked.is_direct
            ),
            aliases=aliases,
            endpoints=endpoints,
            attributes=attributes,
            statement_ids=recall.statement_ids,
            reported=self._reported_statement_ids(recall.statement_ids),
        )
        return PersonProfileView(
            person_id=canonical,
            display_name=self._identity.display_name(
                canonical, context=checked, for_group=not checked.is_direct
            ),
            card="\n".join(lines),
            statement_ids=recall.statement_ids,
            source_refs=recall.source_refs,
            attributes=attributes,
            aliases=aliases,
            endpoints=endpoints,
            conflicts=self._profile_conflicts(attributes),
            identity_revision=self._store.identity_revision,
            acl_epoch=self._store.acl_epoch,
            truncated=attribute_truncated or recall.truncated,
            reason="ok" if lines else "empty",
            denied_count=recall.denied_count,
        )

    def _profile_attributes(
        self, statement_ids: tuple[str, ...], person_id: str
    ) -> tuple[tuple[tuple[str, tuple[str, ...]], ...], bool]:
        """Facets of the permitted statements, grouped and bounded per key."""
        if not statement_ids:
            return (), False
        placeholders = ",".join("?" for _ in statement_ids)
        rows = self._store.query(
            "SELECT a.attribute_key, a.value_json, a.polarity"
            " FROM knowledge_person_attributes a"
            f" WHERE a.statement_id IN ({placeholders}) AND a.person_id = ?"
            " ORDER BY a.attribute_key, a.value_key, a.polarity",
            (*statement_ids, person_id),
        )
        grouped: dict[str, list[str]] = {}
        for row in rows:
            try:
                payload = json.loads(str(row["value_json"]))
            except ValueError:  # pragma: no cover - a corrupt row is not a reader error
                continue
            text = str(payload.get("text") or "").strip()
            if not text:
                continue
            if str(row["polarity"]) == "negative":
                text = f"nicht {text}"
            bucket = grouped.setdefault(str(row["attribute_key"]), [])
            if text not in bucket:
                bucket.append(text)
        truncated = any(
            len(values) > self.MAX_PROFILE_VALUES_PER_KEY for values in grouped.values()
        )
        return (
            tuple(
                (key, tuple(values[: self.MAX_PROFILE_VALUES_PER_KEY]))
                for key, values in sorted(grouped.items())
            ),
            truncated,
        )

    def _profile_endpoints(self, person_id: str, context: TrustedReadContext) -> tuple[Any, ...]:
        """Proven, permitted contact ways.  Never a guessed or legacy address."""
        out: list[Any] = []
        for channel in ("whatsapp", "telegram"):
            resolution = self._identity.resolve_endpoint(person_id, channel)
            if resolution.status == "resolved" and resolution.identifier is not None:
                out.append(resolution.identifier)
        return tuple(out)

    def _reported_statement_ids(self, statement_ids: tuple[str, ...]) -> frozenset[str]:
        """Statements whose value was reported by somebody else, not self-stated."""
        if not statement_ids:
            return frozenset()
        placeholders = ",".join("?" for _ in statement_ids)
        rows = self._store.query(
            "SELECT statement_id, COUNT(DISTINCT person_id) AS people,"
            " SUM(CASE WHEN role = 'reported_speaker' THEN 1 ELSE 0 END) AS reported"
            " FROM knowledge_statement_people"
            f" WHERE statement_id IN ({placeholders}) AND status = 'active'"
            " GROUP BY statement_id",
            tuple(statement_ids),
        )
        return frozenset(
            str(row["statement_id"])
            for row in rows
            if int(row["reported"]) > 0
        )

    def _profile_lines(
        self,
        *,
        display_name: str | None,
        aliases: tuple[str, ...],
        endpoints: tuple[Any, ...],
        attributes: tuple[tuple[str, tuple[str, ...]], ...],
        statement_ids: tuple[str, ...],
        reported: frozenset[str],
    ) -> list[str]:
        """Assemble the card.  Order is fixed, so two reads of the same rows agree."""
        lines: list[str] = []
        if display_name:
            lines.append(f"name: {display_name}")
        if aliases:
            lines.append("aliases: " + ", ".join(aliases))
        if endpoints:
            lines.append(
                "contact: " + ", ".join(f"{item.channel}:{item.kind}" for item in endpoints)
            )
        for key, values in attributes:
            lines.append(f"{key}: " + ", ".join(values))
        for statement_id in statement_ids:
            row = self._store.query_one(
                "SELECT n.content FROM memory2_nodes n WHERE n.id = ?", (statement_id,)
            )
            content = "" if row is None else str(row["content"] or "").strip()
            if not content:
                continue
            lines.append(f"reported: {content}" if statement_id in reported else content)
        return lines

    def _profile_conflicts(
        self, attributes: tuple[tuple[str, tuple[str, ...]], ...]
    ) -> tuple[str, ...]:
        """Attribute groups that carry more than one value: visible, never resolved here."""
        return tuple(key for key, values in attributes if len(values) > 1)

    def revalidate(
        self,
        result: KnowledgeContext,
        *,
        context: TrustedReadContext,
        max_chars: int | None = None,
        group_wide: bool = False,
    ) -> KnowledgeContext:
        """Re-check a prepared context against current rights, membership and sources.

        Returns a context with only the currently permitted ids/text.  A caller that
        sees an empty result must discard the whole draft - filtering single sentences
        out of an already generated answer is not authorization.
        """
        decision = self.decide(context)
        if not decision.allowed:
            return KnowledgeContext(
                text="",
                statement_ids=(),
                source_refs=(),
                identity_revision=self._store.identity_revision,
                acl_epoch=self._store.acl_epoch,
                context_revision=self.context_revision(
                    context, decision, (), group_wide=group_wide
                ),
                reason=decision.reason,
            )
        from yeoman_gateway.knowledge._history_identity import current_history_scope
        if current_history_scope(self._store) is not None and result.context_revision != self.context_revision(
                context, decision, result.statement_ids, group_wide=group_wide):
            return KnowledgeContext(text='', statement_ids=(), source_refs=(),
                                    identity_revision=self._store.identity_revision,
                                    acl_epoch=self._store.acl_epoch, reason='stale_context')
        if result.acl_epoch != self._store.acl_epoch:
            pass  # epoch changed: the id recheck below is the authoritative decision
        allowed_ids = self._recheck_ids(
            result.statement_ids, context, decision, group_wide=group_wide
        )
        if not allowed_ids:
            return KnowledgeContext(
                text="",
                statement_ids=(),
                source_refs=(),
                identity_revision=self._store.identity_revision,
                acl_epoch=self._store.acl_epoch,
                context_revision=self.context_revision(
                    context, decision, (), group_wide=group_wide
                ),
                reason="stale_context",
            )
        text, rendered_ids, source_refs, source_refs_by_statement, entry_texts = self._render(
            allowed_ids, context, decision, max_chars=max_chars
        )
        if result.context_revision and result.context_revision != self.context_revision(
            context, decision, rendered_ids, group_wide=group_wide
        ):
            # The context was prepared against different source revisions.
            return KnowledgeContext(
                text=text,
                statement_ids=rendered_ids,
                source_refs=source_refs,
                source_refs_by_statement=source_refs_by_statement,
                identity_revision=self._store.identity_revision,
                acl_epoch=self._store.acl_epoch,
                context_revision=self.context_revision(
                    context, decision, rendered_ids, group_wide=group_wide
                ),
                reason="revalidated",
                entry_texts=entry_texts,
            )
        return KnowledgeContext(
            text=text,
            statement_ids=rendered_ids,
            source_refs=source_refs,
            source_refs_by_statement=source_refs_by_statement,
            identity_revision=self._store.identity_revision,
            acl_epoch=self._store.acl_epoch,
            context_revision=self.context_revision(
                context, decision, rendered_ids, group_wide=group_wide
            ),
            reason="ok",
            entry_texts=entry_texts,
        )

    def _recheck_ids(
        self,
        statement_ids: tuple[str, ...],
        context: TrustedReadContext,
        decision: ReadDecision,
        *,
        view: str = "current",
        group_wide: bool = False,
        as_of_ms: int | None = None,
    ) -> tuple[str, ...]:
        """Final id recheck with *current* rows, immediately before rendering.

        This is where a revocation or a rights change that happened while the answer was
        being prepared wins over the already-selected candidates.
        """
        if not decision.allowed or not statement_ids:
            return ()
        clauses, params = self._gate_clause(
            context, decision, view=view, group_wide=group_wide, as_of_ms=as_of_ms
        )
        placeholders = ",".join("?" for _ in statement_ids)
        rows = self._store.query(
            f"SELECT s.statement_id FROM knowledge_statements s"
            f" WHERE {clauses} AND s.statement_id IN ({placeholders})",
            (*params, *statement_ids),
        )
        allowed = {str(row["statement_id"]) for row in rows}
        return tuple(item for item in statement_ids if item in allowed)

    def _render(
        self,
        statement_ids: tuple[str, ...],
        context: TrustedReadContext,
        decision: ReadDecision,
        *,
        view: str = "current",
        max_chars: int | None = None,
        max_entries: int | None = None,
    ) -> tuple[
        str,
        tuple[str, ...],
        tuple[SourceRef, ...],
        tuple[tuple[str, tuple[SourceRef, ...]], ...],
        tuple[str, ...],
    ]:
        """Render permitted statements with eligible names.  Evidence ids stay structured.

        Text is only ever read for ids that survived the gate *and* a fresh recheck, and
        only active person roles supply labels: a withheld role never names anybody.
        """
        if not statement_ids:
            return "", (), (), (), ()
        placeholders = ",".join("?" for _ in statement_ids)
        rows = self._store.query(
            "SELECT s.statement_id, s.status, s.superseded_by, s.supersession_reason,"
            " s.valid_from_ms, s.valid_until_ms, s.revoked_at_ms, n.content"
            " FROM knowledge_statements s"
            " JOIN memory2_nodes n ON n.id = s.statement_id"
            f" WHERE s.statement_id IN ({placeholders})",
            tuple(statement_ids),
        )
        at_ms = self._read_time_ms(context, view)
        contents = {
            str(row["statement_id"]): str(row["content"] or "")
            for row in rows
            if row_is_visible(view, row, at_ms=at_ms)
        }
        people = self._identity.person_ids_for_statements(statement_ids)
        names: dict[str, str | None] = {}
        lines: list[str] = []
        used: list[SourceRef] = []
        sources_by_statement: list[tuple[str, tuple[SourceRef, ...]]] = []
        rendered_ids: list[str] = []
        entry_texts: list[str] = []
        total = 0
        char_limit = MAX_CONTEXT_CHARS if max_chars is None else max(0, int(max_chars))
        for statement_id in statement_ids:
            if not self._history_sources_permit(statement_id, context, decision):
                continue
            content = contents.get(statement_id, "")
            if not content:
                continue
            person_ids = people.get(statement_id, ())
            labels: list[str] = []
            for person_id in person_ids:
                if person_id not in names:
                    names[person_id] = self._identity.display_name(
                        person_id, context=context, for_group=not context.is_direct
                    )
                name = names[person_id] or "unbekannt"
                if name not in labels:
                    labels.append(name)
            line = content if not labels else f"{content} ({', '.join(labels)})"
            line_size = len(line) + (1 if lines else 0)
            if total + line_size > char_limit:
                break
            total += line_size
            lines.append(line)
            entry_texts.append(line)
            rendered_ids.append(statement_id)
            active_sources = tuple(
                source
                for source, status in self._statements.sources_of(statement_id)
                if status == "active"
            )
            sources_by_statement.append((statement_id, active_sources))
            for source in active_sources:
                if source not in used:
                    used.append(source)
            if max_entries is not None and len(rendered_ids) >= max(0, int(max_entries)):
                break
        return (
            "\n".join(lines),
            tuple(rendered_ids),
            tuple(used),
            tuple(sources_by_statement),
            tuple(entry_texts),
        )

    def context_revision(
        self,
        context: TrustedReadContext,
        decision: ReadDecision,
        statement_ids: tuple[str, ...],
        *,
        group_wide: bool = False,
    ) -> str:
        """A stable fingerprint of everything this context depends on."""
        source_rows: list[tuple[str, int]] = []
        if statement_ids:
            placeholders = ",".join("?" for _ in statement_ids)
            rows = self._store.query(
                "SELECT event_id, revision, status FROM knowledge_statement_sources"
                f" WHERE statement_id IN ({placeholders}) ORDER BY event_id, revision",
                tuple(statement_ids),
            )
            source_rows = [
                (str(row["event_id"]), int(row["revision"])) for row in rows
            ]
        from yeoman_gateway.knowledge._history_identity import current_history_scope
        scope = current_history_scope(self._store)
        history_revision = None if scope is None else (
            scope.queries.snapshot.generation,
            tuple((event, revision, scope.queries.content_fingerprint(
                alias.message_id if (alias := scope.sources._alias((event, revision))) else event))
                  for event, revision in source_rows))
        payload = json.dumps(
            {
                "history": history_revision,
                "principal": context.principal_id,
                "scope": context.scope_key(),
                "recipients": sorted(decision.recipients),
                "membership": decision.membership_revision,
                "policy": int(context.policy_revision),
                "acl_epoch": self._store.acl_epoch,
                "statements": sorted(statement_ids),
                "sources": source_rows,
                "group_wide": bool(group_wide),
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]

    # ── authority helpers used by the composition root ───────────────────────

    def require_read(self, context: TrustedReadContext) -> ReadDecision:
        decision = self.decide(context)
        if not decision.allowed:
            raise KnowledgeError("unauthorized", decision.reason)
        return decision
