---
name: code-review
description: Review a diff, branch or pull request for real bugs before it merges. Use when the user asks to review, check or look over code changes, a PR or "what I just wrote".
---

# Code review

Find problems that would hurt in production. Do not rewrite the code and do not comment on taste.

1. **Get the change.** Use what the user named: `git diff` (working tree), `git diff main...HEAD` (branch), or `gh pr diff <number>`. If nothing is named, review the uncommitted diff. Read the whole diff first, then open the surrounding code of each changed function: a line is only right or wrong in context.
2. **Look for, in this order:**
   - Wrong results: off-by-one, wrong operator, unhandled null/empty, wrong units or time zones, a changed condition that flips a case.
   - Failure paths: an error swallowed, a `try` that hides the cause, a retry with no limit, a resource not closed.
   - Safety: user input reaching a query, shell command, path or HTML; secrets in code or logs; missing permission checks.
   - Concurrency and state: shared state without a lock, check-then-act races, work done twice.
   - Callers: a changed signature or behaviour whose other callers are not updated (search for them).
   - Tests: new behaviour with no test, or a test that cannot fail.
3. **Prove it before you say it.** For each suspected bug, name the input and the wrong output. If you cannot, drop it or label it "unsure".
4. **Report** at most 10 findings, worst first. Each: `file:line`, one sentence for the defect, and the concrete input that breaks it. End with one line: what you did not check (for example "did not run the tests").

Say "no problems found" when that is true. Never pad the list.
