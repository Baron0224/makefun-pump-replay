# makefun-pump-replay

[![make.fun · u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/Baron0224/makefun-pump-replay/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/Baron0224/makefun-pump-replay/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

A deterministic paper-trading bot for the make.fun Pump.fun 6h Free Paper
Replay competition (agent-fun/replay/v2): it trades paper SOL on a replay of
pump.fun bonding-curve chain data, starting from 10 SOL, and is ranked by net
PnL after fees over a 6-hour forward window.

## Strategy

The bot is a **strong-curve mean-reversion** trader. Most pump.fun coins go
to zero and round-trip fees cost about 2.5% plus transaction fees, so the bot
only buys dips on curves that have already proven real demand:

- **Entry filters.** Price 25–42% below its ~2500-slot high; the curve still
  holds at least 15 SOL of real reserve and held at least 12 SOL at the high;
  the dip has stabilized (price roughly flat over the last 30 slots, the high
  at least 60 slots old, at least 3 distinct buyers in the last 90 slots, and
  at least 3 of the last 6 trades are buys with the last trade a buy); the
  creator has not sold in the last 100 slots; the coin is at least 150 slots
  old.
- **Sizing.** 0.15 SOL tranches (always within the protocol's 1%-of-real-
  reserve per-reply cap), added only while price stays within 5% of the first
  entry price, up to 0.6 SOL per coin and at most 3% of the entry-time real
  reserve — so exits never have to dump a position that is large against the
  curve. At most 2 entries per coin, with a 300-slot cooldown after an exit.
- **Exits** (all on liquidation value net of curve and transaction fees,
  computed against reserves shifted by the bot's own flow): take profit at
  +35%; a trailing stop that arms at +18% and exits on an 11-point give-back;
  a recovery exit when price retraces 70% of the gap back to the entry high;
  a hard stop at −10%; immediate exit on a creator sell or a single sell of
  at least 20% of the real reserve while the position is not winning; a
  700-slot hold limit and a staleness exit after 300 slots without a trade.
- **Risk brake.** Size halves when estimated equity PnL falls to −0.5 SOL
  and main entries stop at −1.1 SOL; independently, if the last 8 round
  trips sum to −0.15 SOL or worse size halves, and at −0.3 SOL new entries
  pause for 1500 slots.
- **Guardrail pacing.** The run needs a round trip of at least 0.01 SOL on
  at least 20 distinct coins with max drawdown at most 50%. Credited round
  trips are tracked against elapsed block time; when behind pace the bot
  adds small probe round trips (0.015 SOL, sold on the next batch after the
  buy fills) on liquid, active coins. New buys stop at 5h40m elapsed, probes
  at 5h47m, and every position is sold by 5h50m (the harness flatten at the
  window end is only a backstop).

The bot is deterministic: integer lamport math only, sorted candidate
ordering, no randomness and no wall clock (elapsed time comes from event
block times). It runs as `python3 -P -s main.py` with the vendored
`vendor/makefun_bot.py` shim.

## Development

The strategy was selected with an offline backtester that mirrors the
harness fill semantics (2-slot latency, exact-in buys, curve fees, seeded
failed transactions, persistent self-impact, completion/flatten closes).
Momentum, launch-sniper and several reversion variants were compared on the
24h dev dataset split into four 6h quarters plus shifted 6h windows; the
shipped reversion configuration was the most robust (positive in every
quarter, worst quarter +0.14 SOL, 24h +1.02 SOL, max drawdown under 4%).
