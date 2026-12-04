# PooperScooper — Agent Instructions

- Shell is Windows PowerShell 5, so no `&&`. Use `;`.
- Tests use system Python 3.11, not `venv/`:
  `C:\Users\jacqu\AppData\Local\Programs\Python\Python311\python.exe -m pytest -q`
- Never read, print, log, or commit `config.json`, `palworld_config.json`, `cogs/utils/palworld_utils/palworld.json`, `lavalink/application.yml`, or any token or webhook key.
- Never stage, overwrite, or delete `data/turkey_hunt_avatar_backup.png`.
- Never edit live `data/` while the bot is running.
- Public features are slash commands. Owner and admin controls are `!` prefix commands.
- Do not bump `VERSION`, commit, tag, push, or restart the live bot unless Nick asks. Tags are only for big ships he names, with no `v` prefix.
