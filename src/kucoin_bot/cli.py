"""One entry point for the workstation, research and explicit live operation."""

from __future__ import annotations

import argparse
from dataclasses import replace
import importlib.metadata
import json
from pathlib import Path
import platform
import sys
import threading
import webbrowser

from kucoin_bot import __version__
from kucoin_bot.config import Settings, load_settings, save_settings
from kucoin_bot.domain import Instrument, RiskSnapshot, dec, now_ms, primitive


def output(value):
    print(json.dumps(primitive(value), indent=2, allow_nan=False), flush=True)


def parser():
    root = argparse.ArgumentParser(
        prog="kucoin-bot", description="KuCoin Classic USDT perpetuals workstation"
    )
    root.add_argument("--version", action="version", version=__version__)
    root.add_argument(
        "--config",
        type=Path,
        default=None,
        help="JSON configuration; otherwise configs/kucoin.json if present",
    )
    commands = root.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="Create a new configuration without overwriting existing files")
    init.add_argument("--path", type=Path, default=Path("configs/kucoin.json"))
    init.add_argument("--data-dir", default="data/kucoin")
    serve = commands.add_parser("serve", help="Run the local paper workstation")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--open-browser", action="store_true")
    serve.add_argument(
        "--container",
        action="store_true",
        help="Allow 0.0.0.0 inside a container; publish its port only on loopback",
    )
    doctor = commands.add_parser(
        "doctor", help="Inspect configuration and optionally public API compatibility"
    )
    doctor.add_argument(
        "--public", action="store_true", help="Read server time, contract rules, quotes and closed candles"
    )
    commands.add_parser("markets", help="Discover supported open USDT perpetual contracts")
    scan = commands.add_parser("scan", help="Read-only market scan with hypothetical flat-account sizing")
    scan.add_argument("--symbol", action="append", help="Exact contract ID; repeat for multiple markets")
    scan.add_argument("--output", type=Path)
    history = commands.add_parser("history", help="Download checksummed futures candles and context warmup")
    research = commands.add_parser(
        "research", help="Run reproducible fixed-policy research in a new directory"
    )
    for sub in (history, research):
        sub.add_argument("--symbol", required=True)
        sub.add_argument(
            "--start",
            required=True,
            help="Inclusive UTC ISO date/time, aligned to the largest context candle",
        )
        sub.add_argument(
            "--end", required=True, help="Exclusive UTC ISO date/time, aligned to the largest context candle"
        )
    research.add_argument(
        "--offline", action="store_true", help="Use cached, checksummed data and instrument snapshot"
    )
    research.add_argument(
        "--funding",
        type=Path,
        help="JSON settlements with timestamp, rate, actual historical mark_price and source",
    )
    research.add_argument("--output-root", type=Path)
    backup = commands.add_parser("backup", help="Create a consistent SQLite backup, including WAL contents")
    backup.add_argument("--output", type=Path, required=True)
    backup.add_argument("--account", choices=["paper", "live"], default="paper")
    status = commands.add_parser("status", help="Read a persisted account without acquiring its writer lease")
    status.add_argument("--account", choices=["paper", "live"], default="paper")
    live = commands.add_parser("live", help="Explicit real-money commands; never invoked by the dashboard")
    lc = live.add_subparsers(dest="live_command", required=True)
    lc.add_parser(
        "preflight", help="Read-only authenticated Classic account compatibility and exposure inspection"
    )
    for name in ("run", "watch"):
        sub = lc.add_parser(
            name,
            help="Run one-position autonomous execution"
            if name == "run"
            else "Reconcile a recorded execution",
        )
        sub.add_argument(
            "--ack",
            default="",
            help="Exact acknowledgement in docs/OPERATIONS.md; required for remote mutations",
        )
        if name == "watch":
            sub.add_argument(
                "--safety-writes",
                action="store_true",
                help="Allow protection/attributable close and own-order cleanup; never new entries",
            )
            sub.add_argument("--once", action="store_true")
    lc.add_parser("status", help="Read only the saved live execution lifecycle")
    history = lc.add_parser(
        "history", help="Read archived live executions without credentials or network access"
    )
    history.add_argument("--limit", type=int, default=100)
    history.add_argument(
        "--cursor", type=Path, help="JSON cursor returned as next_cursor by the previous page"
    )
    history.add_argument("--output", type=Path)
    recover = lc.add_parser(
        "recover", help="Clear a reviewed halt only after read-only flat-account reconciliation"
    )
    recover.add_argument("--reason", required=True)
    return root


