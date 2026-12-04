from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from kucoin_bot.api import JobRunner, ResearchRequest, create_app
from kucoin_bot.config import Settings
from kucoin_bot.service import Runtime
from test_signals import instrument


class FakeRuntime(Runtime):
    """Use actual queue/reservation rules without starting a network worker."""

    def __init__(self, settings):
        super().__init__(settings, client_factory=lambda: pytest.fail("Unexpected network client"))
        self.started = self.stopped = 0
        self._update(account={"positions": [], "pending": []}, scanning=False)

    def start(self):
        self.started += 1
        self._update(worker_online=True, status="IDLE")

    def stop(self):
        self.stopped += 1
        self._update(worker_online=False)


@pytest.fixture
def workstation(tmp_path):
    settings = replace(Settings(), data_dir=str(tmp_path))
    runtime = FakeRuntime(settings)
    app = create_app(settings, runtime=runtime, config_path=tmp_path / "config.json")
    with TestClient(app) as client:
        yield client, runtime, app


def auth(client, **extra):
    return {"x-csrf-token": client.get("/api/session").json()["csrf_token"], **extra}


def test_lifespan_is_managed_without_any_network_call(tmp_path):
    settings = replace(Settings(), data_dir=str(tmp_path))
    runtime = FakeRuntime(settings)
    app = create_app(settings, runtime=runtime)
    with TestClient(app) as client:
        assert runtime.started == 1
        assert client.get("/healthz").status_code == 200
        assert client.get("/api/status").json()["live_enabled"] is False
        assert client.get("/api/session").json()["live_routes"] is False
    assert runtime.stopped == 1
    assert not tmp_path.joinpath("accounts.sqlite3").exists()


def test_local_session_requires_token_and_same_origin(workstation):
    client, runtime, _ = workstation
    payload = {"action": "scan"}
    assert client.post("/api/command", json=payload).status_code == 403
    assert client.post("/api/command", json=payload, headers={"x-csrf-token": "wrong"}).status_code == 403
    assert (
        client.post(
            "/api/command", json=payload, headers=auth(client, origin="https://evil.example")
        ).status_code
        == 403
    )
    assert client.post("/api/command", json=payload, headers=auth(client, origin="null")).status_code == 403
    assert not runtime._commands
    accepted = client.post("/api/command", json=payload, headers=auth(client, origin="http://testserver"))
    assert accepted.status_code == 200
    assert accepted.json()["accepted"] is True
    assert list(runtime._commands) == [("scan", "")]


def test_untrusted_host_cannot_read_session_and_security_headers_present(workstation):
    client, _, _ = workstation
    assert client.get("/api/session", headers={"host": "attacker.example"}).status_code == 400
    response = client.get("/api/status")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


@pytest.mark.parametrize(
    "payload",
    [
        {"risk": {"leverage": 5}},
        {"strategy": {"target_r": 20}},
        {"unrecognized": 1},
        {"data_dir": "/tmp/other"},
        [],
    ],
)
def test_config_endpoint_rejects_policy_and_unknown_edits_without_stopping_worker(workstation, payload):
    client, runtime, _ = workstation
    original = runtime.settings
    response = client.post("/api/config", json=payload, headers=auth(client))
    assert response.status_code == 422
    assert runtime.settings == original
    assert runtime.stopped == 0
    assert not Path(runtime.settings.data_dir, "config.json").exists()


def test_unknown_command_fields_and_unsupported_actions_are_rejected(workstation):
    client, runtime, _ = workstation
    headers = auth(client)
    assert (
        client.post("/api/command", headers=headers, json={"action": "scan", "live": True}).status_code == 422
    )
    assert (
        client.post("/api/command", headers=headers, json={"action": "execute_real_order"}).status_code == 422
    )
    assert (
        client.post("/api/command", headers=headers, json={"action": "resume", "reason": "yes"}).status_code
        == 422
    )
    assert not runtime._commands


