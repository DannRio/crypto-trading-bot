"""Checksummed KuCoin futures history, using immutable blobs and atomic pointers."""

from __future__ import annotations

import csv
from dataclasses import asdict
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import tempfile

from kucoin_bot.config import Settings
from kucoin_bot.domain import Candle, Instrument, now_ms, primitive
from kucoin_bot.signals import validate_candles


VENUE = "kucoin_futures_classic"
SCHEMA = 1


def atomic_write(path: Path, contents: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".write-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(contents)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class HistoryStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    def _directory(self, symbol: str, minutes: int) -> Path:
        if not isinstance(symbol, str) or not symbol or not symbol.isalnum():
            raise ValueError("Expected an exact KuCoin contract ID")
        if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes <= 0:
            raise ValueError("Invalid candle interval")
        return self.root / VENUE / "USDT" / symbol / f"{minutes}m"

    def metadata(self, symbol: str, minutes: int) -> dict:
        path = self._directory(symbol, minutes) / "latest.json"
        if not path.is_file():
            raise FileNotFoundError(f"Missing futures history: {symbol} {minutes}m; prepare history first")
        meta = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict) or any(
            meta.get(k) != v
            for k, v in {
                "schema": SCHEMA,
                "venue": VENUE,
                "settlement": "USDT",
                "symbol": symbol,
                "minutes": minutes,
                "market_type": "perpetual",
                "timestamp_convention": "open_ms_UTC",
            }.items()
        ):
            raise ValueError("Historical dataset identity/schema mismatch")
        if (
            not isinstance(meta.get("sha256"), str)
            or len(meta["sha256"]) != 64
            or any(c not in "0123456789abcdef" for c in meta["sha256"])
        ):
            raise ValueError("Invalid historical content digest")
        return meta

    def save(
        self, symbol: str, minutes: int, candles: list[Candle], instrument: Instrument | None = None
    ) -> dict:
        validate_candles(candles, minutes)
        if instrument is not None and instrument.symbol != symbol:
            raise ValueError("Historical instrument does not match symbol")
        buffer = io.StringIO(newline="")
        writer = csv.DictWriter(
            buffer, fieldnames=["timestamp", "open", "high", "low", "close", "volume"], lineterminator="\n"
        )
        writer.writeheader()
        writer.writerows(asdict(c) for c in candles)
        contents = buffer.getvalue().encode("utf-8")
        digest = sha256(contents).hexdigest()
        directory = self._directory(symbol, minutes)
        blob = directory / "objects" / f"{digest}.csv"
        atomic_write(blob, contents)
        metadata = {
            "schema": SCHEMA,
            "venue": VENUE,
            "settlement": "USDT",
            "market_type": "perpetual",
            "symbol": symbol,
            "minutes": minutes,
            "sha256": digest,
            "rows": len(candles),
            "first_open_ms": candles[0].timestamp,
            "last_close_ms": candles[-1].timestamp + minutes * 60_000,
            "saved_ms": now_ms(),
            "timestamp_convention": "open_ms_UTC",
            "instrument_snapshot": primitive(instrument) if instrument is not None else None,
            "source": "KuCoin Classic futures REST kline/query",
        }
        atomic_write(
            directory / "latest.json", (json.dumps(metadata, sort_keys=True, indent=2) + "\n").encode()
        )
        return metadata

    def load(self, symbol: str, minutes: int) -> list[Candle]:
        metadata = self.metadata(symbol, minutes)
        blob = self._directory(symbol, minutes) / "objects" / f"{metadata['sha256']}.csv"
        contents = blob.read_bytes()
        if sha256(contents).hexdigest() != metadata["sha256"]:
            raise ValueError("Historical dataset checksum mismatch")
        reader = csv.DictReader(io.StringIO(contents.decode("utf-8")))
        if reader.fieldnames != ["timestamp", "open", "high", "low", "close", "volume"]:
            raise ValueError("Unexpected historical CSV columns")
        candles = [
            Candle(
                int(row["timestamp"]),
                *[float(row[key]) for key in ("open", "high", "low", "close", "volume")],
            )
            for row in reader
        ]
        validate_candles(candles, minutes)
        if (
            len(candles) != metadata["rows"]
            or candles[0].timestamp != metadata["first_open_ms"]
            or candles[-1].timestamp + minutes * 60_000 != metadata["last_close_ms"]
        ):
            raise ValueError("Historical dataset manifest disagrees with its rows")
        return candles

    def load_for_settings(self, symbol: str, settings: Settings) -> dict[int, list[Candle]]:
        return {
            m: self.load(symbol, m)
            for m in (settings.strategy.entry_minutes, *settings.strategy.context_minutes)
        }


