"""The tale remembers its model; the app remembers the last tale and model."""

import json

from tale_buffet.appstate import AppState
from tale_buffet.config import ConnectionProfile
from tale_buffet.session import Session
from tale_buffet.storage import JsonFileStore

import pytest

LOCAL = ConnectionProfile("local", "Local", "http://localhost:5001/v1")
REMOTE = ConnectionProfile("remote", "Remote", "https://example.invalid/v1")


class NoClient:
    def __init__(self, profile):
        self.profile = profile

    async def aclose(self):
        pass


def make(tmp_path, *, state=True):
    return Session(
        [LOCAL, REMOTE],
        client_factory=NoClient,
        store=JsonFileStore(tmp_path / "tales"),
        app_state=AppState(tmp_path / "app_state.json") if state else None,
    )


# --------------------------------------------------------------------------- #
# AppState file
# --------------------------------------------------------------------------- #


def test_app_state_missing_or_broken_file_is_empty(tmp_path):
    assert AppState(tmp_path / "nope.json").data == {}
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert AppState(bad).data == {}
    bad.write_text('{"model": 5, "last_tale": "x", "junk": "y"}', encoding="utf-8")
    assert AppState(bad).data == {"last_tale": "x"}


def test_app_state_round_trip(tmp_path):
    st = AppState(tmp_path / "s" / "app_state.json")
    st.update(last_tale="Deli", model="m")
    assert AppState(tmp_path / "s" / "app_state.json").data == {"last_tale": "Deli", "model": "m"}
    with pytest.raises(KeyError):
        st.update(api_key="nope")


# --------------------------------------------------------------------------- #
# The tale remembers its model
# --------------------------------------------------------------------------- #


def test_model_is_stored_in_the_tale_file(tmp_path):
    s = make(tmp_path)
    s.configure(connection="remote", model="vendor/model-a")
    s.save_tale("Deli")
    data = json.loads((tmp_path / "tales" / "Deli.json").read_text(encoding="utf-8"))
    assert data["settings_override"] == {"connection": "remote", "model": "vendor/model-a",
                                         "context_size": 32768, "max_output": 512}

    s.configure(model="vendor/model-b")  # autosaved, the tale has a name
    data = json.loads((tmp_path / "tales" / "Deli.json").read_text(encoding="utf-8"))
    assert data["settings_override"]["model"] == "vendor/model-b"


def test_opening_switches_to_the_stored_model_and_connection(tmp_path):
    s = make(tmp_path)
    s.configure(connection="remote", model="vendor/model-a")
    s.save_tale("Deli")
    s.new_tale()
    s.configure(connection="local", model="local-model")

    s.open_tale("Deli")
    assert (s.connection_id, s.model) == ("remote", "vendor/model-a")
    assert s.view()["tale"]["open_note"] is None


def test_tale_without_stored_model_keeps_the_current_one(tmp_path):
    s = make(tmp_path)
    s.save_tale("Old")  # no model selected: nothing stored
    s.configure(model="current")
    s.open_tale("Old")
    assert s.model == "current"


def test_unknown_stored_connection_leaves_the_model_alone(tmp_path):
    s = make(tmp_path)
    s.configure(model="vendor/model-a")
    s.save_tale("Deli")
    s.new_tale()  # Deli closed: later changes are not autosaved into it
    path = tmp_path / "tales" / "Deli.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["settings_override"]["connection"] = "gone"
    path.write_text(json.dumps(data), encoding="utf-8")

    s.configure(model="other")
    s.open_tale("Deli")
    assert s.model == "other"
    assert "not configured" in s.view()["tale"]["open_note"]


# --------------------------------------------------------------------------- #
# The app remembers the last tale and model
# --------------------------------------------------------------------------- #


def test_restore_last_reopens_tale_and_model(tmp_path):
    s = make(tmp_path)
    s.configure(connection="remote", model="vendor/model-a")
    s.save_tale("Deli")

    fresh = make(tmp_path)  # next start
    note = fresh.restore_last()
    assert note == "reopened 'Deli'"
    assert fresh.tale_name == "Deli"
    assert (fresh.connection_id, fresh.model) == ("remote", "vendor/model-a")


def test_restore_last_without_tale_restores_the_model(tmp_path):
    s = make(tmp_path)
    s.configure(connection="remote", model="vendor/model-a")
    fresh = make(tmp_path)
    assert fresh.restore_last() is None
    assert (fresh.connection_id, fresh.model) == ("remote", "vendor/model-a")
    assert fresh.tale_name is None


def test_restore_last_with_deleted_file_is_a_message_not_a_crash(tmp_path):
    s = make(tmp_path)
    s.save_tale("Deli")
    (tmp_path / "tales" / "Deli.json").unlink()
    note = make(tmp_path).restore_last()
    assert note.startswith("could not reopen the last tale 'Deli'")


def test_opening_and_deleting_update_the_last_tale(tmp_path):
    s = make(tmp_path)
    s.save_tale("A")
    s.save_tale("B")
    s.open_tale("A")
    assert s.app_state.get("last_tale") == "A"
    s.delete_tale("A")  # B opens in its place
    assert s.app_state.get("last_tale") == "B" and s.tale_name == "B"
    s.delete_tale("B")
    assert s.app_state.get("last_tale") is None


def test_no_app_state_is_fine(tmp_path):
    s = make(tmp_path, state=False)
    s.configure(model="m")
    s.save_tale("Deli")
    assert s.restore_last() is None
