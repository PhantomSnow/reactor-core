# AI Usage Log

Source material for the report's **AI Process Statement** (required for all teams).
Add one entry each time AI meaningfully shapes code, tests, seeds or docs.

## Tools used

| Tool | Used for |
| --- | --- |
| Claude | Proposal, planning, test strategy, test code, coverage measurement |
| | |

## Log

<!-- Copy this template for each entry, newest at the bottom. -->

### YYYY-MM-DD — <short title>

- **Tool:**
- **Task:** (e.g. generate boundary-value tests for Buffer::retrieve)
- **Prompt:** (paste the exact prompt, or the key part of it)
- **Output used:** (file / PR / commit)
- **Verification:** How did you check it was correct? (ran under ASan, failed at first, compared with spec, reviewed by hand ...)
- **What you had to fix:**
- **Good prompt candidate for the report?** yes / no

### 2026-11-26 — Buffer unit tests B-01..B-14 (#4)

- **Tool:** Claude
- **Task:** Write the 14 Buffer test cases defined in the test strategy
- **Prompt:** "go #4 的 Buffer 測試" (after the test strategy listing B-01..B-14 had been reviewed)
- **Output used:** `tests/buffer_test.cpp` (14 new tests)
- **Verification:** all 20 tests pass under ASan and UBSan; coverage re-measured (all reachable `Buffer.cpp` branches covered); mutation check: changing `<` to `<=` in `make_space` is caught by B-06 but not by the 6 original tests
- **What you had to fix:** nothing in the tests; gcovr run from inside the repo left a stray `.gcov` file, so `*.gcov`/`*.gcda`/`*.gcno` were added to `.gitignore`
- **Good prompt candidate for the report?** no

### 2026-11-26 — TimerQueue tests T-01..T-09 (#5)

- **Tool:** Claude
- **Task:** Write the 9 TimerQueue test cases from the test strategy
- **Prompt:** continued from #4 in the same session
- **Output used:** `tests/timer_test.cpp`, `tests/CMakeLists.txt`
- **Verification:** 9/9 pass, 3 runs each under ASan and UBSan; two mutants of `Timer.cpp` checked (both killed, one of them survives the original tests); coverage measured 7 times because results varied
- **What you had to fix:** the EventLoop API cannot create timers with exactly the same expiry, so T-03 and T-06 drive a `TimerQueue` directly. Repeated measurement showed the library total varies between runs (TcpConnection timing), so single-run totals were replaced by per-mode comparisons
- **Good prompt candidate for the report?** no

### 2026-11-26 — Buffer fuzzer (#7)

- **Tool:** Claude
- **Task:** Write a libFuzzer harness for Buffer with a reference model, add it to CMake and CI
- **Prompt:** "開始第7步吧" (start step 7)
- **Output used:** `fuzz/buffer_fuzzer.cpp`, `fuzz/CMakeLists.txt`, `CMakeLists.txt` (`TINYNET_BUILD_FUZZERS`), fuzz job in `ci.yml`, `docs/fuzzing.md`
- **Verification:** the fuzzer itself rejected the first version: the AI-written invariant `len <= W + P - 8` underflows when P < 8 and reported a false crash after 1 228 runs. Diagnosed by replaying the crash input with extra logging; Buffer was correct, the harness was fixed. Then 6.5 M executions without findings, and the `<`/`<=` mutant was detected in under a second
- **What you had to fix:** the unsigned-underflow bug in the AI-written harness (kept as a regression input)
- **Good prompt candidate for the report?** no, but a good **verification** example: AI-written test code can itself be wrong

### 2026-11-30 — TcpConnection tests C-01..C-06 and deterministic coverage (#26)

- **Tool:** Claude
- **Task:** Design and write TcpConnection tests for the C-cases of the test strategy, raise library branch coverage to 70%, and remove the run-to-run coverage variation
- **Prompt:** a structured task list from the user: "【1】C-01–C-03：TcpConnection 測試（最優先）… 目標：TcpConnection 的 branch coverage 從 32–40% 明顯提高，整體 branch coverage 達到 70% 以上 … 順便處理 coverage 每次量都會跳動的問題 … 要能在 sanitizer（ASan/UBSan/TSan）下穩定通過"
- **Output used:** `tests/tcp_connection_test.cpp` (12 tests), `tests/CMakeLists.txt`, TSan added to the CI sanitizer matrix, `docs/test-strategy.md`, `docs/coverage.md`
- **Verification:** each sanitizer build (ASan, UBSan, TSan) ran the new tests 10 times and a plain build 50 times, all passing; the whole suite passes under all three sanitizers; coverage measured 10 times with identical results; the remaining variation was found by diffing per-branch hit counts between runs instead of guessing
- **What you had to fix (AI mistakes):**
  - The first version shrank both the server's send buffer and the client's receive buffer to 4 KB. The 1 MiB flush then ran at a few dozen KB/s (tiny TCP windows), the 3 s timeout expired, and the test hung in `join()`. Only the server's send buffer is shrunk now
  - A test expected the peer to see EOF after `force_close()`. That was a wrong assumption about the library: the fd is closed only when the `TcpConnection` is destroyed. The test now checks the connection's state and callbacks
  - The planned three cases (C-01..C-03) did not cover the paths that caused the variation; C-04..C-06 and extra variants were added after reading the uncovered-branch list
