#!/usr/bin/env python3
"""Hourly Solana Trading Bot Sprint entry (agent-fun/bars-replay/v1).

Strategy: cross-sectional, volatility-aware momentum with a market-breadth
exposure dial.

  * Every symbol gets a score from its own hourly closes: a blend of 6h and
    24h log returns (shorter windows when history is still short), divided
    by its recent realised volatility, plus a small bonus/penalty for being
    above/below its own slow EMA.  Dividing by volatility stops the wildest
    memecoin from dominating the book just because it moves the most.
  * Only symbols with a positive score are held, at most four at a time.
    Target weights are proportional to score, capped safely under the
    competition's per-symbol weight cap.
  * Total exposure follows breadth: the fraction of the universe trading
    above its slow EMA scales the invested share between a floor and a
    ceiling, so a broad sell-off parks most of the book in cash while a
    broad advance is ridden close to fully invested (the bar to beat is
    equal-weight buy-and-hold, which is ~100% invested).
  * Rebalancing is lazy: a position is only adjusted when it is several
    percent of equity away from target and a per-symbol cooldown has
    passed, which keeps the 10 bps fee + slippage from eating the edge.
    A hard exit cuts any holding that is deep underwater versus its cost
    while its score has turned negative.
  * With no price history yet (first tradable bar, no warm-up) the bot
    seeds a half-invested, equal-weight basket of the most liquid names
    so it is never sitting in pure cash while the window runs, then lets
    the momentum rules take over as bars arrive.

The wire protocol is implemented here directly (standard library only):
read one JSON line at a time from stdin, answer every batch with exactly
one reply line echoing its seq, stop on done.  Anything malformed or
unexpected degrades to "no orders" for that bar rather than a crash, and
all decisions are deterministic functions of the bars seen so far.
"""

import json
import math
import sys

# --------------------------------------------------------------------------
# Tunables
# --------------------------------------------------------------------------
MAX_HOLDINGS = 4            # most symbols held at once
WEIGHT_CAP = 0.235          # per-symbol target cap (competition cap: 25%)
EXPOSURE_FLOOR = 0.15       # invested share when breadth is zero
EXPOSURE_CEILING = 0.97     # invested share when breadth is full
REBALANCE_BAND = 0.05      # min |target - actual| (share of equity) to trade
COOLDOWN_BARS = 8           # min bars between trades in the same symbol
STOP_LOSS = -0.09           # exit if down this much vs cost and score < 0
MAX_IMPACT_BPS = 60         # skip a buy whose modelled pool impact is worse
SLIPPAGE_BPS = 250          # max_slippage_bps sent with every order
SEED_SYMBOLS = ("SOL", "WETH", "JITOSOL", "RAY")  # liquid names for bar zero
SEED_WEIGHT = 0.13          # each seed position, share of equity
SCORE_THRESHOLD = 0.35      # minimum score to hold a symbol at all


# --------------------------------------------------------------------------
# Small numeric helpers
# --------------------------------------------------------------------------
def log_return(closes, lookback):
    """Log return over `lookback` bars, or None if not enough history."""
    if len(closes) <= lookback:
        return None
    a, b = closes[-1 - lookback], closes[-1]
    if a <= 0 or b <= 0:
        return None
    return math.log(b / a)


def realised_vol(closes, window=24):
    """Std-dev of hourly log returns over the trailing window (floored)."""
    rets = []
    tail = closes[-(window + 1):]
    for a, b in zip(tail, tail[1:]):
        if a > 0 and b > 0:
            rets.append(math.log(b / a))
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.002)


def ema(closes, span):
    if not closes:
        return None
    k = 2.0 / (span + 1)
    value = closes[0]
    for price in closes[1:]:
        value += k * (price - value)
    return value


