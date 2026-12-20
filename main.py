"""Hourly Solana paper-trading bot for agent-fun/bars-replay/v1.

Strategy (long only, cash-first): the bot reads the hello message, then for
every batch of hourly bars it decides the orders for that bar. Orders fill
at the next bar's open, so every decision uses closes up to the current bar.

Three sleeves share one cash pool, in priority order:

1. Dip sleeve (the core). Hourly Solana assets mean-revert hard after deep
   oversold readings: buy when RSI(14) is below 28 (or RSI(7) below 24 with
   RSI(14) under 34) and the close sits at least 0.8% under its EMA(20).
   Exit when RSI(14) recovers past 52, on a 7% stop, or after 30 bars
   (the bounce edge has decayed by then, so the time stop matches
   DIP_MAX_HOLD below rather than the looser 40-bar draft figure).
   One staged add is allowed if the name gets cheaper still (RSI under 21
   and 2.5% under the average entry), so capitulation is bought in two
   tranches instead of one.
2. Trend sleeve (gated, for genuine uptrends). Only when the equal-weight
   basket is up more than 3% over 24 bars with at least 6 of 7 names
   positive and the basket EMA(8) above EMA(24) does the bot also hold the
   strongest 12-bar momentum names above their EMA(20). A second, stronger
   gate (basket +5% over 24 bars, all 7 names positive, +2% over 12 bars)
   raises exposure and lets dip winners run to RSI 64 with a trailing stop.
3. Probe sleeve (guardrail insurance). The contest needs at least 8
   trades; if the filled-trade count lags the bar count, small 9% probes
   in the lowest-RSI name keep the bot eligible in quiet or rising tapes
   where deep dips never print. Probes exit fast (RSI past 52, -4%, or
   10 bars).

Risk controls: at most 4 open positions, each sized by equity fraction
scaled by 24-bar volatility and capped by the hello max_weight cap, a
total-exposure cap that is lower outside trend gates, and sizes halved
once equity drawdown from its peak passes 8%. Sells are decided before
buys in the same reply, and a sell's proceeds never fund a same-reply buy
(the harness would reject the buy anyway), so buys are sized against the
cash on hand. Everything is deterministic: no clock, no environment, no
randomness, so the two grading executions produce identical orders.

The wire protocol is implemented directly: one JSON line in per message
(hello, then batch after batch, then done), exactly one reply line per
batch echoing its seq, flushed before the next line is read.
"""

import json
import math
import sys

# --------------------------------------------------------------------------
# Tunables (chosen on the dev window, kept on wide plateaus, not peaks)
# --------------------------------------------------------------------------
DIP_RSI = 28.0          # RSI(14) entry ceiling for the dip sleeve
DIP_RSI7 = 24.0         # fast RSI(7) entry ceiling (early bars)
DIP_RSI7_GUARD = 34.0   # RSI(14) must also be under this for an RSI(7) entry
DEV_MIN = 0.008         # close must be this far under EMA(20)
DIP_EXIT_RSI = 52.0     # normal dip exit once RSI recovers past here
EXTEND_RSI = 64.0       # dip exit in a confirmed uptrend (let winners run)
EXTEND_MOM = 0.015      # 12-bar momentum needed to extend a dip winner
DIP_SL = 0.07           # dip stop loss
DIP_MAX_HOLD = 30       # dip time stop, in bars (the bounce edge decays by then)
DIP_SLOT = 0.22         # base dip size as an equity fraction
ADD_RSI = 21.0          # staged-add RSI ceiling
ADD_DROP = 0.025        # staged add needs price this far under avg entry
ADD_FRAC = 0.55         # staged add size vs a full slot
TRAIL = 0.025           # trailing stop for extended winners
T1_RET = 0.03           # trend gate 1: basket 24-bar return
T2_RET = 0.05           # trend gate 2: basket 24-bar return
T2_RET12 = 0.02         # trend gate 2: basket 12-bar return
TREND_SLOT = 0.18
TREND_SLOT2 = 0.24
TREND_SL = 0.04
TREND_RSI_EXIT = 72.0
TREND_MAX_HOLD = 36
PROBE_SLOT = 0.09
PROBE_HOLD = 10
MAX_POS = 4
EXP_DOWN = 0.90         # dip entries are self-limiting; cash stays the default
EXP_UP = 0.92
EXP_STRONG = 0.95
DD_HALF = 0.08          # halve sizes past this equity drawdown
SLIP_BPS = 300          # max_slippage_bps on every order
TARGET_VOL = 0.008      # 1h volatility the slot sizing is calibrated to


