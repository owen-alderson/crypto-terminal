import asyncio
import json
import math
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows, where `watch` can't run
    fcntl = None

import httpx
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, Static

from .alerts import PERP_KINDS, Alert, Fired, Watcher, desktop_notify, parse_alert, push, push_url, valid_alert
from .book import BookFeed
from .derivs import PERPS, perp_symbol
from .feed import STALE_AFTER, Feed, Tick
from .history import (GRANULARITIES, MAX_CANDLES, SYMBOL_RE, fetch_candles, fetch_products, product_exists,
                      search_products)
from .theme import AMBER
from .venues import VENUES, rate_symbol
from .widgets import (INDICATORS, ChartPane, CorrelationPane, DepthPane, DerivsPane, PairPicker, PriceTable,
                      VenuesPane)

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "crypto-terminal"
WATCHLIST_FILE = CONFIG_DIR / "watchlist.json"
CONFIG_FILE = CONFIG_DIR / "config.json"
ALERTS_FILE = CONFIG_DIR / "alerts.json"
WATCH_PID_FILE = CONFIG_DIR / "watch.pid"  # locked while `crypto-terminal watch` runs
DEFAULT_WATCHLIST = ["BTC-USD", "ETH-USD", "XRP-USD", "SOL-USD", "ADA-USD"]
QUERY_RE = re.compile(r"[A-Z0-9]{1,20}")  # coin search: `add sol`, `add solana`
ZOOMS = (1, 2, 4)  # chart columns per candle
VIEWS = ("split", "chart", "watchlist")  # `f` cycles through these
BOOK_MIN_WIDTH = 140  # narrower terminals start with the book hidden so the chart keeps its room (`b` shows it)
CHART_REFRESH = 15  # seconds between re-reads of the chart's candles: ticks carry no volume, and none arrive in an outage
BOOK_DELAY = 0.3  # seconds a pair must stay selected before its book (a ~1 MB snapshot) is requested


# ── Watchlist, config + commands ──────────────────────────────────────────────

def write_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    with tmp.open("rb+") as f:
        os.fsync(f.fileno())  # on disk before the rename, or a power cut can leave an empty file
    tmp.replace(path)  # atomic: a crash mid-save never leaves a half-written file


