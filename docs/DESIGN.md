# Design notes

## What it is

crypto-terminal is a live crypto market screen that runs in a terminal: a watchlist, candlestick chart, order book and trade tape streamed from Coinbase's public feed, with the same pair's prices on four other exchanges and perpetual-futures data beside them. The same feeds also drive alerts (inside the app or in a headless `watch` process), one-shot commands with `--json` output, and an MCP server so an AI assistant can query them.

## Architecture

Python and asyncio throughout. A websocket is a connection the exchange keeps open and pushes updates down, so nothing is polled; REST requests are used only for what doesn't stream (candle history, the product list, one-shot snapshots).

```
Coinbase ws: ticker, heartbeat, trades ──► feed.Feed ─────────┐
Coinbase ws: order book, trades ─────────► book.BookFeed ─────┤
Kraken / Binance / Bybit / OKX ws ───────► venues.*Feed ──────┼──► app.TerminalApp ──► widgets.* (Textual panes)
Binance / Bybit perp ws (+ REST OI) ─────► derivs.*Perp ──────┤          │
Coinbase REST: candles, products ────────► history ───────────┘          │ ticks, trades, funding, liquidations
                                            └─► indicators, chart.render  ▼
                                                                   alerts.Watcher ──► bell, toast, desktop, ntfy push
watch.py ─── same feeds + alerts.Watcher, no screen
snapshot.py ─ same parsers, REST + short-lived streams ──► __main__ (text or --json) and mcp_server.py (MCP tools)
```

- **One connection class.** `feed.Feed` owns connecting, subscribing, reading frames, a silence timeout and reconnecting with exponential backoff (waits of 1 s, 2 s, 4 s... up to 30 s, with a little random jitter). Backoff resets only once real data arrives, not on connect. Every other exchange connection (`BookFeed`, the four venue feeds, the two perp feeds) is a subclass that overrides what it subscribes to and how it reads a message.
- **Validate at the edge.** Every message is checked before it is used: prices must be finite and positive, a crossed bid and ask (bid above ask) is ignored. A bad ticker is skipped; a bad order-book message forces a reconnect and a fresh snapshot, because a book with one level silently missing would look right and be wrong.
- **Workers, one per job.** The Textual app runs each connection as an async worker in its own group (feed, book, venues, perps, chart, perp alerts). Workers are exclusive, so starting one cancels the previous one: switching pair can never draw the last pair's chart or book. The book, venue and perp connections exist only while their pane is visible, for the highlighted pair, and open 0.3 s after the selection settles so scrolling doesn't download a ~1 MB book per pair.
- **Pure functions where possible.** `chart.render` takes candles and returns lines of text; `indicators` are plain functions over lists. `history.apply_tick` folds each live price into the last candle. Panes redraw at most four times a second.
- **One alert engine, one alerts file.** `alerts.Watcher` is a plain class: it is fed ticks, trades, funding rates and liquidations and returns what fired. The terminal and `crypto-terminal watch` both host it, and both read the same `alerts.json` in `~/.config/crypto-terminal/`. The MCP server reads and writes that file too. `watch` writes a pid file; while that process is alive the terminal stops checking alerts so nothing fires twice.
- **One-shots reuse the panels' code.** `snapshot.py` gets price and book from Coinbase REST through the same `parse_tick` checks the live feed uses. The other exchanges and the perps only stream, so their feeds run until each has answered or 15 s pass, then close; one that hasn't answered says `no data within 15s`. `__main__` prints the result as text or JSON, and `mcp_server.py` exposes the same functions as MCP tools (MCP is the protocol Claude and other assistants use to call outside tools).

## Key decisions

**1. Stream from exchange websockets instead of polling an aggregator.** The repo started as a Streamlit dashboard that polled CoinGecko every 60 s (kept at the `v1-streamlit` tag). I rebuilt it on Coinbase's public websocket because a market screen that is up to a minute old isn't much use, and the websocket needs no API key or account. The cost is connection management: a 30 s silence timeout for sockets that die without an error, backoff, and a `STALE` marker after 10 s without data.

