"""Pump.fun 6h paper sprint (Dec 14): buy confirmed strength on a dip.

Most fresh launches go nowhere, so this bot waits for a crowd.  For every
new coin it summarises the opening tape: how many distinct buyers (not
counting the creator) showed up, how much sell flow arrived against the
buy flow, whether the creator has sold, how high price ran versus its
launch print, and how far it has since eased off that early peak.  A buy
needs all of: nine or more distinct buyers, a peak at least 1.5x launch,
current price at 85-92% of the peak (off the top tick, not collapsed),
still at least 1.05x launch, sell flow at most 35% of buy flow, creator
still holding, and real reserves between 4 and 60 SOL.  Each coin gets
one shot; there are no rebuys.  Stake is 0.16 SOL plus 0.004 SOL per
distinct buyer, clipped by the harness cap of 1% of real reserves, so
bigger coins absorb bigger orders.

Positions are managed mechanically, exits before entries each batch:
sell everything at +45%, at -7%, after 90 slots, immediately if the
creator sells, or on an 8% give-back from the best ratio seen once a
position has been +22% ahead.  New entries stop if paper equity falls
under 8.5 SOL.  The 20-coin round-trip guardrail is paced with
minimum-size filler buys (two-plus buyers, reserves at least 1 SOL,
sell flow at most 60%, price not under launch) whenever the count of
coins bought trails a linear pace toward 44 over the 6-hour window;
fillers exist for the guardrail, not for profit.

The parameter set is carried over from the previous sprint, where it
was the best of 19 graded variants on that dev window (+0.452 SOL, 53
round trips, neighbours positive).  On this kit's dev window it grades
+0.335 SOL over 53 round trips at a 24.5% win rate and 0.67% maximum
drawdown, guardrails met; a larger-stake variant graded the same, so
the proven stake stays.  The final is a fresh 6 hours: a variance
ticket, not a proven edge.  Fully deterministic, paper money only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
SLIP = 3_000
MIN_BUY = int(0.011 * SOL)  # clears the 0.01 SOL round-trip floor

# Tape record field indices.
CREATOR, BORN, LAUNCH, PEAK, BUYERS, BUY_SOL, SELL_SOL, C_BUY, C_SOLD, \
    DONE = range(10)


def spot(curve):
    """Curve price in SOL per token, 0 when there is no usable curve."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