def load_watchlist() -> list[str]:
    try:
        data = json.loads(WATCHLIST_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return list(DEFAULT_WATCHLIST)
    symbols = data.get("symbols") if isinstance(data, dict) else None
    if not isinstance(symbols, list):
        return list(DEFAULT_WATCHLIST)
    # file is user-editable: keep only well-formed pairs, drop duplicates
    return list(dict.fromkeys(s for s in symbols if isinstance(s, str) and SYMBOL_RE.fullmatch(s)))


def save_watchlist(symbols: list[str]):
    write_json(WATCHLIST_FILE, {"symbols": symbols})


def load_config() -> dict:
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def update_config(**changes):
    write_json(CONFIG_FILE, {**load_config(), **changes})  # keeps the other settings


def load_indicators() -> list[str]:
    names = load_config().get("indicators")
    return [n for n in INDICATORS if isinstance(names, list) and n in names]


def save_indicators(names):
    update_config(indicators=[n for n in INDICATORS if n in names])


def load_push() -> str | None:
    url = load_config().get("push")
    try:
        return push_url(url) if isinstance(url, str) else None
    except ValueError:
        return None


def load_alerts() -> list[Alert]:
    try:
        data = json.loads(ALERTS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for a in data if isinstance(data, list) else []:
        try:
            alert = Alert(a["symbol"], a["kind"], float(a["level"]), None if a.get("ref") is None else float(a["ref"]),
                          a.get("window"))
        except (TypeError, KeyError, ValueError, AttributeError):
            continue
        if valid_alert(alert):
            out.append(alert)
    return out


def save_alerts(alerts: list[Alert]):
    write_json(ALERTS_FILE, [vars(a) for a in alerts])


def alerts_mtime() -> int | None:
    try:
        return ALERTS_FILE.stat().st_mtime_ns
    except OSError:
        return None


def lock_watch():
    """Claim the watch lock; keep the returned file open to hold it. None if another `watch` has it.
    The system frees the lock when the process ends, however it ends, so a crash never leaves it taken."""
    WATCH_PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    file = WATCH_PID_FILE.open("a+", encoding="utf-8")
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        file.close()
        return None
    file.truncate(0)
    file.write(str(os.getpid()))
    file.flush()
    return file


def watch_pid() -> int | None:
    """pid of a running `crypto-terminal watch`, if any."""
    if fcntl is None:
        return None
    try:
        with WATCH_PID_FILE.open(encoding="utf-8") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return int(file.read())
    except (OSError, ValueError):
        pass
    return None  # no file, or nobody holds its lock


def parse_command(text: str) -> tuple[str, str | list[str] | Alert | int | None]:
    """`add SOL-USD` -> ("add", "SOL-USD"), `add sol` -> ("find", "SOL"), `ind rsi` -> ("ind", ["rsi"]),
    `alert BTC-USD > 90000` -> ("alert", Alert(...)), `unalert 2` -> ("unalert", 2), `quit` -> ("quit", None),
    `push mytopic` -> ("push", "https://ntfy.sh/mytopic"), `push off` -> ("push", ""), `push` -> ("push", None).

    Raises ValueError with a user-facing message.
    """
    parts = text.split()
    if not parts:
        raise ValueError("empty command")
    cmd, args = parts[0].lower(), parts[1:]
    if cmd == "quit" and not args:
        return "quit", None
    if cmd in ("add", "rm"):
        if len(args) != 1:
            raise ValueError(f"usage: {cmd} BASE-QUOTE, e.g. {cmd} SOL-USD")
        symbol = args[0].upper()
        if SYMBOL_RE.fullmatch(symbol):
            return cmd, symbol
        if cmd == "add" and QUERY_RE.fullmatch(symbol):
            return "find", symbol
        raise ValueError(f"not a pair: {args[0]} (expected e.g. SOL-USD{', or a coin: add solana' if cmd == 'add' else ''})")
    if cmd == "ind":
        names = [a.lower() for a in args]
        if names == ["off"]:
            return "ind", []
        if not names or any(n not in INDICATORS for n in names):
            raise ValueError(f"usage: ind {' '.join(INDICATORS)} (toggles) or ind off")
        return "ind", names
    if cmd == "alert":
        return "alert", parse_alert(args)
    if cmd == "push" and len(args) <= 1:
        if not args:
            return "push", None
        return "push", "" if args[0].lower() == "off" else push_url(args[0])
    if cmd == "alerts" and not args:
        return "alerts", None
    if cmd == "unalert":
        try:
            index = int(args[0]) if len(args) == 1 else 0
        except ValueError:
            index = 0
        if index < 1:
            raise ValueError("usage: unalert N (numbers from `alerts`)")
        return "unalert", index
    raise ValueError(f"unknown command: {text.strip()} (try add / rm / ind / alert / alerts / unalert / push / quit)")


# ── App ───────────────────────────────────────────────────────────────────────

class TerminalApp(App):
    TITLE = "Crypto Terminal"
    CSS = """
    Screen { background: black; }
    #title { height: 1; padding: 0 1; background: #ffb000; color: black; text-style: bold; }
    #main { height: 1fr; padding-right: 1; }  /* macOS overlay scrollbars cover the last column */
    #bar { height: 1; color: #ffb000; }
    PriceTable { width: auto; height: 1fr; background: black; border-right: solid #ffb000; }
    PriceTable.alone { width: 1fr; border-right: none; }
    PriceTable > .datatable--header { background: black; color: #ffb000; text-style: bold; }
    PriceTable > .datatable--cursor { background: #3a2a00; }
    #cmd { display: none; background: black; border: solid #ffb000; }
    #status { height: 1; padding: 0 1; background: #1c1c1c; color: #ffb000; }
    #side { width: auto; }
    """
    BINDINGS = [
        ("slash", "command", "Command"),
        ("colon", "command", "Command"),
        ("escape", "close_command", "Close command bar"),
        *((key, f"timeframe('{key}')", label) for key, (label, _) in GRANULARITIES.items()),
        ("left_square_bracket", "step_timeframe(-1)", "Shorter candles"),
        ("right_square_bracket", "step_timeframe(1)", "Longer candles"),
        ("plus,equals_sign", "zoom(1)", "Zoom in"),
        ("minus", "zoom(-1)", "Zoom out"),
        ("f", "cycle_view", "Split / chart / watchlist"),
        ("b", "toggle_book", "Order book + trades"),
        ("g", "group_book", "Group book prices"),
        ("x", "toggle_venues", "Other exchanges"),
        ("d", "toggle_derivs", "Perps: funding, open interest, liquidations"),
        ("c", "toggle_correlation", "Correlation with the watchlist"),
    ]

    def compose(self) -> ComposeResult:
        # the keys fit in 80 columns; the name comes last because a narrow window cuts the end off
        yield Static("/ cmd  1-6 candles  +- zoom  f view  b book  g group  x exch  d perps  c corr"
                     "  │  CRYPTO TERMINAL · COINBASE SPOT", id="title", markup=False)
        with Horizontal(id="main"):
            yield PriceTable(id="watchlist")
            with Vertical(id="chart-col"):
                yield Static(id="bar", markup=False)
                yield ChartPane(id="chart")
            with Vertical(id="side"):
                yield VenuesPane(id="venues")
                yield DerivsPane(id="derivs")
                yield CorrelationPane(id="correlation")
                yield DepthPane(id="depth")
        yield Input(placeholder="add SOL-USD · add solana · rm ADA-USD · ind sma20 ema50 vwap rsi · ind off · "
                                "alert BTC-USD > 90000 · alert BTC-USD print 500k · alert BTC-USD liq 1m · alerts · "
                                "unalert 1 · push mytopic · "
                                "quit   (esc closes)", id="cmd")
        yield Static(id="status", markup=False)  # status carries server text: never parse it as markup

    def on_mount(self):
        self.symbols = load_watchlist()
        self.http = httpx.AsyncClient()
        self.products = None  # online Coinbase pairs, loaded once at startup for `add` search
        self.feed: Feed | None = None
        self.feed_status = "idle"
        self.last_tick = 0.0
        self.selected: str | None = None
        self.timeframe = "1"
        self.view = "split"
        self.show_book = self.size.width >= BOOK_MIN_WIDTH  # split and chart views
        self.book_beside_watchlist = False  # watchlist view: `b` adds the book beside it
        self.show_venues = self.show_derivs = self.show_correlation = False
        self.query_one(VenuesPane).display = self.query_one(DerivsPane).display = False
        self.query_one(CorrelationPane).display = False
        self.perp_alert_symbols: list[str] = []
        table = self.query_one(PriceTable)
        table.set_symbols(self.symbols)
        table.focus()
        self.query_one(ChartPane).set_indicators(load_indicators())
        self.watcher = Watcher(load_alerts())
        self.alerts_seen = alerts_mtime()  # the file's version we hold: another process may change it
        self.watch = watch_pid()
        self.push = load_push()
        table.set_alerts({a.symbol for a in self.alerts})
        self.refresh_bar()
        self.restart_feed()
        self.sync_perp_alerts()
        self.load_products()
        self.set_interval(1, self.refresh_status)
        self.set_interval(CHART_REFRESH, lambda: self.load_chart(refresh=True))
        self.refresh_status()

    def on_resize(self):
        # Terminal.app keeps the old characters past the right edge when its window narrows and shows them in the
        # sliver beside the last column; clearing the whole screen before the repaint wipes them
        if self._driver is not None:
            self._driver.write("\x1b[2J")
        self.screen.refresh(layout=True)

    @property
    def alerts(self) -> list[Alert]:
        return self.watcher.alerts

    async def on_unmount(self):
        await self.http.aclose()

    # ── feed ──

    def restart_feed(self):
        if self.symbols:
            self.run_feed()  # exclusive worker: cancels the previous connection
        else:
            self.workers.cancel_group(self, "feed")
            self.feed = None
            self.handle_feed_status("idle")

    def trade_symbols(self) -> list[str]:
        # trades stream only for pairs with a trade alert, and alerts only get ticks for watchlist pairs
        return [s for s in self.watcher.trade_symbols if s in self.symbols]

    @work(exclusive=True, group="feed")
    async def run_feed(self):
        self.feed = Feed(self.symbols, self.handle_tick, self.handle_feed_status,
                         trade_symbols=self.trade_symbols(), on_trade=self.handle_trade)
        await self.feed.run()

    def handle_tick(self, tick: Tick):
        self.last_tick = time.monotonic()
        self.query_one(PriceTable).update_tick(tick)
        if tick.symbol == self.selected:
            self.query_one(ChartPane).update_price(tick.symbol, tick.price)
        if self.alerts and not self.watch:  # a running `watch` checks the alerts instead, so none fires twice
            self.deliver(self.watcher.on_tick(tick))

    def handle_trade(self, symbol: str, trade):
        if not self.watch:
            self.deliver(self.watcher.on_trade(symbol, trade))

    def sync_perp_alerts(self):
        """Perp feeds for the watchlist pairs with funding or liq alerts (the pane opens its own, for one pair)."""
        symbols = [s for s in self.watcher.perp_symbols if s in self.symbols]
        if symbols == self.perp_alert_symbols:
            return  # unchanged: keep the open connections
        self.perp_alert_symbols = symbols
        if symbols:
            self.run_perp_alerts(self.perp_alert_symbols)
        else:
            self.workers.cancel_group(self, "perp-alerts")

    @work(exclusive=True, group="perp-alerts")
    async def run_perp_alerts(self, symbols: list[str]):
        def feed(perp, symbol):
            def on_funding(rate):
                if not self.watch:
                    self.deliver(self.watcher.on_funding(symbol, perp.NAME, rate))

            def on_liq(liq):
                if not self.watch:
                    self.deliver(self.watcher.on_liquidation(symbol, liq))
            return perp(symbol, on_liq=on_liq, on_funding=on_funding)

        await asyncio.gather(*(feed(perp, symbol).run() for symbol in symbols for perp in PERPS))

    def deliver(self, fired: list[Fired]):
        if not fired:
            return
        if gone := [f.alert for f in fired if not f.alert.repeats]:  # one-shot alerts are gone
            self.alerts_changed(removed=gone)
        self.bell()
        for f in fired:
            self.notify(f.message, title="🔔 alert", severity="error", timeout=15, markup=False)
            desktop_notify("crypto-terminal alert", f.message)
            if self.push:
                self.send_push(f.message)

    @work(group="push")
    async def send_push(self, message: str):
        error = await push(self.http, self.push, message)
        if error:
            self.notify(error, severity="error", markup=False)

    def handle_feed_status(self, status: str):
        self.feed_status = status
        self.refresh_status()

    def refresh_status(self):
        self.sync_alerts()
        now = time.monotonic()
        state = self.feed_status.upper()
        if self.feed and self.feed_status == "live" and now - self.feed.last_msg > STALE_AFTER:
            state = "STALE"
        age = f"{now - self.last_tick:.0f}s ago" if self.last_tick else "—"
        clock = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
        watch = f"  │  alerts checked by watch (pid {self.watch})" if self.watch else ""
        self.query_one("#status", Static).update(f"● {state}  │  last tick {age}{watch}  │  {clock}")

    def sync_alerts(self):
        """Pick up alert changes made by another process (`watch` removing a fired alert, or a second terminal)."""
        self.watch = watch_pid()
        if alerts_mtime() != self.alerts_seen:
            self.watcher.set_alerts(load_alerts())
            self.alerts_seen = alerts_mtime()
            self.alerts_marked()

    @work(exclusive=True, group="products")
    async def load_products(self):
        try:
            self.products = await fetch_products(self.http)
        except (httpx.HTTPError, ValueError):
            pass  # `add` falls back to a per-pair lookup; search stays unavailable

    # ── chart ──

    def on_data_table_row_highlighted(self, event: PriceTable.RowHighlighted):
        self.selected = event.row_key.value
        self.refresh_bar()
        self.load_chart()
        self.restart_book()
        self.restart_venues()
        self.restart_derivs()
        pane = self.query_one(CorrelationPane)
        pane.symbol = self.selected  # the candles are already there: only the comparison changes
        pane.refresh()

    def action_timeframe(self, key: str):
        self.timeframe = key
        self.refresh_bar()
        self.load_chart()
        if self.show_correlation:
            self.restart_correlation()

    def action_step_timeframe(self, step: int):
        keys = list(GRANULARITIES)
        key = keys[min(max(keys.index(self.timeframe) + step, 0), len(keys) - 1)]
        if key != self.timeframe:  # clamped at 1m and 1d
            self.action_timeframe(key)

    def action_zoom(self, step: int):
        # redraws the candles already fetched: no request, so never more than history.MAX_CANDLES
        chart = self.query_one(ChartPane)
        chart.slot = ZOOMS[min(max(ZOOMS.index(chart.slot) + step, 0), len(ZOOMS) - 1)]
        chart.refresh()
        self.refresh_bar()

    def action_cycle_view(self):
        """split -> chart only -> watchlist only -> split; whatever stays visible takes the full width."""
        self.view = VIEWS[(VIEWS.index(self.view) + 1) % len(VIEWS)]
        table = self.query_one(PriceTable)
        table.display = self.view != "chart"
        table.set_class(self.view == "watchlist", "alone")
        self.query_one("#chart-col").display = self.view != "watchlist"
        if self.query_one(DepthPane).display != self.book_wanted:  # split <-> chart keeps the open connection
            self.restart_book()

    # ── order book + trades ──

    def action_group_book(self):
        self.query_one(DepthPane).cycle_group()

    def action_toggle_book(self):
        if self.view == "watchlist":
            self.book_beside_watchlist = not self.book_beside_watchlist
        else:
            self.show_book = not self.show_book
        self.restart_book()

    @property
    def book_wanted(self) -> bool:
        return self.book_beside_watchlist if self.view == "watchlist" else self.show_book

    def restart_book(self):
        """One book connection, for the selected pair, only while the pane is visible."""
        pane = self.query_one(DepthPane)
        pane.display = self.book_wanted
        if pane.symbol != self.selected:
            pane.group = None  # each pair opens at its own default grouping
        pane.symbol, pane.feed = self.selected, None  # never show the previous pair's book, even for a moment
        if pane.display and self.selected in self.symbols:
            self.run_book(self.selected)
        else:
            self.workers.cancel_group(self, "book")

    @work(exclusive=True, group="book")
    async def run_book(self, symbol: str):
        pane = self.query_one(DepthPane)  # before the wait: the app may be closing when it ends
        await asyncio.sleep(BOOK_DELAY)  # scrolling through the watchlist cancels this before anything is fetched
        feed = pane.feed = BookFeed(symbol)
        await feed.run()

    # ── other exchanges ──

    def action_toggle_venues(self):
        self.show_venues = not self.show_venues
        self.restart_venues()

    def restart_venues(self):
        """Connections to the other exchanges, for the selected pair, only while the pane is visible."""
        pane = self.query_one(VenuesPane)
        pane.display = self.show_venues
        pane.symbol, pane.feeds, pane.coinbase = self.selected, [], {}  # never the previous pair's prices
        if pane.display and self.selected in self.symbols:
            self.run_venues(self.selected)
        else:
            self.workers.cancel_group(self, "venues")

    @work(exclusive=True, group="venues")
    async def run_venues(self, symbol: str):
        pane = self.query_one(VenuesPane)
        await asyncio.sleep(BOOK_DELAY)  # scrolling past a pair opens nothing

        def on_status(status: str):
            pane.coinbase_status = status
            if status != "live":
                pane.coinbase.clear()

        rate = rate_symbol(symbol)  # USDT-USD, to compare USDT venues with a USD pair
        coinbase = Feed([symbol, *([rate] if rate else [])], lambda tick: pane.coinbase.__setitem__(tick.symbol, tick),
                        on_status)
        pane.feeds = [venue(symbol) for venue in VENUES]
        await asyncio.gather(coinbase.run(), *(feed.run() for feed in pane.feeds))

    # ── perpetual futures ──

    def action_toggle_derivs(self):
        self.show_derivs = not self.show_derivs
        self.restart_derivs()

    def restart_derivs(self):
        """Perp feeds for the selected pair, only while the pane is visible."""
        pane = self.query_one(DerivsPane)
        pane.display = self.show_derivs
        pane.symbol, pane.feeds = self.selected, []  # never the previous pair's numbers
        if pane.display and self.selected in self.symbols:
            self.run_derivs(self.selected)
        else:
            self.workers.cancel_group(self, "derivs")

    @work(exclusive=True, group="derivs")
    async def run_derivs(self, symbol: str):
        pane = self.query_one(DerivsPane)
        await asyncio.sleep(BOOK_DELAY)  # scrolling past a pair opens nothing
        pane.feeds, pane.since = [perp(symbol) for perp in PERPS], time.time()
        await asyncio.gather(*(feed.run() for feed in pane.feeds))

    # ── correlation ──

    def action_toggle_correlation(self):
        self.show_correlation = not self.show_correlation
        self.restart_correlation()

    def restart_correlation(self):
        """Candles for every watchlist pair at the chart's timeframe, fetched only while the pane is visible."""
        pane = self.query_one(CorrelationPane)
        pane.display = self.show_correlation
        pane.symbol, pane.label = self.selected, GRANULARITIES[self.timeframe][0]
        pane.set_symbols(list(self.symbols))
        pane.candles, pane.fetched_at = {}, None  # never compare against another timeframe's candles
        pane.loading = bool(pane.display and self.symbols)
        if pane.loading:
            self.run_correlation(list(self.symbols), GRANULARITIES[self.timeframe][1])
        else:
            self.workers.cancel_group(self, "correlation")
        pane.refresh()

    @work(exclusive=True, group="correlation")
    async def run_correlation(self, symbols: list[str], granularity: int):
        pane = self.query_one(CorrelationPane)
        for symbol in symbols:  # one at a time: a long watchlist stays well inside Coinbase's rate limit
            try:
                pane.candles[symbol] = await fetch_candles(self.http, symbol, granularity)
            except (httpx.HTTPError, ValueError):  # ValueError: a reply that isn't JSON
                pass  # the pane says "history unavailable" for this pair
            pane.refresh()
        pane.loading, pane.fetched_at = False, time.time()
        pane.refresh()

    def refresh_bar(self):
        bar = Text(f" {self.selected or '—'} │ ")
        for key, (label, _) in GRANULARITIES.items():
            bar.append(f" {label} ", style=f"bold black on {AMBER}" if key == self.timeframe else "")
        bar.append(f" │ zoom ×{self.query_one(ChartPane).slot} ")
        self.query_one("#bar", Static).update(bar)

    @work(exclusive=True, group="chart")
    async def load_chart(self, refresh: bool = False):
        """`refresh` re-reads the pair already on screen, and leaves its candles up if that fails."""
        # exclusive: a newer selection cancels this fetch, so a slow reply can't draw the wrong pair
        chart = self.query_one(ChartPane)
        if self.selected not in self.symbols:
            chart.show_message("watchlist empty: press / then `add BTC-USD`")
            return
        symbol, (label, granularity) = self.selected, GRANULARITIES[self.timeframe]
        refresh = refresh and bool(chart.candles)  # nothing drawn (the last load failed): a full load
        if not refresh:
            chart.show_message(f"loading {symbol} {label}…")
        try:
            now = int(time.time())
            candles = await fetch_candles(self.http, symbol, granularity, now)
        except (httpx.HTTPError, ValueError) as e:  # ValueError: a reply that isn't JSON
            if refresh:
                return
            chart.show_message(f"{symbol} {label}: history unavailable ({type(e).__name__})")
            return
        if candles or not refresh:
            chart.show(symbol, label, granularity, candles, now - MAX_CANDLES * granularity, now)
        try:
            while chart.missing_today():
                earlier = await fetch_candles(self.http, symbol, granularity, chart.since)
                chart.prepend(earlier, chart.since - MAX_CANDLES * granularity)
        except (httpx.HTTPError, ValueError):
            pass  # VWAP stays hidden until a refresh gets the rest of the day

    # ── command bar ──

    def action_command(self):
        cmd = self.query_one("#cmd", Input)
        cmd.display = True
        cmd.focus()

    def action_close_command(self):
        cmd = self.query_one("#cmd", Input)
        cmd.value, cmd.display = "", False
        self.query_one(PriceTable).focus()

    def on_input_submitted(self, event: Input.Submitted):
        text = event.value
        self.action_close_command()
        try:
            cmd, arg = parse_command(text)
        except ValueError as e:
            self.notify(str(e), severity="error")
            return
        if cmd == "quit":
            self.exit()
        elif cmd == "add":
            self.add_symbol(arg)
        elif cmd == "find":
            self.find_pair(arg)
        elif cmd == "ind":
            chart = self.query_one(ChartPane)
            chart.set_indicators(chart.indicators ^ set(arg) if arg else ())  # toggle
            save_indicators(chart.indicators)
            self.load_chart(refresh=True)  # VWAP may need candles from earlier today
        elif cmd == "alert":
            self.add_alert(arg)
        elif cmd == "alerts":
            self.notify("\n".join(f"{i}. {self.describe(a)}" for i, a in enumerate(self.alerts, 1)) or "no alerts",
                        markup=False)
        elif cmd == "push":
            self.set_push(arg)
        elif cmd == "unalert":
            if arg > len(self.alerts):
                self.notify(f"no alert {arg} (see `alerts`)", severity="error")
            else:
                removed = self.alerts[arg - 1]
                self.alerts_changed(removed=[removed])
                self.notify(f"removed: {removed}", markup=False)
        elif arg not in self.symbols:
            self.notify(f"{arg} is not on the watchlist", severity="error")
        else:
            self.symbols.remove(arg)
            self.watchlist_changed()
            if any(a.symbol == arg for a in self.alerts) and not self.watch:
                self.notify(f"{arg} still has alerts, which won't be checked while it's off the watchlist "
                            "(`alerts` lists them, `unalert N` removes one)", severity="warning", markup=False)

    @work(group="commands")
    async def add_symbol(self, symbol: str):
        if symbol in self.symbols:
            self.notify(f"{symbol} is already on the watchlist")
            return
        try:
            exists = (any(p.id == symbol for p in self.products) if self.products
                      else await product_exists(self.http, symbol))
        except httpx.HTTPError as e:
            self.notify(f"could not check {symbol} with Coinbase ({type(e).__name__})", severity="error")
            return
        if not exists:
            self.notify(f"unknown pair: {symbol}", severity="error")
        elif symbol not in self.symbols:  # re-check: a second `add` may have landed while we awaited
            self.symbols.append(symbol)
            self.watchlist_changed()

    def find_pair(self, query: str):
        if not self.products:
            self.notify("coin search unavailable (Coinbase product list not loaded): add an exact pair, e.g. add SOL-USD",
                        severity="error")
            return
        matches = search_products(self.products, query)
        if not matches:
            self.notify(f"no matches for {query}", severity="error")
        else:
            self.push_screen(PairPicker(query, matches), lambda symbol: symbol and self.add_symbol(symbol))

    def describe(self, alert: Alert) -> str:
        unchecked = "" if alert.symbol in self.symbols or self.watch else " (not checked: off the watchlist)"
        if not alert.repeats:
            return f"{alert}{unchecked}"
        warming = self.watcher.warming(alert)
        warmup = f" (warming up: {math.ceil(warming / 60)}m of trades to go)" if warming > 0 else ""
        return f"{alert} ↻{unchecked}{warmup}"

    def set_push(self, url: str | None):
        if url is None:
            self.notify(f"push: {self.push}" if self.push else "push is off (push <topic> turns it on)", markup=False)
            return
        self.push = url or None
        update_config(push=self.push)
        if self.push:
            self.notify(f"push on: {self.push} · sending a test", markup=False)
            self.send_push("crypto-terminal: push works")
        else:
            self.notify("push off")

    def add_alert(self, alert: Alert):
        # ticks only arrive for watchlist pairs, so an alert anywhere else could never fire
        if alert.symbol not in self.symbols:
            self.notify(f"{alert.symbol} is not on the watchlist: add it first", severity="error")
            return
        if alert.kind in PERP_KINDS and not perp_symbol(alert.symbol):
            self.notify(f"{alert.kind} alerts need a USD or USDT pair: there's no USDT perp for {alert.symbol}",
                        severity="error")
            return
        if alert.kind == "move" and not alert.window:  # a one-shot move counts from the price now
            ref = self.query_one(PriceTable).last_price(alert.symbol)
            if ref is None:
                self.notify(f"no price for {alert.symbol} yet: try again in a moment", severity="error")
                return
            alert = Alert(alert.symbol, alert.kind, alert.level, ref)
        self.alerts_changed(added=[alert])
        self.notify(f"alert set: {alert}", markup=False)

    def alerts_changed(self, added=(), removed=()):
        """Apply this change to the latest file, not to our own copy: an alert another process (MCP, watch, a second
        terminal) wrote since we last synced is kept rather than saved over."""
        alerts = load_alerts()
        for alert in removed:
            if alert in alerts:
                alerts.remove(alert)
        alerts += added
        self.watcher.set_alerts(alerts)
        save_alerts(alerts)
        self.alerts_seen = alerts_mtime()
        self.alerts_marked()

    def alerts_marked(self):
        """Watchlist bells, and the trade stream for exactly the pairs with trade alerts."""
        self.query_one(PriceTable).set_alerts({a.symbol for a in self.alerts})
        if self.feed and self.feed.trade_symbols != self.trade_symbols():
            self.restart_feed()
        self.sync_perp_alerts()

    def watchlist_changed(self):
        save_watchlist(self.symbols)
        self.query_one(PriceTable).set_symbols(self.symbols)
        self.query_one(PriceTable).set_alerts({a.symbol for a in self.alerts})
        self.restart_feed()
        self.sync_perp_alerts()
        self.restart_correlation()
        if not self.symbols:
            self.load_chart()
            self.restart_book()
