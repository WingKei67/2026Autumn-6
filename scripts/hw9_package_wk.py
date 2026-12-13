"""HW 9, seat 6_rings_trader_1: build the Canvas package from a COMMITTED tree (never from the working copy).

    HW9_Six_Rings_CANVAS_READY/
      README.md                 docs/wk/HW9_SUBMISSION_README.md
      HW9_WRITEUP.md            docs/wk/HW9_wk.md
      TRACEABILITY_MATRIX.md    docs/wk/HW9_TRACEABILITY_wk.md
      RUNBOOK.md (+ .pdf)       docs/wk/RUNBOOK_wk.md (PDF printed by headless Chrome when it is installed)
      HELDOUT_SUMMARY.json      metrics extracted from research/phase5/results/*.json, with each source's SHA-256
      code/                     `git archive <commit>` minus what HW 9 does not need (EXCLUDE below)
      SHA256SUMS.txt
    HW9_Six_Rings_CANVAS_READY.zip

It refuses to package a tree with uncommitted changes, and fails if any packaged text file contains a home-directory
path, a credential-looking string, a .env file, a virtualenv or a cache.

Run:  python scripts/hw9_package_wk.py --out <parent dir>   [--commit HEAD]
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = "HW9_Six_Rings_CANVAS_READY"

# Paths left out of code/: course guides and other seats' material HW 9 does not need, and the few tracked files that
# carry a machine path (they are not edited here: they are left out, and the reason is listed in README.md).
EXCLUDE = [
    (r"^docs/(?!wk/(HW9_wk|HW9_TRACEABILITY_wk|HW9_SUBMISSION_README|RUNBOOK_wk|FINALE_LIVE_trader1_20261206)\.md$"
     r"|wk/evidence/|HW9\.md$|RUNBOOK\.md$|hw9_ci_green\.png$)"),
    r"^research/phase5/results/(desk_tells\.json|pytest_final\.txt)$",   # carry local data / venv paths
                                                                          # (their numbers: HELDOUT_SUMMARY.json)
    r"^artifacts/(?!wk/|finale_)",               # include seat 3's comparative run
    r"^artifacts/finale_summary\.txt$",           # seat 3 console output embeds an absolute path
    r"^artifacts/wk/gitflow/git_(tag_n1|log_graph_all)\.txt$",  # replace with current captures
    r"^docs/(HW9|RUNBOOK)\.md$",                 # cited separately in the team report
    r"^(legacy_fc80668|data/reports)/",
    r"^research/phase5/results/(demo_verification|ops_drill|e2e[^/]+)/",
    r"^scripts/(finale_build_news|finale_tells_study|week02_event_backtest)\.py$",
    r"^tests/wk/test_wk_trader1_exit_e2e\.py$",  # hard-codes a local log directory (season strategy, not the finale bot)
    r"^scripts/week08_find_links\.py$",
    r"^(ALLOCATION|OPS|POSTMORTEM|README)\.md$",
]
FORBIDDEN = [
    (re.compile(r"/Users/[A-Za-z]|/home/[a-z]+/|C:\\Users\\"), "home-directory path"),
    (re.compile(r"sk-ant-[A-Za-z0-9]{8}|ghp_[A-Za-z0-9]{20}|github_pat_[A-Za-z0-9]{20}|xox[bp]-[0-9]"),
     "credential-looking string"),
    (re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*['\"][A-Za-z0-9_\-]{16,}['\"]"), "credential assignment"),
]
BAD_NAMES = re.compile(r"(^|/)(\.env(\..*)?|\.venv|venv|__pycache__|\.pytest_cache|\.coverage|\.git)(/|$)")


def git(*a: str) -> str:
    return subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True, check=True).stdout


def sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def heldout_summary(commit: str) -> dict:
    """The numbers HW9_wk.md cites from the research results, without the results' local data paths."""
    out = {"note": "Extracted (not edited) from the committed research results; each source's SHA-256 is of the file "
                   f"at commit {commit}.", "sources": {}}
    for rel, pick in [
        ("research/phase5/results/desk_tells.json", ["model_test", "model_test_per_session", "economics_test",
                                                      "baselines_test", "control_shuffled_labels"]),
        ("research/phase5/results/news_sentiment.json", ["data", "test"]),
    ]:
        raw = subprocess.run(["git", "show", f"{commit}:{rel}"], cwd=ROOT, capture_output=True, check=True).stdout
        d = json.loads(raw)
        out["sources"][rel] = {"sha256": hashlib.sha256(raw).hexdigest(), **{k: d[k] for k in pick if k in d}}
    return out


