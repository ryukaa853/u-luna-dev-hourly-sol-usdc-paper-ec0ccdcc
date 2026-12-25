# Washout Bounce + Trend Sleeve (hourly SOL universe)

Deterministic paper-trading bot for the make.fun `solana-bars-1h` replay
(7 symbols: FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF; hourly bars;
long only; 25% max weight per symbol; orders decided on a close fill at
the next open).

## Strategy

Hourly crypto returns mean-revert more than they trend at this horizon
(in the dev window, 12h momentum correlates about -0.26 with the next
12h return), so the core sleeve buys washouts instead of chasing strength:

- **Dip sleeve** — assets down >= 3% over 12h are bought at ~20-24% weight
  (scaled by dip depth and inverse hourly volatility), up to 5 positions.
  Exits: +4% take-profit, -6% stop, trailing give-back after a +2% peak,
  recovery of the 12h return to ~flat, or a 16h time exit.
- **Trend sleeve** — only armed when the median symbol's 12h return is
  above +1% (a genuinely rising market): the top 3 by blended 6h/12h
  momentum get 22% weight, so an up-window is not watched from cash.
- **Cash otherwise** — in a falling window, mostly-cash already beats
  buy-and-hold; the dip sleeve aims to add positive PnL on bounces.
- Entries are checked every 8 bars with a no-trade band to keep turnover
  (and the ~30-50 bps round-trip cost incl. pool impact) low. A late
  activity guard opens small positions if the trade count is still short
  of the 8-trade minimum late in the window.

No clock, no randomness, no network: identical bars give identical orders.

## Local measurement (dev window, own replay harness)

Faithful-cost replay (10 bps fee + 5 bps slippage per side plus
constant-product pool impact, next-open fills, end flatten):

- Full 136-bar dev window: **+527.8 USDC** vs buy-and-hold **-869.3**
  (margin +1,397.2), 34 trades, max drawdown 2.3%.
- Rolling fresh-start 72h windows (17 starts, step 4): mean PnL +9.0,
  median margin over buy-and-hold +285.8, beat buy-and-hold in 13/17,
  minimum 10 trades per window.

The dev window is a falling market, so these numbers flatter a
cash-heavy dip buyer; the trend sleeve is the hedge for a rising final
window. Past dev performance does not guarantee the forward window.

## Layout

- `main.py` — entrypoint; pure `Bot` decision logic plus wire wrapper.
- `vendor/makefun_bars.py` — the kit's Python SDK shim, vendored as the
  baselines do.

License: MIT.
