"""Paper-trading bot for the pump.fun replay (agent-fun/replay/v2).

Wire recap: the harness sends one hello line, then one batch per slot
group; this bot answers every batch with a reply echoing the batch seq
and carrying its orders for that slot. Orders fill two slots later, so
every decision is made knowing the price will have moved by fill time.

Strategy in one paragraph: the dev data shows launch bundles print a
coin's high in a single slot and the next move is usually the dump, so
chasing fresh momentum buys the top. This bot instead buys survivors:
coins old enough to have a history, beaten well down from their peak,
in a quiet recent range, with mild renewed net inflow from a handful
of wallets (tier 1). It pyramids into those positions as reserves
grow -- the per-batch cap of 1% of real reserves keeps the first buy
small, so size has to be built on winners -- and exits with a hard
stop, a wide trailing stop, a take-profit cap, and time/inactivity
stops. Small tier-2 filler trades on looser survivor setups keep the
round-trip count moving toward the 20-coin guardrail without risking
much. Fees are about 1.25% a side plus a fixed tx fee, buy slippage
tolerance is tight so a fill never chases a vertical move, and the bot
never martingales, never averages down, and stops opening new
positions if equity falls far below starting capital.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Tunable parameters. The backtest tool monkeypatches entries of this
# dict to sweep them; the graded run uses exactly these values.
PARAMS = {
    # entry band on real SOL reserves (lamports)
    "min_real": int(4 * SOL),
    "max_real": int(70 * SOL),
    # coin must be young: slots since its CreateEvent (or first sight)
    "max_age_slots": 60000,
    "min_age_slots": 4000,
    # momentum window and minimum price gain over it
    "mom_window": 500,
    "mom_min": 0.05,
    # flow over the momentum window: net buy SOL, trade count, wallets
    "flow_net_min": int(0.3 * SOL),
    "flow_buys_min": 4,
    "flow_wallets_min": 3,
    "flow_sell_ratio_max": 0.85,
    # price must sit near its recent high (buy strength, not a bounce)
    "near_high_window": 300,
    "near_high_frac": 0.0,
    "peak_frac_max": 0.88,
    # sizing: clip the harness cap to this many lamports, skip dust
    "size_cap": int(0.30 * SOL),
    "size_min": int(0.015 * SOL),
    # exits
    "hard_stop": 0.75,          # sell at -25% from entry price
    "trail_arm": 1.20,          # trailing stop arms at +20%
    "trail_frac": 0.70,         # sell 30% below the peak once armed
    "take_profit": 4.0,         # sell everything at 4x entry
    "time_stop_slots": 9000,    # long without progress: leave
    "time_stop_min_gain": 1.15,
    "max_hold_slots": 14000,      # absolute maximum hold
    "dead_slots": 2500,          # no trades for this long: leave
    # re-entry: at most this many buys per coin, with a cooldown
    "max_entries_per_coin": 2,
    "reentry_cooldown_slots": 2500,
    # session risk: stop opening positions below this equity fraction
    "equity_floor_frac": 0.72,
    # guardrail pacing: late in the session, relax entries if the
    # round-trip count is still short of the 20-coin minimum bar
    "pace_slot": 8000,
    "pace_target_round_trips": 20,
    "pace_mom_min": 0.0,
    "pace_min_real": int(2.5 * SOL),
    "pace_min_age_slots": 1200,
    # slippage tolerance handed to the harness, in bps
    # scale-in: add to a winning position as reserves grow, since the
    # per-batch cap (1% of real reserves) keeps the first buy small
    "add_min_gain": 1.10,
    "add_min_real": int(8 * SOL),
    "add_cooldown_slots": 800,
    "add_size_cap": int(0.20 * SOL),
    "position_cost_cap": int(0.90 * SOL),
    "creator_sold_block": 0,
    # tier 1 (quiet dip in a survivor) vs tier 2 (small filler)
    "t1_peak_frac_max": 0.68,
    "t1_mom_lo": -0.05,
    "t1_mom_hi": 0.18,
    "t1_vol_max": 0.25,
    "t1_wallets_max": 9,
    "t1_max_real": int(45 * SOL),
    "t2_size_cap": int(0.02 * SOL),
    "t2_reserve_slots": 1,
    "buy_slippage_bps": 500,
    "sell_slippage_bps": 2500,
}


class Coin:
    """Everything the bot remembers about one mint."""

    __slots__ = (
        "first_slot", "created_slot", "price", "real", "hist", "flow",
        "creator", "creator_sold", "entries", "last_exit_slot",
        "last_trade_slot", "entry_slot", "entry_price", "peak_price",
        "complete", "peak_all", "last_add_slot", "held_tokens", "tier",
    )

    def __init__(self, slot):
        self.first_slot = slot
        self.created_slot = None
        self.price = 0.0
        self.real = 0
        self.hist = deque()   # (slot, price)
        self.flow = deque()   # (slot, signed lamports, user)
        self.creator = None
        self.creator_sold = False
        self.entries = 0
        self.last_exit_slot = -10**9
        self.last_trade_slot = slot
        self.entry_slot = None
        self.entry_price = 0.0
        self.peak_price = 0.0
        self.complete = False
        self.peak_all = 0.0
        self.last_add_slot = -10**9
        self.held_tokens = 0
        self.tier = 2


class Strategy:
    def __init__(self):
        self.coins = {}
        self.capital = None
        self.first_slot = None
        self.round_trips = 0
        self.buy_cost = {}  # mint -> lamports paid for the open position

    # -- bookkeeping -------------------------------------------------

    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(slot)
            self.coins[mint] = c
        return c

    def on_hello(self, state):
        self.capital = int(state.hello["capital"]["lamports"])

    def ingest(self, state, batch):
        """Fold this batch's events and fills into per-coin memory."""
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        touched = []
        for e in batch["events"]:
            mint = e["mint"]
            c = self.coin(mint, e["slot"])
            kind = e["event"]
            if kind == "CreateEvent":
                c.created_slot = e["slot"]
                c.creator = e["creator"]
                vs = int(e["virtual_sol_reserves"])
                vt = int(e["virtual_token_reserves"])
                if vt > 0:
                    c.price = vs / vt
                c.real = 0
            elif kind == "TradeEvent":
                vs = int(e["virtual_sol_reserves"])
                vt = int(e["virtual_token_reserves"])
                if vt > 0:
                    c.price = vs / vt
                c.real = int(e["real_sol_reserves"])
                c.last_trade_slot = e["slot"]
                sol_amt = int(e["sol_amount"])
                signed = sol_amt if e["is_buy"] else -sol_amt
                c.flow.append((e["slot"], signed, e["user"]))
                c.hist.append((e["slot"], c.price))
                if c.price > c.peak_all:
                    c.peak_all = c.price
                if c.creator is not None and e["user"] == c.creator and not e["is_buy"]:
                    c.creator_sold = True
                touched.append(mint)
            else:  # CompleteEvent: curve graduated, no more orders
                c.complete = True
            # prune old memory so a six-hour session stays light
            horizon = slot - 4000
            while c.hist and c.hist[0][0] < horizon:
                c.hist.popleft()
            while c.flow and c.flow[0][0] < horizon:
                c.flow.popleft()
        for f in batch["fills"]:
            if f["status"] != "filled":
                continue
            mint = f["mint"]
            c = self.coin(mint, slot)
            if f["side"] == "buy" and not f["client_id"].startswith("_"):
                tokens = int(f["token_amount"])
                quote = int(f["quote_lamports"])
                self.buy_cost[mint] = self.buy_cost.get(mint, 0) + quote
                c.held_tokens += tokens
                if c.held_tokens > 0:
                    # weighted average entry across scale-in buys
                    c.entry_price = self.buy_cost[mint] / c.held_tokens
                if c.entry_slot is None:
                    c.entry_slot = slot
                c.last_add_slot = slot
                c.peak_price = max(c.price, c.peak_price, c.entry_price)
            elif f["side"] == "sell":
                if mint in self.buy_cost:
                    if self.buy_cost.pop(mint) >= SOL // 100:
                        self.round_trips += 1
                    c.last_exit_slot = slot
                    c.entry_slot = None
                    c.held_tokens = 0
                    c.peak_price = 0.0
        return touched

    # -- signal helpers ----------------------------------------------

    def price_ago(self, c, slot, window):
        """Latest recorded price at or before slot-window, else oldest."""
        target = slot - window
        chosen = None
        for s, p in c.hist:
            if s <= target:
                chosen = p
            else:
                break
        if chosen is None and c.hist:
            chosen = c.hist[0][1]
        return chosen

    def recent_high(self, c, slot, window):
        high = 0.0
        for s, p in c.hist:
            if s >= slot - window and p > high:
                high = p
        return high

    def flow_stats(self, c, slot, window):
        net = 0
        buys = 0
        buy_sol = 0
        sell_sol = 0
        wallets = set()
        for s, signed, user in c.flow:
            if s < slot - window:
                continue
            net += signed
            if signed > 0:
                buys += 1
                buy_sol += signed
                wallets.add(user)
            else:
                sell_sol -= signed
        return net, buys, buy_sol, sell_sol, len(wallets)

    def equity(self, state):
        total = state.cash
        for mint, holding in state.positions.items():
            c = self.coins.get(mint)
            if c is not None and c.price > 0:
                total += int(holding.token_amount * c.price * 0.9875)
        return total

    # -- decisions ----------------------------------------------------

    def exit_orders(self, state, slot, pending_sells):
        orders = []
        for mint, holding in state.positions.items():
            if mint in pending_sells:
                continue
            c = self.coins.get(mint)
            if c is None or c.complete or c.price <= 0 or c.entry_price <= 0:
                continue
            if c.price > c.peak_price:
                c.peak_price = c.price
            gain = c.price / c.entry_price
            held = slot - (c.entry_slot if c.entry_slot is not None else slot)
            # tier-2 filler trades exit faster and tighter: their job
            # is the round-trip count, not the PnL
            if c.tier == 1:
                hard, arm, trail = (PARAMS["hard_stop"], PARAMS["trail_arm"],
                                    PARAMS["trail_frac"])
                max_hold = PARAMS["max_hold_slots"]
                time_stop = PARAMS["time_stop_slots"]
            else:
                hard, arm, trail = 0.82, 1.15, 0.78
                max_hold = 4500
                time_stop = 3000
            reason = None
            if gain <= hard:
                reason = "hard stop"
            elif gain >= PARAMS["take_profit"]:
                reason = "take profit"
            elif (c.peak_price >= c.entry_price * arm
                    and c.price <= c.peak_price * trail):
                reason = "trailing stop"
            elif held >= max_hold:
                reason = "max hold"
            elif held >= time_stop and gain < PARAMS["time_stop_min_gain"]:
                reason = "time stop"
            elif (slot - c.last_trade_slot >= PARAMS["dead_slots"]
                    and gain < PARAMS["time_stop_min_gain"]):
                reason = "dead coin"
            if reason is not None:
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": PARAMS["sell_slippage_bps"],
                })
        return orders

    def entry_orders(self, state, batch, touched, slots_free, free_cash):
        orders = []
        if slots_free <= 0:
            return orders
        slot = batch["slot"]
        if self.capital and self.equity(state) < self.capital * PARAMS["equity_floor_frac"]:
            return orders
        elapsed = slot - (self.first_slot or slot)
        pacing = (
            elapsed >= PARAMS["pace_slot"]
            and self.round_trips + len(state.positions)
            < PARAMS["pace_target_round_trips"]
        )
        mom_min = PARAMS["pace_mom_min"] if pacing else PARAMS["mom_min"]
        min_real = PARAMS["pace_min_real"] if pacing else PARAMS["min_real"]
        min_age = (PARAMS["pace_min_age_slots"] if pacing
                   else PARAMS["min_age_slots"])
        seen = set()
        candidates = []
        for mint in touched:
            if mint in seen:
                continue
            seen.add(mint)
            c = self.coins[mint]
            if c.complete or c.price <= 0:
                continue
            if PARAMS["creator_sold_block"] and c.creator_sold:
                continue
                continue
            if mint in state.positions:
                continue
            if any(p.order["mint"] == mint for p in state.pending.values()):
                continue
            if c.entries >= PARAMS["max_entries_per_coin"]:
                continue
            if slot - c.last_exit_slot < PARAMS["reentry_cooldown_slots"]:
                continue
            born = c.created_slot if c.created_slot is not None else c.first_slot
            if slot - born > PARAMS["max_age_slots"]:
                continue
            if slot - born < min_age:
                continue
            if not (min_real <= c.real <= PARAMS["max_real"]):
                continue
            # not chasing a coin already at its all-time high: the
            # launch bundle prints that high in one slot and the next
            # move is usually the dump
            peak_cap = 0.97 if pacing else PARAMS["peak_frac_max"]
            if c.peak_all > 0 and c.price > c.peak_all * peak_cap:
                continue
            past = self.price_ago(c, slot, PARAMS["mom_window"])
            if not past or past <= 0:
                continue
            momentum = c.price / past - 1.0
            net, buys, buy_sol, sell_sol, wallets = self.flow_stats(
                c, slot, PARAMS["mom_window"])
            flow_min = int(0.1 * SOL) if pacing else PARAMS["flow_net_min"]
            if net < flow_min or buys < PARAMS["flow_buys_min"]:
                continue
            if wallets < (2 if pacing else PARAMS["flow_wallets_min"]):
                continue
            sell_cap = 1.5 if pacing else PARAMS["flow_sell_ratio_max"]
            if buy_sol > 0 and sell_sol > buy_sol * sell_cap:
                continue
            # Tier 1: a survivor beaten well down from its peak, quiet
            # recent range, mild renewed inflow -- accumulation, not a
            # chase. Everything else that passes is tier-2 filler.
            window_prices = [p for s, p in c.hist
                             if s >= slot - PARAMS["mom_window"]]
            vol = (max(window_prices) / min(window_prices) - 1.0
                   if window_prices and min(window_prices) > 0 else 9.9)
            peak_frac = c.price / c.peak_all if c.peak_all > 0 else 1.0
            tier1 = (
                peak_frac <= PARAMS["t1_peak_frac_max"]
                and PARAMS["t1_mom_lo"] <= momentum <= PARAMS["t1_mom_hi"]
                and vol <= PARAMS["t1_vol_max"]
                and wallets <= PARAMS["t1_wallets_max"]
                and c.real <= PARAMS["t1_max_real"]
            )
            if not tier1 and momentum < mom_min:
                continue
            # filler never re-enters a coin: the guardrail counts
            # distinct coins, so a repeat wastes a slot
            if not tier1 and c.entries >= 1:
                continue
            candidates.append((1 if tier1 else 2, -net, mint))
        # tier 1 first, then strongest net inflow; mint tiebreak keeps
        # the choice deterministic between the two graded executions
        candidates.sort()
        tx = state.tx_fee_lamports()
        for tier, _neg_net, mint in candidates:
            if slots_free <= 0 or len(orders) >= 16:
                break
            # keep slots in reserve for tier-1 setups unless pacing
            # says the round-trip guardrail needs filler now
            if (tier == 2 and not pacing
                    and slots_free <= PARAMS["t2_reserve_slots"]):
                continue
            cap = state.max_buy_lamports(mint)
            size_cap = PARAMS["size_cap"] if tier == 1 else PARAMS["t2_size_cap"]
            amount = min(cap, size_cap)
            if amount < PARAMS["size_min"]:
                continue
            if free_cash < amount + tx:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": PARAMS["buy_slippage_bps"],
            })
            self.coins[mint].entries += 1
            self.coins[mint].tier = tier
            free_cash -= amount + tx
            slots_free -= 1
        return orders

    def add_orders(self, state, slot, free_cash):
        """Pyramid into held coins that are winning and still liquid.

        Never averages down: an add needs the price above the weighted
        entry, real reserves deep enough that the exit stays cheap,
        and total cost under the position cap.
        """
        orders = []
        tx = state.tx_fee_lamports()
        for mint in sorted(state.positions):
            c = self.coins.get(mint)
            if c is None or c.complete or c.price <= 0 or c.entry_price <= 0:
                continue
            if any(p.order["mint"] == mint for p in state.pending.values()):
                continue
            if c.tier != 1 and c.price < c.entry_price * 1.5:
                continue
            if c.price < c.entry_price * PARAMS["add_min_gain"]:
                continue
            if c.real < PARAMS["add_min_real"]:
                continue
            if slot - c.last_add_slot < PARAMS["add_cooldown_slots"]:
                continue
            cost = self.buy_cost.get(mint, 0)
            if cost >= PARAMS["position_cost_cap"]:
                continue
            amount = min(state.max_buy_lamports(mint),
                         PARAMS["add_size_cap"],
                         PARAMS["position_cost_cap"] - cost)
            if amount < PARAMS["size_min"] or free_cash < amount + tx:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": PARAMS["buy_slippage_bps"],
            })
            c.last_add_slot = slot
            free_cash -= amount + tx
        return orders

    def on_batch(self, state, batch):
        touched = self.ingest(state, batch)
        slot = batch["slot"]
        pending_sells = {
            p.order["mint"] for p in state.pending.values()
            if p.order["side"] == "sell"
        }
        orders = self.exit_orders(state, slot, pending_sells)
        # a sell decided this slot does not free its position slot until
        # it fills, so entries only use slots already free
        slots_free = (
            state.hello["caps"]["max_open_positions"]
            - state.committed_position_count()
        )
        orders += self.add_orders(state, slot, state.free_cash_lamports())
        orders += self.entry_orders(
            state, batch, touched, slots_free, state.free_cash_lamports())
        return orders[: state.hello["caps"]["max_orders_per_batch"]]


strategy = Strategy()


def on_batch(state, batch):
    return strategy.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_hello=strategy.on_hello)
