"""Learn the house desk's hidden tell rule from the week-9 history (Phase 5 Part A).

    .venv/bin/python -m research.seat2.tells_model [week09_history]   # report + team/seat2/models/tells_rule.json

What the desk does (read off the prints, every session alike):
    1. a SMALL marketable order — the tell: 1–8 shares in one tick
    2. exactly 3 ticks later, sometimes, a LARGE order: 5 consecutive ticks of one size
       (9–20 shares) in one direction
    3. then it works back to flat with 9–14-share orders the other way
The starter's label (the mark 8 ticks on) mixes step 2 with step 3 — the trap. The label
here is step 2 alone: the sign of the desk's order at T+3, if it repeats for ≥ 4 of the
next 5 ticks; no such order → the tell announced nothing.

Every desk print of one tick, one side is ONE order (an order can fill against several
resting orders): prints are summed per (session, symbol, tick, side) first. The bot does
the same on arrival time, because live prints carry no tick.

Train on sessions < SPLIT, test on the others. Models:
    baselines   follow the tell's side · 10-tick momentum (the starter's two)
    qty rule    per tell size: follow / fade / none, from the train sessions' relation
    GBM         gradient boosting on size, side, symbol, momentum, book imbalance, desk
                inventory, time since the last desk order — does anything beyond size help?
Output: team/seat2/models/tells_rule.json — the rule the bot trades.
"""
from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "team" / "seat2" / "models" / "tells_rule.json"
TELL_MAX = 8          # a desk order of ≤ 8 shares is a tell
LAG = 3               # the large order starts this many ticks after the tell
RUN_MIN = 4           # … and repeats (same signed size) for ≥ 4 of the 5 ticks
SPLIT = 140           # train sessions 0..139, test 140..199
EDGE = 0.30           # |relation| a size needs on the train sessions to be traded


