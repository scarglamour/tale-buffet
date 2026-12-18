"""Step 10: JSONL request log, copy as curl, context meter."""

import asyncio
import os
import shutil
import subprocess
import json

import pytest
from fastapi.testclient import TestClient

from tale_buffet.client import ApiClient, ApiError
from tale_buffet.config import ConnectionProfile
from tale_buffet.logs import UNSAVED, GenerationLog, read_log
from tale_buffet.model import WorldInfoEntry
from tale_buffet.server import create_app
from tale_buffet.session import Session
from tale_buffet.storage import JsonFileStore

from test_session import FakeClient, chunk, collect, run

KEY = "fl-secret-key-1234567890"
KEYED = ConnectionProfile("featherless", "Featherless", "https://api.featherless.ai/v1", "TB_TEST_KEY")


@pytest.fixture
def api_key(monkeypatch):
    monkeypatch.setenv("TB_TEST_KEY", KEY)


def make(tmp_path, *, log_dir=None):
    fake = FakeClient(KEYED)
    s = Session(
        [KEYED],
        client_factory=lambda p: fake,
        store=JsonFileStore(tmp_path / "tales"),
        log=GenerationLog(log_dir or tmp_path / "logs"), write_logs=True,
    )
    s.configure(model="alpha-7b")
    return s, fake


# --------------------------------------------------------------------------- #
# GenerationLog
# --------------------------------------------------------------------------- #


def test_log_paths_and_secret_guard(tmp_path):
    log = GenerationLog(tmp_path)
    p = log.write(None, {"a": 1, "note": f"oops {KEY}"}, secrets=[KEY, None, ""])
    assert p.parent.name == UNSAVED and p.suffix == ".jsonl"
    log.write(None, {"a": 2})
    records = read_log(p)
    assert [r["a"] for r in records] == [1, 2]
    assert KEY not in p.read_text(encoding="utf-8") and records[0]["note"] == "oops <redacted>"
    assert log.path_for("Night Deli").parent.name == "Night Deli"
    assert log.path_for("a/b\\c:d").parent.name == "a_b_c_d"


def test_a_key_that_json_escapes_is_redacted_too(tmp_path):
    odd = 'sk-"quoted"\\back\tslash-é'
    p = GenerationLog(tmp_path).write(None, {"note": f"echo {odd}"}, secrets=[odd])
    text = p.read_text(encoding="utf-8")
    assert "quoted" not in text and read_log(p)[0]["note"] == "echo <redacted>"


def test_the_inspector_record_never_holds_the_key(tmp_path, api_key):
    """The log line was redacted, the record the inspector shows was not: a
    server that echoes the key in its error put it on the page."""
    s, fake = make(tmp_path)
    fake.scripts.append(ApiError(f"HTTP 401: invalid key {KEY}", status=401))
    run(collect(s.generate("send", "go")))
    assert s.last_record["status"] == "error" and "<redacted>" in s.last_record["error"]
    assert KEY not in json.dumps(s.last_record)
    with TestClient(create_app(s)) as http:
        assert KEY not in http.get("/api/inspector").text


# --------------------------------------------------------------------------- #
# Session writes a record per request
# --------------------------------------------------------------------------- #


def test_every_generation_is_logged_with_everything(tmp_path, api_key):
    s, fake = make(tmp_path)
    s.tale.context.world_info.append(WorldInfoEntry(id="wi1", title="Tessa", keys=["Tessa"], content="Tessa runs a deli."))
    s.save_tale("Night Deli")
    fake.scripts.append([chunk(reasoning="Plan."), chunk("Tessa smiles.", finish="stop")])
    run(collect(s.generate("send", f"Tessa looks up. {KEY}")))

    path = GenerationLog(tmp_path / "logs").path_for("Night Deli")
    [rec] = read_log(path)
    assert rec["tale"] == "Night Deli" and rec["action"] == "send" and rec["status"] == "completed"
    assert rec["request"]["model"] == "alpha-7b" and rec["request"]["messages"]
    assert rec["prompt"]["source_map"] and rec["prompt"]["wi_fired"][0]["entry_id"] == "wi1"
    assert rec["prompt"]["dropped_turns"] == []
    assert rec["raw_chunks"] and rec["parsed"] == {
        "content": "Tessa smiles.", "reasoning": "Plan.", "runaway_at": None, "flags": [],
    }
    assert rec["finish_reason"] == "stop" and rec["total_s"] >= 0 and "first_token_s" in rec
    assert rec["curl"] == "curl ..."  # FakeClient; the real one is tested below
    assert KEY not in path.read_text(encoding="utf-8")  # even though the user typed it
    assert s.last_record["log_file"] == str(path)


