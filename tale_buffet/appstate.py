"""Small app-level state that survives restarts (not part of any tale).

Stored as JSON (`app_state.json` in the data folder, docs/SPEC.md section 4.3):
    {"last_tale": "name or null", "connection": "id", "model": "model id",
     "recent_models": "{\"<connection id>\": [\"model id\", ...]}", ...}

Every value is a string or null; structured values (export_options,
recent_models) are JSON text. Only names, ids and UI choices, never secrets (the user's saved prompt texts
moved to settings.json, 2026-12-01). A missing or unreadable file is an empty
state: this is a convenience, never a reason to fail.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .files import atomic_write_text

# export_options: Export for discussion's include options, as JSON text.
# write_logs: "1" when the user switched request logs on (the Inspector).
# recent_models: per connection id, the models whose requests completed there,
# newest first, as JSON text (docs/SPEC.md section 7).
KEYS = ("last_tale", "connection", "model", "guided_retry_template", "last_chat", "last_view", "export_options",
        "last_chronicle", "planning_prompt", "export_options_chronicle", "write_logs", "pov_convert_template",
        "recent_models")
# "Save as default" values that moved into settings.json (2026-12-01, settings.py):
# still read so they can be moved, never written.
MOVED_KEYS = ("guided_retry_template", "planning_prompt", "pov_convert_template")
# Keys of files written before 2026-11-22: read once as a fallback, never written.
OLD_KEYS = {"last_adventure": "last_tale"}


class AppState:
    def __init__(self, path: str | Path = "app_state.json"):
        self.path = Path(path)
        self.data: dict[str, Any] = self._load()
        self.error: str | None = None  # last write error, if any

    def _load(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return {}
        if not isinstance(raw, dict):
            return {}
        data = {k: v for k, v in raw.items() if k in KEYS and (v is None or isinstance(v, str))}
        old = [k for k in OLD_KEYS if k in raw]
        for k in old:
            v = raw[k]
            if OLD_KEYS[k] not in data and (v is None or isinstance(v, str)):
                data[OLD_KEYS[k]] = v
        if old:  # rewritten with the new keys only
            try:
                atomic_write_text(self.path, json.dumps(data, indent=2))
            except OSError:
                pass  # read again next time
        return data

    def get(self, key: str) -> str | None:
        return self.data.get(key)

    def remove(self, *keys: str) -> None:
        """Take keys out of the file (values moved elsewhere, e.g. into settings.json)."""
        if not any(k in self.data for k in keys):
            return
        for k in keys:
            self.data.pop(k, None)
        try:
            atomic_write_text(self.path, json.dumps(self.data, indent=2))
            self.error = None
        except OSError as e:
            self.error = str(e)

    def update(self, **values: str | None) -> None:
        """Set keys and write the file (atomically) if anything changed."""
        unknown = set(values) - set(KEYS)
        unknown |= {k for k in values if k in MOVED_KEYS}
        if unknown:
            raise KeyError(f"unknown app state keys: {sorted(unknown)}")
        if all(self.data.get(k) == v for k, v in values.items()):
            return
        self.data.update(values)
        try:
            atomic_write_text(self.path, json.dumps(self.data, indent=2))
            self.error = None
        except OSError as e:
            self.error = str(e)