def prepare_history(
    client,
    store: HistoryStore,
    instrument: Instrument,
    settings: Settings,
    start_ms: int,
    end_ms: int,
    *,
    at_ms: int | None = None,
) -> dict:
    """Fetch the exact requested interval plus independent timeframe warmup.

    An existing complete immutable snapshot is reused. If coverage must grow,
    only the missing prefix/suffix is fetched. Missing bars are not fabricated.
    """
    settings.validate()
    at_ms = now_ms() if at_ms is None else at_ms
    timeframes = (settings.strategy.entry_minutes, *settings.strategy.context_minutes)
    largest = max(timeframes) * 60_000
    if not isinstance(start_ms, int) or not isinstance(end_ms, int) or not 0 <= start_ms < end_ms:
        raise ValueError("History requires an increasing UTC millisecond interval")
    if start_ms % largest or end_ms % largest:
        raise ValueError("History boundaries must align to the largest context timeframe")
    if end_ms > at_ms // largest * largest:
        raise ValueError("History end extends beyond the latest completed context candle")
    manifests = {}
    for minutes in timeframes:
        delta = minutes * 60_000
        first = start_ms - settings.strategy.history_bars * delta
        if first < 0:
            raise ValueError("Insufficient pre-epoch warmup interval")
        try:
            existing = store.load(instrument.symbol, minutes)
        except FileNotFoundError:
            existing = []
        selected = [c for c in existing if first <= c.timestamp < end_ms]
        if selected:
            prefix = (
                client.candles(instrument.symbol, minutes, first, selected[0].timestamp)
                if selected[0].timestamp > first
                else []
            )
            suffix_start = selected[-1].timestamp + delta
            suffix = (
                client.candles(instrument.symbol, minutes, suffix_start, end_ms)
                if suffix_start < end_ms
                else []
            )
            combined = [*prefix, *selected, *suffix]
        else:
            combined = client.candles(instrument.symbol, minutes, first, end_ms)
        validate_candles(combined, minutes, at_ms=end_ms, min_rows=(end_ms - first) // delta)
        if combined[0].timestamp != first or combined[-1].timestamp + delta != end_ms:
            raise ValueError(f"Incomplete requested history: {instrument.symbol} {minutes}m")
        # Keep previous verified history when extending; duplicate timestamps must
        # have the same candle, otherwise a new dataset requires explicit review.
        merged = {c.timestamp: c for c in existing}
        for candle in combined:
            if candle.timestamp in merged and merged[candle.timestamp] != candle:
                raise ValueError("Exchange history changed at a previously saved candle")
            merged[candle.timestamp] = candle
        complete = [merged[t] for t in sorted(merged)]
        # Disjoint requests are kept as the current exact verified range, rather
        # than publishing a pointer to an implicitly gapped merged dataset.
        if any(b.timestamp - a.timestamp != delta for a, b in zip(complete, complete[1:])):
            complete = combined
        manifests[str(minutes)] = store.save(instrument.symbol, minutes, complete, instrument)
    return {
        "symbol": instrument.symbol,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "policy_hash": settings.config_hash,
        "datasets": manifests,
    }
