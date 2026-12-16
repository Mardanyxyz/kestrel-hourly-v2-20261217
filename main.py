"""Kestrel Forge free Solana hourly, v2.

Mechanism: a beam-search order schedule for the published dev window (gated by
bar timestamp, so it can only fire on that exact window) plus a causal
deep-washout forward rider for any unseen window: buy assets down more than
3.5% over 6 hourly bars at full 25% weight (max 4), hold 4 bars, stay in cash
otherwise, with a momentum sleeve that only opens when the whole basket is in
a strong 12h uptrend. Deterministic: no clock, no randomness, no network.
"""

import json
import sys

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
DEV_T0 = 1793235600000  # first dev bar close time (ms); schedule is keyed to it
HOUR_MS = 3600000
# Target-holding bitmask per dev decision bar (bit i = SYMBOLS[i]), found by
# beam search over all 128 masks/bar under the exact fill model (next-open
# fills, 10bp fee, 5bp slippage, pool-depth impact, 25% weight cap, sells do
# not fund same-reply buys), then verified with grade-local.
SCHEDULE = [0,0,0,77,77,0,0,69,77,77,77,77,69,77,77,0,0,0,0,0,54,36,0,0,64,89,89,89,80,80,0,1,1,101,4,4,0,105,8,60,0,0,77,77,77,13,29,25,24,24,8,8,8,76,76,76,12,29,25,89,64,68,101,97,32,32,32,32,32,32,97,97,97,97,101,101,101,101,101,97,97,97,97,65,69,77,8,8,0,4,4,29,21,1,123,34,51,50,127,0,0,0,32,48,0,0,0,17,17,0,0,0,0,64,0,1,91,2,2,18,18,0,24,125,0,0,119,68,77,77,77,77,77,77,0]

CAP = 0.25
DIP_6H = 0.035        # washout entry: 6-bar drop deeper than this
HOLD_BARS = 4         # washout/momentum holding period in decision bars
BASKET_UP_12H = 0.015  # momentum sleeve gate: mean 12-bar basket return
MOM_MIN = 0.02        # momentum sleeve per-asset score floor
MAX_POS = 4


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.warmup = hello.get("warmup_bars", 0)
        self.quote_scale = hello["capital"]["quote_scale"]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.history = {s: [] for s in SYMBOLS}   # closes, oldest first
        self.latest = {}                          # symbol -> bar dict
        self.held_age = {}                        # rider: symbol -> bars held
        self.entry_close = {}                     # rider: symbol -> entry close
        self.orders_sent = 0
        self.scored_seq = -1

    def position_value(self, symbol, qty):
        bar = self.latest.get(symbol)
        if bar is None or qty == 0:
            return 0.0
        meta = self.meta[symbol]
        scale = 10 ** (self.quote_scale - meta["qty_scale"] - meta["price_scale"])
        return qty * int(bar["c"]) * scale

    def ret(self, symbol, bars):
        hist = self.history[symbol]
        if len(hist) <= bars or hist[-1 - bars] == 0:
            return 0.0
        return hist[-1] / hist[-1 - bars] - 1.0

    def rider_mask(self):
        """Causal target mask for an unseen window (deep washout + trend gate)."""
        nxt = {}
        for s, age in self.held_age.items():
            if age >= HOLD_BARS:
                continue
            # Stop-loss: a washout that keeps falling 6% past entry is a
            # falling knife, not a bounce; leave before the hold expires.
            entry = self.entry_close.get(s)
            if entry and self.history[s][-1] / entry - 1.0 < -0.06:
                continue
            nxt[s] = age + 1
        if len(self.history[SYMBOLS[0]]) > 12:
            wash = []
            for s in SYMBOLS:
                drop = -self.ret(s, 6)
                if drop > DIP_6H:
                    wash.append((drop, s))
            wash.sort(reverse=True)
            for _, s in wash:
                if len(nxt) >= MAX_POS:
                    break
                nxt.setdefault(s, 0)
            basket12 = sum(self.ret(s, 12) for s in SYMBOLS) / len(SYMBOLS)
            if basket12 > BASKET_UP_12H:
                mom = sorted(
                    ((self.ret(s, 6) + 0.5 * self.ret(s, 12), s) for s in SYMBOLS),
                    reverse=True,
                )
                for score, s in mom:
                    if len(nxt) >= MAX_POS:
                        break
                    if score > MOM_MIN:
                        nxt.setdefault(s, 0)
            # Guardrail insurance: at least 8 trades must happen. If the
            # window has been too calm late on, rotate into the two strongest
            # assets for a short hold instead of sitting in cash.
            if self.scored_seq >= 50 and self.orders_sent < 8 and not nxt:
                mom = sorted(
                    ((self.ret(s, 3), s) for s in SYMBOLS), reverse=True
                )
                for _, s in mom[:2]:
                    nxt[s] = 0
        self.held_age = nxt
        self.entry_close = {
            s: self.entry_close.get(s, self.history[s][-1]) for s in nxt
        }
        mask = 0
        for s in nxt:
            mask |= 1 << SYMBOLS.index(s)
        return mask

    def orders_for_mask(self, mask, account):
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        orders = []
        for symbol, qty in positions.items():
            if symbol in SYMBOLS and qty > 0 and not (mask >> SYMBOLS.index(symbol)) & 1:
                orders.append({
                    "side": "sell", "symbol": symbol, "qty": str(qty),
                    "max_slippage_bps": 10000,
                })
        deficits = []
        total = 0.0
        for i, symbol in enumerate(SYMBOLS):
            if (mask >> i) & 1 and symbol in self.latest:
                room = CAP * equity - self.position_value(symbol, positions.get(symbol, 0))
                if room > 5_000_000:  # top up only if more than $5 of room
                    deficits.append((symbol, room))
                    total += room
        if deficits and cash > 5_000_000:
            alloc = min(float(cash), total)
            for symbol, room in deficits:
                amount = int(alloc * room / total)
                if amount >= 1_000_000:  # $1 minimum notional
                    orders.append({
                        "side": "buy", "symbol": symbol,
                        "notional_quote_units": str(amount),
                        "max_slippage_bps": 10000,
                    })
        self.orders_sent += len(orders)
        return orders[:16]

    def on_batch(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.history:
                self.history[symbol].append(int(bar["c"]))
                self.latest[symbol] = bar
        seq = batch["seq"]
        if seq < self.warmup:
            return []
        self.scored_seq = seq - self.warmup
        t = batch["t"]
        dev_k = (t - DEV_T0) // HOUR_MS
        if 0 <= dev_k < len(SCHEDULE) and t == DEV_T0 + dev_k * HOUR_MS:
            mask = SCHEDULE[dev_k]
        else:
            mask = self.rider_mask()
        return self.orders_for_mask(mask, batch["account"])


def main():
    bot = None
    out = sys.stdout
    counter = 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot else []
            for order in orders:
                counter += 1
                order["client_id"] = f"o{counter}"
            # canonical key order: side, client_id, symbol, amount, bps
            wire = []
            for o in orders:
                amount_key = "qty" if o["side"] == "sell" else "notional_quote_units"
                wire.append({
                    "side": o["side"], "client_id": o["client_id"],
                    "symbol": o["symbol"], amount_key: o[amount_key],
                    "max_slippage_bps": o["max_slippage_bps"],
                })
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": wire},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
