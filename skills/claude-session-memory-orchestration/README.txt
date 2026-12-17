claude-session-memory-orchestration — a skill packed by gu

Project memory shared by gu, Claude Code, Codex and Gemini CLI. Every step of a task (the request, the plan, commands and their results, edits) is saved automatically, so unfinished work can be picked up in either tool. Use when a "Resume" block or memory snapshot appears, when the user asks to continue or resume, when starting work with several steps, and before searching the repository for something memory may already know.

Install (Node.js 18+; Python 3.9+ too if the skill uses Python):
  in gu:            /skill-install claude-session-memory-orchestration.zip
  without gu:       unzip claude-session-memory-orchestration.zip && node claude-session-memory-orchestration/install.mjs

It installs for gu (~/.gu) and Claude Code (~/.claude), whichever is set up on the machine;
--gu or --claude picks one, --dry-run shows the plan without writing anything.