def _settings(args):
    path = args.config
    if path is not None:
        return load_settings(path), path
    baseline = Path("configs/kucoin.json")
    settings = load_settings(baseline if baseline.is_file() else None)
    persisted = Path(settings.data_dir) / "settings.json"
    return (load_settings(persisted), persisted) if persisted.is_file() else (settings, persisted)


def _funding(path, symbol):
    from kucoin_bot.backtest import FundingEvent

    if path is None:
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or set(raw) != {"symbol", "events"} or raw["symbol"] != symbol:
        raise ValueError(
            "Funding input must identify the exact requested contract with symbol and events fields"
        )
    if not isinstance(raw["events"], list) or not raw["events"]:
        raise ValueError("Funding events must be a nonempty array of sourced settlement records")
    return [FundingEvent(**row) for row in raw["events"]]


def _history_or_research(args, settings):
    from kucoin_bot.history import HistoryStore, prepare_history
    from kucoin_bot.kucoin import KucoinClient
    from kucoin_bot.research import run_research
    from kucoin_bot.service import parse_date

    start, end = parse_date(args.start), parse_date(args.end)
    store = HistoryStore(Path(settings.data_dir) / "history")
    if args.command == "research" and args.offline:
        raw = store.metadata(args.symbol, settings.strategy.entry_minutes).get("instrument_snapshot")
        if not raw:
            raise ValueError("Cached history has no contract snapshot; prepare history first")
        instrument = Instrument(**raw)
    else:
        with KucoinClient() as client:
            instrument = client.contracts().get(args.symbol)
            if instrument is None:
                raise ValueError("Symbol is unavailable or outside supported USDT perpetual scope")
            manifest = prepare_history(client, store, instrument, settings, start, end)
            if args.command == "history":
                output(manifest)
                return
    result = run_research(
        instrument,
        store.load_for_settings(args.symbol, settings),
        settings,
        start,
        end,
        args.output_root or Path(settings.data_dir) / "research",
        funding=_funding(args.funding, args.symbol),
    )
    output(result)


