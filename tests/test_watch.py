"""`crypto-terminal watch` with the network stubbed out."""

import asyncio
import os

import pytest

from crypto_terminal import app as app_module
from crypto_terminal import watch as watch_module
from crypto_terminal.alerts import Alert
from crypto_terminal.feed import Tick
from crypto_terminal.watch import watch


class FakeFeed:
    instances = []

    def __init__(self, symbols, on_tick, on_status, trade_symbols=(), on_trade=None):
        self.symbols, self.on_tick, self.trade_symbols = symbols, on_tick, list(trade_symbols)
        FakeFeed.instances.append(self)

    async def run(self):
        await asyncio.Event().wait()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    FakeFeed.instances = []
    for name, file in (("WATCHLIST_FILE", "watchlist.json"), ("CONFIG_FILE", "config.json"),
                       ("ALERTS_FILE", "alerts.json"), ("WATCH_PID_FILE", "watch.pid")):
        monkeypatch.setattr(app_module, name, tmp_path / file)
    monkeypatch.setattr(watch_module, "Feed", FakeFeed)
    monkeypatch.setattr(watch_module, "RELOAD_EVERY", 0.05)
    desktop, pushed = [], []
    monkeypatch.setattr(watch_module, "desktop_notify", lambda title, message: desktop.append(message))

    async def fake_push(client, url, message):
        pushed.append((url, message))
        return "push to x failed (ConnectError)" if message == "fail" else None

    monkeypatch.setattr(watch_module, "push", fake_push)
    return tmp_path, desktop, pushed


async def test_watch_fires_saves_reloads_and_cleans_up(setup):
    tmp_path, desktop, pushed = setup
    app_module.save_alerts([Alert("BTC-USD", ">", 100), Alert("ETH-USD", "print", 1000)])
    app_module.update_config(push="my-topic")
    out, err = [], []
    task = asyncio.create_task(watch(out.append, err.append))
    await asyncio.sleep(0.1)
    assert app_module.watch_pid() == os.getpid()
    assert err[0] == "watching 2 alerts on 2 pairs · push https://ntfy.sh/my-topic · Ctrl-C stops"
    feed = FakeFeed.instances[-1]
    assert feed.symbols == ["BTC-USD", "ETH-USD"] and feed.trade_symbols == ["ETH-USD"]

    feed.on_tick(Tick("BTC-USD", 100.5, 90.0))
    await asyncio.sleep(0.01)
    assert out[0].endswith("UTC  BTC-USD > 100.00 · now 100.50")
    assert desktop == ["BTC-USD > 100.00 · now 100.50"] and pushed == [("https://ntfy.sh/my-topic", desktop[0])]
    assert app_module.load_alerts() == [Alert("ETH-USD", "print", 1000)]  # one-shot removed on disk too

    app_module.save_alerts([Alert("SOL-USD", "<", 50)])  # changed in the terminal
    await asyncio.sleep(0.2)
    assert FakeFeed.instances[-1].symbols == ["SOL-USD"] and FakeFeed.instances[-1].trade_symbols == []
    assert any("changed: watching 1 alert on 1 pair" in line for line in err)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert app_module.watch_pid() is None


async def test_watch_one_shot_fire_keeps_alerts_added_just_before_it(setup):
    _, _, _ = setup
    app_module.save_alerts([Alert("BTC-USD", ">", 100)])
    task = asyncio.create_task(watch())
    await asyncio.sleep(0.1)
    feed = FakeFeed.instances[-1]
    app_module.save_alerts([Alert("BTC-USD", ">", 100), Alert("ETH-USD", "print", 1000)])  # concurrent add
    feed.on_tick(Tick("BTC-USD", 100.5, 90.0))
    await asyncio.sleep(0.02)
    assert app_module.load_alerts() == [Alert("ETH-USD", "print", 1000)]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_only_one_watch_at_a_time(setup):
    lock = app_module.lock_watch()
    err = []
    assert await watch(err=err.append) == 1
    assert err == [f"already running (pid {os.getpid()})"]
    assert app_module.watch_pid() == os.getpid()  # left alone
    lock.close()


async def test_a_pid_left_by_a_crash_never_counts_even_when_reused(setup):
    tmp_path, _, _ = setup
    (tmp_path / "watch.pid").write_text(str(os.getppid()), encoding="utf-8")  # now some other live process
    assert app_module.watch_pid() is None
    task = asyncio.create_task(watch(err=lambda line: None))
    await asyncio.sleep(0.1)
    assert app_module.watch_pid() == os.getpid()  # started, and replaced the old pid
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_watch_with_no_alerts_says_how_to_add_them(setup):
    err = []
    task = asyncio.create_task(watch(err=err.append))
    await asyncio.sleep(0.1)
    assert FakeFeed.instances == []  # nothing to watch: no connection
    assert err[1].startswith("no alerts yet")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_watch_opens_perp_feeds_for_funding_and_liq_alerts(setup, monkeypatch):
    from crypto_terminal.derivs import BinancePerp, BybitPerp

    perps = []

    def fake(cls):
        class Fake(cls):
            async def run(self):
                perps.append(self)
                self._status("live")
                await asyncio.Event().wait()
        return Fake

    monkeypatch.setattr(watch_module, "PERPS", (fake(BinancePerp), fake(BybitPerp)))
    _, desktop, _ = setup
    app_module.save_alerts([Alert("BTC-USD", ">", 1e9), Alert("ETH-USD", "funding", 0.05)])
    out, err = [], []
    task = asyncio.create_task(watch(out.append, err.append))
    await asyncio.sleep(0.1)
    assert FakeFeed.instances[-1].symbols == ["BTC-USD", "ETH-USD"]
    assert [(p.NAME, p.symbol) for p in perps] == [("Binance", "ETH-USD"), ("Bybit", "ETH-USD")]
    assert any(line.endswith("Bybit ETH-USD perp live") for line in err)  # connection news on stderr
    perps[1].handle({"topic": "tickers.ETHUSDT", "type": "snapshot", "data": {
        "markPrice": "2366.1", "indexPrice": "2366.5", "fundingIntervalHour": "8", "fundingRate": "-0.0007",
        "nextFundingTime": "1792080000000"}})
    await asyncio.sleep(0.01)
    assert desktop == ["ETH-USD perp funding -0.0700% on Bybit"] and out[0].endswith(desktop[0])

    app_module.save_alerts([Alert("BTC-USD", ">", 1e9)])  # perp alert removed: its feeds close
    await asyncio.sleep(0.2)
    assert len(perps) == 2 and len(FakeFeed.instances) == 2
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
