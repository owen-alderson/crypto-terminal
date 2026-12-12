import math
import random

from textual.app import App

from crypto_terminal.history import Candle
from crypto_terminal.widgets import CorrelationPane, fmt_span


def walk(n, seed, scale=1.0, base=None):
    """Hourly candles following a random walk, or `scale` times the log returns of `base`."""
    rng, price, out = random.Random(seed), 100.0, []
    for i in range(n):
        step = rng.gauss(0, 0.01) if base is None else scale * math.log(base[i].c / base[i - 1].c) if i else 0.0
        price *= math.exp(step)
        out.append(Candle(i * 3600.0, price, price, price, price, 1.0))
    return out


class PaneApp(App):
    def compose(self):
        yield CorrelationPane()


def test_fmt_span():
    assert fmt_span(299 * 60) == "5h"
    assert fmt_span(299 * 3600) == "12 days"


async def test_pane_lists_pairs_by_correlation_with_beta():
    btc = walk(300, seed=1)
    app = PaneApp()
    async with app.run_test(size=(40, 20)):
        pane = app.query_one(CorrelationPane)
        pane.symbol, pane.label, pane.fetched_at = "BTC-USD", "1h", 1_800_000_000
        pane.set_symbols(["BTC-USD", "ETH-USD", "XRP-USD", "SOL-USD", "ADA-USD"])
        pane.candles = {
            "BTC-USD": btc,
            "ETH-USD": walk(300, seed=0, scale=1.5, base=btc),  # 1.5x BTC's moves: corr 1, beta 1.5
            "XRP-USD": walk(300, seed=2),  # independent
            "SOL-USD": btc[:10],  # too short to say anything
        }
        lines = pane.render().plain.splitlines()
        assert lines[0] == "BTC-USD vs watchlist"
        assert lines[1] == "300 × 1h candles, 12 days"
        assert lines[3].startswith("ETH-USD     1.00  1.50 ███")
        assert lines[4].startswith("XRP-USD")
        assert lines[5] == "SOL-USD   too little history"
        assert lines[6] == "ADA-USD   history unavailable"
        assert lines[-2:] == ["β: % move per 1% move in BTC", "candles as of 08:00 UTC"]
        pane.loading = True
        assert "ADA-USD   loading…" in pane.render().plain
