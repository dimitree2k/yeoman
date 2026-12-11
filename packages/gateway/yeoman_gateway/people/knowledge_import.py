"""Translate Knowledge identifiers for directory subject matching."""

from __future__ import annotations

import re

from .identifiers import ObservedId, identifier_from_history, is_valid_value, normalize_phone

_DIGITS = re.compile(r"^[0-9]+$")


def seed_identifiers(kind: str, value: str) -> list[ObservedId]:
    """Map a Knowledge contact_identifiers row (lid / phone_jid / telegram_id) to directory ids."""
    value = value.strip()
    if kind == "lid":
        ident = identifier_from_history("lid", value if "@" in value else value + "@lid")
        return [ident] if ident else []
    if kind == "phone_jid":
        if "@" in value:
            ident = identifier_from_history("pn_jid", value)
            return [ident] if ident else []
        phone = normalize_phone(value if value.startswith(("+", "00")) else "+" + value)
        return [ObservedId("phone", phone)] if phone else []
    if kind == "telegram_id":
        # The Telegram adapter stores "<user id>|<username>" when the user has a username.
        digits, _, username = value.removeprefix("telegram:").partition("|")
        if not _DIGITS.match(digits):
            return []
        result = [ObservedId("telegram_id", digits)]
        if is_valid_value("telegram_username", username):
            result.append(ObservedId("telegram_username", username))
        return result
    return []