def load(root: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    con = duckdb.connect()
    desk = con.execute(f"""
        SELECT session::INT AS session, symbol, tick,
               CASE WHEN buyer_id = 'house_desk' THEN 1 ELSE -1 END AS side,
               sum(quantity)::INT AS qty
        FROM read_parquet('{root}/trades/*.parquet')
        WHERE buyer_id = 'house_desk' OR seller_id = 'house_desk'
        GROUP BY ALL ORDER BY session, symbol, tick""").df()
    books = con.execute(f"""
        SELECT session::INT AS session, symbol, tick, mark,
               lag(mark, 10) OVER w AS mark_m10, lead(mark, 8) OVER w AS mark_f8,
               (bid_qty1 - ask_qty1) / nullif(bid_qty1 + ask_qty1, 0) AS imb
        FROM read_parquet('{root}/books/*/*.parquet', hive_partitioning = 1)
        WINDOW w AS (PARTITION BY session, symbol ORDER BY tick)""").df()
    return desk, books


def label_tells(desk: pd.DataFrame) -> pd.DataFrame:
    """One row per tell, with lab = sign of the large order at T+LAG (0 = none)."""
    signed: dict[tuple, list[int]] = {}
    for s, y, t, side, q in desk[["session", "symbol", "tick", "side", "qty"]].itertuples(index=False):
        signed.setdefault((s, y, t), []).append(side * q)
    desk = desk.copy()
    # desk inventory before each order, and ticks since its previous order (per symbol)
    flow = desk.side * desk.qty
    desk["inv_before"] = flow.groupby([desk.session, desk.symbol]).cumsum() - flow
    desk["dt_prev"] = desk.groupby(["session", "symbol"]).tick.diff().fillna(999)
    tells = desk[desk.qty <= TELL_MAX].copy()
    lab = []
    for s, y, t in tells[["session", "symbol", "tick"]].itertuples(index=False):
        big = [v for v in signed.get((s, y, t + LAG), []) if abs(v) > TELL_MAX]
        if not big:
            lab.append(0)
            continue
        v = big[0]
        run = sum(v in signed.get((s, y, t + LAG + k), []) for k in range(5))
        lab.append(int(np.sign(v)) if run >= RUN_MIN else 0)
    tells["lab"] = lab
    return tells.reset_index(drop=True)


def binom_p(k: int, n: int) -> float:
    """One-sided P(X ≥ k) for X ~ Bin(n, 1/2), normal approximation."""
    if n == 0:
        return 1.0
    z = (k - 0.5 * n - 0.5) / math.sqrt(0.25 * n)
    return 0.5 * math.erfc(z / math.sqrt(2))


def score(name: str, pred: np.ndarray, lab: np.ndarray, sessions: np.ndarray) -> None:
    """Grader-style: moments = tells we take a side on AND the desk did work an order."""
    m = (pred != 0) & (lab != 0)
    k, n = int((pred[m] == lab[m]).sum()), int(m.sum())
    per = pd.Series((pred[m] == lab[m])).groupby(sessions[m]).mean()
    print(f"  {name:28s} {k / max(n, 1):6.1%} of {n:6d} moments · per session "
          f"min {per.min():.1%} median {per.median():.1%} · {n / len(set(sessions)):.0f}/session"
          f" · p = {binom_p(k, n):.1e}")


def main() -> None:
    root = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "week09_history")
    t0 = time.perf_counter()
    desk, books = load(root)
    tells = label_tells(desk)
    tells = tells.merge(books, on=["session", "symbol", "tick"], how="left")
    print(f"{desk.session.nunique()} sessions · {len(desk):,} desk orders · {len(tells):,} tells "
          f"({time.perf_counter() - t0:.1f} s)")

    tr, te = tells[tells.session < SPLIT], tells[tells.session >= SPLIT]
    lab, ses = te.lab.to_numpy(), te.session.to_numpy()

    # the large order's timing: how often is it exactly LAG ticks after the tell?
    print(f"\ntells followed by a large order at T+{LAG}: {np.mean(tells.lab != 0):.1%}")

    # per-size relation on the TRAIN sessions: +1 the desk works the tell's side, −1 the other
    rel = tr.assign(r=tr.lab * tr.side).groupby("qty").agg(
        n=("r", "size"), p_order=("r", lambda r: np.mean(r != 0)),
        relation=("r", lambda r: r[r != 0].mean()))
    rel["action"] = np.where(rel.relation > EDGE, "follow", np.where(rel.relation < -EDGE, "fade", "none"))
    print("\ntrain sessions — per tell size (relation = mean of lab × side when an order follows):")
    print(rel.round(3).to_string())
    follow = [int(q) for q in rel.index[rel.action == "follow"]]
    fade = [int(q) for q in rel.index[rel.action == "fade"]]

    print(f"\ntest sessions {SPLIT}–{tells.session.max()} (never seen in training):")
    mom = np.sign(te.mark - te.mark_m10).fillna(0).to_numpy()
    score("baseline: follow the side", te.side.to_numpy(), lab, ses)
    score("baseline: 10-tick momentum", mom, lab, ses)
    naive = np.sign(te.mark_f8 - te.mark).fillna(0).to_numpy()
    score("(starter's mark label, side)", te.side.to_numpy(), naive, ses)
    q = te.qty.to_numpy()
    rule = np.where(np.isin(q, follow), te.side, np.where(np.isin(q, fade), -te.side, 0))
    score(f"qty rule follow {follow} fade {fade}", rule, lab, ses)

    # does anything beyond size carry signal? GBM on the tells with an order, train → test
    feats = ["qty", "side", "sym", "mom", "imb", "inv", "dt_prev"]

    def X(d: pd.DataFrame) -> pd.DataFrame:
        return pd.DataFrame({"qty": d.qty, "side": d.side, "sym": d.symbol.astype("category").cat.codes,
                             "mom": np.sign(d.mark - d.mark_m10).fillna(0) * d.side,
                             "imb": d.imb.fillna(0) * d.side, "inv": d.inv_before * d.side,
                             "dt_prev": d.dt_prev})
    a, b = tr[tr.lab != 0], te[te.lab != 0]
    gbm = HistGradientBoostingClassifier(max_iter=200, learning_rate=0.05, random_state=0)
    gbm.fit(X(a)[feats], (a.lab * a.side > 0).astype(int))
    rel_pred = np.where(gbm.predict_proba(X(te)[feats])[:, 1] > 0.5, 1, -1)
    score("GBM, all tells", rel_pred * te.side.to_numpy(), lab, ses)
    small = ~np.isin(q, follow + fade)
    score("GBM, sizes the rule skips", np.where(small, rel_pred * te.side.to_numpy(), 0), lab, ses)

    # what the price does after a traded tell (bp, in the predicted direction): the exit timing
    mk = books.set_index(["session", "symbol", "tick"]).mark
    x = te[rule != 0].assign(pred=rule[rule != 0])
    path = {}
    for k in (1, 3, 5, 8, 12, 20, 40):
        fwd = mk.reindex(list(zip(x.session, x.symbol, x.tick + k))).to_numpy()
        path[f"T+{k}"] = round(float(np.nanmean((fwd / x.mark.to_numpy() - 1) * 1e4 * x.pred)), 1)
    print(f"\nmark after a traded tell, bp in the predicted direction: {path}")

    spec = {"tell_max_qty": TELL_MAX, "follow": follow, "fade": fade, "lag_ticks": LAG,
            "order_ticks": 5, "hold_ticks": 8,
            "test_accuracy": float(np.mean(rule[(rule != 0) & (lab != 0)] == lab[(rule != 0) & (lab != 0)])),
            "trained_on": f"week09_history sessions < {SPLIT}"}
    OUT.write_text(json.dumps(spec, indent=1))
    print(f"\nwrote {OUT.relative_to(ROOT)}: {spec}")


if __name__ == "__main__":
    main()
