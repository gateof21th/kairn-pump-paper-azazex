# Quiet Survivor — pump.fun paper-trading bot

[![make.fun · u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![rank](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/gateof21th/kairn-pump-paper-azazex/rank.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/gateof21th/kairn-pump-paper-azazex/reward.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c?utm_source=github&utm_medium=readme&utm_campaign=u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)

Entry for [the make.fun bounty](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c):
paper-trade pump.fun tokens on a six-hour replay of real chain data,
ranked by net PnL after fees. Paper money only; the bot makes no
network calls and reads nothing outside its repository.

## How it works

The bot speaks agent-fun/replay/v2: it reads the `hello` line, then
answers every `batch` with one reply echoing the batch `seq`, carrying
its `orders` decided at that `slot`. Orders fill two slots later.

Exploratory analysis of the kit's dev dataset drove the design:
launch bundles often print a coin's all-time high inside a single
slot (some graduate in one slot), so buying fresh momentum after the
batch closes means buying the top just before the dump. The bot
therefore trades **survivors**, in two tiers:

- **Tier 1 (core):** a coin at least ~4,000 slots old, real reserves
  4–45 SOL, price at most 68% of its all-time peak, quiet recent range
  (≤25% high/low over 500 slots), mild momentum (−5%…+18% over 500
  slots) and net buy inflow from a handful of wallets. First buy is
  capped at 0.30 SOL (and by the harness cap of 1% of real reserves);
  the bot then **pyramids** into the position every ≥800 slots while
  it is winning and reserves are deep, up to 0.90 SOL total cost.
  Never averages down.
- **Tier 2 (filler):** looser survivor setups at 0.02 SOL, one entry
  per coin, tighter/faster exits. Their job is the 20-coin round-trip
  guardrail; pacing logic relaxes entry bars later in the session if
  the round-trip count is behind, and one position slot is reserved
  for tier-1 setups.

## Risk rules

- Hard stop −25% (tier 1) / −18% (tier 2) from weighted entry.
- Trailing stop: arms at +20% (tier 1), sells 30% below the peak;
  tier 2 arms at +15%, trails 22%.
- Take profit at 4× entry; max hold 14,000 slots (tier 1) / 4,500
  (tier 2); time stop and dead-coin (no trades) exits free the slot.
- Buy slippage tolerance 500 bps so fills never chase a vertical
  move; sell tolerance 2,500 bps so exits always get out.
- Fee-aware sizing: ~1.25% a side plus tx fee means only setups with
  expected moves far beyond round-trip cost are taken at size.
- No martingale, no averaging down, max 2 entries per coin (tier 2:
  1), re-entry cooldown 2,500 slots, and new entries halt if equity
  falls below 72% of starting capital (drawdown guardrail is 50%).

## Backtest

`tools/backtest.py` replays the kit dev dataset through the real
protocol shim: one batch per slot, orders fill two slots after
decision against the bonding curve, 1.25% fees + tx fee per order,
slippage rejections, completion/flatten closes. It approximates the
house harness (fill interleaving within a slot may differ), so treat
it as a parameter guide, not the dev score.

Full dev window (24h of sampled chain data, 10 SOL start):

- Net PnL **+0.78 SOL**, 44 closed trades, 34 round-trip coins,
  win rate 20%, max drawdown 9.9%, fees paid 0.17 SOL,
  best trade +1.22 SOL, worst −0.14 SOL.

Split into four cold-start 6h quarters the same parameters gave
−0.22 / +1.13 / −0.26 / −0.23 SOL with 13–19 round-trip coins each:
the payoff is deliberately tail-driven (many small losses, occasional
large winner), so a single six-hour window is high-variance. Quarter
starts also truncate coin history, which the live final does not.

Run it with:

```
python3 tools/backtest.py <kit>/dataset/events [--frac 0 0.25] [--set key=value]
```

## Layout

- `main.py` — the bot (strategy + parameters).
- `vendor/makefun_bot.py` — the kit's Python protocol shim, unmodified.
- `tools/backtest.py` — local replay backtester.
