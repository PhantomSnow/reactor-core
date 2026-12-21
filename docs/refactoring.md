# Safe refactoring with tests (#9)

## What changed

`Buffer::make_space` decided between growing and compacting with one inline condition and two
inline branches:

```cpp
void Buffer::make_space(std::size_t len) {
    if (writable_bytes() + prependable_bytes() < len + kCheapPrepend) {
        buf_.resize(writer_ + len);
    } else {
        std::size_t readable = readable_bytes();
        std::copy(begin() + reader_, begin() + writer_, begin() + kCheapPrepend);
        reader_ = kCheapPrepend;
        writer_ = reader_ + readable;
    }
}
```

This is the condition behind the project's central boundary (B-06/B-07, mutant M02), and the one the
first fuzz harness got wrong. After the refactoring the decision has a name, and each branch is its own
function:

```cpp
void Buffer::make_space(std::size_t len) {
    if (fits_after_compaction(len)) {
        compact();
    } else {
        grow(len);
    }
}

bool Buffer::fits_after_compaction(std::size_t len) const noexcept {
    return len + kCheapPrepend <= writable_bytes() + prependable_bytes();
}
```

`fits_after_compaction` is the negation of the old condition (`a < b` becomes `b <= a`), so the
behaviour is meant to be identical. No test was changed. The only other edit is the M02 mutant in
`scripts/mutation_score.py`, which names the condition by its new text.

## Evidence that behaviour did not change

All numbers below come from actual runs in the same environment (Ubuntu 24.04, GCC 13.3, gcovr 8.9,
coverage flags as in CI).

| Check | Before | After |
| --- | --- | --- |
| `ctest`, all 7 test programs, 3 runs | 3 × 100% passed | 3 × 100% passed |
| `Buffer.cpp` branch coverage | 21 / 25 (only the 4 `assert` failure sides uncovered) | 21 / 25 (same 4) |
| `Buffer.cpp` line coverage | 53 / 53 | 61 / 61 |
| Library branch coverage | 393 / 520 | 393 / 520 |
| ASan, UBSan, TSan | — | all pass |
| Mutation score, current tests | 20 / 21 | 20 / 21 (Buffer: 6 / 6) |
| Mutation score, baseline tests | 8 / 21 | 8 / 21 |
| Fuzzing, 2 × 60 s | — | 3 175 324 executions, no crash |

The line count grows only because the code is now spread over more lines; every one of them runs.

## Would the tests have caught a wrong refactoring?

The obvious way to write the new condition is the subtraction form, which is mathematically the same:

```cpp
return len <= writable_bytes() + prependable_bytes() - kCheapPrepend;   // wrong
```

It is not the same on `size_t`: after a `prepend`, `prependable_bytes()` can be smaller than
`kCheapPrepend`, and when `writable + prependable < 8` the subtraction wraps around to a huge number,
so the buffer "compacts" data into space it does not have.

We applied this version on purpose and ran the safety net:

- **Unit tests: all 7 programs passed.** No unit test reaches a state with `writable + prependable < 8`.
- **Fuzzer: crashed on its 4th input in all 3 runs** with an AddressSanitizer heap-buffer-overflow
  in `compact()`. The input was `fuzz/corpus/buffer/regress-prepend-underflow`, the seed saved when the
  first, AI-written fuzz harness made the same subtraction mistake in its own check (`docs/fuzzing.md`).

So the regression seed from an earlier bug in the test harness is what protects this refactoring. The
wrong version was then reverted; the committed version uses the addition form, with a comment saying why.
