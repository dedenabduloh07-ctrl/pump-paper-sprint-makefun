"""Pump.fun paper sprint bot: survivor momentum scalp.

Design:
- Watch every bonding curve the harness shows us.  For each mint keep a
  short price/volume history keyed by slot, derived only from the batch
  events, so two executions of the same window agree byte for byte.
- Enter only a survivor coin that is already moving: at least 8 SOL of
  real reserves (most launches die before that; the 1%-of-reserve size
  cap then still allows a meaningful stake),
  price up over the recent window but not yet parabolic from first
  sight, and recent buy volume clearly beating sell volume.
- One round trip per mint, at most five open positions, stake capped
  by the harness size cap and by a fixed fraction of starting capital.
  That spreads the book over far more than the 20 distinct mints the
  guardrail asks for, each buy well above the 0.01 SOL minimum.
- Exit fast: take profit, hard stop, trailing stop after a real pop,
  or a time stop so a dead coin never squats in a slot.  Fees are
  about 1.25% a side, so exits are set well clear of that round trip.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Entry filters
MIN_REAL_SOL = 8.0          # curve must hold at least this much real SOL
MAX_REAL_SOL = 85.0         # past this the easy multiple is usually gone
MIN_AGE_SLOTS = 15          # let the first sniper burst settle
MAX_AGE_SLOTS = 20000        # ~27 minutes at 0.4s a slot
MIN_TRADES = 25
MOMENTUM_WINDOW = 120       # slots to measure the recent move over
MIN_MOMENTUM = 0.03         # price up at least 8% over the window
MAX_FROM_FIRST = 3.0        # but not more than +300% from first sight
MIN_BUY_SHARE = 0.55        # buys must dominate recent volume

# Sizing
MAX_STAKE_SOL = 0.10
MIN_STAKE_SOL = 0.015

# Exits, as price ratios versus the entry mark
TAKE_PROFIT = 1.18
STOP_LOSS = 0.94
TRAIL_ARM = 1.12           # trailing stop arms after +15%
TRAIL_GIVEBACK = 0.94      # sell if price falls to 92% of the peak
MAX_HOLD_SLOTS = 1000
FADE_SLOTS = 400           # below entry after this long: cut it

MAX_ROUND_TRIPS = 36   # enough for the 20-mint guardrail, capped fee drag
BUY_SLIPPAGE_BPS = 3000
SELL_SLIPPAGE_BPS = 3000


class Watch:
    """Per-mint history built purely from batch events."""

    __slots__ = ("first_price", "created_slot", "history", "trades")

    def __init__(self, price, slot):
        self.first_price = price
        self.created_slot = slot
        self.history = deque()   # (slot, price, buy_lamports, sell_lamports)
        self.trades = 0


watches = {}
traded = set()        # mints we have already bought once
entry_mark = {}       # mint -> (slot, price, peak_price)
selling = set()       # mints with a sell already sent
filled = set()        # mints whose buy fill we have actually seen held


def curve_price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def note_events(state, batch):
    for e in batch["events"]:
        mint = e["mint"]
        curve = state.curves.get(mint)
        price = curve_price(curve)
        if price is None:
            continue
        w = watches.get(mint)
        if w is None:
            created = curve.created_slot if curve.created_slot is not None else e["slot"]
            w = Watch(price, created)
            watches[mint] = w
        if e["event"] == "TradeEvent":
            w.trades += 1
            amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            buy = amount if e.get("is_buy") else 0
            sell = 0 if e.get("is_buy") else amount
            w.history.append((e["slot"], price, buy, sell))
            while w.history and e["slot"] - w.history[0][0] > MOMENTUM_WINDOW * 2:
                w.history.popleft()


def recent_stats(w, slot):
    """Price change and buy share over the momentum window."""
    past_price = None
    buys = sells = 0
    for s, price, buy, sell in w.history:
        if slot - s >= MOMENTUM_WINDOW:
            past_price = price
        if slot - s <= MOMENTUM_WINDOW:
            buys += buy
            sells += sell
    return past_price, buys, sells


def should_enter(state, mint, slot):
    
    if mint in traded or mint in state.positions or len(traded) >= MAX_ROUND_TRIPS:
        return False
    curve = state.curves.get(mint)
    w = watches.get(mint)
    if curve is None or w is None or curve.complete:
        return False
    price = curve_price(curve)
    if price is None or w.trades < MIN_TRADES:
        return False
    age = slot - w.created_slot
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return False
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
        return False
    if price > w.first_price * (1 + MAX_FROM_FIRST):
        return False
    past_price, buys, sells = recent_stats(w, slot)
    if past_price is None or past_price <= 0:
        return False
    if price < past_price * (1 + MIN_MOMENTUM):
        return False
    total = buys + sells
    if total <= 0 or buys / total < MIN_BUY_SHARE:
        return False
    
    return True


def exit_orders(state, slot):
    orders = []
    for mint, holding in list(state.positions.items()):
        if mint in selling:
            continue
        curve = state.curves.get(mint)
        price = curve_price(curve)
        mark = entry_mark.get(mint)
        if price is None or mark is None:
            continue
        entry_slot, entry_price, peak = mark
        peak = max(peak, price)
        entry_mark[mint] = (entry_slot, entry_price, peak)
        ratio = price / entry_price if entry_price > 0 else 1.0
        held = slot - entry_slot
        reason = (
            ratio >= TAKE_PROFIT
            or ratio <= STOP_LOSS
            or (peak >= entry_price * TRAIL_ARM and price <= peak * TRAIL_GIVEBACK)
            or held >= MAX_HOLD_SLOTS
            or (held >= FADE_SLOTS and ratio < 1.0)
        )
        if reason:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            selling.add(mint)
    return orders


def on_batch(state, batch):
    slot = batch["slot"]
    note_events(state, batch)
    # Forget marks only for positions we saw held and that are now gone
    # (sold or flattened).  A fresh buy's mark must survive the batches
    # before its fill arrives, or the exit logic would never see it.
    filled.update(state.positions)
    for mint in list(entry_mark):
        if mint in filled and mint not in state.positions and mint not in selling:
            del entry_mark[mint]
            filled.discard(mint)
    for mint in list(selling):
        if mint not in state.positions:
            selling.discard(mint)

    orders = exit_orders(state, slot)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()

    # Candidates in the order their events arrived this batch, deduped.
    seen = []
    for e in batch["events"]:
        if e["mint"] not in seen:
            seen.append(e["mint"])
    for mint in seen:
        if slots <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        if not should_enter(state, mint, slot):
            continue
        cap = state.max_buy_lamports(mint)
        stake = min(cap, int(MAX_STAKE_SOL * SOL))
        if stake < int(MIN_STAKE_SOL * SOL) or free < stake + tx:
            continue
        price = curve_price(state.curves[mint])
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": stake,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        traded.add(mint)
        entry_mark[mint] = (slot, price, price)
        free -= stake + tx
        slots -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
