# gu skills

Skills for [gu](https://gucli.com) and Claude Code: plain instructions (and for some, a small runtime) that an AI coding agent loads when the task fits.

This repository is the same set that gucli.com serves. It is on GitHub so it can be installed from networks that block other sites.

| Skill | What it does |
|---|---|
| [`claude-session-memory-orchestration`](skills/claude-session-memory-orchestration/skill/SKILL.md) | Project memory shared by gu and Claude Code: every step of a task is saved, so unfinished work can be picked up later, in either tool. |
| [`code-review`](skills/code-review/SKILL.md) | Review a diff or pull request for real bugs. |
| [`systematic-debugging`](skills/systematic-debugging/SKILL.md) | Find the root cause before changing code. |
| [`git-commit-and-pr`](skills/git-commit-and-pr/SKILL.md) | Clear commit messages and pull request descriptions. |

## Install the session memory skill

Needs Node 18+ and Python 3. The installer builds its own Python environment. The only other download is one Python package from PyPI.

**macOS / Linux**

```bash
git clone --depth 1 https://github.com/tiennsloit/gu-skills.git /tmp/gu-skills
node /tmp/gu-skills/skills/claude-session-memory-orchestration/install.mjs
```

**Windows (PowerShell)**

```powershell
git clone --depth 1 https://github.com/tiennsloit/gu-skills.git "$env:TEMP\gu-skills"
node "$env:TEMP\gu-skills\skills\claude-session-memory-orchestration\install.mjs"
```

No git? Download the repository as a ZIP from the green **Code** button, unzip it, and run the same `node …/install.mjs` line.

The installer shows what it will change and asks first. Options:
- `--yes` installs without asking.
- `--claude` or `--gu` picks the tool. By default it installs for whichever of the two is set up on this computer.

## Install one of the plain skills

These are a single `SKILL.md` each. Copy the folder into your skills folder:

- Claude Code: `~/.claude/skills/<name>/SKILL.md`
- gu: `~/.gonext/skills/<name>/SKILL.md`

```bash
git clone --depth 1 https://github.com/tiennsloit/gu-skills.git /tmp/gu-skills
mkdir -p ~/.claude/skills && cp -R /tmp/gu-skills/skills/code-review ~/.claude/skills/
```

## Updates

gucli.com/skills and this repository carry the same files. Pull again, or rerun the installer, to update.

## Licence

MIT. See [LICENSE](LICENSE).
