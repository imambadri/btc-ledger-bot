# STRATEGY.md — BTC Ledger bot

## How the bot decides

The bot trades ETH, SOL and RAY against BTC on 15-minute candles, starting
from 1 BTC of paper money. It is a **conservative short-horizon momentum**
bot with hard drawdown control. It never shorts (the rules only allow long
positions or cash) and it never uses leverage.

### 1. Entry — one signal only: 1-hour momentum

For each asset, on every candle close the bot computes the return over the
last 4 candles (1 hour):

```
mom = close / close[-4] - 1
```

It buys **35% of total holdings** when `mom >= 1.0%`. No other entry exists:
an earlier mean-reversion ("buy the dip") variant was tested and rejected —
after the 0.3% fee each way and the next-open fill, dip-buying had a
negative expected return on the practice data, while 1-hour momentum kept a
small positive edge (about +0.6% gross over the following 4 candles, before
fees). An EMA-crossover variant was also tested and rejected: it churned
(380 trades for the house momentum baseline) and lost money.

Position limits:

- At most **2 simultaneous positions** (out of 3 assets), so at most 70%
  of holdings is ever at risk in the market; the rest stays in BTC.
- A 2-candle cooldown after an exit before the same asset can be re-entered.
- A buy is only sent when the bot's internal ledger shows the BTC balance
  can actually cover it (see §4).

### 2. Exit — fixed holding period

A position is sold in full (100%) after **12 candles (3 hours)** held.
There is no take-profit and no trailing stop: on the practice data both cut
winners short and added losing whipsaws. The fixed horizon matches the
measured persistence of the momentum signal (about 1–2 hours of follow
through) while capping how long a position can drift against the bot.

### 3. Drawdown guard — the score multiplier

The score is `final BTC × (1 − worst drawdown)`, so a 2% drawdown costs
as much as a 2% return. The bot therefore tracks its own equity (BTC
balance + positions at latest closes) and its running peak. If equity falls
**2% below its peak**, the bot sells every position on its next line. This
guard never triggered on the practice window (worst drawdown there was
1.9%), it is insurance for a sharp move in the unseen final window — and in
a synthetic stress test (the practice window's returns sign-flipped, same
volatility, opposite drift) it cut the worst drawdown from 3.2% to 2.1% and
raised the stress score from 0.938 to 0.960.

### 4. Internal ledger — orders that can actually fill

The bot mirrors the house engine exactly, in integer pBTC:

- BTC balance, quantity held per asset, and pending orders.
- A buy decided on a candle fills at that asset's **next candle open**;
  quantity = `floor(after_fee(spend) × 10^12 / open)`. A sell fills the
  same way, proceeds = `after_fee(qty × open / 10^12)`.
- If an asset's next line arrives later than one step after the decision,
  the order was rejected (no candle) and the pending entry is dropped.
- Total holdings `E` (balance + positions at latest closes) is recomputed
  for every decision, so a buy's `pct` is always a fraction of current
  holdings, never of a stale number.

This is why the bot never sends a sell for a position it does not hold and
never sends a buy the balance cannot cover.

### 5. Determinism

No randomness, no clock, no network, no wall-clock time. All state is a
function of the candle lines seen so far. Prices are compared as integers;
floats are used only for the momentum ratio, with a fixed order of
operations, so two runs on the same candles give byte-identical answers.

## Tuning (practice window Dec 1–4 2026, 288 steps)

The practice window is an up market in BTC terms (ETH +9.5%, SOL +7.1%,
RAY +9.9% against BTC over 3 days — BTC fell in USD while the alts fell
less), so any strategy that stays long gains and any strategy that stays in
cash scores 1.0. Variants were scored with an exact integer replica of the
house `LedgerEngine` (rebuilt from the kit's `harness-src.tar.gz`), then
validated with walk-forward splits (tune on the first 144 steps, check the
last 144, and vice versa) **and** a sign-flipped mirror of the window
(same volatility, opposite drift) as a down-market stress test. The final
parameters were chosen for the best worst-split score together with the
best mirror score, not the best single number. Note the replica was
cross-checked against the official `grade-local` grader and reproduces its
score exactly (see Verification below).

| variant | practice score | final BTC | worst DD | trades | worst half | mirror |
|---|---|---|---|---|---|---|
| house momentum baseline | 0.621 BTC | 0.788 | 21.2% | 440 | — | — |
| EMA crossover (best) | 1.010 BTC | 1.019 | 0.9% | 21 | — | — |
| momentum + mean-reversion | 1.018 BTC | 1.033 | 1.5% | 37 | 0.984 | — |
| momentum-only, 20% size | 1.018 BTC | 1.029 | 1.1% | 24 | 1.004 | 0.946 |
| **momentum-only, final** | **1.032 BTC** | **1.052** | **1.9%** | **24** | **1.004** | **0.960** |

Final parameters: `mom_n=4, mom_thr=0.010, max_hold=12, buy_pct=35,
max_pos=2, guard=0.02, cooldown=2`. Mean-reversion entries and the long-EMA
regime filter are disabled (`use_mr=False, long=0`); take-profit, trailing
stop and reversal exits are disabled (`tp=1.0, stop=1.0, rev_thr=0.0`).
Sizing was deliberately **not** pushed to the 45–60% that scored highest
on the rising practice window (up to 1.044): the size trend is a
rising-window artefact, and in the mirror stress test larger sizes gave
back the gain, so 35% is the balanced point.

## Known limits

- The final window (Dec 11–14) is recorded after entries close, so no
  parameter was fitted to it. The edge is small (about +0.1–0.2% per trade
  net of fees) and the practice score is only just above 1.0; in a strongly
  trending final window the bot should do better, in a choppy one it should
  stay near cash and lose little (mirror stress test: 0.960).
- The bot cannot profit from a falling market beyond staying in cash: there
  is no shorting in this competition.

## Verification

- The exact-integer replica of the house engine used for tuning reproduces
  the official grader's score to the pBTC (checked with
  `makefun grade-local --driver process` on the pre-final parameters:
  replica 1.009564 BTC = grader 1,009,563,507,415 pBTC, 22 trades,
  0 rejected decisions).
- The final bot was graded twice with `makefun grade-local --driver
  process` (see commit message for the score); the two executions'
  action logs were byte-identical, and a direct subprocess run over all
  864 practice lines returns 864 valid JSON decisions and exits cleanly.
- Docker was not available on this machine, so the `--driver docker` grade
  could not be run here; the server will grade in its own sandbox.
- A decision on the very last candle cannot fill (`after_end`); the engine
  closes any open position at its latest close, which the bot accepts.
