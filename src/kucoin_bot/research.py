"""Reproducible fixed-policy research; every invocation gets a unique directory."""

from __future__ import annotations

import csv
from dataclasses import asdict, replace
from datetime import datetime, timezone
import importlib.metadata
from hashlib import sha256
import json
import math
from pathlib import Path
import platform
import subprocess
import uuid

import numpy as np

from kucoin_bot.backtest import FundingEvent, paired_exit_replay, run_backtest
from kucoin_bot.config import Settings
from kucoin_bot.domain import Candle, Instrument, dec, fingerprint, primitive
from kucoin_bot.history import atomic_write


def block_bootstrap(
    values: list[float], *, samples: int = 2000, seed: int = 7, block_size: int | None = None
) -> dict:
    """Circular moving-block bootstrap of trade R means; exploratory uncertainty."""
    if (
        isinstance(samples, bool)
        or not isinstance(samples, int)
        or samples < 100
        or any(not math.isfinite(float(v)) for v in values)
    ):
        raise ValueError("Finite trade outcomes and at least 100 bootstrap samples are required")
    if block_size is not None and (
        isinstance(block_size, bool) or not isinstance(block_size, int) or block_size < 1
    ):
        raise ValueError("Bootstrap block size must be a positive integer")
    if len(values) < 30:
        return {
            "status": "INSUFFICIENT_TRADES",
            "observations": len(values),
            "mean": float(np.mean(values)) if values else None,
            "lower_95": None,
            "upper_95": None,
            "probability_mean_nonpositive": None,
            "reason": "Fewer than 30 trades: an interval would imply more precision than this sample supports. Thirty trades is only a reporting floor, not proof of adequate statistical power.",
        }
    data = np.asarray(values, dtype=float)
    n = len(data)
    size = max(1, min(n, int(block_size or max(2, round(math.sqrt(n))))))
    rng = np.random.default_rng(seed)
    means = np.empty(samples)
    offsets = np.arange(size)
    for i in range(samples):
        starts = rng.integers(0, n, size=math.ceil(n / size))
        indices = ((starts[:, None] + offsets) % n).reshape(-1)[:n]
        means[i] = data[indices].mean()
    return {
        "status": "EXPLORATORY",
        "observations": n,
        "samples": samples,
        "seed": seed,
        "block_size": size,
        "mean": float(data.mean()),
        "lower_95": float(np.quantile(means, 0.025)),
        "upper_95": float(np.quantile(means, 0.975)),
        "probability_mean_nonpositive": float((means <= 0).mean()),
        "method": "circular moving-block bootstrap of trade-order R outcomes",
        "limitations": "Conditional on this selected strategy/sample; does not correct model selection, regime change or historical survivorship. Small samples remain unreliable.",
    }