- **Good prompt candidate for the report?** yes: the prompt states measurable goals (coverage target, stability under three sanitizers, report actual numbers), which made every result checkable

### 2026-12-09 — Mutation score and three tests found by it

- **Tool:** Claude
- **Task:** Measure how many seeded bugs the original tests and the current tests catch, and close any real gaps found
- **Prompt:** the user accepted the proposal "有系統的 mutation score：在 Buffer、Timer、TcpConnection 植入約 20 個 mutant，分別算「原本測試」和「新測試」的殺死率" with "好"
- **Output used:** `scripts/mutation_score.py`, `docs/mutation.md`, `docs/mutation-results.md` (generated), tests B-15, C-07, C-08, rows in `docs/test-strategy.md`
- **Verification:** the script refuses to run unless the unmutated code passes; every mutant string must match exactly once. Results from actual runs: baseline 8/21, after #26 17/21, now 20/21. The new tests pass 3 times under ASan, UBSan and TSan. Branch coverage measured 3 times before and after the new tests in the same environment: 393/520 both times (so the tests add checking, not coverage)
- **What you had to fix:** none of the generated code failed, but the first result needed reading before it could be reported: four survivors were each traced to a reason. Three were missing partitions (now B-15, C-07, C-08). The fourth (M20) is argued to be equivalent on Linux, and is reported as a survivor, not counted as killed
- **Good prompt candidate for the report?** yes: a short prompt with a measurable outcome (kill rate before vs. after) gave a result that can be checked by rerunning one script

### 2026-12-10 — Repeated fuzzing and the fuzzer against the mutants

- **Tool:** Claude
- **Task:** Run the Buffer fuzzer repeatedly for longer, record each run, and measure which mutants the fuzzer finds
- **Prompt:** "好 重複的fuzzing" (OK, repeated fuzzing), after the AI compared our fuzzing (5 minutes) with other groups (24 h, 4 × 10^8 executions)
- **Output used:** `scripts/fuzz_campaign.py`, `.github/workflows/fuzz-long.yml`, a new invariant in `fuzz/buffer_fuzzer.cpp`, sections in `docs/fuzzing.md` and `docs/mutation.md`, `fuzz-results/` added to `.gitignore`
- **Verification:** the script was smoke-tested with 20-second runs before the real campaign. All numbers in the docs are copied from the script's output: 3 × 3 600 s, 147 006 662 executions, no crash; the fuzzer killed M02, M03, M04 and M06 in all 3 seeds and missed M01 and M05. The new harness check was run on the unmodified library first (2 × 120 s, no crash) and then killed M01 in all 3 seeds
- **What you had to fix:** the first harness oracle could not see M01 (data stays correct, only the index is not reset); found by running the fuzzer against the mutants, fixed by adding the reset invariant. Same seed did not always give the same number of executions to a crash between separate invocations (M04 seed 1: 9 950 in a smoke test, 5 392 in the recorded run), so only the recorded run is reported
- **Good prompt candidate for the report?** no

### 2026-12-11 — Safe refactoring of Buffer::make_space (#9)

- **Tool:** Claude
- **Task:** Refactor one piece of library code safely, and show with tests that behaviour did not change (Category 3 requirement)
- **Prompt:** "#9 #12 都做" (do both #9 and #12), after the AI listed the report's missing Category 3 items
- **Output used:** the refactoring of `src/Buffer.cpp` and `include/tinynet/Buffer.h`, `docs/refactoring.md`, the updated M02 string in `scripts/mutation_score.py`
- **Verification:** before and after, in the same environment: tests 3 × 100% pass; `Buffer.cpp` branch coverage 21/25 both times; library 393/520 both times; mutation score 8/21 (baseline tests) and 20/21 (current tests) both times; ASan, UBSan, TSan pass; 2 × 60 s fuzzing, no crash. A deliberately wrong version (the subtraction form of the condition) passed every unit test but crashed the fuzzer on the saved regression seed in all 3 runs
- **What you had to fix:** nothing in the final version. The experiment shows that the unit tests alone would not have caught the most natural wrong refactoring
- **Good prompt candidate for the report?** no

### 2026-12-11 — Tests written vs. code written chart (#12)

- **Tool:** Claude
- **Task:** Produce the Category 3 "tests written vs. code written over time" graph from the repository history
- **Prompt:** "#9 #12 都做" (do both #9 and #12)
- **Output used:** `scripts/tests_vs_code.py`, `docs/tests-vs-code.csv`, `docs/tests-vs-code.png`
- **Verification:** the counts are non-blank lines read with `git show` at each first-parent commit from `baseline`; the chart was rendered and checked by eye. Library code stays at 1,624 lines until the #9 refactoring (1,639); test code grows from 695 to 1,525. Commits not yet merged on GitHub are shaded and labelled; the chart must be regenerated after the pull requests are merged
- **What you had to fix:** the first rendering had overlapping x-axis labels; replaced with short names
- **Good prompt candidate for the report?** no

## LLM seed experiment (optional AI theme)

| Harness | Seed set | Corpus size | Coverage @10 min | Coverage @60 min |
| --- | --- | --- | --- | --- |
| http_parser | empty | | | |
| http_parser | random | | | |
| http_parser | LLM | | | |
| buffer_ops | empty | | | |
| buffer_ops | random | | | |
| buffer_ops | LLM | | | |
