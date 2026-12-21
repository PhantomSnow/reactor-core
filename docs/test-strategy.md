# Test Strategy

Scope: the term-project testing work on reactor-core (tinynet), measured against the `baseline` tag.

## 1. Objective and metric

Baseline measurement (see [coverage.md](coverage.md)) showed **86% line coverage but only 61% branch
coverage**. Line coverage is therefore a weak signal for this code: the existing tests run most lines
on the happy path, but rarely take the error side of a decision. **Branch coverage is the primary
metric.**

| Target | Baseline | Goal |
| --- | ---: | ---: |
| `Buffer.cpp` branch coverage | 80% | ≥ 95% of reachable branches |
| `Timer.cpp` branch coverage | 84% | ≥ 95% of reachable branches |
| Library branch coverage (total) | 61% | ≥ 70% |
| Sanitizer findings (ASan/UBSan) on all tests and the fuzzer | — | 0 open |

"Reachable" excludes the intentionally uncovered branches listed in section 7.

## 2. Testing scope

**In scope**
- `Buffer`: every public operation, including the space-management and `read_fd` paths
- `TimerQueue` (through the `EventLoop` timer API): add, fire, repeat, cancel in every timer state
- `TcpConnection`: error and shutdown paths, enough to reach the total branch goal
- Memory and undefined-behaviour checking of all of the above (ASan/UBSan, libFuzzer)

**Out of scope, and why**
- Performance and benchmarks: not a correctness property; covered by the existing benchmark README
- Dedicated multi-threaded stress testing: deferred for time. All tests do run under ThreadSanitizer in CI from #26 on, which checks the existing multi-threaded tests for data races
- `EpollPoller`, `Socket` system-call failure paths: need fault injection into the kernel interface, which is outside the time budget
- Examples (echo/HTTP servers): demonstration code, not library code

## 3. Risk assessment

Impact: what a defect would do to a server built on the library. Likelihood: how complex and how
exposed to untrusted input the code is.

| Module | Failure mode | Impact | Likelihood | Priority |
| --- | --- | --- | --- | --- |
| Buffer | Out-of-bounds read/write when growing or compacting | High: memory corruption from network input | Medium: index arithmetic in `make_space`, `read_fd` | **1** |
| Buffer | Data lost or reordered after compaction | High: silent data corruption | Medium | **1** |
| TimerQueue | Use-after-free when a timer is cancelled while its batch is running | High: crash | Medium: several cancel states | **2** |
| TimerQueue | Cancelled repeating timer fires again / never stops | Medium: wrong behaviour, leak | Medium | **2** |
| TcpConnection | Send after peer close, shutdown with unsent data | High: crash or lost data | Medium: 40% branch coverage at baseline | **3** |
| EventLoop | Lost wakeup on cross-thread task | Medium: hang | Low: already covered by existing tests | 4 |
| Socket / EpollPoller | Unhandled system-call failure | Medium | Low in practice | 5 (out of scope) |

## 4. Equivalence partitioning

Notation: R = readable bytes, W = writable bytes, P = prependable bytes, `kCheapPrepend` = 8,
`kInitialSize` = 1024, extra read buffer = 65 536 bytes.

### Buffer

| Input | Valid partitions | Invalid partitions |
| --- | --- | --- |
| `retrieve(len)` | len = 0 · 0 < len < R (partial) · len = R (everything; indices reset) | len > R (assert) |
| `append(len)` | len ≤ W (fits, no change) · W < len ≤ W + (P − 8) (fits after moving data to the front) · len > W + (P − 8) (vector grows) | — |
| `prepend(len)` | len ≤ P | len > P (assert) |
| `read_fd` result n | n < 0 (error, errno saved) · n = 0 (EOF) · 0 < n ≤ W (fits) · n > W (spills into extra buffer, then appended) | — |
| `read_fd` buffer size | W < 65 536 (two iovecs) · W ≥ 65 536 (one iovec) | — |
| `find_crlf` content | empty · no CRLF · CRLF at start · CRLF in middle · `\r` alone at the end | — |

### TimerQueue

| Input | Valid partitions | Invalid partitions |
| --- | --- | --- |
| Expiry time | in the past · now (zero delay) · less than 100 µs ahead (clamped by `reset_timerfd`) · in the future | — |
| Interval | 0 (one-shot) · > 0 (repeating) | — |
| Expiry relative to queue | queue empty · earlier than current earliest · later than current earliest · equal to another timer | — |
| `cancel` target state | pending · already fired (one-shot) · itself, inside its own callback · another timer of the same expired batch, inside a callback · default `TimerId{}` | — |
| Queue at destruction | empty · still holding pending timers (must be freed) | — |

### TcpConnection

