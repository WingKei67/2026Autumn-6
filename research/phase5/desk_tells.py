"""Desk-tell research (Phase 5): learn what the house desk's small prints announce.

Data: the course's week09_history.zip (200 simulated week-9 sessions, same hidden rule as the finale venue),
unpacked anywhere; pass its folder. Nothing here reads the network.

    python research/phase5/desk_tells.py /path/to/week09_history [--out research/phase5/results]

Definitions (all from what the desk printed; see PHASE5_RESEARCH.md):
  desk print   a trade with buyer_id or seller_id == "house_desk"; its side is the desk's side (+1 buy, -1 sell).
  order group  the desk's prints on one (session, symbol, tick, side). A marketable order that walks two
               price levels prints twice in one tick, so a group is one desk order.
  tell         an order group whose total quantity is <= 8 (the desk's small marketable orders).
  large order  a run of desk prints of one size and one side on consecutive ticks, at least 3 long
               (the desk "working" an order; almost all are 5 ticks of 12-20 shares).
  label        +1 / -1: the side of a large order on the same symbol that starts exactly 3 ticks after the
               tell (the announcement lag found in the data); 0 if none starts then ("means nothing").
  target       for a tell that announces (label != 0): same = label == tell side.

Split: train sessions and test sessions never overlap (sessions 0-139 train, 140-199 test), plus 5-fold
cross-validation by session for the spread. The rule is fitted on train only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import pathlib
import time

import duckdb
import numpy as np
import pandas as pd

TELL_MAX_QTY = 8
LAG = 3
RUN_MIN = 3
TRAIN_SESSIONS = range(0, 140)
TEST_SESSIONS = range(140, 200)
FEES_BP = (0, 5, 10, 50, 200, 400)


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (c - h, c + h)


def binom_p_greater(k: int, n: int, p0: float = 0.5) -> float:
    """One-sided normal-approximation p-value that the hit rate exceeds p0."""
    if n == 0:
        return float("nan")
    z = (k - n * p0) / math.sqrt(n * p0 * (1 - p0))
    return 0.5 * math.erfc(z / math.sqrt(2))


def load(root: pathlib.Path) -> tuple[pd.DataFrame, pd.DataFrame, duckdb.DuckDBPyConnection]:
    con = duckdb.connect()
    con.execute(f"CREATE VIEW books AS SELECT * REPLACE (CAST(session AS INTEGER) AS session) "
                f"FROM read_parquet('{root}/books/*/*.parquet', hive_partitioning=1)")
    con.execute(f"CREATE VIEW trades AS SELECT * FROM read_parquet('{root}/trades/*.parquet')")
    con.execute(f"CREATE VIEW events AS SELECT * FROM read_parquet('{root}/events/*.parquet')")
    desk = con.execute("""
        SELECT session, tick, symbol, price, quantity,
               CASE WHEN buyer_id = 'house_desk' THEN 1 ELSE -1 END AS side
        FROM trades WHERE buyer_id = 'house_desk' OR seller_id = 'house_desk'""").df()
    return desk, con.execute("SELECT * FROM events").df(), con


def build_tells(desk: pd.DataFrame) -> pd.DataFrame:
    grp = (desk.groupby(["session", "symbol", "tick", "side"])
           .agg(qty=("quantity", "sum"), n_prints=("quantity", "size"), price=("price", "first"))
           .reset_index())
    # large orders: identical size and side on consecutive ticks
    big = desk[desk.quantity > TELL_MAX_QTY].sort_values(["session", "symbol", "tick"]).copy()
    g = big.groupby(["session", "symbol"])
    big["new"] = g.quantity.diff().ne(0) | g.side.diff().ne(0) | g.tick.diff().ne(1)
    big["run"] = big["new"].cumsum()
    runs = big.groupby("run").agg(session=("session", "first"), symbol=("symbol", "first"),
                                  start=("tick", "first"), n=("tick", "size"), run_side=("side", "first"))
    runs = runs[runs.n >= RUN_MIN]
    tells = grp[grp.qty <= TELL_MAX_QTY].copy()
    starts = runs.assign(tick=runs.start - LAG)[["session", "symbol", "tick", "run_side"]]
    starts = starts.drop_duplicates(["session", "symbol", "tick"])
    tells = tells.merge(starts, on=["session", "symbol", "tick"], how="left")
    tells["label"] = tells.run_side.fillna(0).astype(int)
    tells["announce"] = (tells.label != 0).astype(int)
    tells["same"] = np.where(tells.announce == 1, (tells.label == tells.side).astype(int), -1)
    return tells.drop(columns="run_side"), runs


def add_market_features(tells: pd.DataFrame, con) -> pd.DataFrame:
    con.register("tells_df", tells[["session", "symbol", "tick"]].drop_duplicates())
    f = con.execute("""
        WITH b AS (
          SELECT session, tick, symbol, mark, bid1, ask1, bid_qty1, ask_qty1,
                 lag(mark, 10) OVER w AS m10, lag(mark, 5) OVER w AS m5,
                 lead(mark, 8) OVER w AS f8, lead(mark, 1) OVER w AS f1
          FROM books WINDOW w AS (PARTITION BY session, symbol ORDER BY tick))
        SELECT b.* FROM b JOIN tells_df t USING (session, symbol, tick)""").df()
    return tells.merge(f, on=["session", "symbol", "tick"], how="left")


def fit_size_rule(train: pd.DataFrame, margin: float = 0.15) -> dict:
    """Per tell size: P(same | announce) on train; direction multiplier +1 (same), -1 (opposite) or 0 (abstain)."""
    a = train[train.announce == 1]
    rule = {}
    for q in range(1, TELL_MAX_QTY + 1):
        s = a[a.qty == q]
        n, k = len(s), int(s.same.sum())
        p = k / n if n else 0.5
        mult = 1 if p >= 0.5 + margin else (-1 if p <= 0.5 - margin else 0)
        rule[str(q)] = {"mult": mult, "p_same": round(p, 4), "n": n,
                        "announce_rate": round(float(train[train.qty == q].announce.mean()), 4)}
    return rule


def predict(rule: dict, qty: np.ndarray, side: np.ndarray) -> np.ndarray:
    mult = np.array([rule.get(str(int(q)), {"mult": 0})["mult"] for q in qty])
    return mult * side


def score(pred: np.ndarray, label: np.ndarray) -> dict:
    traded = pred != 0
    scored = traded & (label != 0)
    k = int((pred[scored] == label[scored]).sum())
    n = int(scored.sum())
    lo, hi = wilson(k, n)
    return {"traded": int(traded.sum()), "scored_moments": n, "correct": k,
            "hit_rate": round(k / n, 4) if n else None, "ci95": [round(lo, 4), round(hi, 4)],
            "p_value_vs_50": binom_p_greater(k, n), "traded_on_nothing_tells": int((traded & (label == 0)).sum())}


def gbm_check(train: pd.DataFrame, test: pd.DataFrame) -> dict:
    """Does a model with market features beat the size rule? (announcing tells only)"""
    from sklearn.ensemble import HistGradientBoostingClassifier

    def feats(d):
        x = pd.DataFrame({"qty": d.qty, "side": d.side,
                          "mom10": np.sign(d.mark - d.m10) * d.side, "mom5": np.sign(d.mark - d.m5) * d.side,
                          "imb": np.sign(d.bid_qty1.fillna(0) - d.ask_qty1.fillna(0)) * d.side,
                          "spread_bp": 1e4 * (d.ask1 - d.bid1) / d.mark, "n_prints": d.n_prints})
        return x.fillna(0)
    tr, te = train[train.announce == 1], test[test.announce == 1]
    m = HistGradientBoostingClassifier(max_iter=200, learning_rate=0.1, random_state=0)
    m.fit(feats(tr), tr.same)
    acc = float((m.predict(feats(te)) == te.same).mean())
    # size rule accuracy on the same announcing tells, restricted to the sizes it trades
    return {"gbm_accuracy_same_vs_opposite_all_sizes": round(acc, 4), "n_test_announcing": len(te)}


def economics(test: pd.DataFrame, pred: np.ndarray) -> dict:
    """Mark-to-mark move in the predicted direction from the tell tick to tick+8 (before costs), in bp."""
    d = test.assign(pred=pred)
    d = d[(d.pred != 0) & d.f8.notna() & d.mark.notna()]
    move_bp = 1e4 * d.pred * (d.f8 - d.mark) / d.mark
    half_spread_bp = (1e4 * (d.ask1 - d.bid1) / d.mark / 2).median()
    out = {"n": len(d), "mean_move_bp": round(float(move_bp.mean()), 3),
           "median_move_bp": round(float(move_bp.median()), 3),
           "hit_rate_of_move": round(float((move_bp > 0).mean()), 4),
           "median_half_spread_bp": round(float(half_spread_bp), 3)}
    for fee in FEES_BP:     # two taker legs (in and out), each paying the fee and half the spread
        out[f"net_bp_round_trip_fee{fee}"] = round(float(move_bp.mean() - 2 * (fee + half_spread_bp)), 3)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("root", type=pathlib.Path)
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path("research/phase5/results"))
    ap.add_argument("--model-out", type=pathlib.Path, default=pathlib.Path("team/models/desk_tell_v1.json"))
    a = ap.parse_args()
    t0 = time.perf_counter()
    desk, events, con = load(a.root)
    tells, runs = build_tells(desk)
    tells = add_market_features(tells, con)
    train = tells[tells.session.isin(TRAIN_SESSIONS)]
    test = tells[tells.session.isin(TEST_SESSIONS)]
    rule = fit_size_rule(train)
    pred_test = predict(rule, test.qty.values, test.side.values)
    label = test.label.values

    res = {"data": {"root": str(a.root), "sessions": int(tells.session.nunique()),
                    "desk_prints": len(desk), "large_orders": len(runs),
                    "large_orders_with_tell_at_lag3": int(tells.announce.sum()), "tells": len(tells),
                    "tells_per_session": round(len(tells) / tells.session.nunique(), 1),
                    "ticks_per_session": int(con.execute("SELECT max(tick) FROM books").fetchone()[0]) + 1},
           "split": {"train_sessions": [TRAIN_SESSIONS.start, TRAIN_SESSIONS.stop - 1],
                     "test_sessions": [TEST_SESSIONS.start, TEST_SESSIONS.stop - 1]},
           "rule": rule}
    mom = np.sign(test.mark - test.m10).fillna(0).astype(int).values
    res["baselines_test"] = {
        "follow_tell": score(test.side.values, label),
        "fade_tell": score(-test.side.values, label),
        "momentum10": score(mom, label),
    }
    res["model_test"] = score(pred_test, label)
    # per-session hit rates of the model on test sessions (the spread a single block can show)
    per = []
    for s, d in test.assign(pred=pred_test).groupby("session"):
        sc = score(d.pred.values, d.label.values)
        per.append((sc["hit_rate"], sc["scored_moments"]))
    hr = np.array([p[0] for p in per]); nm = np.array([p[1] for p in per])
    res["model_test_per_session"] = {"hit_rate_min": float(hr.min()), "hit_rate_p10": float(np.quantile(hr, .1)),
                                     "hit_rate_median": float(np.median(hr)), "hit_rate_max": float(hr.max()),
                                     "moments_per_session_median": float(np.median(nm)),
                                     "moments_per_session_min": int(nm.min())}
    # 5-fold CV by session
    folds = []
    sessions = np.array(sorted(tells.session.unique()))
    for k in range(5):
        te_s = sessions[k::5]
        tr = tells[~tells.session.isin(te_s)]; te = tells[tells.session.isin(te_s)]
        r = fit_size_rule(tr)
        folds.append(score(predict(r, te.qty.values, te.side.values), te.label.values)["hit_rate"])
    res["model_cv5_by_session"] = {"hit_rates": folds, "mean": round(float(np.mean(folds)), 4),
                                   "std": round(float(np.std(folds)), 4)}
    # shuffled-label control: the rule fitted on train with labels permuted within session
    rng = np.random.default_rng(0)
    sh = train.copy()
    sh["same"] = sh.groupby("session").same.transform(lambda s: rng.permutation(s.values))
    r_sh = fit_size_rule(sh)
    res["control_shuffled_labels"] = {"rule_mults": {q: v["mult"] for q, v in r_sh.items()},
                                      "test": score(predict(r_sh, test.qty.values, test.side.values), label)}
    res["gbm_vs_rule"] = gbm_check(train, test)
    res["economics_test"] = economics(test, pred_test)
    res["elapsed_s"] = round(time.perf_counter() - t0, 1)

    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "desk_tells.json").write_text(json.dumps(res, indent=2, default=float))
    zip_path = a.root.parent / "week09_history.zip"
    model = {"name": "desk_tell_v1", "tell_max_qty": TELL_MAX_QTY, "lag_ticks": LAG,
             "rule": {q: v["mult"] for q, v in rule.items()},
             "p_same": {q: v["p_same"] for q, v in rule.items()},
             "fitted_on": "week09_history sessions 0-139 (course data)",
             "data_sha256": hashlib.sha256(zip_path.read_bytes()).hexdigest() if zip_path.exists() else None,
             "test_hit_rate": res["model_test"]["hit_rate"], "test_ci95": res["model_test"]["ci95"]}
    a.model_out.parent.mkdir(parents=True, exist_ok=True)
    a.model_out.write_text(json.dumps(model, indent=2))
    print(json.dumps({k: res[k] for k in ("data", "baselines_test", "model_test", "model_cv5_by_session",
                                          "model_test_per_session", "control_shuffled_labels", "gbm_vs_rule",
                                          "economics_test")}, indent=1, default=float))
    print("rule:", {q: (v["mult"], v["p_same"]) for q, v in rule.items()})


if __name__ == "__main__":
    main()
