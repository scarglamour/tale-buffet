"""Recent models per connection and the unlisted-model warning
(docs/plans/2026-12-06-model-field.md, SPEC §7)."""

import json

import pytest

from tale_buffet.appstate import AppState
from tale_buffet.client import ApiError

from test_session import PROFILE, chunk, collect, run
from test_settings import END_REPLY, GLM, OTHER, chronicle_played, end_scene, full


def recent(s):
    return json.loads(s.app_state.get("recent_models") or "{}")


def send(s, text="Go on."):
    return run(collect(s.generate("send", text)))


def test_recent_models_round_trips_and_unknown_keys_are_refused(tmp_path):
    st = AppState(tmp_path / "app_state.json")
    st.update(recent_models=json.dumps({"local": ["a", "b"]}))
    assert json.loads(AppState(tmp_path / "app_state.json").get("recent_models")) == {"local": ["a", "b"]}
    with pytest.raises(KeyError):
        st.update(recent_model="x")


def test_a_completed_send_records_the_model_on_its_connection(tmp_path):
    s, _ = full(tmp_path)
    s.configure(model="alpha-7b")
    assert recent(s) == {}  # choosing a model doesn't count
    send(s)
    assert recent(s) == {"local": ["alpha-7b"]}


def test_an_error_or_an_empty_reply_records_nothing(tmp_path):
    s, fakes = full(tmp_path)
    s.configure(model="alpha-7b")
    fakes["local"].scripts.append(ApiError("model not found"))
    send(s)
    fakes["local"].scripts.append([chunk("", finish="stop")])
    send(s)
    assert recent(s) == {}


def test_newest_first_without_duplicates_and_at_most_ten(tmp_path):
    s, _ = full(tmp_path)
    for m in ("m1", "m2", "m1"):
        s.configure(model=m)
        send(s)
    assert recent(s)["local"] == ["m1", "m2"]
    for i in range(2, 12):  # m2 … m11: m1 and the first m2 fall out
        s.configure(model=f"m{i}")
        send(s)
    assert recent(s)["local"] == [f"m{i}" for i in range(11, 1, -1)]
    assert len(recent(s)["local"]) == 10


def test_unreadable_or_misshapen_recent_models_count_as_empty(tmp_path):
    s, _ = full(tmp_path)
    s.app_state.update(recent_models="{not json")
    s.configure(model="alpha-7b")
    send(s)
    assert recent(s) == {"local": ["alpha-7b"]}
    s.app_state.update(recent_models=json.dumps({"local": "alpha-7b", "other": [1, "x"]}))
    send(s)
    assert recent(s) == {"local": ["alpha-7b"], "other": ["x"]}


def test_two_connections_keep_separate_lists(tmp_path):
    s, _ = full(tmp_path, profiles=(PROFILE, OTHER))
    s.configure(model="alpha-7b")
    send(s)
    s.configure(connection="other")
    s.configure(model="beta-70b")
    send(s)
    assert recent(s) == {"local": ["alpha-7b"], "other": ["beta-70b"]}


def test_a_one_off_request_records_under_the_connection_it_went_to(tmp_path):
    s, fakes = chronicle_played(tmp_path)
    s.save_request_default("end_scene", {"model": {"connection": "other", "model": GLM}})
    fakes["other"].scripts.append([chunk(END_REPLY, finish="stop")])
    end_scene(s)
    assert s.last_record["connection"] == "other"
    assert recent(s)["other"] == [GLM]
    assert GLM not in recent(s)["local"]


def test_models_offers_recent_filtered_by_search_and_by_the_server_list(tmp_path):
    s, _ = full(tmp_path)
    s.app_state.update(recent_models=json.dumps({"local": ["beta-70b", "gone-13b", "alpha-7b"], "x": ["other"]}))
    data = run(s.models())
    assert data["recent"] == ["beta-70b", "alpha-7b"]  # gone-13b: no longer listed
    assert run(s.models("ALPHA"))["recent"] == ["alpha-7b"]


def test_recent_is_kept_when_the_server_list_is_empty(tmp_path):
    s, fakes = full(tmp_path)

    async def empty():
        return []
    fakes["local"].list_models = empty
    s.app_state.update(recent_models=json.dumps({"local": ["typed-model"]}))
    assert run(s.models())["recent"] == ["typed-model"]


def test_model_listed_in_the_view(tmp_path):
    s, fakes = full(tmp_path)
    assert s.view()["model_listed"] is None  # no model
    s.configure(model="alpha-7b")
    assert s.view()["model_listed"] is None  # list not loaded: never fetched by view()
    data = run(s.models())
    assert data["model_listed"] is True and s.view()["model_listed"] is True
    calls = []
    original = fakes["local"].list_models

    async def counted():
        calls.append(1)
        return await original()
    fakes["local"].list_models = counted
    s.configure(model="alhpa-7b")  # a typo
    assert s.view()["model_listed"] is False and not calls
    s.configure(model="")
    assert s.view()["model_listed"] is None
