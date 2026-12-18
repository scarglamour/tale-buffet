"""Connection profiles and secrets (CLAUDE.md sections 3 and 7).

API keys come only from the environment (or a local .env loaded into it);
they are never stored in config.json, tale files or logs.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import formats
from .files import atomic_write_json, atomic_write_text

MODES = ("chat", "text")
# The environment variables an API key may be read from (and written to):
# names like FEATHERLESS_API_KEY. The suffix rules out PATH, PYTHONPATH and
# every other variable the app or Python uses, without a deny list.
KEY_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]*_(API_KEY|KEY|TOKEN)$")
KEY_ENV_RULE = ("the key variable must be upper-case letters, digits and _, start with a letter "
                "and end in _API_KEY, _KEY or _TOKEN (e.g. MY_SERVER_API_KEY)")
KEY_ENV_NOT_ALLOWED = "Key variable name not allowed: rename it"


def key_env_allowed(name: str | None) -> bool:
    return bool(name) and KEY_ENV_RE.fullmatch(name) is not None
PREFILL_SUPPORT = ("unknown", "true", "false")
# How a connection asks for thinking on / off / effort (2026-12-04, section 7):
# the preset says what the model can do, the style says how this provider is
# told. `template_kwargs`: the preset's chat_template_kwargs and effort path
# (vLLM-style servers: Featherless, KoboldCpp, LM Studio); `openrouter`:
# `reasoning: {enabled, effort}`; `openai_effort`: top-level `reasoning_effort`.
THINKING_STYLES = ("template_kwargs", "openrouter", "openai_effort")


@dataclass
class ConnectionProfile:
    id: str
    name: str
    base_url: str
    api_key_env: str | None = None
    mode: str = "chat"
    supports_prefill: str = "unknown"
    thinking_style: str = "template_kwargs"
    # Whether Text Completions is offered (off by default for the gateways:
    # their raw-completion support varies by upstream model).
    text_mode_allowed: bool = True

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"connection {self.id}: mode must be one of {MODES}")
        if self.thinking_style not in THINKING_STYLES:
            raise ValueError(f"connection {self.id}: thinking_style must be one of {THINKING_STYLES}")
        if not isinstance(self.text_mode_allowed, bool):
            raise ValueError(f"connection {self.id}: text_mode_allowed must be true or false")
        if not self.text_mode_allowed and self.mode == "text":
            self.mode = "chat"  # text mode is not offered: the profile's default follows
        self.supports_prefill = str(self.supports_prefill).lower()
        if self.supports_prefill not in PREFILL_SUPPORT:
            raise ValueError(f"connection {self.id}: supports_prefill must be one of {PREFILL_SUPPORT}")
        self.base_url = self.base_url.rstrip("/")

    @property
    def key_env_problem(self) -> str | None:
        """Why the key variable cannot be used (a hand-edited config.json), or None."""
        if self.api_key_env and not key_env_allowed(self.api_key_env):
            return f"{KEY_ENV_NOT_ALLOWED} ({self.api_key_env})"
        return None

    @property
    def needs_key(self) -> bool:
        """It needs an API key and has none usable: the page offers Add API key…"""
        return bool(self.api_key_env) and (self.key_env_problem is not None or self.api_key() is None)

    def api_key(self) -> str | None:
        """The key from the environment, or None if this connection needs none /
        it is unset. A variable whose name breaks KEY_ENV_RE is never read: its
        value (PATH, say) would go to the provider as an API key."""
        if not self.api_key_env or not key_env_allowed(self.api_key_env):
            return None
        return os.environ.get(self.api_key_env) or None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "base_url": self.base_url,
            "api_key_env": self.api_key_env,
            "mode": self.mode,
            "supports_prefill": self.supports_prefill,
            "thinking_style": self.thinking_style,
            "text_mode_allowed": self.text_mode_allowed,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ConnectionProfile:
        return cls(
            id=d["id"],
            name=d.get("name") or d["id"],
            base_url=d["base_url"],
            api_key_env=d.get("api_key_env"),
            mode=d.get("mode", "chat"),
            supports_prefill=d.get("supports_prefill", "unknown"),
            # Profiles saved before 2026-12-04 have neither: today's behavior.
            thinking_style=d.get("thinking_style") or "template_kwargs",
            text_mode_allowed=d.get("text_mode_allowed", True),
        )


DEFAULT_CONNECTIONS = [
    ConnectionProfile("featherless", "Featherless", "https://api.featherless.ai/v1", "FEATHERLESS_API_KEY"),
    ConnectionProfile("koboldcpp", "KoboldCpp", "http://localhost:5001/v1"),
    ConnectionProfile("lmstudio", "LM Studio", "http://localhost:1234/v1"),
]


# Add connection ▾ (2026-12-04, section 7): starting values for a new profile,
# all editable. `api_key_env` None: no key needed; "<NAME>_API_KEY" is shown as
# a hint and filled from the id when a key is set.
CONNECTION_TEMPLATES: list[dict[str, Any]] = [
    {"template": "featherless", "label": "Featherless", "id": "featherless", "name": "Featherless",
     "base_url": "https://api.featherless.ai/v1", "api_key_env": "FEATHERLESS_API_KEY",
     "thinking_style": "template_kwargs", "text_mode_allowed": True},
    {"template": "openrouter", "label": "OpenRouter", "id": "openrouter", "name": "OpenRouter",
     "base_url": "https://openrouter.ai/api/v1", "api_key_env": "OPENROUTER_API_KEY",
     "thinking_style": "openrouter", "text_mode_allowed": False},
    {"template": "nanogpt", "label": "NanoGPT", "id": "nanogpt", "name": "NanoGPT",
     "base_url": "https://nano-gpt.com/api/v1", "api_key_env": "NANOGPT_API_KEY",
     "thinking_style": "openai_effort", "text_mode_allowed": False},
    {"template": "koboldcpp", "label": "KoboldCpp (local)", "id": "koboldcpp", "name": "KoboldCpp",
     "base_url": "http://localhost:5001/v1", "api_key_env": None,
     "thinking_style": "template_kwargs", "text_mode_allowed": True},
    {"template": "lmstudio", "label": "LM Studio (local)", "id": "lmstudio", "name": "LM Studio",
     "base_url": "http://localhost:1234/v1", "api_key_env": None,
     "thinking_style": "template_kwargs", "text_mode_allowed": True},
    {"template": "custom", "label": "Custom", "id": "", "name": "",
     "base_url": "", "api_key_env": None,
     "thinking_style": "template_kwargs", "text_mode_allowed": True},
]


def connection_template(name: str) -> dict[str, Any]:
    """A fresh profile dict from a template (mode chat, prefill unknown)."""
    t = next((t for t in CONNECTION_TEMPLATES if t["template"] == name), None)
    if t is None:
        raise ValueError(f"unknown connection template {name!r}")
    out = {k: v for k, v in t.items() if k not in ("template", "label")}
    return {**out, "mode": "chat", "supports_prefill": "unknown"}


class ConfigError(ValueError):
    """config.json exists but cannot be used."""


def default_connections() -> list[ConnectionProfile]:
    return [ConnectionProfile.from_dict(c.to_dict()) for c in DEFAULT_CONNECTIONS]


def load_connections(path: str | Path = "config.json") -> list[ConnectionProfile]:
    """Profiles from config.json (`{"connections": [...]}`), or the defaults if absent.
    Raises ConfigError if the file cannot be read or holds no usable profile."""
    p = Path(path)
    if not p.exists():
        return default_connections()
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        formats.version_of("config", data)  # a version that is not a whole number: unreadable
        profiles = [ConnectionProfile.from_dict(c) for c in data["connections"]]
    except (OSError, ValueError, RecursionError, KeyError, TypeError, AttributeError) as e:
        raise ConfigError(f"{type(e).__name__}: {e}") from None
    if not profiles:
        raise ConfigError("it lists no connections")
    return profiles


def load_connections_or_defaults(path: str | Path = "config.json") -> tuple[list[ConnectionProfile], str | None]:
    """At startup: the profiles, or the defaults and a note saying why. The
    unreadable file is left as it is (see `keep_unreadable`)."""
    try:
        return load_connections(path), None
    except ConfigError as e:
        return default_connections(), (
            f"{path} could not be read ({e}), so the default connections are used. Fix the file and restart, "
            f"or edit the connections in the app: the first save keeps the old file as {Path(path).name}.unreadable.")


def config_newer(path: str | Path) -> int | None:
    """config.json's version when a newer Tale Buffet wrote it (SPEC section
    4.5), else None. Its profiles are used as far as understood; the file is
    not written until `keep_newer` (Reset to this version's format)."""
    try:
        return formats.check("config", json.loads(Path(path).read_text(encoding="utf-8-sig")))
    except (OSError, ValueError, RecursionError):
        return None


def newer_config_note(path: str | Path, version: int) -> str:
    return (f"{Path(path).name} was {formats.newer_short('config', version)}. Its connections are used as far as "
            "this version understands them, and the file is not changed: editing connections is refused until you "
            f"choose Reset to this version's format in Settings (the file is kept as {Path(path).name}.newer).")


def keep_newer(path: str | Path) -> Path | None:
    """Before a newer config.json is first written over: copy it to
    `config.json.newer` (`.newer-2`, … if taken). Returns the copy."""
    p = Path(path)
    if not p.exists():
        return None
    target, n = p.with_name(p.name + ".newer"), 2
    while target.exists():
        target, n = p.with_name(f"{p.name}.newer-{n}"), n + 1
    target.write_bytes(p.read_bytes())
    return target


def keep_unreadable(path: str | Path) -> Path | None:
    """Before config.json is first written over an unreadable one: copy it to
    `config.json.unreadable` (`.unreadable-2`, … if taken). Returns the copy."""
    p = Path(path)
    if not p.exists():
        return None
    target, n = p.with_name(p.name + ".unreadable"), 2
    while target.exists():
        target, n = p.with_name(f"{p.name}.unreadable-{n}"), n + 1
    target.write_bytes(p.read_bytes())  # a new file next to it: the original stays until the safe write replaces it
    return target


CONNECTION_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,99}")


