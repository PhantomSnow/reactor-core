# Mutation testing

Coverage says which lines the tests *run*. It does not say whether the tests would *notice* a bug
on those lines. Mutation testing checks that directly: put one small, deliberate bug (a *mutant*)
into the library, run the test suite, and see whether any test fails. A failing test *kills* the
mutant; if every test still passes, the mutant *survived* and the tests have a gap.

## Method

- 21 hand-written mutants in the three classes the test strategy focuses on: Buffer (6),
  TimerQueue (5) and TcpConnection (10). Each one is a typical slip: `<` vs `<=`, a dropped
  statement, a missing state check, an inverted condition.
- `scripts/mutation_score.py` applies one mutant at a time to a copy of the code, rebuilds, runs
  the whole suite with `ctest --timeout 30`, records killed/survived, and restores the file. A test
  that hangs past the timeout counts as a kill. A mutant that does not compile would be excluded
  (none did). The script first checks that the unmutated code passes, so a kill always means the
  mutant changed the result.
- Two suites run against the **same library code**, the current `src/` and `include/`. Since the
  `baseline` tag the only change there is the behaviour-preserving Buffer refactoring of #9
  (`docs/refactoring.md`); the numbers below were measured both before and after it and are identical:
  - **baseline**: the tests at the `baseline` tag (before this course)
  - **current**: the tests in this repository
- Environment: Ubuntu 24.04, GCC 13.3.0, CMake 3.28.3, Debug build, 2 cores. One full run of
  both suites takes about 5.5 minutes.

Reproduce (Linux or WSL, from the repository root):

```bash
python3 scripts/mutation_score.py            # both suites, writes docs/mutation-results.md
python3 scripts/mutation_score.py --suite current
```

## Results

| Mutant | Class | Defect | baseline | after #26 | now |
| --- | --- | --- | --- | --- | --- |
| M01 | Buffer | `retrieve(len)` with len == R does not reset the indices | survived | killed | killed |
| M02 | Buffer | `make_space` off-by-one: grows when compacting would do | survived | killed | killed |
| M03 | Buffer | compaction drops the last byte | killed | killed | killed |
| M04 | Buffer | `ensure_writable` makes space even when the data fits exactly | survived | **survived** | killed (B-15) |
| M05 | Buffer | `read_fd` never uses the 64 KB extra buffer | killed | killed | killed |
| M06 | Buffer | `find_crlf` returns end instead of null when there is no CRLF | killed | killed | killed |
| M07 | Timer | no 100 µs minimum in `reset_timerfd` | survived | killed | killed |
| M08 | Timer | repeating timer cancelled in its own batch is rescheduled | killed | killed | killed |
| M09 | Timer | cancel during a running batch is lost | killed | killed | killed |
| M10 | Timer | `insert` re-arms for a later timer instead of an earlier one | killed | killed | killed |
| M11 | Timer | one-shot timers repeat (`>` → `>=`) | killed | killed | killed |
| M12 | TcpConnection | `send(string_view)` has no state check | survived | **survived** | killed (C-07) |
| M13 | TcpConnection | `send(Buffer*)` has no state check | survived | killed | killed |
| M14 | TcpConnection | write-complete callback never queued after a direct send | survived | killed | killed |
| M15 | TcpConnection | data for a reset peer is queued instead of dropped | survived | killed | killed |
| M16 | TcpConnection | high-water-mark callback fires on every send above the mark | survived | killed | killed |
| M17 | TcpConnection | EPOLLOUT stays enabled after the output buffer is drained | survived | killed | killed |
| M18 | TcpConnection | no FIN after a pending shutdown is flushed | survived | killed | killed |
| M19 | TcpConnection | peer EOF does not close the connection | killed | killed | killed |
| M20 | TcpConnection | `handle_close` has no guard against running twice | survived | survived | survived |
| M21 | TcpConnection | `force_close` ignored while disconnecting | survived | **survived** | killed (C-08) |

| Suite | Killed | Mutation score |
| --- | --- | --- |
| baseline tests | 8 / 21 | 38.1 % |
| after #26 (B-01..B-14, T-01..T-09, C-01..C-06) | 17 / 21 | 81.0 % |
| now (+ B-15, C-07, C-08) | 20 / 21 | 95.2 % |