def test_research_reservation_blocks_queued_start_and_api_configuration(workstation):
    client, runtime, _ = workstation
    assert client.post("/api/command", headers=auth(client), json={"action": "start"}).status_code == 200
    request = {"symbol": "XBTUSDTM", "start": "2020-01-01", "end": "2020-01-02", "download": False}
    response = client.post("/api/research", headers=auth(client), json=request)
    assert response.status_code == 409
    assert client.post("/api/config", headers=auth(client), json={"symbols": ["ETHUSDTM"]}).status_code == 409
    assert runtime.stopped == 0


@pytest.mark.parametrize("download", [False, True])
def test_research_wrapper_uses_matching_instrument_prepare_load_and_run(tmp_path, monkeypatch, download):
    from kucoin_bot import history, kucoin, research

    settings = replace(Settings(), data_dir=str(tmp_path))
    runtime = FakeRuntime(settings)
    runtime.start()
    jobs = JobRunner(runtime)
    calls = []
    market = instrument()
    datasets = {15: ["fixture-bars"]}

    class Client:
        def __enter__(self):
            calls.append("enter")
            return self

        def __exit__(self, *args):
            calls.append("exit")

        def contracts(self):
            calls.append("contracts")
            return {market.symbol: market}

    class Store:
        def __init__(self, path):
            assert path == tmp_path / "history"
            calls.append("store")

        def load_for_settings(self, symbol, policy):
            assert symbol == market.symbol and policy is settings
            calls.append("load")
            return datasets

    def prepare(client, store, passed_market, policy, start, end):
        assert isinstance(client, Client) and isinstance(store, Store)
        assert passed_market is market and policy is settings
        assert start == 1577836800000 and end == 1577923200000
        calls.append("prepare")

    def run(passed_market, passed_data, policy, start, end, root):
        assert passed_market is market and passed_data is datasets and policy is settings
        assert start == 1577836800000 and end == 1577923200000
        assert root == tmp_path / "research"
        calls.append("run")
        return {"state": "COMPLETE", "path": str(root / "unique"), "summary": {"trades": 0}}

    monkeypatch.setattr(kucoin, "KucoinClient", Client)
    monkeypatch.setattr(history, "HistoryStore", Store)
    monkeypatch.setattr(history, "prepare_history", prepare)
    monkeypatch.setattr(research, "run_research", run)
    runtime.reserve_research()
    request = ResearchRequest(symbol=market.symbol, start="2020-01-01", end="2020-01-02", download=download)
    jobs._work(request, 1577836800000, 1577923200000)
    assert calls == ["enter", "contracts", "store", *(["prepare"] if download else []), "load", "run", "exit"]
    assert jobs.status()["state"] == "COMPLETED"
    assert jobs.status()["result"]["summary"]["trades"] == 0
    assert runtime.command("start")["accepted"]


def test_failed_research_releases_reservation_and_preserves_failure_reason(tmp_path, monkeypatch):
    from kucoin_bot import kucoin

    settings = replace(Settings(), data_dir=str(tmp_path))
    runtime = FakeRuntime(settings)
    runtime.start()
    jobs = JobRunner(runtime)

    class FailedClient:
        def __enter__(self):
            raise ValueError("Missing verified historical bars")

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(kucoin, "KucoinClient", FailedClient)
    runtime.reserve_research()
    jobs._work(ResearchRequest(symbol="XBTUSDTM", start="2020-01-01", end="2020-01-02"), 1, 2)
    assert jobs.status()["state"] == "FAILED"
    assert "Missing verified historical bars" in jobs.status()["error"]
    assert runtime.command("scan")["accepted"]


def test_research_reservation_blocks_new_entry_work_but_allows_pause(tmp_path):
    runtime = FakeRuntime(replace(Settings(), data_dir=str(tmp_path)))
    runtime.start()
    runtime.reserve_research()
    for action in ("start", "scan"):
        with pytest.raises(RuntimeError):
            runtime.command(action)
    assert runtime.command("pause")["accepted"]
    runtime.release_research()
    assert runtime.command("start")["accepted"]