def key_env_name(connection_id: str) -> str:
    """Default environment variable for a connection's API key: FEATHERLESS_API_KEY
    (`lm-studio` -> LM_STUDIO_API_KEY). Always fits KEY_ENV_RE."""
    name = re.sub(r"[^A-Z0-9_]", "_", connection_id.upper())
    if not name[:1].isalpha() or not name.isascii():
        name = "CONN_" + name
    return name + "_API_KEY"


def save_connections(path: str | Path, profiles: list[ConnectionProfile]) -> None:
    """Write config.json atomically. Profiles hold no keys, only the variable names."""
    atomic_write_json(path, {"version": formats.CURRENT["config"], "connections": [c.to_dict() for c in profiles]})


def set_env_value(path: str | Path | None, name: str, value: str | None) -> None:
    """Set (or with None remove) `name` in the process environment and in the .env file.

    Other lines of the file are kept as they are. The value is written
    unquoted unless it contains spaces, quotes or '#'; inside the quotes a
    backslash and a double quote are written with a backslash before them,
    which `load_dotenv` takes off again. The file is replaced in one step, so a
    failed write cannot leave it half written (it holds the API keys).
    """
    if not ENV_NAME_RE.fullmatch(name):
        raise ValueError(f"invalid environment variable name {name!r}")
    # Every character `str.splitlines` breaks at (as `load_dotenv` and the
    # rewrite below read the file), not only \n and \r: a value must never
    # turn into a line of its own, which could set another variable.
    if value is not None and len((value + "x").splitlines()) > 1:
        raise ValueError("the value cannot contain line breaks")
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value
    if path is None:
        return
    p = Path(path)
    lines = p.read_text(encoding="utf-8-sig").splitlines() if p.exists() else []
    pattern = re.compile(rf"\s*(export\s+)?{re.escape(name)}\s*=")
    out, done = [], False
    if value is not None and re.search(r"[\s'\"#]", value):
        value = '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    for line in lines:
        if pattern.match(line):
            if value is not None and not done:
                out.append(f"{name}={value}")
                done = True
            continue  # drop the old line (and any duplicates)
        out.append(line)
    if value is not None and not done:
        out.append(f"{name}={value}")
    atomic_write_text(p, "\n".join(out) + ("\n" if out else ""), newline=None)


