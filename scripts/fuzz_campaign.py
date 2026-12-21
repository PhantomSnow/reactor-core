#!/usr/bin/env python3
"""Repeated fuzzing of the Buffer harness, and the fuzzer's kill rate on the Buffer mutants.

Two modes (Linux or WSL with Clang and the libFuzzer runtime, from the repository root):

  python3 scripts/fuzz_campaign.py campaign --runs 3 --seconds 3600
      N independent runs in parallel, each with its own -seed and its own copy of the seed corpus.
      Records executions, speed, coverage (cov/ft) over time, corpus size and any crash, then merges
      the corpora to see how much the runs overlap.

  python3 scripts/fuzz_campaign.py mutants --runs 3 --seconds 300
      For each Buffer mutant of scripts/mutation_score.py: build the fuzzer against the mutant and
      run it N times (different seeds) for at most --seconds. A crash (trap, sanitizer report or
      assert) kills the mutant; the time and executions until the crash are recorded.

Build flags are the ones the CI fuzz job uses: Clang, -O1 -g, ASan + UBSan.
Results go to fuzz-results/ (raw logs) and are printed as markdown tables.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "scripts"))
from mutation_score import MUTANTS  # noqa: E402

SEED_CORPUS = os.path.join(REPO, "fuzz", "corpus", "buffer")
OUT = os.path.join(REPO, "fuzz-results")
CHECKPOINTS = [60, 300, 900, 1800, 3600]  # seconds at which coverage is sampled
STATUS = re.compile(r"^#(\d+)\s+\w+\s+cov: (\d+) ft: (\d+) corp: (\d+)/")


def build_fuzzer(src_dir, build_dir):
    env = dict(os.environ, CC="clang", CXX="clang++")
    cmd = ["cmake", "-S", src_dir, "-B", build_dir, "-DCMAKE_BUILD_TYPE=Debug",
           "-DCMAKE_CXX_FLAGS=-O1 -g", "-DTINYNET_BUILD_FUZZERS=ON",
           "-DTINYNET_SANITIZER=address,undefined", "-DTINYNET_BUILD_TESTS=OFF",
           "-DTINYNET_BUILD_EXAMPLES=OFF", "-DTINYNET_BUILD_BENCHMARKS=OFF"]
    for c in (cmd, ["cmake", "--build", build_dir, "-j", "--target", "buffer_fuzzer"]):
        r = subprocess.run(c, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if r.returncode != 0:
            return None, r.stdout
    return os.path.join(build_dir, "fuzz", "buffer_fuzzer"), ""


def fuzz_once(binary, seed, seconds, workdir, log_path):
    """Run the fuzzer once; return a dict of results. Each log line is prefixed with elapsed time."""
    corpus = os.path.join(workdir, "corpus")
    shutil.copytree(SEED_CORPUS, corpus)
    cmd = [binary, f"-seed={seed}", f"-max_total_time={seconds}", "-print_final_stats=1",
           f"-artifact_prefix={workdir}/", corpus]
    env = dict(os.environ, ASAN_OPTIONS="abort_on_error=0", UBSAN_OPTIONS="halt_on_error=1")
    t0 = time.time()
    last = None
    samples = {}
    stats = {}
    with open(log_path, "w") as log:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             errors="replace", env=env)
        for line in p.stdout:
            t = time.time() - t0
            log.write(f"[{t:8.1f}] {line}")
            m = STATUS.match(line)
            if m:
                last = (t, *map(int, m.groups()))
                for cp in CHECKPOINTS:
                    if t <= cp:
                        samples[cp] = last  # the latest status line at or before each checkpoint
            if line.startswith("stat::"):
                k, v = line.split(":", 2)[2].split(":")
                stats[k.strip()] = int(v)
        p.wait()
    elapsed = time.time() - t0
    crashes = [f for f in os.listdir(workdir) if f.startswith(("crash-", "timeout-", "oom-"))]
    return {
        "seed": seed,
        "seconds": round(elapsed, 1),
        "execs": stats.get("number_of_executed_units", last[1] if last else 0),
        "exec_per_sec": stats.get("average_exec_per_sec", 0),
        "cov": last[2] if last else None,
        "ft": last[3] if last else None,
        "corpus": len(os.listdir(corpus)),
        "crash": crashes[0] if crashes else None,
        "coverage_over_time": {cp: {"cov": s[2], "ft": s[3]} for cp, s in sorted(samples.items())
                               if cp <= seconds},
        "exit_code": p.returncode,
    }


def run_parallel(binary, seeds, seconds, tag):
    results = [None] * len(seeds)

    def worker(i, seed):
        workdir = os.path.join(OUT, f"{tag}-seed{seed}")
        shutil.rmtree(workdir, ignore_errors=True)
        os.makedirs(workdir)
        results[i] = fuzz_once(binary, seed, seconds, workdir, os.path.join(workdir, "fuzz.log"))

    threads = [threading.Thread(target=worker, args=(i, s)) for i, s in enumerate(seeds)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def campaign(args):
    binary, err = build_fuzzer(REPO, os.path.join(REPO, "build-fuzz"))
    if not binary:
        sys.exit("build failed:\n" + err)
    seeds = list(range(1, args.runs + 1))
    results = run_parallel(binary, seeds, args.seconds, "campaign")

    # Merge the corpora: how many inputs are still needed once all runs are combined?
    merged = os.path.join(OUT, "campaign-merged")
    shutil.rmtree(merged, ignore_errors=True)
    os.makedirs(merged)
    dirs = [os.path.join(OUT, f"campaign-seed{s}", "corpus") for s in seeds]
    r = subprocess.run([binary, "-merge=1", f"-artifact_prefix={merged}/", merged, *dirs], stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True)
    m = re.findall(r"MERGE-OUTER: (\d+) new files with (\d+) new features", r.stdout)
    merged_info = {"files": len(os.listdir(merged)), "features": int(m[-1][1]) if m else None}

    with open(os.path.join(OUT, "campaign.json"), "w") as f:
        json.dump({"runs": results, "merged": merged_info, "cores": os.cpu_count()}, f, indent=2)

    print(f"\n| Run (seed) | Time | Executions | Speed | cov / ft | Corpus | Result |")
    print("| --- | ---: | ---: | ---: | --- | ---: | --- |")
    for r in results:
        print(f"| {r['seed']} | {r['seconds']:.0f} s | {r['execs']:,} | {r['exec_per_sec']:,}/s | "
              f"{r['cov']} / {r['ft']} | {r['corpus']} | {r['crash'] or 'no crash'} |")
    print(f"\nMerged corpus: {merged_info['files']} inputs, {merged_info['features']} features")
    print("\nCoverage over time (cov / ft):")
    cps = sorted({cp for r in results for cp in r["coverage_over_time"]})
    print("| Run | " + " | ".join(f"{cp // 60} min" for cp in cps) + " |")
    print("| --- | " + " | ".join("---" for _ in cps) + " |")
    for r in results:
        cells = [f"{r['coverage_over_time'][cp]['cov']} / {r['coverage_over_time'][cp]['ft']}"
                 if cp in r["coverage_over_time"] else "" for cp in cps]
        print(f"| {r['seed']} | " + " | ".join(cells) + " |")


def mutants(args):
    buffer_mutants = [m for m in MUTANTS if os.path.basename(m[1]) == "Buffer.cpp"
                      and (not args.only or m[0] in args.only)]
    seeds = list(range(1, args.runs + 1))
    rows = []
    for mid, rel, old, new, desc in buffer_mutants:
        src = tempfile.mkdtemp(prefix=f"fuzzmut-{mid}-")
        for name in ("CMakeLists.txt", "cmake", "include", "src", "fuzz"):
            s = os.path.join(REPO, name)
            (shutil.copytree if os.path.isdir(s) else shutil.copy2)(s, os.path.join(src, name))
        path = os.path.join(src, rel)
        text = open(path, encoding="utf-8").read()
        assert text.count(old) == 1, mid
        open(path, "w", encoding="utf-8").write(text.replace(old, new))
        binary, err = build_fuzzer(src, os.path.join(src, "build"))
        if not binary:
            rows.append((mid, desc, None))
            continue
        res = run_parallel(binary, seeds, args.seconds, f"mutant-{mid}")
        rows.append((mid, desc, res))
        shutil.rmtree(src, ignore_errors=True)
        print(f"{mid}: " + ", ".join(
            f"seed {r['seed']}: {'killed' if r['crash'] else 'survived'} {r['seconds']:.1f}s {r['execs']:,} execs"
            for r in res), flush=True)

    with open(os.path.join(OUT, "mutants.json"), "w") as f:
        json.dump([{"id": m, "defect": d, "runs": r} for m, d, r in rows], f, indent=2)
    print(f"\n| Mutant | Defect | " + " | ".join(f"seed {s}" for s in seeds) + " |")
    print("| --- | --- | " + " | ".join("---" for _ in seeds) + " |")
    for mid, desc, res in rows:
        if res is None:
            print(f"| {mid} | {desc} | " + " | ".join("compile error" for _ in seeds) + " |")
            continue
        cells = [f"killed, {r['seconds']:.1f} s, {r['execs']:,} execs" if r["crash"]
                 else f"survived {r['seconds']:.0f} s" for r in res]
        print(f"| {mid} | {desc} | " + " | ".join(cells) + " |")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["campaign", "mutants"])
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--seconds", type=int, default=3600)
    ap.add_argument("--only", nargs="*", help="mutants mode: only these ids, e.g. M01 M05")
    args = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)
    (campaign if args.mode == "campaign" else mutants)(args)


if __name__ == "__main__":
    main()
