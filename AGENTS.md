# Agent guide

## Running Public Paper checks
Skill: [`.claude/skills/checking-public-paper`](.claude/skills/checking-public-paper/SKILL.md).
It runs parallel agents that check papers on publicpaper.org for your account.
Claude Code finds it automatically in this repository; other agents should read
its `SKILL.md` first.

Ask for it explicitly, for example: "run a 2 hour Public Paper session".

```bash
python3 .claude/skills/checking-public-paper/scripts/setup_workdir.py ~/pp-run
```

The working directory holds your token and paper text. Keep it out of git.

## Working on the server code
See [README.md](README.md). The skill above is not needed for that.