# A larger file is not a .env (`--env`): it is not read through.
MAX_ENV_BYTES = 1024 * 1024


def config_file_problem(path: str | Path) -> str | None:
    """`--config FILE`: the file may be missing, or a config.json (a JSON
    object with a "connections" list). The app rewrites it, so any other file
    is refused: the reason, else None. A data folder's own config.json is not
    checked (an unreadable one is kept aside on the first save instead)."""
    p = Path(path)
    if not p.exists():
        return None
    if not p.is_file():
        return f"The connections file {p} is not a file."
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError) as e:
        return (f"The connections file {p} cannot be read as JSON ({type(e).__name__}: {e}). "
                "Fix it, or choose a new file with --config.")
    if not isinstance(data, dict) or not isinstance(data.get("connections"), list):
        return (f"The connections file {p} is not a Tale Buffet config.json (it has no \"connections\" list). "
                "Choose a new file with --config.")
    return None


def env_file_problem(path: str | Path) -> str | None:
    """`--env FILE`: the file may be missing, or hold only `NAME=value` lines,
    `#` comments and blank lines (what `load_dotenv` reads). The app rewrites
    it when a key is saved, so any other file is refused: the reason, else None."""
    p = Path(path)
    if not p.exists():
        return None
    if not p.is_file():
        return f"The keys file {p} is not a file."
    refuse = f"The keys file {p} is not a .env file (KEY=value lines). Choose a new file with --env."
    try:
        if p.stat().st_size > MAX_ENV_BYTES:
            return refuse
        text = p.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return refuse
    except OSError as e:
        return f"Cannot read the keys file {p}: {e}"
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, eq, _ = line.partition("=")
        if not eq or not ENV_NAME_RE.fullmatch(name.strip()):
            return refuse
    return None


def load_dotenv(path: str | Path = ".env", *, override: bool = False) -> list[str]:
    """Minimal .env loader: KEY=VALUE lines, # comments, optional quotes.

    Existing environment variables win unless `override`. Returns the names set.
    """
    p = Path(path)
    if not p.exists():
        return []
    loaded: list[str] = []
    for raw in p.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            quote, value = value[0], value[1:-1]
            if quote == '"':  # as written by set_env_value: \" and \\
                value = re.sub(r'\\(["\\])', r"\1", value)
        if key and (override or key not in os.environ):
            os.environ[key] = value
            loaded.append(key)
    return loaded