def test_unsaved_aborted_and_failed_requests_are_logged(tmp_path):
    s, fake = make(tmp_path)
    fake.scripts.append(ApiError("HTTP 500: boom", status=500))
    run(collect(s.generate("send", "go")))

    async def abort_run():
        fake.hang = asyncio.Event()
        fake.scripts.append([chunk("partial")])
        events = []

        async def consume():
            async for ev in s.generate("send", "again"):
                events.append(ev)

        task = asyncio.create_task(consume())
        while not any(e["type"] == "content" for e in events):
            await asyncio.sleep(0.005)
        s.abort()
        await asyncio.wait_for(task, 2)

    run(abort_run())
    records = read_log(GenerationLog(tmp_path / "logs").path_for(None))
    assert [r["status"] for r in records] == ["error", "aborted"]
    assert records[0]["error"].startswith("HTTP 500")


def test_requests_never_sent_are_not_logged(tmp_path):
    s, fake = make(tmp_path)
    s.tale.context.summary = "M" * 100_000
    s.configure(context_size=1000, max_tokens=100)
    run(collect(s.generate("send", "go")))
    assert not (tmp_path / "logs").exists()


def test_log_failure_is_reported_not_fatal(tmp_path):
    blocker = tmp_path / "logs"
    blocker.write_text("a file where the log directory should be", encoding="utf-8")
    s, fake = make(tmp_path, log_dir=blocker)
    events = run(collect(s.generate("send", "go")))
    assert events[-1]["status"] == "completed"
    assert "could not write the log" in s.last_record["log_error"]


# --------------------------------------------------------------------------- #
# Copy as curl
# --------------------------------------------------------------------------- #


def test_curl_references_the_key_variable_and_the_right_endpoint(api_key):
    client = ApiClient(KEYED)
    try:
        cmd = client.curl("completions", {"model": "m", "prompt": "<｜User｜>hi", "max_tokens": 5, "top_k": None})
        assert "https://api.featherless.ai/v1/completions" in cmd
        assert "Authorization: Bearer $TB_TEST_KEY" in cmd and KEY not in cmd
        assert '"stream": true' in cmd and "top_k" not in cmd and "<｜User｜>" in cmd
    finally:
        asyncio.run(client.aclose())


def test_the_curl_key_header_is_expanded_by_the_shell(api_key):
    """In single quotes the shell sends "$TB_TEST_KEY" itself as the key."""
    cmd = ApiClient(KEYED).curl("chat/completions", {"model": "m", "messages": []})
    assert '-H "Authorization: Bearer $TB_TEST_KEY"' in cmd
    bash = shutil.which("bash")
    if bash:  # what a shell makes of the line: the key, not the variable's name
        header = next(line for line in cmd.splitlines() if "Authorization" in line).strip().rstrip("\\").strip()
        out = subprocess.run([bash, "-c", f"printf '%s' {header[3:]}"], capture_output=True, text=True,
                             env={**os.environ, "TB_TEST_KEY": "the-key-value"}).stdout
        assert out == "Authorization: Bearer the-key-value"


# --------------------------------------------------------------------------- #
# Context meter
# --------------------------------------------------------------------------- #


def test_meter_counts_the_next_send_including_typed_text(tmp_path):
    s, _ = make(tmp_path)
    s.configure(context_size=1000, max_tokens=200)
    m = s.view()["meter"]
    assert m["budget"] == 1000 - 200 - 50 and m["estimated"] and m["error"] is None
    empty = m["tokens"]
    typed = s.preview("x" * 350)["tokens"]
    assert empty > 0  # the "[Begin the story.]" nudge of an empty story
    assert typed > empty and typed >= 100  # 350 chars / 3.5; the typed text replaces the nudge