def _live(args, settings):
    from kucoin_bot.execution import ARM_ACKNOWLEDGEMENT
    from kucoin_bot.kucoin import Credentials, KucoinClient
    from kucoin_bot.storage import Journal

    path = Path(settings.data_dir) / "accounts.sqlite3"
    if args.live_command in {"status", "history"}:
        with Journal(path, account="live", read_only=True) as journal:
            if args.live_command == "history":
                before = json.loads(args.cursor.read_text(encoding="utf-8")) if args.cursor else None
                report = journal.execution_history(args.limit, before=before)
                if args.output:
                    from kucoin_bot.history import atomic_write

                    atomic_write(
                        args.output,
                        (json.dumps(primitive(report), indent=2, allow_nan=False) + "\n").encode(),
                    )
                output(report)
                return
            local = journal.account_state()
            output(
                {
                    "halt_metadata": {
                        k: local[k] for k in ("halted", "halt_reason", "reconciliation_required")
                    },
                    "observed_venue_account": journal.get("live_runner:account"),
                    "risk_checkpoint": journal.get("execution:risk_checkpoint"),
                    "execution": journal.get("execution:active", {"status": "DISARMED"}),
                }
            )
        return
    mutating = args.live_command == "run" or (args.live_command == "watch" and args.safety_writes)
    if mutating and args.ack != ARM_ACKNOWLEDGEMENT:
        raise ValueError(
            "Real-order operations require --ack 'I UNDERSTAND LIVE FUTURES ORDERS'. Read docs/OPERATIONS.md first."
        )
    credentials = Credentials.from_env(required=True)
    with KucoinClient(credentials, allow_mutations=mutating) as client:
        if args.live_command == "preflight":
            report = client.preflight(settings.symbols)
            output(report)
            if not report["ready"]:
                raise ValueError("Account preflight failed; inspect the reported reasons")
            return
        with Journal(path, account="live", initial_equity=settings.initial_equity) as journal:
            from kucoin_bot.live import LiveRunner

            if args.live_command == "run":
                runner = LiveRunner(client, journal, settings, acknowledgement=args.ack, emit=output)
                runner.run()
            elif args.live_command == "recover":
                output(LiveRunner(client, journal, settings).recover(args.reason))
            else:
                runner = LiveRunner(
                    client,
                    journal,
                    settings,
                    acknowledgement=args.ack,
                    emit=output,
                    safety_writes=args.safety_writes,
                )
                runner.run(watch_only=True, max_cycles=1 if args.once else None)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "init":
            if args.path.exists():
                raise ValueError(f"Configuration already exists: {args.path}")
            settings = replace(Settings(), data_dir=args.data_dir).validate()
            save_settings(settings, args.path)
            output({"saved": str(args.path), "mode": "paper", "config_hash": settings.config_hash})
            return 0
        settings, config_path = _settings(args)
        if args.command == "serve":
            if not (
                args.host in {"127.0.0.1", "localhost", "::1"} or args.container and args.host == "0.0.0.0"
            ):
                raise ValueError(
                    "The operator workstation must bind to loopback; use --container only for a loopback-published container"
                )
            if not 1024 <= args.port <= 65535:
                raise ValueError("Port must be between 1024 and 65535")
            from kucoin_bot.api import create_app
            import uvicorn

            url = f"http://127.0.0.1:{args.port}"
            output(
                {
                    "url": url,
                    "mode": "paper",
                    "entries": "paused until started",
                    "config": str(config_path) if config_path else "built-in defaults",
                }
            )
            if args.open_browser:
                timer = threading.Timer(1.5, lambda: webbrowser.open(url))
                timer.daemon = True
                timer.start()
            uvicorn.run(
                create_app(settings, config_path=config_path),
                host=args.host,
                port=args.port,
                workers=1,
                log_level="info",
            )
        elif args.command == "doctor":
            report = {
                "version": __version__,
                "python": platform.python_version(),
                "platform": platform.system(),
                "config_valid": True,
                "config_hash": settings.config_hash,
                "data_dir": str(Path(settings.data_dir).resolve()),
                "dependencies": {
                    name: importlib.metadata.version(name)
                    for name in ("httpx", "numpy", "pandas", "fastapi", "uvicorn")
                },
                "scope": "KuCoin Classic / USDT linear perpetuals / isolated / one-way",
                "live_armed": False,
                "profitability_validated": False,
            }
            if args.public:
                from kucoin_bot.kucoin import KucoinClient

                with KucoinClient() as client:
                    contracts = client.contracts()
                    symbol = settings.symbols[0]
                    if symbol not in contracts:
                        raise ValueError(f"Configured contract {symbol} not found in supported discovery")
                    at = client.exchange_now_ms()
                    interval = settings.strategy.entry_minutes * 60000
                    end = at // interval * interval
                    bars = client.candles(
                        symbol,
                        settings.strategy.entry_minutes,
                        end - 3 * interval,
                        end,
                        require_contiguous=True,
                    )
                    report["public_api"] = {
                        "server_ms": at,
                        "contracts": len(contracts),
                        "instrument": primitive(contracts[symbol]),
                        "quote": primitive(client.quote(symbol)),
                        "closed_candles": len(bars),
                    }
            output(report)
        elif args.command == "markets":
            from kucoin_bot.kucoin import KucoinClient

            with KucoinClient() as client:
                output(list(client.contracts().values()))
        elif args.command == "scan":
            from kucoin_bot.history import atomic_write
            from kucoin_bot.kucoin import KucoinClient
            from kucoin_bot.service import Scanner

            if args.symbol:
                settings = replace(settings, symbols=tuple(args.symbol), auto_universe=False).validate()
            equity = dec(settings.initial_equity)
            snapshot = RiskSnapshot(equity, equity, daily_start_equity=equity, peak_equity=equity)
            with KucoinClient() as client:
                scanner = Scanner(client, settings)
                symbols, rejected = scanner.universe()
                results = list(rejected)
                for symbol in symbols:
                    try:
                        results.append(scanner.analyze(symbol, snapshot))
                    except Exception as exc:
                        from kucoin_bot.service import error_text

                        results.append({"symbol": symbol, "status": "ERROR", "reasons": [error_text(exc)]})
            report = {
                "mode": "READ_ONLY",
                "sizing": "Hypothetical independent flat account; no orders or paper admissions",
                "observed_ms": now_ms(),
                "config_hash": settings.config_hash,
                "results": results,
            }
            if args.output:
                atomic_write(
                    args.output, (json.dumps(primitive(report), indent=2, allow_nan=False) + "\n").encode()
                )
            output(report)
        elif args.command in {"history", "research"}:
            _history_or_research(args, settings)
        elif args.command in {"status", "backup"}:
            from kucoin_bot.storage import Journal

            with Journal(
                Path(settings.data_dir) / "accounts.sqlite3", account=args.account, read_only=True
            ) as journal:
                output(journal.backup(args.output) if args.command == "backup" else journal.status())
        elif args.command == "live":
            _live(args, settings)
        return 0
    except KeyboardInterrupt:
        print(
            "Stopped. Any real exchange position and native protective orders still require reconciliation.",
            file=sys.stderr,
        )
        return 130
    except Exception as exc:
        from kucoin_bot.service import error_text

        print(error_text(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
