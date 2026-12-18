"""Editing connections and API keys; Rename / Duplicate / Save as for tales."""

import json
import os

import pytest
from fastapi.testclient import TestClient

from tale_buffet.tale import Tale
from tale_buffet.chat import Chat
from tale_buffet.config import ConnectionProfile, key_env_name, load_connections, load_dotenv, set_env_value
from tale_buffet.importers import TALE_BUFFET, import_save
from tale_buffet.logs import GenerationLog
from tale_buffet.server import create_app
from tale_buffet.session import Session, SessionError
from tale_buffet.storage import JsonFileStore

from test_session import FakeClient, chunk, collect, run

ENV = "TB_TEST_FEATHER_KEY"


@pytest.fixture(autouse=True)
def clean_env():
    yield
    for name in (ENV, "LOCAL_API_KEY", "TB_TEST_OTHER"):
        os.environ.pop(name, None)


def profiles():
    return [
        ConnectionProfile("feather", "Feather", "https://api.example.com/v1", ENV),
        ConnectionProfile("local", "Local", "http://localhost:5001/v1"),
    ]


def make(tmp_path):
    fakes = {}

    def factory(p):
        fakes.setdefault(p.id, FakeClient(p))
        return fakes[p.id]

    s = Session(
        profiles(), client_factory=factory,
        store=JsonFileStore(tmp_path / "tales"),
        chat_store=JsonFileStore(tmp_path / "chats", Chat.from_dict, "chat"),
        log=GenerationLog(tmp_path / "logs"), write_logs=True,
        config_path=tmp_path / "config.json", env_path=tmp_path / ".env",
    )
    return s


# --------------------------------------------------------------------------- #
# .env
# --------------------------------------------------------------------------- #


