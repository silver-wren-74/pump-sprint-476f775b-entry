"""Pump.fun 6H paper sprint bot (agent-fun/replay/v2).

Strategy, in one paragraph: most fresh pump.fun curves bleed to zero, so
this bot never buys a launch. It keeps a per-curve tape of TradeEvents
(slot, signed SOL flow, buyer, spot price from virtual reserves) and only
enters a curve that is already proving demand: at least 400 slots old,
2-60 SOL of real quote reserves, at least 0.8 SOL net inflow over the
last 30 slots from at least 4 distinct buyers, price up 5%-150% across
that window, still within 5% of the window high, and flow accelerating
(newer half >= older half). Entries start tiny (0.05 SOL, capped by the
1%-of-real-reserve order cap) and pyramid in 0.2 SOL adds only while
price holds at/above the last buy and net flow stays positive, up to
2 SOL per coin, 5 open positions, 6 SOL total exposure. Exits are
mechanical: -20% stop versus cost, -30% trailing stop from the best
mark once +5% is reached, 1500-slot max hold. The 20-coin round-trip
guardrail is met with pacing probes: small 0.01-0.02 SOL round trips on
liquid curves, sold on the next batch after the fill, paced so at least
25 coins are round-tripped well before the window ends. Deterministic:
no clock, no randomness, sorted iteration everywhere orders are chosen.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -------------------------------------------------------
MIN_AGE_SLOTS = 400            # ignore launches; demand must be proven
MIN_REAL_QUOTE = 2 * SOL       # curve must hold real SOL already
MAX_REAL_QUOTE = 60 * SOL      # near graduation the upside is gone
WINDOW_SLOTS = 30              # momentum lookback on the tape
MIN_NET_INFLOW = int(0.8 * SOL)
MIN_BUYERS = 4
MIN_PRICE_UP = 1.05            # up at least 5% across the window ...
MAX_PRICE_UP = 2.50            # ... but not already vertical (+150%)
NEAR_HIGH = 0.95               # still within 5% of the window high

# --- sizing --------------------------------------------------------------
INITIAL_BUY = SOL // 20        # 0.05 SOL scout position
ADD_BUY = SOL // 5             # 0.2 SOL pyramid adds
MAX_PER_COIN = 2 * SOL
MAX_EXPOSURE = 6 * SOL
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 10_000     # exits must fill; price is secondary

# --- exits ---------------------------------------------------------------
STOP_LOSS = 0.80               # sell at -20% versus cost
TRAIL_ARM = 1.05               # trailing stop arms at +5% ...
TRAIL_DROP = 0.70              # ... and sells 30% below the best mark
MAX_HOLD_SLOTS = 1500

# --- guardrail probes ----------------------------------------------------
PROBE_TARGET = 25              # round trips wanted (guardrail needs 20)
PROBE_BUY = SOL // 50          # 0.02 SOL, above the 0.01 SOL minimum
PROBE_MIN_REAL_QUOTE = 5 * SOL  # liquid enough that the cap allows it
PROBE_PACE_SLOTS = 600         # aim to finish probes early, not at the end

# Per-mint tape: deque of (slot, signed_lamports, buyer, price).
tape = {}
# Main (non-probe) position bookkeeping by mint.
book = {}      # mint -> {"entry_slot", "spent", "last_buy_price", "best_value"}
probes_open = set()    # probe buys sent, awaiting fill then immediate sell
probes_done = set()    # mints with a completed >=0.01 SOL round trip
probe_sold_pending = set()
first_slot = None
last_probe_slot = -10**9


def price_of(curve):
    """Spot price in lamports per token unit from virtual reserves."""
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def record_tape(batch):
    """Fold this batch's TradeEvents into the per-curve tape."""
    slot = batch["slot"]
    for e in batch["events"]:
        if e["event"] != "TradeEvent":
            continue
        mint = e["mint"]
        try:
            amount = int(e.get("sol_amount") or e.get("quote_amount") or 0)
            vt = int(e.get("virtual_token_reserves") or 0)
            vq = int(e.get("virtual_quote_reserves")
                     or e.get("virtual_sol_reserves") or 0)
        except (TypeError, ValueError):
            continue  # one malformed print must not kill the bot
        if amount <= 0:
            continue  # zero-amount prints carry no flow signal
        signed = amount if e.get("is_buy") else -amount
        price = (vq / vt) if vt > 0 else 0.0
        dq = tape.setdefault(mint, deque())
        dq.append((slot, signed, e.get("user", ""), price))
        while dq and dq[0][0] < slot - WINDOW_SLOTS * 4:
            dq.popleft()


def window_stats(mint, slot):
    """Net flow, buyers, price move and acceleration over the window."""
    dq = tape.get(mint)
    if not dq:
        return None
    rows = [r for r in dq if r[0] >= slot - WINDOW_SLOTS]
    if len(rows) < 4:
        return None
    net = sum(r[1] for r in rows)
    buyers = {r[2] for r in rows if r[1] > 0 and r[2]}
    prices = [r[3] for r in rows if r[3] > 0]
    if not prices:
        return None
    mid = slot - WINDOW_SLOTS // 2
    older = sum(r[1] for r in rows if r[0] < mid)
    newer = sum(r[1] for r in rows if r[0] >= mid)
    return {
        "net": net,
        "buyers": len(buyers),
        "start_price": prices[0],
        "high_price": max(prices),
        "accelerating": newer >= older,
    }


