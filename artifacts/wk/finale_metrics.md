# trader_1 shipped finale bot: integrated offline run (seed 7, 2,000 ticks, AAPL/NVDA/TSLA)

| Metric | Result |
|---|---|
| Total return | +0.0000 % ($100,000.00 → $100,000.00) |
| Volatility of returns | 0.000000 % per 60-tick snapshot; 0.000000 % per tick (population std) |
| Sharpe-like ratio | undefined: vol = 0 (no position, no P&L); per snapshot, (mean r − rf) / vol, rf = 1.200e-04 |
| Maximum drawdown | 0.0000 % on snapshots; 0.0000 % per tick |
| Official season score | **-1.0000** (`score_equity` on 35 snapshots; vol floor 1.200e-04) |
| Turnover | 0.0000× of start equity ($0.00 traded; 0 fills, 0 shares) |
| Taker fees paid | $0.0000 |
| Maker rebates earned | $0.0000 (the sim's flat fee model pays none) |
| Fee reconciliation | taker $0.0000 + maker-side $0.0000 − rebate $0.0000 = exchange ledger $0.0000 (leaderboard, to the cent: $0.00): reconciles |

guard armed, never fired; team/risk.py kill switch off; strategy errors 0; on_tick calls 6000, non-None signals 0; end positions {}, end cash $100,000.00.

Reading: the finale preset trades only house-desk tells and NEWS headlines (FINALE_BASE=0: no order from on_tick). SimSession produces neither (no desk prints, no NEWS events), so the bot sends no order: the equity path is flat. A flat path scores -1.0, because score_equity charges the risk-free drift over a volatility floor of the same size; a do-nothing bot scores the same. This run shows that the shipped bot runs end to end inside the simulator and stays inside every limit. It does not measure the strategy's edge; the live and held-out evidence is in docs/wk/HW9_wk.md section 4. SimSession's `seed` seeds only the global random module; the price path comes from random.Random(f"{symbol}:{tick}:{FUNDAMENTAL_SEED}"), so any seed gives this same path.

Configuration: `{"n_ticks": 2000, "seed": 7, "symbols": ["AAPL", "NVDA", "TSLA"], "strategy": "my_finale_bot: team.trader_shipped_wk.ShippedFinaleTraderWK()", "commit": "74a4f8053cdbb2b9f6cb6c442a4b96a2ca59f6ba", "python": "3.11.2", "FUNDAMENTAL_SEED": "algoarena-fundamental-1", "finale_preset": {"FINALE_BASE": false, "FINALE_LINKS": false, "FINALE_EVENTS": false, "FINALE_IPO": false}, "guard": {"max_pos_shares": 200, "max_gross_usd": 135000.0, "max_daily_loss_usd": 5000.0}, "risk": {"max_pos_shares": 200, "max_gross_usd": 135000.0, "session_hard_stop": 0.02}, "env_overrides": []}`

Reproduce: `PYTHONPATH=engine:. python scripts/hw9_integrated_run_wk.py`