| Input | Partitions |
| --- | --- |
| `send` while state is | connected · disconnecting · disconnected · closed between queuing (other thread) and running |
| `send` vs. socket send buffer | fits (written directly) · partly fits (partial write, rest queued) · full (EAGAIN, all queued) · output already queued (append behind it) |
| `shutdown` with output buffer | empty · non-empty (must flush first) · called again |
| Output buffer drained while | connected · disconnecting (FIN follows) |
| Peer action | sends data · half-closes (EOF) · resets while idle · resets while output is queued · resets, then server sends |
| `force_close` on | open connection · already closed connection · called twice |

## 5. Boundary value analysis

| Function | Boundary | Values tested |
| --- | --- | --- |
| `retrieve(len)` | 0 and R | 0, 1, R − 1, R |
| `append` vs. writable space | W | W, W + 1 |
| `append` move vs. grow (`make_space`) | W + P − 8 | W + P − 8 (move, capacity unchanged), W + P − 7 (grow) |
| `prepend(len)` | P = 8 on a fresh buffer | 0, 8 |
| `read_fd` fits vs. spills | W | n = W, n = W + 1 |
| `read_fd` one vs. two iovecs | W = 65 536 | W = 65 535, W = 65 536 |
| `find_crlf` | position of `\r\n` | index 0, last two bytes, `\r` as last byte only |
| Timer delay | 0 and the 100 µs clamp | −1 ms, 0, 50 µs, 1 ms |
| Timer interval | 0 | 0 (one-shot), 1 ms (repeat) |
| Repeat count before cancel | 1 | cancel after 1st and after 3rd firing |
| `send` size vs. kernel send buffer | buffer space left | 4 bytes (fits), 1 MiB with a ~4 KB send buffer (partial), any size with 0 bytes left (EAGAIN) |
| High-water mark (64 KiB) | buffered size crossing the mark | first crossing fires the callback; a later send while already above it does not |

## 6. Test cases

