"""Action schema built from the server's `/v1/schema` response.

Validation is deliberately structural: a dict with a known `kind` and every
required field present.  Unknown extra fields are left for the server to judge.
"""
from __future__ import annotations

from typing import Any

MAX_BATCH = 64


class ActionSchema:
    def __init__(self, entries: dict[str, dict]):
        self._entries = entries
        self.kinds: set[str] = set(entries)

    @classmethod
    def from_server(cls, schema_json: dict) -> "ActionSchema":
        entries: dict[str, dict] = {}
        for entry in (schema_json or {}).get("actions") or []:
            if isinstance(entry, dict) and isinstance(entry.get("kind"), str):
                entries[entry["kind"]] = entry
        return cls(entries)

    def validate(self, action: Any) -> list[str]:
        if not isinstance(action, dict):
            return [f"action must be an object, got {type(action).__name__}"]
        kind = action.get("kind")
        if not isinstance(kind, str) or not kind:
            return ["action is missing a string 'kind'"]
        entry = self._entries.get(kind)
        if entry is None:
            return [f"unknown action kind {kind!r}"]
        missing = [f for f in entry.get("required") or [] if f not in action or action[f] is None]
        if missing:
            return [f"{kind}: missing required field(s) {', '.join(missing)}"]
        return []

    def validate_batch(self, actions: Any) -> list[str]:
        if not isinstance(actions, list):
            return [f"actions must be a list, got {type(actions).__name__}"]
        if not actions:
            return ["actions list is empty (need 1..64)"]
        if len(actions) > MAX_BATCH:
            return [f"too many actions: {len(actions)} > {MAX_BATCH} per batch"]
        errors: list[str] = []
        for i, action in enumerate(actions):
            errors.extend(f"action[{i}]: {e}" for e in self.validate(action))
        return errors

    def describe(self, kinds: list[str]) -> list[dict]:
        return [self._entries[k] for k in kinds if k in self._entries]
