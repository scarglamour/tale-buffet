import pytest

import tale_buffet.server as server


@pytest.fixture(autouse=True)
def _test_client_host(monkeypatch):
    """Starlette's TestClient calls the app as "testserver"; the app itself only
    answers to its local names (server.LocalOnly)."""
    monkeypatch.setattr(server, "LOCAL_HOSTS", (*server.LOCAL_HOSTS, "testserver"))
