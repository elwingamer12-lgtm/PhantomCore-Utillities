"""Run once, in the folder with bot.py and dashboard.py. Removes the RCON and SFTP settings from both."""
import re
from pathlib import Path

CHANGES = {
    "bot.py": [
        (r' *\("[^"\n]*", "(?:mc_\w+|whitelist)"\),\n', "", 6),
        (r'\["status", "mc_join".*?"whitelist"\]', '["status"]', 1),
        (r'\("⛏️ Minecraft", "`/server status`.*?False\),',
         '("⛏️ Minecraft", "`/server status` `players` `start`", False),', 1),
        (r"status, chat bridge, logs, whitelist, linking", "server status and player list", 0),
    ],
    "dashboard.py": [
        (r",\['erlc','Minecraft logs'\]", "", 1),
        (r",mc_join:'.*?whitelist:'Whitelist requests for staff to review'", "", 1),
        (r"chk\('Minecraft channels',n\(\[.*?\]\),6,'erlc'\),", "", 1),
        (r"erlc\(\)\{return \[head\('Minecraft logs'.*?\n", "", 1),
    ],
}

done = {}
for name, changes in CHANGES.items():
    text = Path(name).read_text(encoding="utf-8")
    for pattern, new, expected in changes:
        text, n = re.subn(pattern, lambda m: new, text, flags=re.S)
        if expected and n != expected:
            raise SystemExit(f"{name} doesn't look as expected, nothing was changed: {pattern}")
    compile(text, name, "exec")
    done[name] = text
for name, text in done.items():
    Path(name + ".bak").write_text(Path(name).read_text(encoding="utf-8"), encoding="utf-8")
    Path(name).write_text(text, encoding="utf-8")
print("Done. The old files were saved as .bak")