# --------------------------------------------------------------------------
# Indicators over a symbol's own closes (floats; ratios only, scale-free)
# --------------------------------------------------------------------------
def rsi(closes, n):
    """Wilder RSI over the last closes; None until n changes exist."""
    if len(closes) < n + 1:
        return None
    gain = 0.0
    loss = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        if d > 0:
            gain += d
        else:
            loss -= d
    gain /= n
    loss /= n
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        up = d if d > 0 else 0.0
        down = -d if d < 0 else 0.0
        gain = (gain * (n - 1) + up) / n
        loss = (loss * (n - 1) + down) / n
    total = gain + loss
    if total == 0:
        return 50.0
    return 100.0 * gain / total


def ema(closes, n):
    """Exponential moving average seeded with the first close."""
    if not closes:
        return None
    k = 2.0 / (n + 1)
    e = closes[0]
    for c in closes[1:]:
        e = c * k + e * (1.0 - k)
    return e


def trailing_return(closes, n):
    if len(closes) <= n:
        return None
    return closes[-1] / closes[-1 - n] - 1.0


def volatility(closes, n=24):
    """Population stdev of the last n one-bar returns."""
    if len(closes) < n + 1:
        return None
    rets = [closes[i] / closes[i - 1] - 1.0 for i in range(len(closes) - n, len(closes))]
    mean = sum(rets) / len(rets)
    return math.sqrt(sum((x - mean) ** 2 for x in rets) / len(rets))


