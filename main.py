"""Confirmation scalper for the pump.fun 6h paper sprint (Dec 14).

A fresh launch is mostly noise until a crowd confirms it.  This bot
watches each coin's opening tape -- distinct non-creator buyers, buy vs
sell flow, creator behaviour, how far price ran from launch and how far
it has eased off its early peak -- and buys only confirmed strength that
is no longer at the exact top tick: at least 9 distinct buyers, an early
peak of at least 1.5x the launch price, a pullback to 85-92% of that
peak, sell flow still a minority, the creator has not sold, and reserves
in a tradable band.  One shot per coin, never a rebuy, at most the
harness's five open positions; stake grows with buyer breadth and is
capped by the harness order cap (1% of real reserves), so size follows
liquidity.

Exits are mechanical and checked before entries every batch: +45%
take-profit, -7% stop-loss, a trailing give-back once a position is
+22% ahead, a 90-slot time stop, and an immediate exit if the creator
sells.  An equity halt stops new entries below 8.5 SOL of the 10 SOL
paper bankroll.  Minimum-size filler buys on a looser filter only pace
the distinct-coin count toward the 20-coin round-trip guardrail when
quality entries fall behind the 6-hour clock; they are pacing, not edge.

This parameter set is the one that graded best on the previous sprint's
dev window (+0.452 SOL over 53 round trips, guardrails met, neighbours
also positive); on this kit's dev window it grades +0.335 SOL over 53
round trips, 24.5% win rate, 0.67% max drawdown, guardrails met (a
0.20 SOL base-stake variant graded +0.335 SOL too, so the proven stake
stays).  The final window is a fresh 6 hours, so it is a variance
ticket, not a proven edge.  Deterministic: no clock, no randomness, no network.
Paper money only; no real funds are traded.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Confirmation gates.
MIN_AGE = 3
MAX_AGE = 70
MIN_BUYERS = 9
MIN_PEAK = 1.5
PULL_LO = 0.85
PULL_HI = 0.92
PRICE_FLOOR = 1.05
RES_MIN = int(4 * SOL)
RES_MAX = int(60 * SOL)
MAX_SELL_RATIO = 0.35
CREATOR_MAX = int(5 * SOL)
BASE_STAKE = int(0.16 * SOL)
STAKE_PER_BUYER = int(0.004 * SOL)
MIN_BUY = int(0.011 * SOL)

# Exits.
TAKE_PROFIT = 1.45
STOP_LOSS = 0.93
TRAIL_ARM = 1.22
TRAIL_GIVEBACK = 0.92
TIME_STOP = 90
EQUITY_HALT = int(8.5 * SOL)

# Guardrail pacing.
WINDOW_SLOTS = 54_000
TARGET_COINS = 44
FILLER_STAKE = int(0.011 * SOL)
FILLER_MIN_BUYERS = 2
FILLER_RES_MIN = int(1.0 * SOL)
FILLER_MAX_SELL = 0.60
FILLER_MAX_AGE = 60

SLIPPAGE_BPS = 3_000


class Tape:
    """Opening-tape summary for one launch."""

    __slots__ = ("creator", "born", "launch", "peak", "buyers", "buy_sol",
                 "sell_sol", "creator_buy", "creator_sold", "done")

    def __init__(self, creator, born, launch):
        self.creator = creator
        self.born = born
        self.launch = launch
        self.peak = launch
        self.buyers = set()
        self.buy_sol = 0
        self.sell_sol = 0
        self.creator_buy = 0
        self.creator_sold = False
        self.done = False


tapes = {}
bought = set()
held_since = {}
held_peak = {}
first_slot = None
halted = False


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def fold_events(state, batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint, kind = e["mint"], e["event"]
        if kind == "CreateEvent":
            tapes[mint] = Tape(e.get("creator"), slot,
                               price_of(state.curves.get(mint)))
        elif kind == "TradeEvent":
            tape = tapes.get(mint)
            if tape is None:
                continue
            amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
            user = e.get("user")
            if e.get("is_buy"):
                tape.buy_sol += amount
                if user == tape.creator:
                    tape.creator_buy += amount
                elif user:
                    tape.buyers.add(user)
            else:
                tape.sell_sol += amount
                if user == tape.creator:
                    tape.creator_sold = True
            tape.peak = max(tape.peak, price_of(state.curves.get(mint)))


def exit_orders(state, slot, order_cap, tx):
    orders, spent = [], 0
    selling = {p.order["mint"] for p in state.pending.values()
               if p.order["side"] == "sell"}
    for mint in sorted(state.positions):
        if mint in selling or len(orders) >= order_cap:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete or holding.token_amount <= 0:
            continue
        held_since.setdefault(mint, slot)
        held_peak.setdefault(mint, 1.0)
        unit_cost = holding.cost_lamports / holding.token_amount
        ratio = price_of(curve) / unit_cost if unit_cost > 0 else 1.0
        held_peak[mint] = max(held_peak[mint], ratio)
        tape = tapes.get(mint)
        reasons = (
            bool(tape and tape.creator_sold),
            slot - held_since[mint] >= TIME_STOP,
            held_peak[mint] >= TRAIL_ARM
            and ratio <= held_peak[mint] * TRAIL_GIVEBACK,
            ratio >= TAKE_PROFIT,
            ratio <= STOP_LOSS,
        )
        if any(reasons):
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            spent += tx
    for mint in list(held_since):
        if mint not in state.positions:
            held_since.pop(mint, None)
            held_peak.pop(mint, None)
    return orders, spent


def entry_candidates(state, slot, behind_pace):
    quality, filler = [], []
    for mint, tape in tapes.items():
        if tape.done or mint in bought or mint in state.positions:
            continue
        age = slot - tape.born
        if age > MAX_AGE:
            tape.done = True
            continue
        if age < MIN_AGE:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or tape.launch <= 0:
            continue
        if tape.creator_sold:
            tape.done = True
            continue
        price = price_of(curve)
        runup = price / tape.launch
        peak_runup = tape.peak / tape.launch
        pullback = price / tape.peak if tape.peak > 0 else 1.0
        sell_ratio = tape.sell_sol / tape.buy_sol if tape.buy_sol else 1.0
        buyers = len(tape.buyers)
        if (buyers >= MIN_BUYERS and peak_runup >= MIN_PEAK
                and PULL_LO <= pullback <= PULL_HI
                and runup >= PRICE_FLOOR
                and RES_MIN <= curve.real_quote_reserves <= RES_MAX
                and sell_ratio <= MAX_SELL_RATIO
                and tape.creator_buy <= CREATOR_MAX):
            quality.append((-buyers, -pullback, mint, False))
        elif (behind_pace and age <= FILLER_MAX_AGE
                and buyers >= FILLER_MIN_BUYERS
                and curve.real_quote_reserves >= FILLER_RES_MIN
                and sell_ratio <= FILLER_MAX_SELL and runup >= 1.0):
            filler.append((0, 0.0, mint, True))
    return sorted(quality) + sorted(filler)


def on_batch(state, batch):
    global first_slot, halted
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()

    fold_events(state, batch)

    held_cost = sum(h.cost_lamports for h in state.positions.values())
    if free + held_cost < EQUITY_HALT:
        halted = True

    orders, spent = exit_orders(state, slot, caps["max_orders_per_batch"],
                                tx)
    free -= spent
    if halted:
        return orders

    slots_free = caps["max_open_positions"] - state.committed_position_count()
    elapsed = max(0, slot - first_slot)
    behind_pace = len(bought) < TARGET_COINS * min(1.0, elapsed / WINDOW_SLOTS)

    for neg_buyers, _pb, mint, is_filler in entry_candidates(
            state, slot, behind_pace):
        if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        cap = state.max_buy_lamports(mint)
        stake = min(cap, FILLER_STAKE) if is_filler else min(
            cap, BASE_STAKE - neg_buyers * STAKE_PER_BUYER)
        if stake < MIN_BUY or free < stake + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": stake,
                       "max_slippage_bps": SLIPPAGE_BPS})
        tapes[mint].done = True
        bought.add(mint)
        free -= stake + tx
        slots_free -= 1

    if len(tapes) > 4000:
        for mint in [m for m, t in tapes.items()
                     if slot - t.born > 300 and m not in state.positions]:
            tapes.pop(mint, None)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
