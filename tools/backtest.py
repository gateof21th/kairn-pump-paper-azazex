"""Local replay backtest for main.py against the kit dev dataset.

This approximates the house harness: events are grouped into one batch
per slot, the bot answers each batch with orders, and orders fill two
slots after the slot they were decided on, against the bonding curve
reserves as they stand then. Buys and sells move the curve, pay the
1.25% protocol+creator fee and the fixed tx fee, and are rejected if
the fill price slips past the order's max_slippage_bps versus the
decision-slot price. A CompleteEvent closes the position at curve
price less fees; anything still open at the end is flattened the same
way. It is an approximation (the real harness interleaves fills with
that slot's chain events), so treat the numbers as a guide for robust
parameters, not as the dev score.

Usage:
    python3 tools/backtest.py <kit-dataset-events-dir> [--frac 0 0.25]
                              [--set key=value ...]
"""

import argparse
import glob
import gzip
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "vendor"))

import main as bot_main  # noqa: E402
import makefun_bot  # noqa: E402

SOL = 1_000_000_000
FEE_BPS = 125            # 95 protocol + 30 creator
TX_FEE = 105_000         # 5_000 base + 100_000 priority, per competition.yaml
CAPITAL = 10 * SOL
LATENCY = 2


def load_events(events_dir):
    events = []
    for path in sorted(glob.glob(os.path.join(events_dir, "*.ndjson.gz"))):
        with gzip.open(path, "rt") as fh:
            for line in fh:
                events.append(json.loads(line))
    events.sort(key=lambda e: (e["slot"], e.get("chain_seq", 0)))
    return events


def make_hello():
    return {
        "type": "hello",
        "protocol": "agent-fun/replay/v2",
        "seed": "1",
        "universe": {
            "program": "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
            "quote": "SOL", "mayhem": "excluded", "exclude_cashback": True,
            "sample": {"hash": "sha256", "modulus": 16, "residue": 15},
        },
        "capital": {"lamports": str(CAPITAL)},
        "caps": {
            "max_open_positions": 5,
            "max_order_bps_of_real_reserve": 100,
            "max_orders_per_batch": 16,
            "shorts": False, "leverage": False,
        },
        "latency_slots": LATENCY,
        "fees": {
            "protocol_bps_fallback": 95, "creator_bps_fallback": 30,
            "base_fee_lamports": "5000", "priority_fee_lamports": "100000",
            "failed_tx_bps": 200,
        },
    }


class CurveSim:
    __slots__ = ("vs", "vt", "real", "complete")

    def __init__(self):
        self.vs = 0
        self.vt = 0
        self.real = 0
        self.complete = False

    @property
    def price(self):
        return self.vs / self.vt if self.vt > 0 else 0.0


def run(events, overrides=None, slot_lo=None, slot_hi=None):
    saved = dict(bot_main.PARAMS)
    if overrides:
        bot_main.PARAMS.update(overrides)
    try:
        return _run(events, slot_lo, slot_hi)
    finally:
        bot_main.PARAMS.clear()
        bot_main.PARAMS.update(saved)