**2. Supplement the exchanges, don't replace them: portfolio P&L was built and then dropped.** I built holdings and live profit-and-loss columns (PR #9, 30 new tests) and closed it unmerged. An exchange or wallet already shows P&L from real fills, fees and tax lots; a version typed in by hand is less accurate and goes stale. So the tool shows what no single exchange screen gives you (the pair across exchanges, futures positioning, alerts) and leaves accounts to the exchanges. The one part I kept was the crash-safe save from that PR (decision 6).

**3. My own chart renderer instead of a plotting library.** v2 drew candles with `textual-plotext`. I replaced it with `chart.py`, a pure function from candles to text lines, so I control exactly where prices land: wick tips placed to half a character row, axis labels at the exact price of their grid line, and gaps for missing candles rather than squashing time. One trade-off followed: Terminal.app leaves gaps between rows of block characters, so candles looked broken. Bodies are now solid background-coloured cells, which never break, at the cost of showing open and close to the nearest whole row (wick tips keep half-row precision).

**4. Compare like with like, even when it costs a connection or a field.** Several numbers were wrong in ways that looked plausible:
- *USDT conversion.* Binance, Bybit and OKX price "USD" pairs in USDT, a stablecoin that drifts slightly around $1. Comparing BTCUSDT with BTC-USD directly showed that drift as a premium: +11.9 bp against a real +1.4 bp in a live check (a basis point, bp, is 0.01%). Their prices are converted at Coinbase's live USDT-USD price, the rate is shown, and no comparison appears until it arrives.
- *Bybit open interest.* Open interest is the number of futures contracts open. Since a June 2026 change, Bybit's `openInterest` field counts both sides of each contract: exactly twice its `singleOpenInterest`, so twice Binance's basis. The code reads only `singleOpenInterest`, with no fallback to the double-counted field.
- *Same-moment quotes.* In the one-shot `venues` command, Coinbase's price was first fetched after the other exchanges' streams had closed, and Binance's close handshake takes about 8 s, so market moves in that gap showed up as a premium. It was caught in review before 2.5.0: Coinbase is now read while the streams are still open, and closing a websocket is capped at 1 s. A regression test checks the quotes come from the same moment.

**5. Show nothing rather than an old number.** When the book's connection drops or goes quiet, the book is hidden until a fresh snapshot arrives. A venue or perp feed clears its numbers when its link isn't live, and the panel shows the connection status instead. One-shots say `no data within 15s` rather than leave a row out or guess. Keeping the last value looks smoother but can't be told apart from a live one. For the same reason I probed each new exchange feed live before building on it: Binance had moved its futures market streams to a `/market/ws` path in June 2026, and the old path accepts a subscription and then sends nothing, which would have shipped a panel that was silently empty.

**6. Crash-safe saves and one shared alerts file.** The watchlist, alerts and settings are JSON files written to a temp file and then renamed into place. A rename replaces the file in one step, so a crash or a full disk mid-save leaves the old file intact instead of a half-written one that would load as defaults; a test makes a write fail halfway and fails on the old code. Because the terminal, `watch` and the MCP server all write `alerts.json`, each one reloads the file, applies only its own change and saves, rather than saving its in-memory copy over alerts another process just added. A shared file needs nothing extra installed or running and stays readable and editable by hand (it is validated on load); the price is that nothing locks it (see Limitations).

## Testing

`pytest` collects 286 tests (154 test functions; some run over several inputs), and all pass at 2.5.2 in about 100 s. None needs the internet:

