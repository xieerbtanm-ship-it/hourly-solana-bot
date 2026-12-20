# Hourly Solana Trading Bot

[![make.fun bounty](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/xieerbtanm-ship-it/hourly-solana-bot/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/xieerbtanm-ship-it/hourly-solana-bot/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard)

An entry for the [Hourly Solana Trading Bot Sprint](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b)
on make.fun: a paper-trading bot that speaks the `agent-fun/bars-replay/v1`
line protocol over stdin/stdout and trades $10,000 of paper money across
seven Solana assets (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF) on
hourly bars. Nothing is traded for real.

## Strategy

Cross-sectional, volatility-aware momentum with a market-breadth exposure
dial:

- **Scoring** — each symbol is scored from its own hourly closes: a blend of
  6h and 24h log returns divided by recent realised volatility, plus a
  small bonus/penalty for trading above/below its slow EMA. Dividing by
  volatility stops the wildest memecoin from dominating the book just
  because it moves the most.
- **Selection** — only symbols clearing a positive score threshold are
  held, at most four at a time, with target weights proportional to score
  and capped safely under the competition's 25% per-symbol weight cap.
- **Exposure** — total invested share follows breadth (the fraction of the
  universe above its slow EMA), scaling from a low floor in a broad
  sell-off to near-fully-invested in a broad advance, since the bar to
  beat is equal-weight buy-and-hold.
- **Turnover control** — positions are only adjusted when several percent
  of equity away from target and a per-symbol cooldown has passed, so the
  10 bps fee plus slippage does not eat the edge. A hard exit cuts a
  holding that is deep underwater versus cost while its score is negative.
- **Cold start** — with no price history yet, the bot seeds a
  half-invested equal-weight basket of the most liquid names, then lets
  the momentum rules take over as bars arrive.
- **Safety** — buys are sized against cash actually on hand (sell proceeds
  only fund later bars), respect the weight/position/order caps and the
  minimum notional, are shrunk when modelled pool impact is high, and any
  malformed input degrades to "no orders" for that bar instead of a crash.
  Decisions are deterministic functions of the bars seen so far.

## Run it

Python 3, standard library only — everything the entry runs is in this
repository (`main.py` implements the wire protocol directly).

```sh
python3 main.py
```

It reads one JSON line at a time from stdin (`hello`, then a `batch` of
hourly bars per step, then `done`) and writes exactly one reply line per
batch to stdout, echoing the batch `seq`:

```json
{"type":"reply","seq":0,"orders":[{"side":"buy","client_id":"o1","symbol":"SOL","notional_quote_units":"1300000000","max_slippage_bps":250}]}
```

## License

MIT — see [LICENSE](LICENSE).