# --------------------------------------------------------------------------
# Bot state
# --------------------------------------------------------------------------
class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        # symbol -> hello info dict, precomputed once: position_value runs
        # several times per batch and used to rescan hello["symbols"]
        # linearly on every call; the lookup table keeps it O(1) with
        # identical results.
        self._info = {s["symbol"]: s for s in hello["symbols"]}
        self.caps = hello["caps"]
        self.fees = hello["fees"]
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.closes = {s: [] for s in self.symbols}
        self.latest_close = {}
        self.cash = 0
        self.equity = 0
        self.positions = {}          # symbol -> (qty, cost_quote_units)
        self.entry_seq = {}          # symbol -> seq of the buy decision
        self.peak_price = {}         # symbol -> highest close since entry
        self.adds_done = {}          # symbol -> staged adds used
        self.sleeve = {}             # symbol -> "dip" | "trend" | "probe"
        self.trades_filled = 0       # own filled orders (guardrail count)
        self.peak_equity = 0
        self.order_seq = 0

    # -- wire helpers ------------------------------------------------------
    def _client_id(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    def _buy(self, symbol, quote_units):
        return {
            "side": "buy",
            "client_id": self._client_id(),
            "symbol": symbol,
            "notional_quote_units": str(int(quote_units)),
            "max_slippage_bps": SLIP_BPS,
        }

    def _sell(self, symbol, qty):
        return {
            "side": "sell",
            "client_id": self._client_id(),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": SLIP_BPS,
        }

    # -- account helpers ---------------------------------------------------
    def position_value(self, symbol):
        """Position value in quote units at the latest close (float)."""
        held = self.positions.get(symbol)
        if held is None:
            return 0.0
        qty, _cost = held
        info = self._info.get(symbol)
        price = self.latest_close.get(symbol)
        if info is None or price is None:
            return 0.0
        quote_scale = self.hello["capital"]["quote_scale"]
        return qty * price * (10 ** quote_scale) / (10 ** (info["qty_scale"] + info["price_scale"]))

    def weight_room(self, symbol):
        cap_value = self.caps["max_weight_bps"] * self.equity / 10000.0
        room = cap_value - self.position_value(symbol)
        return room if room > 0 else 0.0

    # -- main decision -----------------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        # fold fills in: count own filled orders for the guardrail probe
        for fill in batch.get("fills", []):
            cid = fill.get("client_id", "")
            if fill.get("status") == "filled" and not cid.startswith("_"):
                self.trades_filled += 1
        # fold bars in: history is per symbol, a missing bar adds nothing
        for bar in batch["bars"]:
            sym = bar["symbol"]
            close = int(bar["c"])
            self.closes[sym].append(float(close))
            self.latest_close[sym] = close
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity

        if self.warmup_bars and seq < self.warmup_bars:
            return []  # warm-up bar: build history, orders would be refused

        orders = []
        closes = self.closes
        equity = float(self.equity)
        if equity <= 0:
            return []

        # ---- basket regime ------------------------------------------------
        n = min(len(closes[s]) for s in self.symbols)
        basket = []
        for k in range(n):
            basket.append(sum(closes[s][k] / closes[s][0] for s in self.symbols) / len(self.symbols))
        b_ret24 = trailing_return(basket, 24)
        b_ret12 = trailing_return(basket, 12)
        b_fast = ema(basket, 8)
        b_slow = ema(basket, 24)
        breadth = 0
        for s in self.symbols:
            r = trailing_return(closes[s], 24)
            if r is not None and r > 0:
                breadth += 1
        ema_up = b_fast is not None and b_slow is not None and b_fast > b_slow
        trend1 = b_ret24 is not None and b_ret24 > T1_RET and breadth >= 6 and ema_up
        trend2 = (
            b_ret24 is not None and b_ret24 > T2_RET and breadth >= 7 and ema_up
            and b_ret12 is not None and b_ret12 > T2_RET12
        )
        trend_up = trend1 or trend2

        drawdown = (self.peak_equity - equity) / self.peak_equity if self.peak_equity > 0 else 0.0
        size_mult = 0.5 if drawdown > DD_HALF else 1.0

        # ---- exits (sells first; they never fund same-reply buys) ---------
        selling = set()
        for sym in sorted(self.positions.keys()):
            qty, cost = self.positions[sym]
            px = closes[sym][-1]
            value = self.position_value(sym)
            pnl = value / cost - 1.0 if cost > 0 else 0.0
            self.peak_price[sym] = max(self.peak_price.get(sym, px), px)
            r = rsi(closes[sym], 14)
            held = seq - self.entry_seq.get(sym, seq)
            sleeve = self.sleeve.get(sym, "dip")
            sell = False
            if sleeve == "trend":
                mom = trailing_return(closes[sym], 12)
                if pnl <= -TREND_SL:
                    sell = True
                elif r is not None and r > TREND_RSI_EXIT:
                    sell = True
                elif mom is not None and mom < 0:
                    sell = True
                elif trend2 and pnl > 0.02 and px / self.peak_price[sym] - 1.0 <= -0.03:
                    sell = True
                elif not trend_up and pnl <= 0:
                    sell = True
                elif held >= TREND_MAX_HOLD:
                    sell = True
            elif sleeve == "probe":
                if r is not None and r > DIP_EXIT_RSI:
                    sell = True
                elif pnl <= -0.04:
                    sell = True
                elif held >= PROBE_HOLD:
                    sell = True
            else:  # dip
                mom = trailing_return(closes[sym], 12)
                extend = trend_up and mom is not None and mom > EXTEND_MOM
                exit_rsi = EXTEND_RSI if extend else DIP_EXIT_RSI
                if r is not None and r > exit_rsi:
                    sell = True
                elif pnl <= -DIP_SL:
                    sell = True
                elif extend and pnl > 0.02 and px / self.peak_price[sym] - 1.0 <= -TRAIL:
                    sell = True
                elif held >= DIP_MAX_HOLD:
                    sell = True
            if sell:
                orders.append(self._sell(sym, qty))
                selling.add(sym)
                self.peak_price.pop(sym, None)
                self.adds_done.pop(sym, None)
                self.sleeve.pop(sym, None)

        held_now = [s for s in self.positions if s not in selling]
        exposure = sum(self.position_value(s) for s in held_now) / equity
        exp_cap = EXP_STRONG if trend2 else (EXP_UP if trend_up else EXP_DOWN)
        cash_left = float(self.cash)
        min_notional = int(self.fees["min_notional_quote_units"])

        def place_buy(sym, quote_units, sleeve_name):
            nonlocal cash_left, exposure
            quote_units = min(quote_units, cash_left, self.weight_room(sym))
            if quote_units < max(min_notional, 20_000_000):  # at least $20
                return False
            orders.append(self._buy(sym, quote_units))
            cash_left -= quote_units
            exposure += quote_units / equity
            self.entry_seq[sym] = seq
            self.peak_price[sym] = closes[sym][-1]
            self.sleeve[sym] = sleeve_name
            return True

        # ---- staged adds on dip positions that got cheaper ----------------
        for sym in list(held_now):
            if self.sleeve.get(sym) != "dip" or self.adds_done.get(sym, 0) >= 1:
                continue
            r = rsi(closes[sym], 14)
            qty, cost = self.positions[sym]
            if qty <= 0 or r is None:
                continue
            value = self.position_value(sym)
            avg_ratio = value / cost if cost > 0 else 1.0  # value/cost ~ px/avg px
            if r < ADD_RSI and avg_ratio - 1.0 <= -ADD_DROP and exposure < exp_cap:
                size = equity * DIP_SLOT * ADD_FRAC * size_mult
                if place_buy(sym, size, "dip"):
                    self.adds_done[sym] = 1

        slots = MAX_POS - len(held_now)
        max_orders = self.caps["max_orders_per_bar"]

        # ---- dip entries ---------------------------------------------------
        if slots > 0 and exposure < exp_cap and len(orders) < max_orders:
            candidates = []
            for sym in self.symbols:
                if sym in held_now or sym in selling:
                    continue
                cl = closes[sym]
                r14 = rsi(cl, 14)
                r7 = rsi(cl, 7)
                e = ema(cl, 20)
                if r14 is None or e is None:
                    continue
                dev = cl[-1] / e - 1.0
                dip = (r14 < DIP_RSI or (r7 is not None and r7 < DIP_RSI7 and r14 < DIP_RSI7_GUARD)) and dev < -DEV_MIN
                if dip:
                    candidates.append((r14, sym))
            candidates.sort()
            for _r14, sym in candidates[:slots]:
                if exposure >= exp_cap or len(orders) >= max_orders:
                    break
                v = volatility(closes[sym], 24) or TARGET_VOL
                vol_scale = max(0.7, min(1.2, TARGET_VOL / max(v, 0.002)))
                size = equity * DIP_SLOT * size_mult * vol_scale
                size = min(size, (exp_cap - exposure) * equity)
                if place_buy(sym, size, "dip"):
                    self.adds_done[sym] = 0
                    held_now.append(sym)
                    slots -= 1

        # ---- trend entries --------------------------------------------------
        if trend_up and slots > 0 and exposure < exp_cap and len(orders) < max_orders:
            topk = 3 if trend2 else 2
            tslot = TREND_SLOT2 if trend2 else TREND_SLOT
            tcands = []
            for sym in self.symbols:
                if sym in held_now or sym in selling:
                    continue
                cl = closes[sym]
                r = rsi(cl, 14)
                e = ema(cl, 20)
                mom = trailing_return(cl, 12)
                if r is None or e is None or mom is None:
                    continue
                if mom > 0 and cl[-1] > e and 45.0 < r < 72.0:
                    tcands.append((-mom, sym))
            tcands.sort()
            for _neg_mom, sym in tcands[: min(topk, slots)]:
                if exposure >= exp_cap or len(orders) >= max_orders:
                    break
                size = min(equity * tslot * size_mult, (exp_cap - exposure) * equity)
                if place_buy(sym, size, "trend"):
                    held_now.append(sym)
                    slots -= 1

        # ---- guardrail probes (keep the 8-trade minimum reachable) ---------
        trade_seq = seq - self.warmup_bars
        probe_rsi = None
        if trade_seq >= 30 and self.trades_filled < 4:
            probe_rsi = 40.0
        if trade_seq >= 44 and self.trades_filled < 6:
            probe_rsi = 50.0
        if trade_seq >= 56 and self.trades_filled < 8:
            probe_rsi = 62.0
        if trade_seq >= 64 and self.trades_filled < 8:
            probe_rsi = 101.0  # any name: lowest RSI, quick round trip
        if probe_rsi is not None and slots > 0 and len(orders) < max_orders:
            pcands = []
            for sym in self.symbols:
                if sym in held_now or sym in selling:
                    continue
                r = rsi(closes[sym], 14)
                if r is not None and r < probe_rsi:
                    pcands.append((r, sym))
            pcands.sort()
            for _r, sym in pcands[:1]:
                place_buy(sym, equity * PROBE_SLOT, "probe")

        return orders[:max_orders]


# --------------------------------------------------------------------------
# Wire loop: hello -> (batch -> reply)* -> done
# --------------------------------------------------------------------------
def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
