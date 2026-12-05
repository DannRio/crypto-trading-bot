"""Synthetic exchange for the standalone browser test; never a production mode."""

from dataclasses import replace
import os
from pathlib import Path

import kucoin_bot.kucoin
from kucoin_bot.api import create_app
from kucoin_bot.config import Settings
from kucoin_bot.domain import Quote, dec, now_ms
from kucoin_bot.service import Runtime
from test_signals import breakout, instrument


root = Path(os.environ["FUTURES_TEST_DATA_DIR"])
settings = replace(Settings(), data_dir=str(root), poll_seconds=3, scan_interval_seconds=6)
at, frames = breakout()
price = dec(frames[15][-1].close)
market = replace(instrument(), turnover_24h=dec(100_000_000), mark_price=price)


class FixtureClient:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        pass

    def contracts(self):
        return {market.symbol: market}

    def candles(self, symbol, minutes, start_ms, end_ms, **kwargs):
        shift = end_ms - at
        rows = [replace(bar, timestamp=bar.timestamp + shift) for bar in frames[minutes]]
        return rows[-200:] if (root / "insufficient_history").exists() else rows

    def quote(self, symbol):
        observed = price + (10 if (root / "close_fixture").exists() else 0)
        return Quote(symbol, observed - dec(".01"), observed, observed, now_ms(), 1_000_000, 1_000_000)

    def __getattr__(self, name):
        raise AssertionError(f"Unexpected exchange method in browser fixture: {name}")


# Historical research's explicitly created public client must also stay offline.
kucoin_bot.kucoin.KucoinClient = FixtureClient
app = create_app(
    settings, runtime=Runtime(settings, client_factory=FixtureClient), config_path=root / "settings.json"
)
