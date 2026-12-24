# Pump.fun 6H — momentum tape bot

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/silver-wren-74/pump-sprint-476f775b-entry/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/silver-wren-74/pump-sprint-476f775b-entry/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)

Deterministic paper-trading bot for make.fun's `pumpfun-replay` template
(`pumpfun-forward-6h`, ranked by net PnL). It keeps a per-curve trade tape
and only enters curves with proven demand: 400+ slots old, 2–60 SOL real
quote reserves, ≥0.8 SOL net inflow over 30 slots from ≥4 distinct buyers,
price up 5–150% and near the window high, flow accelerating. Entries scout
at 0.05 SOL and pyramid 0.2 SOL adds up to 2 SOL per coin (5 positions,
6 SOL max exposure), with a −20% stop, a 30% trailing stop armed at +5%,
and a 1500-slot max hold. Small paced round-trip probes on liquid curves
satisfy the 20-coin guardrail. No clock, no randomness: the same feed
always produces the same orders.