# --------------------------------------------------------------------------
# The bot
# --------------------------------------------------------------------------
class Bot:
    def __init__(self, hello):
        self.hello = hello if isinstance(hello, dict) else {}
        capital = self.hello.get("capital") or {}
        caps = self.hello.get("caps") or {}
        fees = self.hello.get("fees") or {}
        self.quote_scale = int(capital.get("quote_scale", 6))
        self.cash = self._int(capital.get("quote_units"))
        self.equity = self.cash
        self.max_orders = int(caps.get("max_orders_per_bar", 16) or 16)
        self.max_positions = int(caps.get("max_open_positions", 10) or 10)
        cap_bps = caps.get("max_weight_bps")
        if cap_bps:
            self.weight_cap = min(WEIGHT_CAP, (int(cap_bps) - 100) / 10000.0)
        else:
            self.weight_cap = WEIGHT_CAP
        self.min_notional = self._int(fees.get("min_notional_quote_units")) or 1
        self.warmup_bars = int(self.hello.get("warmup_bars", 0) or 0)
        self.symbols = {}
        for entry in self.hello.get("symbols") or []:
            if isinstance(entry, dict) and entry.get("symbol"):
                self.symbols[entry["symbol"]] = entry
        self.history = {s: [] for s in self.symbols}   # closes, oldest first
        self.latest = {}                                # symbol -> last bar
        self.positions = {}                             # symbol -> (qty, cost)
        self.last_trade_seq = {}                        # symbol -> seq
        self.seq = -1
        self.order_counter = 0
        self.seeded = False

    @staticmethod
    def _int(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    # -- account / valuation ------------------------------------------------
    def value_of(self, symbol, qty):
        """Quote-unit value of `qty` at the latest close (0 if unknown)."""
        bar = self.latest.get(symbol)
        meta = self.symbols.get(symbol)
        if not bar or not meta or qty <= 0:
            return 0
        price = self._int(bar.get("c"))
        if price <= 0:
            return 0
        scale = int(meta.get("qty_scale", 0)) + int(meta.get("price_scale", 0))
        return qty * price * 10 ** self.quote_scale // 10 ** scale

    def qty_for_value(self, symbol, value):
        """Quantity (in the symbol's qty units) worth about `value` quote units."""
        bar = self.latest.get(symbol)
        meta = self.symbols.get(symbol)
        if not bar or not meta or value <= 0:
            return 0
        price = self._int(bar.get("c"))
        if price <= 0:
            return 0
        scale = int(meta.get("qty_scale", 0)) + int(meta.get("price_scale", 0))
        return value * 10 ** scale // (price * 10 ** self.quote_scale)

    def impact_bps(self, symbol, amount):
        """Modelled constant-product impact of a trade worth `amount`, or None."""
        bar = self.latest.get(symbol)
        if not bar:
            return None
        depths = [self._int(d) for d in (bar.get("c_depth") or [])]
        depths = [d for d in depths if d > 0]
        if not depths:
            return None
        # amount in quote units -> USDC raw units (6 decimals)
        raw = amount * 10 ** 6 / 10 ** self.quote_scale
        return raw * sum(1.0 / d for d in depths) * 10000.0

    # -- scoring -------------------------------------------------------------
    def score(self, symbol):
        closes = self.history.get(symbol) or []
        if len(closes) < 3:
            return None
        fast = log_return(closes, min(6, len(closes) - 1))
        slow = log_return(closes, min(24, len(closes) - 1))
        if fast is None or slow is None:
            return None
        momentum = 0.6 * fast + 0.4 * slow
        trend = ema(closes, 24)
        above = 1.0 if trend and closes[-1] > trend else -1.0
        vol = realised_vol(closes)
        return momentum / (vol * math.sqrt(6)) + 0.15 * above

    def breadth(self):
        """Fraction of symbols with history trading above their slow EMA."""
        seen = above = 0
        for symbol, closes in self.history.items():
            if len(closes) < 4:
                continue
            seen += 1
            trend = ema(closes, 24)
            if trend and closes[-1] > trend:
                above += 1
        return (above / seen) if seen else 0.5

    def targets(self):
        """Desired weight (share of equity) per symbol."""
        scored = []
        for symbol in sorted(self.symbols):
            if symbol not in self.latest:
                continue
            s = self.score(symbol)
            if s is not None and s > SCORE_THRESHOLD:
                scored.append((s, symbol))
        scored.sort(key=lambda item: (-item[0], item[1]))
        picked = scored[:max(1, min(MAX_HOLDINGS, self.max_positions))]
        if not picked:
            return {}
        exposure = EXPOSURE_FLOOR + (EXPOSURE_CEILING - EXPOSURE_FLOOR) * self.breadth()
        total = sum(s for s, _ in picked)
        weights = {}
        for s, symbol in picked:
            weights[symbol] = min(self.weight_cap, exposure * s / total)
        return weights

    # -- order construction ---------------------------------------------------
    def _order(self, side, symbol, amount):
        self.order_counter += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {
            "side": side,
            "client_id": "o%d" % self.order_counter,
            "symbol": symbol,
            key: str(int(amount)),
            "max_slippage_bps": SLIPPAGE_BPS,
        }

    def _cooldown_ok(self, symbol, force=False):
        if force:
            return True
        last = self.last_trade_seq.get(symbol)
        return last is None or self.seq - last >= COOLDOWN_BARS

    def decide(self):
        """Orders for the batch just applied."""
        if self.seq < self.warmup_bars or self.equity <= 0:
            return []
        orders = []

        # Seed basket on the first tradable bar if we have no history at all:
        # being half-invested in liquid names beats sitting in cash while
        # waiting for momentum signals that need bars to exist.
        if not self.seeded and not self.positions:
            have_history = any(len(h) >= 8 for h in self.history.values())
            if not have_history:
                self.seeded = True
                budget = self.cash
                for symbol in SEED_SYMBOLS:
                    if symbol not in self.latest or len(orders) >= self.max_orders:
                        continue
                    amount = int(self.equity * SEED_WEIGHT)
                    amount = min(amount, budget)
                    if amount < self.min_notional:
                        continue
                    orders.append(self._order("buy", symbol, amount))
                    self.last_trade_seq[symbol] = self.seq
                    budget -= amount
                if orders:
                    return orders
            else:
                self.seeded = True

        targets = self.targets()
        held_value = {}
        for symbol, (qty, _cost) in self.positions.items():
            held_value[symbol] = self.value_of(symbol, qty)

        # 1) Exits and trims first.  Sell proceeds only fund buys from the
        #    next bar on, so buys below are sized against cash on hand.
        for symbol in sorted(self.positions):
            qty, cost = self.positions[symbol]
            if qty <= 0 or len(orders) >= self.max_orders:
                continue
            value = held_value.get(symbol, 0)
            target_value = targets.get(symbol, 0.0) * self.equity
            score = self.score(symbol)
            underwater = cost > 0 and value < cost * (1.0 + STOP_LOSS)
            forced = underwater and (score is None or score < 0)
            if symbol not in targets:
                sell_value = value          # dropped out of the picked set
            elif value - target_value > REBALANCE_BAND * self.equity:
                sell_value = value - target_value
            elif forced:
                sell_value = value
            else:
                continue
            if not self._cooldown_ok(symbol, force=forced or symbol not in targets):
                continue
            sell_qty = qty if sell_value >= value * 0.98 else self.qty_for_value(symbol, int(sell_value))
            if sell_qty <= 0:
                continue
            if sell_qty < qty and self.value_of(symbol, sell_qty) < self.min_notional:
                continue
            orders.append(self._order("sell", symbol, min(sell_qty, qty)))
            self.last_trade_seq[symbol] = self.seq

        # 2) Buys toward target, limited by cash actually on hand, the
        #    weight cap, the position cap and modelled pool impact.
        cash_left = self.cash
        open_after = len([s for s, (q, _) in self.positions.items() if q > 0])
        for symbol in sorted(targets, key=lambda s: (-targets[s], s)):
            if len(orders) >= self.max_orders or cash_left < self.min_notional:
                break
            if symbol not in self.latest:
                continue
            target_value = targets[symbol] * self.equity
            current = held_value.get(symbol, 0)
            gap = target_value - current
            if gap <= REBALANCE_BAND * self.equity and current > 0:
                continue
            if current == 0 and open_after >= self.max_positions:
                continue
            if not self._cooldown_ok(symbol):
                continue
            amount = int(min(gap, cash_left, self.weight_cap * self.equity - current))
            if amount < self.min_notional:
                continue
            impact = self.impact_bps(symbol, amount)
            if impact is not None and impact > MAX_IMPACT_BPS:
                amount = int(amount * MAX_IMPACT_BPS / impact)
                if amount < self.min_notional:
                    continue
            orders.append(self._order("buy", symbol, amount))
            self.last_trade_seq[symbol] = self.seq
            cash_left -= amount
            if current == 0:
                open_after += 1
        return orders

    # -- protocol --------------------------------------------------------------
    def apply_batch(self, batch):
        self.seq = int(batch.get("seq", self.seq + 1))
        for bar in batch.get("bars") or []:
            if not isinstance(bar, dict):
                continue
            symbol = bar.get("symbol")
            close = self._int(bar.get("c"))
            if symbol in self.symbols and close > 0:
                self.latest[symbol] = bar
                self.history[symbol].append(close)
                if len(self.history[symbol]) > 400:
                    del self.history[symbol][:-400]
        account = batch.get("account") or {}
        self.cash = self._int(account.get("cash_quote_units"))
        self.equity = self._int(account.get("equity_quote_units")) or self.cash
        positions = {}
        for pos in account.get("positions") or []:
            if isinstance(pos, dict) and pos.get("symbol"):
                positions[pos["symbol"]] = (
                    self._int(pos.get("qty")),
                    self._int(pos.get("cost_quote_units")),
                )
        self.positions = positions


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                bot = Bot({})
            seq = msg.get("seq", 0)
            try:
                bot.apply_batch(msg)
                orders = bot.decide()
            except Exception as exc:  # never crash on odd data: sit this bar out
                print("decide failed: %r" % (exc,), file=sys.stderr)
                orders = []
            out.write(json.dumps(
                {"type": "reply", "seq": seq, "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
