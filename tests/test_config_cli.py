from dataclasses import replace
import json

import pytest

from kucoin_bot.cli import _funding, main
from kucoin_bot.config import Settings, load_settings, save_settings


@pytest.mark.parametrize(
    "field,value",
    [
        ("history_bars", 300.5),
        ("ema_fast", 50.1),
        ("entry_minutes", True),
        ("atr_period", 400),
        ("breakout_lookback", 299),
        ("context_minutes", (60, 60)),
    ],
)
def test_indicator_policy_rejects_noninteger_or_insufficient_history(field, value):
    base = Settings()
    with pytest.raises(ValueError):
        replace(base, strategy=replace(base.strategy, **{field: value})).validate()


@pytest.mark.parametrize(
    "payload",
    [
        {"auto_universe": 1},
        {"max_markets": 2.5},
        {"poll_seconds": float("nan")},
        {"scan_interval_seconds": True},
        {"symbols": "XBTUSDTM"},
        {"symbols": ["xbtusdtm"]},
        {"risk": {"leverage": 1.5}},
        {"risk": {"max_positions": 2.5}},
        {"risk": {"fee_rate": -0.01}},
        {"strategy": []},
        {"strategy": {"context_minutes": "60"}},
        {"timezone": "not/a/zone"},
        {"data_dir": ""},
        {"venue": "kucoin_uta"},
        {"margin_mode": "CROSS"},
    ],
)
def test_bad_json_configuration_is_rejected(tmp_path, payload):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        load_settings(path)


def test_settings_atomic_roundtrip_and_no_partial_file(tmp_path):
    path = tmp_path / "configs" / "kucoin.json"
    settings = replace(Settings(), data_dir=str(tmp_path / "account"))
    save_settings(settings, path)
    assert load_settings(path) == settings
    assert list(path.parent.glob("*.tmp")) == []


def test_cli_init_does_not_overwrite_policy(tmp_path, capsys):
    path = tmp_path / "config.json"
    assert main(["init", "--path", str(path), "--data-dir", str(tmp_path / "data")]) == 0
    before = path.read_bytes()
    assert main(["init", "--path", str(path)]) == 1
    assert path.read_bytes() == before
    assert "already exists" in capsys.readouterr().err


def test_cli_refuses_public_dashboard_binding_before_start(monkeypatch, capsys):
    import kucoin_bot.api

    monkeypatch.setattr(
        kucoin_bot.api, "create_app", lambda *a, **k: pytest.fail("Server must not be created")
    )
    assert main(["serve", "--host", "0.0.0.0"]) == 1
    assert "loopback" in capsys.readouterr().err


@pytest.mark.parametrize("args", [["live", "run"], ["live", "watch", "--safety-writes"]])
def test_cli_requires_explicit_live_ack_before_credentials_or_journal(monkeypatch, args, capsys, tmp_path):
    from kucoin_bot.kucoin import Credentials

    monkeypatch.setattr(
        Credentials, "from_env", lambda **kw: pytest.fail("Must not read credentials before acknowledgement")
    )
    path = tmp_path / "config.json"
    save_settings(replace(Settings(), data_dir=str(tmp_path / "account")), path)
    assert main(["--config", str(path), *args]) == 1
    assert not (tmp_path / "account").exists()
    assert "ack" in capsys.readouterr().err


def test_doctor_is_offline_by_default(monkeypatch, capsys, tmp_path):
    from kucoin_bot.kucoin import KucoinClient

    monkeypatch.setattr(
        KucoinClient,
        "__init__",
        lambda *a, **kw: pytest.fail("Offline doctor must not create a network client"),
    )
    monkeypatch.chdir(tmp_path)
    assert main(["doctor"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["config_valid"] and not report["live_armed"]
    assert not report["profitability_validated"]
    assert not (tmp_path / "data").exists()


def test_readonly_status_never_creates_account(tmp_path, capsys):
    config = tmp_path / "config.json"
    save_settings(replace(Settings(), data_dir=str(tmp_path / "data")), config)
    assert main(["--config", str(config), "status"]) == 1
    assert not (tmp_path / "data").exists()


def test_funding_input_requires_exact_contract_identity_and_sourced_marks(tmp_path):
    path = tmp_path / "funding.json"
    payload = {
        "symbol": "XBTUSDTM",
        "events": [
            {
                "timestamp": 1700000000000,
                "rate": "0.0001",
                "mark_price": "50000",
                "source": "verified historical settlement export",
            }
        ],
    }
    path.write_text(json.dumps(payload))
    assert _funding(path, "XBTUSDTM")[0].mark_price == 50000
    with pytest.raises(ValueError, match="exact requested contract"):
        _funding(path, "ETHUSDTM")
    del payload["events"][0]["mark_price"]
    path.write_text(json.dumps(payload))
    with pytest.raises(TypeError):
        _funding(path, "XBTUSDTM")


def test_live_history_and_status_use_saved_observations_without_credentials(tmp_path, monkeypatch, capsys):
    from kucoin_bot.kucoin import Credentials
    from kucoin_bot.storage import Journal

    config = tmp_path / "config.json"
    settings = replace(Settings(), data_dir=str(tmp_path / "account"))
    save_settings(settings, config)
    with Journal(tmp_path / "account" / "accounts.sqlite3", account="live") as journal:
        journal.set(
            "execution:archive:original", {"plan": {"plan_id": "original"}, "status": "NO_FILL"}, 1000
        )
        journal.set("live_runner:account", {"accountEquity": "245.12", "observed_ms": 1000})
    monkeypatch.setattr(
        Credentials, "from_env", lambda **kw: pytest.fail("History/status must remain offline")
    )
    assert main(["--config", str(config), "live", "history"]) == 0
    history = json.loads(capsys.readouterr().out)
    assert history["items"][0]["plan_id"] == "original"
    assert main(["--config", str(config), "live", "status"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["observed_venue_account"]["accountEquity"] == "245.12"
    assert "cash" not in report["halt_metadata"]
