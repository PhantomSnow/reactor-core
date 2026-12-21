# Fuzzing

## Buffer fuzzer (#7)

`fuzz/buffer_fuzzer.cpp` is a [libFuzzer](https://llvm.org/docs/LibFuzzer.html) harness for
`tinynet::Buffer`, built with AddressSanitizer and UndefinedBehaviorSanitizer.

### How it works

1. libFuzzer generates byte strings and keeps those that reach new code (coverage-guided).
2. The harness decodes each byte string into a sequence of Buffer operations: `append`,
   `retrieve`, `retrieve_as_string`, `retrieve_all`, `prepend`, writing in place through
   `ensure_writable` / `begin_write` / `has_written`, `find_crlf` and `retrieve_until`.
3. Each operation is repeated on a `std::string` **reference model**. After every operation the
   harness checks:
   - the Buffer holds exactly the model's bytes, in order
   - `prependable + readable + writable == capacity`
   - `append` follows the space rules from the test strategy (section 5): fits without moving,
     compacts without growing when `len + 8 <= W + P`, grows otherwise
   - `find_crlf` returns the same position as `std::string::find("\r\n")`
4. A failed check calls `__builtin_trap()`. libFuzzer reports it as a crash and writes the input
   to a `crash-<hash>` file, which reproduces the failure exactly.

Sanitizers catch crashes and memory errors. The reference model and the invariants catch the
other kind of defect: wrong results that do not crash.

The preconditions that `Buffer` enforces with `assert` (`retrieve(n)` with `n <= readable`,
`prepend(n)` with `n <= prependable`) are respected by the harness, so an assertion firing would be
a real defect. This is how the `assert` branches listed as intentionally uncovered in the test
strategy are still exercised: the fuzzer runs millions of operation sequences right up to those
limits.

### Results (2026-11-26, Clang 18.1, `-O1`, ASan + UBSan)

| Run | Executions | Speed | Coverage (`cov` / `ft`) | Corpus | Result |
| --- | ---: | ---: | --- | ---: | --- |
| First version of the harness | 1 228 | — | — | — | Crash: **harness bug**, see below |
| Fixed harness, 5 minutes | 6 514 740 | 21 643 exec/s | 229 / 1 571 | 353 inputs | No defects found |

### A defect in the harness, found by the fuzzer

The first version checked the "compacts" rule as `len <= W + P - 8`. After a `prepend`, the
prependable space P can be smaller than 8. Because the values are unsigned (`size_t`),
`W + P - 8` then wraps around to a huge number, and the harness wrongly expected compaction.

| Before `append(11)` | After |
| --- | --- |
| W = 0, P = 2, capacity = 8 | capacity = 19 (grew, which is correct) |

`Buffer` itself was right: it writes the condition as `W + P < len + 8`, with no subtraction, so it
cannot underflow. The harness was changed to the same form (`len + 8 <= W + P`), and the input that
exposed the problem was kept in the corpus as `regress-prepend-underflow`.

### Mutation check

The same off-by-one used for #4 (changing `<` to `<=` in `Buffer::make_space`) was given to the
fuzzer, without telling it anything about that boundary:

| Suite | Result on the mutant |
| --- | --- |
| Original unit tests (6) | Not detected |
| Unit tests after #4 (B-06) | Detected |
| Buffer fuzzer | Detected after about 6 700 executions (under 1 second) |

The unit test found it because the boundary was worked out by hand; the fuzzer found it without
anyone having to think of that boundary.

## Repeated runs (2026-12-10)

One 5-minute run says little: libFuzzer is random, so a single run can be lucky or unlucky.
`scripts/fuzz_campaign.py` runs the fuzzer several times independently (own `-seed`, own copy of
the seed corpus, all in parallel) and records each run.

Environment: cloud VM with 2 vCPUs (Intel Xeon, 2.1 GHz), Ubuntu 24.04, Clang 18.1.3, `-O1`,
ASan + UBSan, the same flags as the CI job. The three runs shared the two vCPUs, so each run's
speed is lower than the single 5-minute run above.

```bash
python3 scripts/fuzz_campaign.py campaign --runs 3 --seconds 3600
```

| Run (seed) | Time | Executions | Speed | cov / ft | Corpus files | Result |
| --- | ---: | ---: | ---: | --- | ---: | --- |
| 1 | 3 601 s | 52 648 310 | 14 620 /s | 229 / 1 585 | 361 | no crash |
| 2 | 3 601 s | 45 481 611 | 12 630 /s | 229 / 1 583 | 371 | no crash |
| 3 | 3 601 s | 48 876 741 | 13 573 /s | 229 / 1 587 | 366 | no crash |
| **Total** | 3 h | **147 006 662** | | | | **no crash** |

Coverage over time (`cov` = code edges reached, `ft` = finer-grained features):

| Run | 1 min | 5 min | 15 min | 30 min | 60 min |
| --- | --- | --- | --- | --- | --- |
| 1 | 229 / 1 566 | 229 / 1 576 | 229 / 1 583 | 229 / 1 584 | 229 / 1 585 |
| 2 | 229 / 1 564 | 229 / 1 575 | 229 / 1 577 | 229 / 1 578 | 229 / 1 583 |
| 3 | 229 / 1 563 | 229 / 1 578 | 229 / 1 585 | 229 / 1 586 | 229 / 1 587 |

Merging the three corpora (`-merge=1`) gives 366 inputs with 1 588 features, only one more than
the best single run.

What this shows:

- All three runs reach the same 229 edges within the first minute and never find another one. The
  harness has reached every edge it can; the extra hour only explores more *combinations*
  (`ft` grows by about 20).
- The three runs end almost at the same point, and merging adds almost nothing, so the result does
  not depend on a lucky seed.
- 147 million operation sequences found no defect in Buffer.

### Which Buffer code the fuzzer reaches

The merged corpus was replayed on a coverage build (Clang `--coverage`, read with
`llvm-cov gcov` and gcovr). Every branch outcome of `src/Buffer.cpp` is reached except:

| Not reached | Why |
| --- | --- |
| `read_fd` (lines 67–86) | The harness does not call it: it needs a file descriptor. Unit tests B-09..B-13 cover it |
| The failing side of the four `assert`s (lines 20, 29, 42, 51) | The harness respects the preconditions; an assert firing would be a defect |
| Exception edges on lines 15, 30, 33 | Only taken if `std::search` or `std::string` throws (out of memory) |

### The fuzzer against the Buffer mutants

The six Buffer mutants from the mutation run (`docs/mutation.md`) were each given to the fuzzer,
three times with different seeds, for at most 300 seconds:

```bash
python3 scripts/fuzz_campaign.py mutants --runs 3 --seconds 300
```

| Mutant | Defect | Seed 1 | Seed 2 | Seed 3 |
| --- | --- | --- | --- | --- |
| M01 | `retrieve(R)` does not reset the indices | survived 300 s | survived 300 s | survived 300 s |
| M02 | `make_space` off-by-one | killed, 0.7 s, 8 094 execs | killed, 0.7 s, 15 826 execs | killed, 0.5 s, 12 406 execs |
| M03 | compaction drops the last byte | killed, 0.2 s, 364 execs | killed, 0.3 s, 8 081 execs | killed, 0.2 s, 2 620 execs |
| M04 | `ensure_writable` makes space when the data fits | killed, 0.4 s, 5 392 execs | killed, 0.7 s, 26 210 execs | killed, 0.4 s, 8 261 execs |
| M05 | `read_fd` never uses the extra buffer | survived 300 s | survived 300 s | survived 300 s |
| M06 | `find_crlf` returns end instead of null | killed, 0.1 s, 3 execs | killed, 0.1 s, 3 execs | killed, 0.1 s, 3 execs |

Two survivors, for two different reasons:

- **M05** is in `read_fd`, which the harness never calls. No amount of fuzzing can find it; the unit
  tests do.
- **M01** *was* executed millions of times, but the harness had no check that could see it: the data
  stays correct, only the read index is not reset, so space is wasted. This was a gap in the
  harness's oracle, the same lesson as the unit-test survivors. The harness now also checks that
  an empty buffer has its indices reset (`prependable == 8` whenever nothing is readable). After
  that change:

| Mutant | Seed 1 | Seed 2 | Seed 3 |
| --- | --- | --- | --- |
| M01 (harness with the new check) | killed, 0.2 s, 323 execs | killed, 0.3 s, 4 710 execs | killed, 0.4 s, 6 557 execs |

The new check was first run on the unmodified library (2 runs × 120 s, 4.35 million executions, no
crash), so it does not report false failures. The 3 × 1 hour campaign above was run *before* this
check was added; the weekly `fuzz-long` workflow runs the current harness.

### Second campaign with the stronger oracle (2026-12-16)

Because the first campaign used the weaker oracle (it could not see M01), the campaign was run again
with the current harness (index-reset invariant included) on the code after the #9 refactor
(commit `cbe960c`). Same environment and command as above
(`python3 scripts/fuzz_campaign.py campaign --runs 3 --seconds 3600`, 2 vCPUs, Clang 18.1.3,
ASan + UBSan).

| Run (seed) | Time | Executions | Speed | cov / ft | Corpus files | Result |
| --- | ---: | ---: | ---: | --- | ---: | --- |
| 1 | 3601 s | 44,676,648 | 12,406/s | 232 / 1605 | 361 | no crash |
| 2 | 3601 s | 39,511,076 | 10,972/s | 232 / 1605 | 372 | no crash |
| 3 | 3602 s | 52,926,354 | 14,697/s | 232 / 1604 | 352 | no crash |
| **Total** | 3 h | **137,114,078** | | | merged 359 | **no crash** |

| Run | 1 min | 5 min | 15 min | 30 min | 60 min |
| --- | --- | --- | --- | --- | --- |
| 1 | 232 / 1576 | 232 / 1602 | 232 / 1602 | 232 / 1603 | 232 / 1605 |
| 2 | 232 / 1575 | 232 / 1597 | 232 / 1598 | 232 / 1604 | 232 / 1605 |
| 3 | 232 / 1584 | 232 / 1593 | 232 / 1597 | 232 / 1602 | 232 / 1604 |

- Both the harness (new invariant) and the library (#9) changed since the first campaign, so the
  edge count (232 vs 229) and the total executions (137,114,078 vs 147,006,662) are not directly
  comparable. As in the first campaign, all three runs reach their final edge count within the
  first minute.
- First and second campaign together: 284,120,740 executions, no crash.

Unit tests and fuzzer complement each other: the fuzzer finds M02–M04 in under a second without
anyone working out the boundary, while the unit tests are the only thing that reaches `read_fd`.

## Corpus

`fuzz/corpus/buffer/` holds small starting inputs and every reproducer worth keeping. CI copies it
to a scratch directory before fuzzing, so new inputs found in CI are not committed automatically.

| File | Purpose |
| --- | --- |
| `empty_ops`, `append_small`, `http_like`, `mixed` | Hand-made seeds |
| `regress-prepend-underflow` | Reproducer of the harness bug above |

## In CI

The `fuzz (buffer, 60s)` job runs the fuzzer for 60 seconds on every pull request and push to
`main`. Its statistics are shown on the run's summary page; if it crashes, the reproducer is
uploaded as the `fuzz-crashes` artifact.

## Long runs on GitHub

The `fuzz-long` workflow (`.github/workflows/fuzz-long.yml`) runs `scripts/fuzz_campaign.py
campaign` weekly and on demand (`gh workflow run fuzz-long -f runs=3 -f seconds=3600`). Its
tables appear on the run's summary page; logs, corpora and any reproducer are uploaded as the
`fuzz-long-results` artifact.

## How to run locally

Requires Clang with the libFuzzer runtime (on Ubuntu: `clang` and `libclang-rt-18-dev`).

```bash
CC=clang CXX=clang++ cmake -S . -B build-fuzz -DCMAKE_BUILD_TYPE=Debug -DCMAKE_CXX_FLAGS="-O1 -g" \
    -DTINYNET_BUILD_FUZZERS=ON -DTINYNET_SANITIZER="address,undefined" \
    -DTINYNET_BUILD_TESTS=OFF -DTINYNET_BUILD_EXAMPLES=OFF -DTINYNET_BUILD_BENCHMARKS=OFF
cmake --build build-fuzz --target buffer_fuzzer
mkdir -p /tmp/corpus && cp fuzz/corpus/buffer/* /tmp/corpus/
./build-fuzz/fuzz/buffer_fuzzer -max_total_time=300 /tmp/corpus

# Reproduce a crash:
./build-fuzz/fuzz/buffer_fuzzer crash-<hash>
```