def print_pdf(md: Path, pdf: Path) -> bool:
    chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    pandoc = shutil.which("pandoc")
    if not (pandoc and chrome.exists()):
        return False
    css = ("html,body{max-width:none!important;padding:0!important;margin:0!important}"
           "body{font-family:-apple-system,Helvetica,Arial,sans-serif;font-size:8.3pt;line-height:1.2}"
           "code{white-space:pre-wrap!important;word-break:break-word;overflow-wrap:anywhere}"
           "table{table-layout:fixed}"
           "h1{font-size:12.5pt;margin:0 0 3pt}h2{font-size:10pt;margin:6pt 0 2pt}p{margin:2pt 0}"
           "table{border-collapse:collapse;width:100%}td,th{border:1px solid #bbb;padding:1.5pt 3pt;vertical-align:top}"
           "th{text-align:left;background:#f2f2f2}th:first-child,td:first-child{width:12%}td:first-child{font-weight:600}"
           "code{font-size:7.6pt}col:first-child{width:12%!important}col:last-child{width:88%!important}"
           "@page{size:Letter;margin:0.45in}")
    with tempfile.TemporaryDirectory() as t:
        html = Path(t) / "runbook.html"
        subprocess.run([pandoc, str(md), "-s", "--metadata", "title= ", "-o", str(html)], check=True)
        html.write_text(html.read_text().replace("</head>", f"<style>{css}</style></head>")
                        .replace('<header id="title-block-header">\n<h1 class="title"> </h1>\n</header>', ""))
        subprocess.run([str(chrome), "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                        f"--print-to-pdf={pdf}", html.as_uri()], capture_output=True, check=True, timeout=60)
    return pdf.exists()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--commit", default="HEAD")
    ap.add_argument("--evidence", type=Path, help="directory with GIT_FLOW.md, VERIFICATION.txt and evidence/")
    ap.add_argument("--runbook-pdf", type=Path, help="pre-rendered one-page PDF of RUNBOOK_wk.md")
    a = ap.parse_args()
    if git("status", "--porcelain", "--untracked-files=no").strip():
        sys.exit("uncommitted changes: commit first, the package must match a commit")
    commit = git("rev-parse", a.commit).strip()
    out = a.out.resolve() / NAME
    if out.exists():
        sys.exit("choose a new output directory to preserve the existing package")
    code = out / "code"
    code.mkdir(parents=True)

    tar = subprocess.run(["git", "archive", "--format=tar", commit], cwd=ROOT, capture_output=True, check=True).stdout
    skipped = []
    with tarfile.open(fileobj=io.BytesIO(tar)) as tf:
        for m in tf.getmembers():
            if not m.isfile():
                continue
            if any(re.search(p, m.name) for p in EXCLUDE):
                skipped.append(m.name)
                continue
            dest = code / m.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(tf.extractfile(m).read())
            dest.chmod(m.mode & 0o777)

    for src, dst in [("docs/wk/HW9_SUBMISSION_README.md", "README.md"), ("docs/wk/HW9_wk.md", "HW9_WRITEUP.md"),
                     ("docs/wk/HW9_TRACEABILITY_wk.md", "TRACEABILITY_MATRIX.md"), ("docs/wk/RUNBOOK_wk.md", "RUNBOOK.md")]:
        shutil.move(code / src, out / dst)
    if a.evidence:
        for name in ["GIT_FLOW.md", "VERIFICATION.txt"]:
            shutil.copyfile(a.evidence / name, out / name)
        shutil.copytree(a.evidence / "evidence", out / "evidence")
    (out / "HELDOUT_SUMMARY.json").write_text(json.dumps(heldout_summary(commit), indent=1) + "\n")
    if a.runbook_pdf:
        shutil.copyfile(a.runbook_pdf, out / "RUNBOOK.pdf")
        pdf_ok = True
    else:
        pdf_ok = print_pdf(out / "RUNBOOK.md", out / "RUNBOOK.pdf")
    (out / "PACKAGE_INFO.txt").write_text(
        f"commit {commit}\nhttps://github.com/WingKei67/2026Autumn-6/commit/{commit}\n"
        f"Four docs/wk markdown files moved to the root as shown in the builder.\nGit archive excludes {len(skipped)} files (rules in scripts/hw9_package_wk.py):\n"
        + "".join(f"  {s}\n" for s in sorted(skipped)) + f"RUNBOOK.pdf: {'printed' if pdf_ok else 'not built'}\n")

    problems = []
    for p in sorted(out.rglob("*")):
        rel = p.relative_to(out).as_posix()
        if BAD_NAMES.search(rel):
            problems.append(f"{rel}: forbidden name")
        if p.is_file() and p.suffix not in (".png", ".pdf", ".parquet", ".gz"):
            text = p.read_text(errors="ignore")
            problems += [f"{rel}: {why}" for rx, why in FORBIDDEN if rx.search(text)]
    if problems:
        print("\n".join(problems))
        sys.exit("package check FAILED")

    files = sorted(p for p in out.rglob("*") if p.is_file())
    (out / "SHA256SUMS.txt").write_text("".join(f"{sha256(p)}  {p.relative_to(out).as_posix()}\n" for p in files))
    zpath = out.parent / f"{NAME}.zip"
    if zpath.exists():
        sys.exit("refusing to replace an existing ZIP")
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(out.rglob("*")):
            if p.is_file():
                z.write(p, f"{NAME}/{p.relative_to(out).as_posix()}")
    print(f"{zpath}\nsha256 {sha256(zpath)}\n{len(files) + 1} files, commit {commit[:7]}, "
          f"{len(skipped)} excluded, RUNBOOK.pdf {'yes' if pdf_ok else 'no'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
