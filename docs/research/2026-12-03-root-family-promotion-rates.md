# Promotion rates for a new root family under five rules (record from PR #3706)

**Status:** record only. PR #3706 (a t floor for a new root family's first promotion, decision #3571) was retired on 2026-12-03 in the parked-PR reconciliation. The pivot (#3768, #3784) makes forward paper with a control book the confirmation, so lab promotion floors are not being built. This note keeps the simulation result. The code stays on the PR's branch.

## Question
How often does each rule promote a new root family's first rung-4 survivor, by true edge?

## Setup
- 40 monthly periods, long-only book vs SPY, tracking error 8%, turnover 0.5x, 50 bp a side, both line-40 legs.
- True Sharpe is the net annual excess Sharpe.
- Row (d) was reproduced from the repo's functions (`window_periods`, `root_family_seed`):
  - window 2020-08-31 to 2024-01-01, T = 40, seed 0.901;
  - 200,000 draws, seed 3706.

## Result (share of books promoted)

| Rule for a new root family | no edge | true 0.25 | 0.5 | 1.0 |
|---|---:|---:|---:|---:|
| (a) SR* seeded from k = 51 looks | 1.0% | 3.8% | 9.3% | 33.1% |
| (b) V fixed at 0.04, k = 51 | 17.2% | 35.4% | 53.4% | 84.0% |
| (c) t >= 1.0 | 13.5% | 29.7% | 46.9% | 79.7% |
| (d) t >= 1.645 | 4.2% | 12.3% | 23.8% | 57.5% |
| (e) main at the time (SR* = 0) | 42.6% | 65.1% | 80.0% | 96.1% |

Row (d) reproduced: no edge 4.3% (closed-form Sharpe leg 3.9%), 0.25: 12.3% (11.7%), 0.5: 24.1% (23.2%), 1.0: 57.4% (57.2%).

## What it says
- With no floor, about 43 in 100 no-edge books passed the first promotion.
- A t >= 1.645 floor cuts that to about 4 in 100, but passes only about 24 in 100 books with a true Sharpe of 0.5.
- Over 40 months, no single-window rule separates a modest real edge from noise well.
- That is the reason the pivot uses forward records rather than backtest promotion bars.

Source: PR #3706 body (branch kept); decision #3571.
