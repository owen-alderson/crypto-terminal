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