def entry_signal(state, mint, slot):
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return False
    if curve.created_slot is None or slot - curve.created_slot < MIN_AGE_SLOTS:
        return False
    if not (MIN_REAL_QUOTE <= curve.real_quote_reserves <= MAX_REAL_QUOTE):
        return False
    stats = window_stats(mint, slot)
    if stats is None:
        return False
    if stats["net"] < MIN_NET_INFLOW or stats["buyers"] < MIN_BUYERS:
        return False
    if not stats["accelerating"]:
        return False
    price = price_of(curve)
    if price <= 0 or stats["start_price"] <= 0:
        return False
    move = price / stats["start_price"]
    if not (MIN_PRICE_UP <= move <= MAX_PRICE_UP):
        return False
    if price < NEAR_HIGH * stats["high_price"]:
        return False
    return True


def mark_value(state, mint):
    """Current lamport value of the held position at spot, roughly."""
    holding = state.positions.get(mint)
    curve = state.curves.get(mint)
    if holding is None or curve is None:
        return 0
    return int(holding.token_amount * price_of(curve))


def on_batch(state, batch):
    global first_slot, last_probe_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    record_tape(batch)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    def room():
        return len(orders) < caps["max_orders_per_batch"]

    # Fills tell us which probes landed; a landed probe is sold at once.
    for f in batch["fills"]:
        mint = f.get("mint")
        if mint in probes_open and f.get("side") == "buy":
            probes_open.discard(mint)
            if f.get("status") == "filled":
                probe_sold_pending.add(mint)
            # A rejected/failed probe simply retries on a later batch.

    # 1) Probe exits first: complete the round trip on the next batch.
    for mint in sorted(probe_sold_pending):
        holding = state.positions.get(mint)
        if holding is None:
            probe_sold_pending.discard(mint)
            probes_done.add(mint)
            continue
        if room() and free >= tx:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            free -= tx
            probe_sold_pending.discard(mint)
            probes_done.add(mint)

    # 2) Main-position exits: stop, trailing stop, max hold.
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    for mint in sorted(list(book)):
        holding = state.positions.get(mint)
        if holding is None:
            # Latency is 2 slots: a just-sent buy has no holding yet.
            # Only forget the coin once no order is in flight and the
            # entry is old enough that a fill would have arrived.
            if mint not in pending_mints and slot - book[mint]["entry_slot"] > 10:
                book.pop(mint, None)
            continue
        info = book[mint]
        value = mark_value(state, mint)
        cost = holding.cost_lamports or info["spent"]
        if value > info["best_value"]:
            info["best_value"] = value
        exit_now = (
            (cost > 0 and value <= STOP_LOSS * cost)
            or (info["best_value"] >= TRAIL_ARM * cost
                and value <= TRAIL_DROP * info["best_value"])
            or slot - info["entry_slot"] >= MAX_HOLD_SLOTS
        )
        if exit_now and room() and free >= tx:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            free -= tx
            book.pop(mint, None)

    committed = state.committed_position_count()
    exposure = sum(h.cost_lamports for h in state.positions.values())

    # 3) Pyramid adds on proven winners still showing inflow.
    for mint in sorted(list(book)):
        if not room():
            break
        holding = state.positions.get(mint)
        if holding is None or holding.cost_lamports >= MAX_PER_COIN:
            continue
        if exposure >= MAX_EXPOSURE:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        stats = window_stats(mint, slot)
        price = price_of(curve)
        if stats is None or stats["net"] <= 0:
            continue
        if price < book[mint]["last_buy_price"]:
            continue
        amount = min(ADD_BUY, state.max_buy_lamports(mint),
                     MAX_PER_COIN - holding.cost_lamports,
                     MAX_EXPOSURE - exposure)
        if amount < SOL // 100 or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free -= amount + tx
        exposure += amount
        book[mint]["last_buy_price"] = price
        book[mint]["spent"] += amount

    # 4) New main entries, strongest net inflow first.
    if committed < caps["max_open_positions"] and exposure < MAX_EXPOSURE:
        candidates = []
        for mint in tape:
            if mint in book or mint in state.positions or mint in probes_open:
                continue
            if entry_signal(state, mint, slot):
                candidates.append((window_stats(mint, slot)["net"], mint))
        for _net, mint in sorted(candidates, reverse=True):
            if not room() or committed >= caps["max_open_positions"]:
                break
            if exposure >= MAX_EXPOSURE:
                break
            amount = min(INITIAL_BUY, state.max_buy_lamports(mint),
                         MAX_EXPOSURE - exposure)
            if amount < SOL // 100 or free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amount + tx
            exposure += amount
            committed += 1
            curve = state.curves[mint]
            book[mint] = {"entry_slot": slot, "spent": amount,
                          "last_buy_price": price_of(curve),
                          "best_value": amount}

    # 5) Guardrail probes, paced: one at a time, liquid curves only,
    #    never crowding out a main position slot for long.
    probes_total = len(probes_done) + len(probes_open) + len(probe_sold_pending)
    elapsed = slot - first_slot
    due = probes_total < PROBE_TARGET and (
        elapsed >= probes_total * PROBE_PACE_SLOTS
        or slot - last_probe_slot >= PROBE_PACE_SLOTS
    )
    if due and room() and committed < caps["max_open_positions"]:
        best = None
        for mint in sorted(tape):
            if mint in book or mint in state.positions or mint in probes_open:
                continue
            if mint in probes_done or mint in probe_sold_pending:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < PROBE_MIN_REAL_QUOTE:
                continue
            if state.max_buy_lamports(mint) < PROBE_BUY:
                continue
            if best is None or curve.real_quote_reserves > best[0]:
                best = (curve.real_quote_reserves, mint)
        if best is not None and free >= PROBE_BUY + tx:
            mint = best[1]
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": PROBE_BUY,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            probes_open.add(mint)
            last_probe_slot = slot

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
