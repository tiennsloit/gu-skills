---
name: systematic-debugging
description: Find the root cause of a bug, failing test or crash before changing code. Use when something is broken, a test fails, an error appears, or a fix did not work.
---

# Systematic debugging

Guessing and patching wastes time. Find the cause, then fix it once.

1. **Reproduce.** Get the exact command, input and error text. Run it and see it fail yourself. If it cannot be reproduced, say so and ask for the missing detail (version, data, environment) instead of guessing.
2. **Read the error fully.** The first error matters, not the last. Note the file and line in the stack trace that is the user's code, not the library's.
3. **Narrow it.** Work out the smallest input or the commit that broke it (`git log`, `git bisect`, remove half the input). Print or log the real values at the failing step; do not assume what a variable holds.
4. **Write one hypothesis**, in one sentence: "X is null here because Y". Test it with one cheap check that would prove it wrong. If it is wrong, write the next one. Change one thing at a time.
5. **Fix the cause, not the symptom.** No `try/except` that hides it, no sleep to dodge a race, no special case for the failing input.
6. **Prove the fix.** Add or run a test that failed before and passes now, then run the rest of the suite. Remove the debug prints you added.
7. **Report** in three lines: the cause, the fix, the proof (command and result).

After two failed fixes in a row, stop, re-read the error and the code path from the top, and tell the user what you now doubt.
