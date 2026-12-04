What changed this week: 12 new predictions made, 9 resolved, 1 new finding (0 passed the code's rule), and the nightly job is healthy.
Nothing needs you.
Week ending 2026-12-04; everything below is as known at 2026-12-04 22:00 UTC.

How to read the numbers: excess is how much a pick beat what it was compared with (positive is good). n counts rows; n_independent counts rows that do not share days or names, which is the honest sample size. An interval that includes zero means no real difference can be seen. 30 rows is a display floor, not evidence: it only decides when a number is printed, and a number above it still has to clear its interval to mean anything.

## Books against SPY
- Account return as scored (lists simulated at the open, after costs, equity over start cash): slow: +1.2% vs SPY +0.8% since 2026-11-02, 5 lists, beats 61 of 100 random lists
  - Return on invested capital, 2026-11-02 to 2026-12-04 (22 snapshot intervals, average capital $9,000, the larger of each interval's opening and closing gross): book +1.50% (P&L $+135), SPY on the same capital +0.90% ($+81), difference +0.60%. Price return, from the journal's own snapshots; a short window is a gauge, not evidence.
  - drawdown 3.1% against SPY 2.0%
  - Switch: switch open, reconcile ok 2026-12-04T21:00:00+00:00

## Predictions
### Book slow: 140 predictions, 12 made this week, 52 resolved (9 this week), 3 unresolvable
- analyst: mean excess +0.0040 (95% interval -0.0027 to +0.0107; n=40, n_independent=11)
- screen: mean excess held back (n=12, n_independent=5; under the display floor of 30)
- Analyst picks minus the unpicked screen candidates (same screen and date): +0.0030 (95% interval -0.0056 to +0.0116; n=78 rows (analyst 40, unpicked 38), n_independent=14). Can't tell yet: the gap is under 2.2 standard errors.
- Analyst and skeptic agreement: the skeptic kept 40 of 60 drafted names, rate 66.7% (95% interval 55.7% to 77.7%; n=60, n_independent=12). That is how often two agents agree, not how often either is right.

## Management
- How positions were managed, beside what was predicted. Daily bars only: the worst and best close say nothing about the order of moves inside a session.
### Book slow
- Risk at the 2026-12-04 list (20 names, sample correlations): the biggest weight is AAA at 5.0% of gross; the biggest risk is BBB at 12.0% of book variance (absolute contribution). Effective names by weight 20.0, by risk 14.5.
- Trade path of 34 resolved predictions (9 entry dates): median worst close -3.1%, median best close +4.2%, median realized daily volatility 1.8%.
- Interventions by reason (this week / to date): aged_out 2/5, skeptic_cut 4/31.

## Learned this week
- f-1 [null, null, target return, explore] "insider buys: no effect" (n_events=400, n_independent=90)
- Register to date: 1 lead, 1 null.
- Data sources that added information: f-2.

## Where the shortfall came from
### Book slow: 52 attributed, 80 not resolved, 5 without price data
- total (direction-adjusted return): +0.0060 (95% interval -0.0028 to +0.0148; n=52, n_independent=12)
- market: +0.0040 (95% interval -0.0026 to +0.0106; n=52, n_independent=12)
- Questions for the researcher (not findings):
  - source=analyst pick vs market: +0.0021 (t=+2.1; n=40, n_independent=11)

## Open questions and data gaps
- data gap: "no operating income facts"

## Machine
- discovery OK: nightly 2026-12-04 ok | slow: switch open, reconcile never
- 40 looks to date, 1 passed. At the |t| >= 2 bar about 1.8 would pass by chance alone.