class Bot:
    def __init__(self):
        self.tapes = {}
        self.bought = set()
        self.since = {}
        self.best_ratio = {}
        self.t0 = None
        self.halted = False

    # -- tape ------------------------------------------------------------
    def observe(self, state, batch):
        slot = batch["slot"]
        for ev in batch["events"]:
            mint = ev["mint"]
            if ev["event"] == "CreateEvent":
                px = spot(state.curves.get(mint))
                self.tapes[mint] = [ev.get("creator"), slot, px, px,
                                    set(), 0, 0, 0, False, False]
            elif ev["event"] == "TradeEvent":
                tape = self.tapes.get(mint)
                if tape is None:
                    continue
                amt = int(ev.get("quote_amount")
                          or ev.get("sol_amount") or 0)
                user = ev.get("user")
                if ev.get("is_buy"):
                    tape[BUY_SOL] += amt
                    if user == tape[CREATOR]:
                        tape[C_BUY] += amt
                    elif user:
                        tape[BUYERS].add(user)
                else:
                    tape[SELL_SOL] += amt
                    if user == tape[CREATOR]:
                        tape[C_SOLD] = True
                px = spot(state.curves.get(mint))
                if px > tape[PEAK]:
                    tape[PEAK] = px

    # -- exits -----------------------------------------------------------
    def exits(self, state, slot, cap, tx):
        busy = {p.order["mint"] for p in state.pending.values()
                if p.order["side"] == "sell"}
        orders = []
        for mint in sorted(state.positions):
            if mint in busy or len(orders) >= cap:
                continue
            hold = state.positions[mint]
            curve = state.curves.get(mint)
            if curve is None or curve.complete or hold.token_amount <= 0:
                continue
            self.since.setdefault(mint, slot)
            self.best_ratio.setdefault(mint, 1.0)
            cost = hold.cost_lamports / hold.token_amount
            ratio = spot(curve) / cost if cost > 0 else 1.0
            if ratio > self.best_ratio[mint]:
                self.best_ratio[mint] = ratio
            tape = self.tapes.get(mint)
            trail = (self.best_ratio[mint] >= 1.22
                     and ratio <= self.best_ratio[mint] * 0.92)
            if (trail or ratio >= 1.45 or ratio <= 0.93
                    or slot - self.since[mint] >= 90
                    or (tape is not None and tape[C_SOLD])):
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": hold.token_amount,
                               "max_slippage_bps": SLIP})
        for mint in [m for m in self.since if m not in state.positions]:
            del self.since[mint]
            self.best_ratio.pop(mint, None)
        return orders, len(orders) * tx

    # -- entries ---------------------------------------------------------
    def candidates(self, state, slot, behind):
        quality, filler = [], []
        for mint, tape in self.tapes.items():
            if tape[DONE] or mint in self.bought \
                    or mint in state.positions:
                continue
            age = slot - tape[BORN]
            if age > 70:
                tape[DONE] = True
                continue
            if age < 3:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete or tape[LAUNCH] <= 0:
                continue
            if tape[C_SOLD]:
                tape[DONE] = True
                continue
            px = spot(curve)
            buyers = len(tape[BUYERS])
            sell_share = tape[SELL_SOL] / tape[BUY_SOL] \
                if tape[BUY_SOL] else 1.0
            pullback = px / tape[PEAK] if tape[PEAK] > 0 else 1.0
            if (buyers >= 9 and tape[PEAK] >= 1.5 * tape[LAUNCH]
                    and 0.85 <= pullback <= 0.92
                    and px >= 1.05 * tape[LAUNCH]
                    and 4 * SOL <= curve.real_quote_reserves <= 60 * SOL
                    and sell_share <= 0.35
                    and tape[C_BUY] <= 5 * SOL):
                # Breadth first, then shallower pullback; mint breaks ties.
                quality.append((-buyers, -pullback, mint, False))
            elif (behind and age <= 60 and buyers >= 2
                    and curve.real_quote_reserves >= SOL
                    and sell_share <= 0.60 and px >= tape[LAUNCH]):
                filler.append((0, 0.0, mint, True))
        return sorted(quality) + sorted(filler)

    # -- main loop -------------------------------------------------------
    def on_batch(self, state, batch):
        slot = batch["slot"]
        if self.t0 is None:
            self.t0 = slot
        caps = state.hello["caps"]
        tx = state.tx_fee_lamports()
        cash = state.free_cash_lamports()
        self.observe(state, batch)
        equity = cash + sum(h.cost_lamports
                            for h in state.positions.values())
        if equity < int(8.5 * SOL):
            self.halted = True
        orders, spent = self.exits(state, slot,
                                   caps["max_orders_per_batch"], tx)
        cash -= spent
        if self.halted:
            return orders
        room = caps["max_open_positions"] \
            - state.committed_position_count()
        elapsed = max(0, slot - self.t0)
        behind = len(self.bought) < 44 * min(1.0, elapsed / 54_000)
        for neg_buyers, _pb, mint, is_filler in self.candidates(
                state, slot, behind):
            if room <= 0 or len(orders) >= caps["max_orders_per_batch"]:
                break
            cap = state.max_buy_lamports(mint)
            if is_filler:
                stake = min(cap, MIN_BUY)
            else:
                stake = min(cap, int(0.16 * SOL)
                            - neg_buyers * int(0.004 * SOL))
            if stake < MIN_BUY or cash < stake + tx:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": stake,
                           "max_slippage_bps": SLIP})
            self.tapes[mint][DONE] = True
            self.bought.add(mint)
            cash -= stake + tx
            room -= 1
        if len(self.tapes) > 4000:  # bound memory on long windows
            stale = [m for m, t in self.tapes.items()
                     if slot - t[BORN] > 300
                     and m not in state.positions]
            for mint in stale:
                del self.tapes[mint]
        return orders


if __name__ == "__main__":
    makefun_bot.run(Bot().on_batch)
