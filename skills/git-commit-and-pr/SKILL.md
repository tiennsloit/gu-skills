---
name: git-commit-and-pr
description: Write clear git commits and a pull request description from the actual changes. Use when the user asks to commit, write a commit message, open a PR, or summarise a branch.
---

# Git commit and pull request

Commit and push only when the user asks. Never force-push, and never commit to `main` or `master` without being told to.

## Commit
1. Run `git status` and `git diff` (plus `git diff --staged`). Read what really changed.
2. Stage by name (`git add path ...`), not `git add -A`: leave out secrets (`.env`, keys), build output and files unrelated to the task. Tell the user what you left out.
3. Message: a first line of at most 72 characters in the imperative ("Fix login timeout", not "fixed"), then a blank line, then a short paragraph on **why** (the diff already shows what). Add the issue number if there is one.
4. If a hook fails, fix the cause and make a NEW commit. Do not use `--no-verify` or `--amend` unless the user asks.

## Pull request
1. Work out the branch's changes: `git log main..HEAD --oneline` and `git diff main...HEAD`.
2. Push the branch (`git push -u origin <branch>`), then `gh pr create --title "..." --body "..."`.
3. Body: **What** changed (2 to 4 bullets), **Why**, **How to test** (the exact commands), **Risks** (what could break, what was not tested).
4. Give the user the PR link. Do not merge it.