- **Parsers and maths as plain unit tests.** Exchange messages are tested with frames captured from the live feeds (the perp frames on 2026-10-15, Coinbase REST shapes on 2026-10-17), including malformed, negative and non-finite values. Indicators are checked against published worked examples (StockCharts' RSI table), and the chart renderer against glyph placement, scale, gaps and odd terminal sizes.
- **Network behaviour against a local websocket server.** Reconnect and backoff, order-book integrity and a venue feed run against a server the test starts on `127.0.0.1`. Coinbase REST is replaced with `httpx.MockTransport`, the other exchanges with fake feeds.
- **The UI and the MCP server end to end.** 28 headless UI tests drive the real app with Textual's Pilot, and the MCP tools are called through an in-process MCP client.
- **A regression test for each bug caught.** For example: a save that dies halfway, a cancel that lands in the same event-loop pass as a frame (before Python 3.12, `asyncio.wait_for` could swallow that cancel and hang the one-shot about 1 run in 10 to 20), and venue quotes taken at the moment Coinbase answers.

Features were also run live against the exchanges before merging (the commit messages record these checks), but by hand, not in the suite.

## Limitations and known gaps

- **Coinbase is the backbone.** The watchlist, chart, book and trade tape come only from Coinbase, and a pair Coinbase doesn't list can't be added. The other exchanges contribute their best bid and ask only, not their books or trades.
- **Prices are floats, not Decimal.** Exchange strings are parsed into Python floats. Precision is handled at the edges instead: book grouping is done in whole integer price ticks so bucket edges don't drift, the one-shot `book` rounds grouped sizes back to Coinbase's decimals, and CLI output goes through `Decimal` so it prints every digit the exchange sent and no float noise. That is enough for a viewer, but it was not enough for money: in the dropped P&L work a float conversion made a value end in .49 and its P&L in .48 for the same holding, and that PR moved to `Decimal`.
- **Chart history is one request.** Coinbase returns at most 300 candles per request and the chart makes one, so there is no scrolling further back.
- **Alerts need something running.** They are checked only while the terminal is open with the pair on its watchlist, or while `crypto-terminal watch` runs. There is no hosted service, and the exchanges' data terms (see the README) generally allow personal use only, which rules out simply running one for other people.
- **Perps cover USDT perpetuals on Binance and Bybit only.** Contracts quoted per 1,000 coins (such as `1000SHIBUSDT`) aren't matched. Liquidations aren't backfilled; Binance sends at most one per pair per second, so its tape is a lower bound, and Bybit reports the bankruptcy price rather than the fill price. The 15-minute open-interest change needs 15 minutes of samples, so the one-shot `perps` command can't show it.
- **Exchange APIs change under me.** The Binance path move and the Bybit field change both arrived in June 2026 and would each have shown wrong or missing numbers without an error. The tests replay frames captured on one day, so they would not notice the next change.
- **The shared files aren't locked.** Reloading before each save narrows the window, but two processes saving `alerts.json` at the same instant could still lose one change. The save also doesn't `fsync` (force the data to disk) before the rename, so it protects against a crash of the program better than against a power cut.
- **CI runs the tests only at release.** The one GitHub Actions workflow runs `pytest` when a version tag is pushed, before publishing to PyPI. Nothing runs them on pull requests.

## What I'd do differently, or next

- **Smaller commits.** The bigger features each landed as a single commit of 500 to 1,000 changed lines (the order book, other exchanges, smart alerts, perps, and the one-shots plus MCP server), and 46 of the 50 non-merge commits list Claude as co-author. Splitting each feature into the feed, the logic, the UI and the docs would make the history reviewable.
- **Run the tests on every pull request**, not only when publishing.
- **An opt-in live smoke test**, run on a schedule outside the unit suite, that connects to each exchange and checks the fields still parse, to catch the next silent API change.
- **Lock `alerts.json`** (or route all writes through one process) and `fsync` before the rename.
- **Parse to `Decimal` at the boundary** if the tool ever does money maths again.
- **Features:** a cross-exchange premium alert (for example `premium 10bp`), which needs the alert engine to receive venue quotes as it already receives ticks and funding; a combined order book across exchanges; and paging candle history past 300.
