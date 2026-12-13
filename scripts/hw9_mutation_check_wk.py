"""HW 9, seat 6_rings_trader_1: do the tests constrain behaviour? A mutation check.

Applies one deliberate break at a time to the guard / risk / finale code, runs the given tests, and restores the
file byte-for-byte (also on Ctrl-C). Every break must be CAUGHT (at least one test fails). The working tree is left
as it was; run it on a clean checkout.

Run:  PYTHONPATH=engine:. python scripts/hw9_mutation_check_wk.py tests/wk/test_hw9_wk.py tests/wk/test_runbook_wk.py
"""
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
MUT = [
 ("strategy before the guard", "team/trader_shipped_wk.py",
  "        go, sig = self.guard.pre_tick(market, OwnFills(portfolio, self.opening, self.opening_value))   # FIRST\n",
  "        _early = self.strategy(market, portfolio)\n        go, sig = self.guard.pre_tick(market, OwnFills(portfolio, self.opening, self.opening_value))   # FIRST\n"),
 ("daily loss on raw equity (grant counted)", "team/trader_shipped_wk.py",
  "self.guard.pre_tick(market, OwnFills(portfolio, self.opening, self.opening_value))",
  "self.guard.pre_tick(market, portfolio)"),
 ("trip does not latch team/risk.py", "team/trader_shipped_wk.py",
  '        self.risk.kill(f"guard: {reason}", flatten=True, source="guard")',
  "        pass"),
 ("no books_ready gate", "team/trader_shipped_wk.py",
  "        if not self.books_ready:\n            return None", "        if False:\n            return None"),
 ("strategy exception propagates", "team/trader_shipped_wk.py",
  "        except Exception:\n            self.strategy_errors += 1",
  "        except ArithmeticError:\n            self.strategy_errors += 1"),
 ("guard.allow skipped", "team/trader_shipped_wk.py",
  "        return self.guard.allow(sig, market, portfolio)", "        return sig"),
 ("pending orders ignored by the position cap", "team/risk.py",
  "        pos = int((positions.get(venue) or {}).get(symbol, 0)) + self._flight(venue, symbol)",
  "        pos = int((positions.get(venue) or {}).get(symbol, 0))"),
 ("in-flight ignored by _room", "team/risk.py",
  "        for e in self.in_flight:\n            if e[4] > 0:\n                seat[e[2]]",
  "        for e in []:\n            if e[4] > 0:\n                seat[e[2]]"),
 ("session hard stop does not flatten", "team/risk.py",
  'f"of ${nw:,.0f}", flatten=True)', 'f"of ${nw:,.0f}", flatten=False)'),
 ("kill-file removal clears any kill", "team/risk.py",
  'elif self.killed and self.kill_source == "human" and "kill file" in self.kill_reason:',
  "elif self.killed:"),
 ("finale loop ignores the switch", "team/trader_finale_wk.py",
  "                if not self.risk.killed:\n                    await self.finale_step()",
  "                if True:\n                    await self.finale_step()"),
 ("stale book check removed", "team/trader_finale_wk.py",
  "        if now - t_book > BOOK_STALE_S:", "        if False:"),
 ("one-sided book check removed", "team/trader_finale_wk.py",
  "        if not (bid and ask) or bid >= ask:\n            st[\"no_quote\"] += 1",
  "        if False:\n            st[\"no_quote\"] += 1"),
 ("venue reference freshness removed", "team/trader_finale_wk.py",
  "        if venue != PRIMARY and self.clock() - self.venue_ref_t.get((venue, symbol), float(\"-inf\")) \\\n                > self.VENUE_REF_MAX_AGE_S:",
  "        if False:"),
]
tests = sys.argv[1:] or ["tests/wk/test_hw9_wk.py"]
out = []
for name, f, a, b in MUT:
    p = ROOT / f
    orig = p.read_bytes()
    s = orig.decode()
    if a not in s:
        out.append((name, "NO-ANCHOR", ([], [])))
        continue
    p.write_text(s.replace(a, b, 1))
    try:
        r = subprocess.run([sys.executable, "-m", "pytest", *tests, "-q", "-p", "no:cacheprovider", "-x", "--no-header"],
                           capture_output=True, text=True, check=False, cwd=ROOT,
                           env={**os.environ, "PYTHONPATH": "engine:."})
        last = [l for l in r.stdout.splitlines() if " passed" in l or " failed" in l or "error" in l.lower()][-1:]
        failed = [l.split("::")[1].split(" ")[0] for l in r.stdout.splitlines() if l.startswith("FAILED")]
        out.append((name, "CAUGHT" if r.returncode else "SURVIVED", (failed[:1], last)))
    finally:
        p.write_bytes(orig)
for name, verdict, (failed, last) in out:
    print(f"{verdict:9} {name:45} first failing test: {failed[0] if failed else '-'}  [{last[0] if last else ''}]")
sys.exit(0 if all(v == "CAUGHT" for _, v, _ in out) else 1)