def test_set_env_value_keeps_other_lines(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# keys\nOTHER=1\nTB_TEST_OTHER=old\nTB_TEST_OTHER=dup\n", encoding="utf-8")
    set_env_value(env, "TB_TEST_OTHER", "new value")
    assert env.read_text(encoding="utf-8") == '# keys\nOTHER=1\nTB_TEST_OTHER="new value"\n'
    assert os.environ["TB_TEST_OTHER"] == "new value"
    os.environ.pop("TB_TEST_OTHER")
    os.environ.pop("OTHER", None)
    assert load_dotenv(env) == ["OTHER", "TB_TEST_OTHER"]
    assert os.environ["TB_TEST_OTHER"] == "new value"  # quoting survives the loader
    set_env_value(env, "TB_TEST_OTHER", None)
    assert "TB_TEST_OTHER" not in env.read_text(encoding="utf-8") and "TB_TEST_OTHER" not in os.environ
    with pytest.raises(ValueError):
        set_env_value(env, "BAD NAME", "x")
    with pytest.raises(ValueError):
        set_env_value(env, "OK", "two\nlines")
    os.environ.pop("OTHER", None)


@pytest.mark.parametrize("sep", ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", " ", " "])
def test_a_key_value_cannot_add_another_env_entry(tmp_path, sep):
    """`load_dotenv` reads the file with `splitlines`, which breaks at more
    than \\n and \\r: none of those characters may get into the file."""
    env = tmp_path / ".env"
    with pytest.raises(ValueError):
        set_env_value(env, ENV, f"abc{sep}TB_TEST_OTHER=injected")
    assert not env.exists() and ENV not in os.environ
    os.environ.pop("TB_TEST_OTHER", None)
    load_dotenv(env)
    assert "TB_TEST_OTHER" not in os.environ
    set_env_value(env, ENV, "a=b=c")  # "=" in a value is fine: the name ends at the first one
    os.environ.pop(ENV)
    load_dotenv(env)
    assert os.environ[ENV] == "a=b=c"


def test_key_env_name():
    assert key_env_name("lm-studio") == "LM_STUDIO_API_KEY"


# --------------------------------------------------------------------------- #
# Connections
# --------------------------------------------------------------------------- #


def test_add_edit_rename_delete_connections_persist(tmp_path):
    s = make(tmp_path)
    run(s.save_connection({"id": "lmstudio", "name": "LM Studio", "base_url": "http://192.168.1.5:1234/v1/", "mode": "text"}))
    assert list(s.connections) == ["feather", "local", "lmstudio"]
    assert s.connections["lmstudio"].base_url == "http://192.168.1.5:1234/v1"  # trailing slash trimmed
    saved = [c.to_dict() for c in load_connections(tmp_path / "config.json")]
    assert [c["id"] for c in saved] == ["feather", "local", "lmstudio"] and saved[2]["mode"] == "text"

    s.connection_id = "local"
    run(s.save_connection({"id": "kobold", "name": "KoboldCpp", "base_url": "http://localhost:5002/v1"}, replace_id="local"))
    assert list(s.connections) == ["feather", "kobold", "lmstudio"] and s.connection_id == "kobold"  # order and selection kept

    for bad, msg in [({"id": "Bad Id", "base_url": "http://x"}, "id"), ({"id": "x", "base_url": "ftp://x"}, "http"),
                     ({"id": "feather", "base_url": "http://x"}, "exists"), ({"id": "y", "base_url": "http://x", "mode": "odd"}, "mode")]:
        with pytest.raises(SessionError, match=msg):
            run(s.save_connection(bad))

    s.model = "something"
    run(s.delete_connection("kobold"))
    assert s.connection_id == "feather" and s.model is None
    run(s.delete_connection("lmstudio"))
    with pytest.raises(SessionError, match="last"):
        run(s.delete_connection("feather"))
    assert [c.id for c in load_connections(tmp_path / "config.json")] == ["feather"]


def test_api_key_goes_to_env_file_never_config(tmp_path):
    s = make(tmp_path)
    run(s.set_api_key("feather", "sk-secret-123"))
    assert (tmp_path / ".env").read_text(encoding="utf-8") == f"{ENV}=sk-secret-123\n"
    assert s.connections["feather"].api_key() == "sk-secret-123"
    run(s.set_api_key("local", "local-key-9"))  # gets a variable name
    assert s.connections["local"].api_key_env == "LOCAL_API_KEY"
    config = (tmp_path / "config.json").read_text(encoding="utf-8")
    assert "LOCAL_API_KEY" in config and "local-key-9" not in config and "sk-secret" not in config
    view = {c["id"]: c for c in s.connections_view()}
    assert view["feather"]["key_set"] and view["local"]["key_set"]
    assert "sk-secret-123" not in json.dumps(view)
    run(s.set_api_key("feather", ""))
    assert ENV not in (tmp_path / ".env").read_text(encoding="utf-8") and not s.connections["feather"].api_key()


def test_test_connection_and_http(tmp_path):
    s = make(tmp_path)
    assert run(s.test_connection("local")) == {"ok": True, "models": 2}

    class Broken(FakeClient):
        async def list_models(self):
            raise RuntimeError("connection refused")
    s.client_factory = Broken
    assert run(s.test_connection("local")) == {"ok": False, "error": "connection refused"}

    c = TestClient(create_app(make(tmp_path / "h")))
    r = c.post("/api/connections/save", json={"connection": {"id": "lm", "base_url": "http://localhost:1234/v1"}, "api_key": "k-123456789"}).json()
    assert r["saved"] == "lm" and [x["key_set"] for x in r["connections"]] == [False, False, True]
    assert "k-123456789" not in json.dumps(r)
    assert c.post("/api/connections/save", json={"connection": {"id": "lm", "base_url": "nope"}, "replace_id": "lm"}).status_code == 400
    assert c.post("/api/connections/test", json={"id": "lm"}).json()["ok"]
    assert [x["id"] for x in c.post("/api/connections/delete", json={"id": "lm"}).json()["connections"]] == ["feather", "local"]


# --------------------------------------------------------------------------- #
# Rename / Duplicate / Save as
# --------------------------------------------------------------------------- #


def test_file_follows_the_title_and_duplicate(tmp_path):
    s = make(tmp_path)
    s.configure(connection="local", model="alpha-7b")
    s.set_title("Night Deli")
    run(collect(s.generate("send", "Hi.")))
    s.new_chat()
    run(collect(s.generate("send", "Ideas?")))
    s.set_view("story")

    s.store.save("Taken", Tale(title="Taken"))
    s.set_title("Taken")  # the name is in use: the file gets a suffix
    assert s.tale_name == "Taken (2)" and s.chat.tale_name == "Taken (2)"
    assert (tmp_path / "logs" / "Taken (2)").is_dir()
    s.set_title("Deli first try")
    assert s.tale_name == "Deli first try" and not s.store.exists("Taken (2)")

    # a file named by hand (older versions) follows from its next title change
    s._rename_tale("Deli first try", "my own name")
    s.set_title("Night Deli")
    assert s.tale_name == "Night Deli"

    copy = s.duplicate_tale()
    assert copy == "Night Deli (copy)" and s.tale_name == copy and s.tale.title == "Night Deli (copy)"
    assert s.store.load("Night Deli").tree.path()[0].content == "Hi."
    assert s.chat.tale_name == "Night Deli"  # the chat stays with the original
    assert s.duplicate_tale("Taken") == "Taken (2)"  # a taken title gets a suffix


def test_deleting_the_open_tale_opens_another_or_a_new_one(tmp_path):
    s = make(tmp_path)
    s.configure(connection="local", model="alpha-7b")
    s.set_title("First")
    run(collect(s.generate("send", "One.")))
    s.new_tale()
    s.set_title("Second")
    run(collect(s.generate("send", "Two.")))
    s.delete_tale("Second")
    assert s.tale_name == "First" and s.tale.tree.path()[0].content == "One."
    s.delete_tale("First")
    assert s.tale_name is None and s.tale.title == "Untitled" and not s.tale.tree.path()
    assert not s.dirty and s.store.list() == []
    s.update_context({"summary": "x"})  # the new one gets a file with its first change
    assert s.tale_name == "Untitled"


def test_save_as_file_imports_back(tmp_path):
    s = make(tmp_path)
    s.configure(connection="local", model="alpha-7b")
    s.set_title("Night Deli")
    run(collect(s.generate("send", "Hi.")))
    s.new_branch("Other")
    exported = TestClient(create_app(s)).get("/api/tale/export").json()
    assert exported["name"] == "Night Deli" and exported["data"]["settings_override"]["model"] == "alpha-7b"
    r = import_save(exported["data"], "Night Deli.json")
    assert r.kind == TALE_BUFFET and r.turns == 2 and not r.warnings
    assert [b["name"] for b in r.tale.tree.branches] == ["Main", "Other"]
    t = make(tmp_path / "other")
    out = t.import_tale(exported["data"], "Night Deli.json")
    assert out["saved_as"] == "Night Deli" and out["kind"] == TALE_BUFFET