Per class, baseline → now: Buffer 3/6 → 6/6, TimerQueue 4/5 → 5/5, TcpConnection 1/10 → 9/10.
The baseline tests kill only one TcpConnection mutant (M19, through the echo test in
`tcp_server_test`), which matches the low TcpConnection branch coverage measured at the start.

## What the survivors taught us

The first run after #26 left four survivors. Three were real gaps in the tests, not in the
library, and each was closed with one new test:

- **M04** — B-04 already appends exactly W bytes, but on a fresh buffer where P = 8, so a needless
  compaction moves nothing and cannot be seen. **B-15** repeats the boundary with P > 8.
- **M12** — C-01 sends after `shutdown()` with an empty output buffer. The socket is already
  shut down for writing, so even without the state check the write fails and nothing arrives.
  The partition *disconnecting with data still queued* was missing: there the mutant appends the
  late data behind the queue and it is delivered before FIN. **C-07** covers it.
- **M21** — `force_close()` was only tested on an open or already closed connection, never while
  `shutdown()` waits for a flush. **C-08** covers it; with the mutant the connection never closes
  because the peer does not read.

These three tests did not change branch coverage at all (393/520 before and after, same
environment): the branches were already executed, just not checked. This is the main lesson of
the mutation run — coverage measures what runs, mutation score measures what is checked.

## The remaining survivor (M20)

M20 removes the `if (state_ == kDisconnected) return;` guard at the top of `handle_close()`. We
believe it is *equivalent* on Linux, i.e. no test can kill it, for these reasons:

- `handle_close()` is reached from `Channel::handle_event` (EPOLLHUP without EPOLLIN), from
  `handle_read()` (read returns 0) and from `force_close_in_loop()`.
- `force_close_in_loop()` checks the state itself before calling `handle_close()`.
- The first two can only both run in one event if EPOLLHUP and EPOLLRDHUP arrive *without*
  EPOLLIN. Linux's `tcp_poll` always sets EPOLLIN together with EPOLLRDHUP, so the HUP path and the
  read path are mutually exclusive.

The guard is still useful as defence on other kernels, and the code comment says so. We did not
try to kill M20 with fault injection; it is reported as an assumed-equivalent survivor, not as a
kill.

## The fuzzer against the same mutants

The Buffer fuzzer was also run against the six Buffer mutants (3 seeds each, see
`docs/fuzzing.md`). It kills M02, M03, M04 and M06 in under a second every time. It cannot reach
M05 (`read_fd` is not called by the harness), and it missed M01 until its oracle got a check for
index reset, after which it kills M01 in under half a second as well.

## Limitations

- 21 hand-chosen mutants are a sample, not an automatic exhaustive set (a tool such as Mull would
  generate hundreds). The mutants were picked at the branches the test strategy calls risky, so
  the score says how well *those* risks are checked.
- The mutants were proposed by an AI assistant and reviewed by hand; each one was checked to
  compile and to change behaviour that the specification cares about.

## Extra check: the opposite-direction mutant (not in the 21)

M02 (`<` → `<=` in `make_space`) only wastes memory: Buffer grows where compacting would do, and the
data stays correct. To see whether the baseline tests also miss the dangerous direction, the
condition was changed by hand so that Buffer compacts even when the room is one byte short
(`len + kCheapPrepend - 1`). Measured 2026-12-16, GCC, `-fsanitize=address,undefined`,
`tests/buffer_test.cpp` only:

| Tests | Debug build | Release build (`-DNDEBUG`) |
| --- | --- | --- |
| `baseline` (6 tests) | 6 passed, 0 failed | 6 passed, 0 failed |
| current (commit `cbe960c`) | B-05 fails `assert(writable_bytes() >= len)` | ASan heap-buffer-overflow in B-05 |

The baseline tests never reach the "one byte short" state, so no out-of-bounds write happens and
ASan has nothing to report. This mutant was not used when writing the tests, but it is a single
example and is not counted in the mutation score.
