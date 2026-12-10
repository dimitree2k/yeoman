"""Audience evidence for projected History sources."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class EvidenceAudience:
    """Who may read one archived source revision.

    ``status`` is one of ``known`` (a proven member list), ``author_only`` (the author
    is the only reader) or ``unknown`` (no proven basis - the caller must fail closed).
    """

    status: str
    members: frozenset[str] = frozenset()
    snapshot_id: str | None = None
    policy_revision: str | None = None
    allowed: frozenset[str] = frozenset()
    explicit: bool = False

    @classmethod
    def known(
        cls,
        members: frozenset[str] | set[str],
        *,
        snapshot_id: str | None = None,
        policy_revision: str | int | None = None,
    ) -> "EvidenceAudience":
        return cls(
            status="known",
            members=frozenset(members),
            snapshot_id=snapshot_id,
            policy_revision=(
                str(policy_revision) if policy_revision is not None else None
            ),
        )

    @classmethod
    def author_only(
        cls,
        *,
        snapshot_id: str | None = None,
        policy_revision: str | int | None = None,
    ) -> "EvidenceAudience":
        return cls(
            status="author_only",
            snapshot_id=snapshot_id,
            policy_revision=(
                str(policy_revision) if policy_revision is not None else None
            ),
        )

    @classmethod
    def unknown(cls) -> "EvidenceAudience":
        return cls(status="unknown")
