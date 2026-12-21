#!/usr/bin/env python3
"""Tests written vs. code written over the project's history (Category 3 "TDD journey").

Walks the first-parent history from the `baseline` tag to a ref (default HEAD) and, for each
commit, counts non-blank lines in:
  library code   src/, include/
  test code      tests/, fuzz/*.cpp
It writes docs/tests-vs-code.csv (the table) and docs/tests-vs-code.png (the chart).

Usage (from the repository root):
  python3 scripts/tests_vs_code.py            # baseline .. HEAD
  python3 scripts/tests_vs_code.py origin/main
"""
import csv
import os
import re
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CODE_EXT = (".cpp", ".cc", ".h", ".hpp")


def git(*args):
    return subprocess.run(["git", *args], cwd=REPO, stdout=subprocess.PIPE, check=True,
                          text=True, errors="replace").stdout


def category(path):
    if not path.endswith(CODE_EXT):
        return None
    if path.startswith(("src/", "include/")):
        return "library"
    if path.startswith("tests/") or path.startswith("fuzz/"):
        return "tests"
    return None


def count(commit):
    totals = {"library": 0, "tests": 0}
    for path in git("ls-tree", "-r", "--name-only", commit).split("\n"):
        cat = category(path)
        if cat:
            text = git("show", f"{commit}:{path}")
            totals[cat] += sum(1 for line in text.split("\n") if line.strip())
    return totals


def main():
    ref = sys.argv[1] if len(sys.argv) > 1 else "HEAD"
    commits = ["baseline"] + git("rev-list", "--first-parent", "--reverse", f"baseline..{ref}").split()
    rows = []
    for c in commits:
        date, subject = git("log", "-1", "--date=short", "--format=%ad%x09%s", c).strip().split("\t", 1)
        t = count(c)
        rows.append({"commit": git("rev-parse", "--short", f"{c}^{{commit}}").strip(), "date": date, "subject": subject,
                     "library_lines": t["library"], "test_lines": t["tests"]})

    with open(os.path.join(REPO, "docs", "tests-vs-code.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    for r in rows:
        print(f"{r['date']}  lib {r['library_lines']:5d}  tests {r['test_lines']:5d}  {r['subject']}")

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    SHORT = [("test strategy", "Test\nstrategy"), ("Buffer unit", "Buffer\ntests"),
             ("TimerQueue", "Timer\ntests"), ("Actions", "CI"),
             ("fuzzing campaign", "Repeated\nfuzzing"), ("fuzz campaign", "Repeated\nfuzzing"),
             ("fuzzer", "Fuzz\nharness"),
             ("#26", "TcpConnection\ntests"), ("TcpConnection", "TcpConnection\ntests"),
             ("mutation", "Mutation\nscore"),
             ("refactor", "Refactor\n(#9)"), ("#12", "Chart\n(#12)")]

    # The chart shows only the changes that moved library or test code; commits that touch
    # neither (docs, CI settings) are kept in the CSV but would only add flat steps here.
    rows = [r for i, r in enumerate(rows)
            if i == 0 or (r["library_lines"], r["test_lines"])
            != (rows[i - 1]["library_lines"], rows[i - 1]["test_lines"])]

    def label(r, i):
        if i == 0:
            return "baseline\n(pre-course)"
        for key, text in SHORT:
            if key.lower() in r["subject"].lower():
                return text
        return r["subject"][:12]

    x = list(range(len(rows)))
    lib = [r["library_lines"] for r in rows]
    tst = [r["test_lines"] for r in rows]
    ink, muted, grid = "#1f1f1f", "#6b6b6b", "#e6e6e6"
    blue, orange = "#257de0", "#f47230"

    fig, ax = plt.subplots(figsize=(11, 5.2), dpi=160)
    ax.step(x, lib, where="post", color=blue, linewidth=2)
    ax.step(x, tst, where="post", color=orange, linewidth=2, linestyle=(0, (5, 2)))
    ax.plot(x, lib, "o", color=blue, markersize=6, markeredgecolor="white", markeredgewidth=1.5)
    ax.plot(x, tst, "s", color=orange, markersize=6, markeredgecolor="white", markeredgewidth=1.5)
    # direct labels at the line ends, in text ink (identity is carried by the marks beside them)
    ax.annotate(f"Library code  {lib[-1]:,}", (x[-1], lib[-1]), xytext=(10, 0),
                textcoords="offset points", va="center", color=ink, fontsize=10)
    ax.annotate(f"Test code  {tst[-1]:,}", (x[-1], tst[-1]), xytext=(10, 0),
                textcoords="offset points", va="center", color=ink, fontsize=10)
    ax.annotate(f"{lib[0]:,}", (0, lib[0]), xytext=(0, 9), textcoords="offset points",
                ha="center", color=muted, fontsize=9)
    ax.annotate(f"{tst[0]:,}", (0, tst[0]), xytext=(0, -15), textcoords="offset points",
                ha="center", color=muted, fontsize=9)
    pending = [i for i, r in enumerate(rows) if r["subject"].startswith("local:")]
    if pending:  # changes that exist only locally, not yet merged on GitHub
        ax.axvspan(pending[0] - 0.5, x[-1] + 0.5, color="#f3f3f3", zorder=0)
        ax.text(pending[0] - 0.4, 80, "not yet merged", color=muted, fontsize=9)
    ax.set_xticks(x)
    ax.set_xticklabels([label(r, i) for i, r in enumerate(rows)], fontsize=8, color=muted)
    ax.set_ylabel("Non-blank lines of C++", color=muted)
    ax.set_ylim(0, max(max(lib), max(tst)) * 1.15)
    ax.set_xlim(-0.4, len(rows) - 1 + 1.6)
    ax.grid(axis="y", color=grid, linewidth=1)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(grid)
    ax.tick_params(axis="y", colors=muted, length=0)
    ax.tick_params(axis="x", length=0)
    ax.set_title("Tests written vs. code written, per change to library or test code", loc="left", color=ink,
                 fontsize=12, fontweight="bold")
    fig.tight_layout()
    fig.savefig(os.path.join(REPO, "docs", "tests-vs-code.png"))


if __name__ == "__main__":
    main()
