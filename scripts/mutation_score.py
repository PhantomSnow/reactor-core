#!/usr/bin/env python3
"""Mutation score for reactor-core: how many hand-written mutants does each test suite kill?

Each mutant is one small, deliberate defect in the library (a flipped comparison, a removed
statement, ...). For every mutant the script builds the library and the tests, runs the whole test
suite, and records whether any test failed (mutant killed) or all passed (mutant survived).

Two suites are compared on the same library code (the current src/ and include/; since the
`baseline` tag the only change there is the behaviour-preserving Buffer refactoring of #9):
  baseline  the tests as they were at the `baseline` tag
  current   the tests in the working tree

Usage (Linux or WSL, from the repository root):
  python3 scripts/mutation_score.py              # both suites
  python3 scripts/mutation_score.py --suite current
Writes docs/mutation-results.md and prints the same table.
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEST_TIMEOUT_S = 30  # per test program; a hang counts as a kill

# (id, file, exact text to replace (must occur once), replacement, short description)
MUTANTS = [
    # ---- Buffer ----
    ("M01", "src/Buffer.cpp", "if (len < readable_bytes()) {", "if (len <= readable_bytes()) {",
     "retrieve(R) no longer resets the indices"),
    ("M02", "src/Buffer.cpp", "return len + kCheapPrepend <= writable_bytes() + prependable_bytes();",
     "return len + kCheapPrepend < writable_bytes() + prependable_bytes();",
     "make_space: off-by-one, grows when compacting would do"),
    ("M03", "src/Buffer.cpp", "writer_ = reader_ + readable;", "writer_ = reader_ + readable - 1;",
     "make_space: compaction drops the last byte"),
    ("M04", "src/Buffer.cpp", "if (writable_bytes() < len) {", "if (writable_bytes() <= len) {",
     "ensure_writable: makes space even when the data fits exactly"),
    ("M05", "src/Buffer.cpp", "writable < sizeof(extrabuf) ? 2 : 1", "writable < sizeof(extrabuf) ? 1 : 1",
     "read_fd: never reads into the 64 KB extra buffer"),
    ("M06", "src/Buffer.cpp", "return pos == end ? nullptr : pos;", "return pos;",
     "find_crlf: returns end instead of nullptr when there is no CRLF"),
    # ---- TimerQueue ----
    ("M07", "src/Timer.cpp", "if (delta < microseconds(100)) {", "if (false) {",
     "reset_timerfd: no 100 us minimum (a zero delay disarms the timer)"),
    ("M08", "src/Timer.cpp",
     "if (timer->repeat() && canceling_timers_.find(key) == canceling_timers_.end()) {",
     "if (timer->repeat()) {", "reset: a repeating timer cancelled in its batch is rescheduled"),
    ("M09", "src/Timer.cpp", "} else if (calling_expired_timers_) {", "} else if (false) {",
     "cancel_in_loop: cancelling a timer whose batch is running is lost"),
    ("M10", "src/Timer.cpp", "timers_.empty() || when < timers_.begin()->first",
     "timers_.empty() || when > timers_.begin()->first",
     "insert: re-arms the timerfd for a later timer instead of an earlier one"),
    ("M11", "include/tinynet/Timer.h", "return interval_ > Duration::zero();",
     "return interval_ >= Duration::zero();", "Timer::repeat: one-shot timers repeat"),
    # ---- TcpConnection ----
    ("M12", "src/TcpConnection.cpp",
     "void TcpConnection::send(std::string_view data) {\n    if (state_ != State::kConnected) {\n        return;\n    }",
     "void TcpConnection::send(std::string_view data) {",
     "send(string_view): no state check"),
    ("M13", "src/TcpConnection.cpp",
     "void TcpConnection::send(Buffer* buf) {\n    if (state_ != State::kConnected) {\n        return;\n    }",
     "void TcpConnection::send(Buffer* buf) {",
     "send(Buffer*): no state check"),
    ("M14", "src/TcpConnection.cpp", "if (remaining == 0 && write_complete_cb_) {",
     "if (remaining != 0 && write_complete_cb_) {", "direct send: write-complete callback never queued"),
    ("M15", "src/TcpConnection.cpp", "fault = true;", "(void)0;",
     "send_in_loop: data sent to a reset peer is queued instead of dropped"),
    ("M16", "src/TcpConnection.cpp", "old_len + remaining >= high_water_mark_ && old_len < high_water_mark_ &&",
     "old_len + remaining >= high_water_mark_ &&", "high-water-mark callback fires on every send above the mark"),
    ("M17", "src/TcpConnection.cpp", "            channel_->disable_writing();\n", "",
     "handle_write: keeps watching EPOLLOUT after the buffer is drained"),
    ("M18", "src/TcpConnection.cpp",
     "            if (state_ == State::kDisconnecting) {\n                shutdown_in_loop();\n            }\n", "",
     "handle_write: no FIN after a pending shutdown is flushed"),
    ("M19", "src/TcpConnection.cpp", "        handle_close();\n    } else {\n        errno = saved_errno;",
     "    } else {\n        errno = saved_errno;", "handle_read: peer EOF does not close the connection"),
    ("M20", "src/TcpConnection.cpp",
     "    if (state_ == State::kDisconnected) {\n        return;\n    }\n    state_ = State::kDisconnected;",
     "    state_ = State::kDisconnected;", "handle_close: no guard against closing twice"),
    ("M21", "src/TcpConnection.cpp",
     "void TcpConnection::force_close() {\n    State s = state_;\n    if (s == State::kConnected || s == State::kDisconnecting) {",
     "void TcpConnection::force_close() {\n    State s = state_;\n    if (s == State::kConnected) {",
     "force_close: ignored while disconnecting"),
]


def run(cmd, cwd, timeout=None):
    return subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, timeout=timeout)


def prepare_tree(suite, workdir):
    """Copy the library and the chosen test suite into workdir."""
    for name in ("CMakeLists.txt", "cmake", "include", "src"):
        src = os.path.join(REPO, name)
        dst = os.path.join(workdir, name)
        (shutil.copytree if os.path.isdir(src) else shutil.copy2)(src, dst)
    tests = os.path.join(workdir, "tests")
    if suite == "current":
        shutil.copytree(os.path.join(REPO, "tests"), tests)
    else:
        os.makedirs(tests)
        names = run(["git", "ls-tree", "--name-only", "baseline", "tests/"], REPO).stdout.split()
        for path in names:
            content = subprocess.run(["git", "show", f"baseline:{path}"], cwd=REPO,
                                     stdout=subprocess.PIPE, check=True).stdout
            with open(os.path.join(workdir, path), "wb") as f:
                f.write(content)


def build(build_dir):
    r = run(["cmake", "--build", build_dir, "-j", str(os.cpu_count() or 2)], REPO)
    return r.returncode == 0, r.stdout


def run_tests(build_dir):
    """True if every test passed."""
    r = run(["ctest", "--test-dir", build_dir, "-j", str(os.cpu_count() or 2),
             "--timeout", str(TEST_TIMEOUT_S), "--output-on-failure"], REPO, timeout=600)
    failed = [l.split(" - ")[1].split(" ")[0] for l in r.stdout.splitlines()
              if " - " in l and ("(Failed)" in l or "(Timeout)" in l or "(Subprocess" in l)]
    return r.returncode == 0, failed


def evaluate(suite):
    workdir = tempfile.mkdtemp(prefix=f"mut-{suite}-")
    prepare_tree(suite, workdir)
    build_dir = os.path.join(workdir, "build")
    r = run(["cmake", "-S", workdir, "-B", build_dir, "-DCMAKE_BUILD_TYPE=Debug",
             "-DTINYNET_BUILD_EXAMPLES=OFF", "-DTINYNET_BUILD_BENCHMARKS=OFF"], REPO)
    if r.returncode != 0:
        sys.exit(f"[{suite}] configure failed:\n{r.stdout}")
    ok, out = build(build_dir)
    if not ok:
        sys.exit(f"[{suite}] build failed:\n{out}")
    passed, failed = run_tests(build_dir)
    if not passed:
        sys.exit(f"[{suite}] unmutated code fails tests {failed}; fix that first")

    results = {}
    for mid, rel, old, new, _ in MUTANTS:
        path = os.path.join(workdir, rel)
        with open(path, encoding="utf-8") as f:
            original = f.read()
        if original.count(old) != 1:
            sys.exit(f"{mid}: expected exactly one match in {rel}, found {original.count(old)}")
        with open(path, "w", encoding="utf-8") as f:
            f.write(original.replace(old, new))
        t0 = time.time()
        ok, _ = build(build_dir)
        if not ok:
            results[mid] = ("compile error", [])
        else:
            passed, failed = run_tests(build_dir)
            results[mid] = ("survived" if passed else "killed", failed)
        with open(path, "w", encoding="utf-8") as f:
            f.write(original)
        print(f"[{suite}] {mid}: {results[mid][0]:13s} {', '.join(results[mid][1])}  ({time.time() - t0:.0f}s)",
              flush=True)
    shutil.rmtree(workdir, ignore_errors=True)
    return results


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--suite", choices=["baseline", "current", "both"], default="both")
    args = ap.parse_args()
    suites = ["baseline", "current"] if args.suite == "both" else [args.suite]
    all_results = {s: evaluate(s) for s in suites}

    lines = ["| Mutant | File | Defect | " + " | ".join(suites) + " |",
             "| --- | --- | --- | " + " | ".join("---" for _ in suites) + " |"]
    for mid, rel, _, _, desc in MUTANTS:
        cells = []
        for s in suites:
            status, failed = all_results[s][mid]
            cells.append(f"{status} ({', '.join(failed)})" if failed else status)
        lines.append(f"| {mid} | `{os.path.basename(rel)}` | {desc} | " + " | ".join(cells) + " |")
    lines.append("")
    for s in suites:
        killed = sum(1 for v in all_results[s].values() if v[0] == "killed")
        valid = sum(1 for v in all_results[s].values() if v[0] != "compile error")
        lines.append(f"- **{s}**: {killed} / {valid} mutants killed ({100 * killed / valid:.1f}%)")
    table = "\n".join(lines)
    print("\n" + table)
    out = os.path.join(REPO, "docs", "mutation-results.md")
    with open(out, "w", encoding="utf-8") as f:
        f.write("# Mutation results\n\nGenerated by `scripts/mutation_score.py`.\n\n" + table + "\n")


if __name__ == "__main__":
    main()