Existing tests are kept. New tests are added to `tests/buffer_test.cpp`, a new `tests/timer_test.cpp`
and a new `tests/tcp_connection_test.cpp` (#4, #5, #26). Each case below traces to a partition (EP) or boundary (BVA) above.

| ID | Case | Covers |
| --- | --- | --- |
| B-01 | `retrieve(0)` leaves the buffer unchanged | EP retrieve, BVA 0 |
| B-02 | `retrieve(1)` and `retrieve(R − 1)` advance the reader only | EP partial, BVA 1, R − 1 |
| B-03 | `retrieve(R)` resets reader and writer to `kCheapPrepend` | EP everything, BVA R |
| B-04 | `append` exactly W bytes: capacity unchanged | BVA W |
| B-05 | `append` W + 1 bytes: grows, content intact | BVA W + 1 |
| B-06 | `append` W + P − 8 bytes after a partial retrieve: moves, capacity unchanged, order kept | BVA move |
| B-07 | `append` W + P − 7 bytes: grows instead of moving | BVA grow |
| B-08 | `prepend` 8 bytes on a fresh buffer | BVA P |
| B-09 | `read_fd` on an invalid fd returns −1 and saves `errno` | EP n < 0 |
| B-10 | `read_fd` on a closed peer returns 0 | EP n = 0 |
| B-11 | `read_fd` with exactly W bytes pending | BVA n = W |
| B-12 | `read_fd` with W + 1 bytes pending | BVA n = W + 1 |
| B-13 | `read_fd` with W ≥ 65 536 (large buffer) | EP one iovec, BVA 65 536 |
| B-14 | `find_crlf` on `\r` alone at the end returns null; at index 0 returns `peek()` | EP / BVA CRLF |
| B-15 | Append exactly W bytes when P > 8: nothing moves, capacity unchanged | BVA len = W with a front gap |
| T-01 | Past and zero-delay timers fire on the next loop iteration | EP past/now, BVA −1 ms, 0 |
| T-02 | 50 µs timer fires (clamp path) | EP < 100 µs |
| T-03 | Several timers with the same expiry all fire (order not guaranteed) | EP equal expiry |
| T-04 | Adding a later timer does not delay an earlier one | EP later than earliest |
| T-05 | Cancelling an already fired one-shot timer is a no-op | EP cancel fired |
| T-06 | Cancelling another timer of the same batch from a callback: it is not rescheduled | EP cancel same batch |
| T-07 | Cancelling a default `TimerId{}` is a no-op | EP default id |
| T-08 | Destroying a loop with pending timers frees them (checked by ASan leak detection) | EP destruction |
| T-09 | Repeating timer cancelled after its 1st firing fires exactly once | BVA repeat 1 |
| C-01 | `send` after the peer closed is ignored; `send(Buffer*)` leaves the caller's buffer untouched | EP disconnected |
| C-01 | `send` after `shutdown` is ignored; a second `shutdown` is a no-op; the peer only sees EOF | EP disconnecting, shutdown again |
| C-01 | Sends queued from another thread are dropped if the connection closes first | EP closed between queuing and running |
| C-02 | `shutdown` with 1 MiB queued: everything arrives in order, then FIN; high-water callback fires once | EP non-empty output, partial write, queued behind; BVA high-water mark |
| C-02 | Partial write drained while connected, with no write-complete callback | EP drained while connected |
| C-03 | Peer half-close: data delivered, close callbacks run once, later `force_close` does nothing | EP EOF, force_close on closed |
| C-03 | `force_close` twice on an open connection closes it once | EP force_close twice |
| C-04 | Peer reset, then server sends: send fails, nothing is queued, connection closes | EP reset then send |
| C-04 | Peer resets while the server is idle | EP reset while idle |
| C-04 | Peer resets while 1 MiB is queued: no crash, connection closes | EP reset while queued (risk 3) |
| C-05 | Kernel send buffer already full: the whole message is queued and delivered later | BVA 0 bytes left (EAGAIN) |
| C-06 | Small send is written directly and the write-complete callback runs; owner destroys the open connection | EP fits, BVA 4 bytes |
| C-07 | `send` while disconnecting with output still queued is dropped; the peer sees only the earlier data | EP disconnecting with non-empty output |
| C-08 | `force_close` while disconnecting (peer not reading) closes at once | EP force_close while disconnecting |

C-04 to C-06 and the extra C-01 to C-03 variants were added while writing the tests (#26), when the
partitions above turned out to be wider than the three cases first planned. B-15, C-07 and C-08
were added after the mutation run (docs/mutation.md) showed three partitions that no test checked.

## 7. Intentionally uncovered branches

| Location | Branch | Reason |
| --- | --- | --- |
| `Buffer.cpp` `assert(...)` (lines 20, 29, 42, 51) | assertion false | Precondition violations abort by design; covered by fuzzer invariants instead of unit tests |
| `Timer.cpp` `create_timerfd` (lines 21–22) | `timerfd_create` fails | Requires exhausting file descriptors; system-call failure is out of scope |
| `Timer.cpp` `delete` statements (lines 40, 71, 118) | pointer is null | Compiler-generated null check; the timer pointers are never null |
| `TcpConnection.cpp` lines 170, 175–176, 188, 200, 226 (20 branches) | `read`/`send` fail inside `handle_read`/`handle_write`; `SO_ERROR` other than reset or broken pipe | `Channel` runs the error callback before the read and write callbacks, and `handle_error` reads `SO_ERROR`, which clears the pending error. By the time `read`/`send` run, the error is gone and `read` returns 0 (normal close). These paths run only if an error arrives between `epoll_wait` and the system call; testing them needs system-call fault injection |
| `TcpConnection.cpp` line 83 (2) | `send` fails with an error other than `EPIPE`/`ECONNRESET` | Same: needs fault injection |
| `TcpConnection.cpp` lines 72, 82 (2) | output queued while not watching `EPOLLOUT`; `EAGAIN` different from `EWOULDBLOCK` | Impossible by construction (the code always enables writing when it queues) and on Linux (the two constants are equal) |
| `TcpConnection.cpp` lines 31, 140 (2) | `assert` fails | Precondition violations abort by design |
| `TcpConnection.cpp` lines 94, 144, 155, 167, 216, 219 (6) | a callback is not set | Low risk: an unset `std::function` is only skipped; not prioritised |
| `TcpConnection.cpp` lines 133, 209 (2) | `force_close` queued after `shutdown`; `handle_close` reached twice in one event batch | Possible but timing-specific; not prioritised |

## 8. Techniques and tools

| Technique | Tool | Where |
| --- | --- | --- |
| Unit and integration tests | Project's zero-dependency test framework (`tests/test_util.h`) | `tests/` |
| Equivalence partitioning, boundary value analysis | This document | sections 4–6 |
| Memory, UB and data-race checking | AddressSanitizer, UndefinedBehaviorSanitizer, ThreadSanitizer | CI jobs, fuzzer |
| Fuzzing with a reference model | libFuzzer: Buffer operations checked against `std::string` | `fuzz/` (#7) |
| Coverage measurement | gcov + gcovr, branch coverage | `docs/coverage.md` |
| Continuous integration | GitHub Actions | `.github/workflows/ci.yml` (#6) |

Note: the proposal listed GoogleTest. The project already has a small zero-dependency test framework
used by all existing tests, so new tests use it too; this keeps the build free of downloads and the
test style consistent.