def _write_json(path: Path, value) -> None:
    atomic_write(
        path, (json.dumps(primitive(value), indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    )


def _write_csv(path: Path, rows: list[dict]) -> None:
    import io

    if not rows:
        atomic_write(path, b"")
        return
    stream = io.StringIO(newline="")
    fields = list(dict.fromkeys(key for row in rows for key in row))
    writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(
        {
            k: json.dumps(primitive(v), sort_keys=True)
            if isinstance(v, (dict, list, tuple))
            else primitive(v)
            for k, v in row.items()
        }
        for row in rows
    )
    atomic_write(path, stream.getvalue().encode())


def _environment() -> dict:
    versions = {}
    for package in ("numpy", "pandas", "httpx", "kucoin-futures-bot"):
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = "not-installed"
    try:
        project = Path(__file__).resolve().parents[2]
        revision = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=project, text=True, stderr=subprocess.DEVNULL, timeout=3
        ).strip()
        dirty = bool(
            subprocess.check_output(
                ["git", "status", "--porcelain"], cwd=project, text=True, stderr=subprocess.DEVNULL, timeout=3
            ).strip()
        )
    except (OSError, subprocess.SubprocessError):
        revision, dirty = "unavailable", None
    sources = {
        p.name: sha256(p.read_bytes()).hexdigest()
        for p in sorted(Path(__file__).resolve().parent.glob("*.py"))
    }
    return {
        "python": platform.python_version(),
        "dependencies": versions,
        "revision": revision,
        "worktree_dirty": dirty,
        "source_sha256": sources,
    }


def run_research(
    instrument: Instrument,
    datasets: dict[int, list[Candle]],
    settings: Settings,
    start_ms: int,
    end_ms: int,
    output_root: str | Path,
    *,
    funding: list[FundingEvent] | None = None,
) -> dict:
    """Freeze input identity, evaluate fixed rules, preserve all reports.

    The 60/20/20 split describes chronology, not an assertion that this data was
    never seen before. No optimizer, auto-winner, or live promotion is invoked.
    """
    settings.validate()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:12]
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    output = root / run_id
    output.mkdir(exist_ok=False)
    manifest = {
        "run_id": run_id,
        "state": "RUNNING",
        "venue": settings.venue,
        "symbol": instrument.symbol,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "settings": asdict(settings),
        "settings_hash": settings.config_hash,
        "instrument": primitive(instrument),
        "instrument_hash": fingerprint(instrument),
        "inputs": {
            str(m): {
                "rows": len(rows),
                "sha256": fingerprint(rows),
                "first_open_ms": rows[0].timestamp if rows else None,
                "last_open_ms": rows[-1].timestamp if rows else None,
            }
            for m, rows in datasets.items()
        },
        "funding_hash": fingerprint(funding) if funding is not None else None,
        "funding_completeness_verified": False,
        "environment": _environment(),
        "validated_profitable": False,
        "independent_out_of_sample": False,
        "warning": "Exploratory fixed-policy research. A chronological split does not establish untouched out-of-sample data. Historical books, contract changes and liquidation are not reconstructed.",
    }
    _write_json(output / "manifest.json", manifest)
    # Preserve exact decision data and policy as portable evidence, not just a
    # pointer to history that a later exchange revision might change.
    for minutes, candles in datasets.items():
        _write_csv(output / f"input-{minutes}m.csv", [asdict(c) for c in candles])
    if funding is not None:
        _write_json(output / "funding-events.json", funding)
    rows = []
    result = None
    try:

        def save(name, replay):
            rows.append(
                {
                    "run": name,
                    **replay.summary,
                    "ambiguous_bars": replay.diagnostics["ambiguous_bars"],
                    "taker_fee_rate": replay.diagnostics["modeled_taker_fee_rate"],
                    "slippage_bps": replay.diagnostics["modeled_slippage_bps"],
                }
            )
            _write_csv(output / f"{name}-trades.csv", replay.trades)
            _write_csv(output / f"{name}-equity.csv", replay.equity_curve)
            _write_json(
                output / f"{name}-diagnostics.json",
                {"diagnostics": replay.diagnostics, "assumptions": replay.assumptions},
            )
            _write_csv(output / "summary.csv", rows)

        result = run_backtest(instrument, datasets, settings, start_ms, end_ms, funding=funding)
        save("baseline", result)
        modeled_fee = max(dec(settings.risk.fee_rate), instrument.taker_fee)
        stressed_fee = min(modeled_fee * dec(1.5), modeled_fee + (dec(".1") - modeled_fee) / 2)
        cost_instrument = replace(instrument, taker_fee=stressed_fee)
        cost_settings = replace(
            settings, risk=replace(settings.risk, slippage_bps=min(100, settings.risk.slippage_bps * 2))
        )
        save(
            "higher-costs",
            run_backtest(cost_instrument, datasets, cost_settings, start_ms, end_ms, funding=funding),
        )
        interval = settings.strategy.entry_minutes * 60_000
        bars = (end_ms - start_ms) // interval
        chronological = []
        if bars >= 30:
            cut1 = start_ms + int(bars * 0.6) * interval
            cut2 = start_ms + int(bars * 0.8) * interval
            for name, first, last in (
                ("train", start_ms, cut1),
                ("validation", cut1, cut2),
                ("test", cut2, end_ms),
            ):
                replay = run_backtest(instrument, datasets, settings, first, last, funding=funding)
                save(name, replay)
                chronological.append({"segment": name, "start_ms": first, "end_ms": last, **replay.summary})
        else:
            chronological.append(
                {
                    "status": "INSUFFICIENT_PERIOD",
                    "reason": "At least 30 entry bars are needed even for descriptive segmentation.",
                }
            )
        _write_json(
            output / "chronological.json",
            {
                "independent_out_of_sample": False,
                "fixed_parameters": True,
                "positions_reset_at_boundaries": True,
                "boundary_exits_forced": True,
                "warmup_may_use_earlier_segment_data": True,
                "parameter_training_performed": False,
                "segments": chronological,
            },
        )
        bootstrap = block_bootstrap([float(t["net_r"]) for t in result.trades])
        _write_json(output / "uncertainty.json", bootstrap)
        primary = [c for c in datasets[settings.strategy.entry_minutes] if start_ms <= c.timestamp < end_ms]
        paired = paired_exit_replay(instrument, result.entry_events, primary, settings)
        _write_csv(output / "paired-exit-diagnostic.csv", paired)
        _write_json(
            output / "paired-exit-notes.json",
            {
                "same_entries_and_contract_counts": True,
                "funding_included": False,
                "portfolio_return": False,
                "automatic_winner_selected": False,
                "description": "Counterfactual full-size 2R/2.5R/3R exits on frozen baseline entries. Overlap is permitted. Follow with whole-system runs before choosing an exit.",
            },
        )
        manifest.update(
            state="COMPLETE",
            summary=result.summary,
            practical_status="RESEARCH_ONLY",
            completed_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
        )
        _write_json(output / "manifest.json", manifest)
    except Exception as exc:
        manifest.update(state="FAILED", error=f"{type(exc).__name__}: {exc}")
        _write_json(output / "manifest.json", manifest)
        raise
    return {
        "run_id": run_id,
        "path": str(output.resolve()),
        "summary": result.summary,
        "comparisons": rows,
        "uncertainty": bootstrap,
        "validated_profitable": False,
        "state": "COMPLETE",
    }