def _run(events, slot_lo, slot_hi):
    state = makefun_bot.BotState(make_hello())
    strat = bot_main.Strategy()
    strat.on_hello(state)
    curves = {}
    cash = CAPITAL
    positions = {}       # mint -> [tokens, cost]
    pending = []         # (exec_slot, order, decision_price)
    fill_queue = []      # fills to deliver in the next batch
    closed = []          # (mint, cost, proceeds)
    fees_paid = 0
    fills = 0
    rejected = 0
    peak_equity = CAPITAL
    max_dd = 0.0
    seq = 0
    order_counter = 0

    def curve_of(mint):
        c = curves.get(mint)
        if c is None:
            c = CurveSim()
            curves[mint] = c
        return c

    def account():
        return {
            "cash_lamports": str(cash),
            "positions": [
                {"mint": m, "token_amount": str(t), "cost_lamports": str(cost)}
                for m, (t, cost) in positions.items() if t > 0
            ],
        }

    def execute(order, decision_price, exec_slot):
        nonlocal cash, fees_paid, fills, rejected
        mint = order["mint"]
        c = curve_of(mint)
        fill = {
            "client_id": order["client_id"], "mint": mint,
            "side": order["side"], "status": "rejected", "reason": None,
            "decided_slot": order["_decided"], "slot": exec_slot,
            "quote_lamports": "0", "token_amount": "0",
            "fee_lamports": "0", "tx_fee_lamports": str(TX_FEE),
            "fee_fallback": False,
        }
        cash -= TX_FEE
        fees_paid += TX_FEE
        if c.complete or c.vt <= 0 or c.vs <= 0:
            fill["reason"] = "token_complete" if c.complete else "not_in_universe"
            rejected += 1
            return fill
        if order["side"] == "buy":
            quote = int(order["quote_lamports"])
            if cash < quote:
                fill["reason"] = "insufficient_cash"
                rejected += 1
                return fill
            fee = quote * FEE_BPS // 10_000
            net = quote - fee
            k = c.vs * c.vt
            new_vt = k // (c.vs + net)
            tokens = c.vt - new_vt
            if tokens <= 0:
                fill["reason"] = "zero_amount"
                rejected += 1
                return fill
            fill_price = quote / tokens
            if decision_price > 0 and fill_price > decision_price * (
                    1 + order["max_slippage_bps"] / 10_000):
                fill["reason"] = "max_slippage"
                rejected += 1
                return fill
            c.vs += net
            c.vt = new_vt
            c.real += net
            cash -= quote
            fees_paid += fee
            pos = positions.setdefault(mint, [0, 0])
            pos[0] += tokens
            pos[1] += quote
            fill.update(status="filled", quote_lamports=str(quote),
                        token_amount=str(tokens), fee_lamports=str(fee))
        else:
            pos = positions.get(mint)
            tokens = int(order["token_amount"])
            if not pos or pos[0] < tokens or tokens <= 0:
                fill["reason"] = "insufficient_tokens"
                rejected += 1
                return fill
            k = c.vs * c.vt
            gross = c.vs - k // (c.vt + tokens)
            fee = gross * FEE_BPS // 10_000
            proceeds = gross - fee
            fill_price = proceeds / tokens
            if decision_price > 0 and fill_price < decision_price * (
                    1 - order["max_slippage_bps"] / 10_000):
                fill["reason"] = "max_slippage"
                rejected += 1
                return fill
            c.vs -= gross
            c.vt += tokens
            c.real = max(0, c.real - gross)
            cash += proceeds
            fees_paid += fee
            cost_share = pos[1] * tokens // pos[0] if pos[0] else 0
            pos[0] -= tokens
            pos[1] -= cost_share
            if pos[0] == 0:
                closed.append((mint, cost_share, proceeds))
                del positions[mint]
            fill.update(status="filled", quote_lamports=str(proceeds),
                        token_amount=str(tokens), fee_lamports=str(fee))
        fills += 1
        return fill

    def force_close(mint, slot, tag):
        """Harness-style close on completion / end of data."""
        nonlocal cash, fees_paid
        pos = positions.pop(mint, None)
        if not pos or pos[0] <= 0:
            return
        c = curve_of(mint)
        tokens, cost = pos
        if c.vt > 0 and c.vs > 0:
            k = c.vs * c.vt
            gross = c.vs - k // (c.vt + tokens)
            proceeds = gross - gross * FEE_BPS // 10_000
            fees_paid += gross * FEE_BPS // 10_000
            c.vs -= gross
            c.vt += tokens
        else:
            proceeds = 0
        cash += proceeds - TX_FEE
        fees_paid += TX_FEE
        closed.append((mint, cost, proceeds))
        fill_queue.append({
            "client_id": f"_{tag}_0", "mint": mint, "side": "sell",
            "status": "filled", "reason": None, "decided_slot": slot,
            "slot": slot, "quote_lamports": str(proceeds),
            "token_amount": str(tokens), "fee_lamports": "0",
            "tx_fee_lamports": str(TX_FEE), "fee_fallback": False,
        })

    # group events by slot inside the requested window
    by_slot = {}
    for e in events:
        if slot_lo is not None and e["slot"] < slot_lo:
            continue
        if slot_hi is not None and e["slot"] >= slot_hi:
            continue
        by_slot.setdefault(e["slot"], []).append(e)

    for slot in sorted(by_slot):
        # fills whose latency has elapsed execute before this slot's
        # events are applied (state through slot-1)
        still = []
        for exec_slot, order, dprice in pending:
            if exec_slot <= slot:
                fill_queue.append(execute(order, dprice, exec_slot))
            else:
                still.append((exec_slot, order, dprice))
        pending = still

        batch_events = by_slot[slot]
        for e in batch_events:
            c = curve_of(e["mint"])
            if e["event"] == "CreateEvent":
                c.vs = int(e["virtual_sol_reserves"])
                c.vt = int(e["virtual_token_reserves"])
                c.real = 0
            elif e["event"] == "TradeEvent":
                c.vs = int(e["virtual_sol_reserves"])
                c.vt = int(e["virtual_token_reserves"])
                c.real = int(e["real_sol_reserves"])
            else:
                c.complete = True
                if e["mint"] in positions:
                    force_close(e["mint"], slot, "complete")

        marks = []
        for mint in positions:
            c = curve_of(mint)
            marks.append({
                "mint": mint, "slot": slot,
                "virtual_token_reserves": str(c.vt),
                "virtual_quote_reserves": str(c.vs),
                "real_token_reserves": "0",
                "real_quote_reserves": str(c.real),
            })
        batch = {
            "type": "batch", "seq": seq, "slot": slot,
            "events": batch_events, "marks": marks,
            "fills": fill_queue, "account": account(),
        }
        fill_queue = []
        seq += 1
        state.apply_batch(batch)
        orders = state.to_orders(strat.on_batch(state, batch))
        state.record_orders(orders)
        for order in orders:
            order_counter += 1
            order = dict(order)
            order["_decided"] = slot
            dprice = curve_of(order["mint"]).price
            pending.append((slot + LATENCY, order, dprice))

        equity = cash + sum(
            int(t * curve_of(m).price) for m, (t, _c) in positions.items())
        if equity > peak_equity:
            peak_equity = equity
        if peak_equity > 0:
            max_dd = max(max_dd, 1 - equity / peak_equity)

    # drain pending orders, then flatten whatever remains
    last_slot = max(by_slot) if by_slot else 0
    for exec_slot, order, dprice in pending:
        execute(order, dprice, exec_slot)
    for mint in list(positions):
        force_close(mint, last_slot, "flatten")

    round_trip_coins = {m for m, cost, _p in closed if cost >= SOL // 100}
    wins = sum(1 for _m, cost, p in closed if p > cost)
    return {
        "pnl_sol": (cash - CAPITAL) / SOL,
        "final_cash_sol": cash / SOL,
        "fills": fills,
        "rejected": rejected,
        "closed_trades": len(closed),
        "round_trip_coins": len(round_trip_coins),
        "win_rate": wins / len(closed) if closed else 0.0,
        "max_drawdown": max_dd,
        "fees_sol": fees_paid / SOL,
        "best_trade_sol": max((p - c) / SOL for _m, c, p in closed) if closed else 0.0,
        "worst_trade_sol": min((p - c) / SOL for _m, c, p in closed) if closed else 0.0,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("events_dir")
    ap.add_argument("--frac", nargs=2, type=float, default=[0.0, 1.0],
                    help="slot-range fraction of the dataset to replay")
    ap.add_argument("--set", action="append", default=[],
                    help="PARAMS override key=value")
    args = ap.parse_args()
    events = load_events(args.events_dir)
    lo = min(e["slot"] for e in events)
    hi = max(e["slot"] for e in events)
    slot_lo = int(lo + (hi - lo) * args.frac[0])
    slot_hi = int(lo + (hi - lo) * args.frac[1])
    overrides = {}
    for item in args.set:
        key, value = item.split("=", 1)
        overrides[key] = float(value) if "." in value else int(value)
    result = run(events, overrides, slot_lo, slot_hi)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