def test_meter_reports_dropped_turns_and_overflow(tmp_path):
    s, _ = make(tmp_path)
    s.configure(context_size=1000, max_tokens=200)
    for i in range(10):
        s.tale.tree.append("user" if i % 2 == 0 else "assistant", "y" * 700, origin="input" if i % 2 == 0 else "generation")
    m = s.preview()
    assert m["dropped"] > 0 and m["tokens"] <= m["budget"]

    s.tale.context.summary = "M" * 10_000
    over = s.preview()
    assert over["error"] and over["tokens"] is None


def test_meter_endpoint(tmp_path):
    s, _ = make(tmp_path)
    c = TestClient(create_app(s))
    a = c.post("/api/meter", json={"input": ""}).json()["tokens"]
    b = c.post("/api/meter", json={"input": "word " * 200}).json()["tokens"]
    assert b > a


# --------------------------------------------------------------------------- #
# Off by default, a switch in the Inspector, 30 days kept (2026-11-29)
# --------------------------------------------------------------------------- #


def test_logs_are_off_by_default_and_the_inspector_still_works(tmp_path):
    fake = FakeClient(KEYED)
    s = Session([KEYED], client_factory=lambda p: fake, log=GenerationLog(tmp_path / "logs"))
    s.configure(model="alpha-7b")
    run(collect(s.generate("send", "go")))
    assert not (tmp_path / "logs").exists()
    assert s.last_record["status"] == "completed" and "log_file" not in s.last_record
    assert s.view()["logging"] == {"on": False, "available": True, "keep_days": 30}


def test_the_switch_is_remembered_across_restarts(tmp_path):
    from tale_buffet.appstate import AppState

    def start():
        fake = FakeClient(KEYED)
        s = Session([KEYED], client_factory=lambda p: fake, log=GenerationLog(tmp_path / "logs"),
                    app_state=AppState(tmp_path / "app_state.json"))
        s.configure(model="alpha-7b")
        return s

    s = start()
    with TestClient(create_app(s)) as c:
        assert c.post("/api/logging", json={"on": True}).json()["logging"]["on"] is True
    run(collect(s.generate("send", "go")))
    assert len(list((tmp_path / "logs").rglob("*.jsonl"))) == 1
    s = start()
    assert s.write_logs is True
    s.set_write_logs(False)
    assert start().write_logs is False


def test_prune_deletes_only_day_files_older_than_the_retention(tmp_path):
    from datetime import date

    logs = tmp_path / "logs"
    files = {
        "Deli/2026-10-29.jsonl": False,  # 31 days before 2026-11-29: deleted
        "Deli/2026-10-30.jsonl": True,  # 30 days: kept
        "Deli/2026-11-29.jsonl": True,
        "Old tale/2026-01-01.jsonl": False,  # the folder goes with it
        "chats/abc/2026-02-01.jsonl": False,  # chats/abc goes, chats/ too
        "chronicles/Harbour/2025-12-31.jsonl": False,
        "chronicles/Harbour/2026-11-28.jsonl": True,
        "Deli/notes.jsonl": True,  # not a day file: never touched
        "Deli/2026-01-01.txt": True,
        "2026-01-01.jsonl": True,  # not in a tale's folder
    }
    for rel in files:
        (logs / rel).parent.mkdir(parents=True, exist_ok=True)
        (logs / rel).write_text("{}\n", encoding="utf-8")
    removed = GenerationLog(logs).prune(today=date(2026, 11, 29))
    assert sorted(p.relative_to(logs).as_posix() for p in removed) == sorted(r for r, keep in files.items() if not keep)
    assert all((logs / r).exists() == keep for r, keep in files.items())
    assert not (logs / "Old tale").exists() and not (logs / "chats").exists() and (logs / "chronicles" / "Harbour").is_dir()


def test_a_running_app_prunes_once_a_day_even_with_logging_off(tmp_path):
    old = tmp_path / "logs" / "Deli" / "2020-01-01.jsonl"
    old.parent.mkdir(parents=True)
    old.write_text("{}\n", encoding="utf-8")
    fake = FakeClient(KEYED)
    log = GenerationLog(tmp_path / "logs")
    s = Session([KEYED], client_factory=lambda p: fake, log=log)
    s.configure(model="alpha-7b")
    run(collect(s.generate("send", "go")))
    assert not old.exists() and not (tmp_path / "logs" / "Deli").exists()
    old.parent.mkdir()
    old.write_text("{}\n", encoding="utf-8")
    run(collect(s.generate("send", "again")))
    assert old.exists()  # already pruned today
