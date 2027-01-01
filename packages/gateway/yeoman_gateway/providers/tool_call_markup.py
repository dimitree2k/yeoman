"""Recover tool arguments that a provider parsed with the model's own tags left inside.

GLM writes calls as ``<arg_key>name</arg_key><arg_value>value</arg_value>``. Some upstream
hosts miss a boundary and return every later argument inside the first string:
``{"group": "X</arg_value><arg_key>period</arg_key>2d"}``.
"""

from __future__ import annotations

import json
import re
from typing import Any

_TAG = re.compile(r"</?arg_(?:key|value)>")
_BOUNDARY = re.compile(r"</arg_value>\s*<arg_key>\s*(\w+)\s*</arg_key>\s*(?:<arg_value>)?")
_TRAILING_CLOSE = re.compile(r"</arg_value>\s*$")


def _typed(text: str, schema: dict[str, Any]) -> Any:
    """Return ``text`` as the declared type; raise ValueError when it is not one."""
    kind = schema.get("type", "string")
    if not isinstance(kind, str):  # e.g. ["string", "null"]: not guessed
        raise ValueError(kind)
    if kind == "string":
        return text
    value = json.loads(text)
    expected: dict[str, type | tuple[type, ...]] = {
        "integer": int,
        "number": (int, float),
        "boolean": bool,
        "array": list,
        "object": dict,
    }
    if kind not in expected or not isinstance(value, expected[kind]):
        raise ValueError(kind)
    if isinstance(value, bool) and kind != "boolean":
        raise ValueError(kind)
    return value


def repair_leaked_arguments(arguments: Any, schema: dict[str, Any]) -> dict[str, Any] | None:
    """Split leaked arguments apart, or return None when there is nothing safe to repair.

    All or nothing: every name must be declared in ``schema`` and appear once, every value
    must fit its declared type, and no tag may remain. Nothing is guessed.
    """
    if not isinstance(arguments, dict):  # a provider may return any JSON value
        return None
    properties = schema.get("properties") or {}
    repaired: dict[str, Any] = {}
    found = False
    for key, value in arguments.items():
        if not isinstance(value, str) or not _TAG.search(value):
            pairs = [(key, value)]
        else:
            # re.split with one group: [first value, name, value, name, value, ...]
            first, *rest = _BOUNDARY.split(_TRAILING_CLOSE.sub("", value))
            if not rest:
                return None
            found = True
            pairs = []
            for name, text in zip([key, *rest[::2]], [first, *rest[1::2]], strict=True):
                if name not in properties or _TAG.search(text):
                    return None
                try:
                    pairs.append((name, _typed(text.strip(), properties[name])))
                except ValueError:
                    return None
        for name, item in pairs:
            if name in repaired:
                return None
            repaired[name] = item
    return repaired if found else None
