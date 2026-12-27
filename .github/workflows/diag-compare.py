"""TEMP: classify AIM/PCG vault changes as typography-only or wording changes."""
import re
import subprocess
import sys
from pathlib import Path

TYPO = str.maketrans({"’": "'", "‘": "'", "−": "-", "‐": "-", "–": "-", "—": "-", "“": '"', "”": '"', "\xa0": " "})


def official(text: str) -> str:
    m = re.search(r"^## Official Text\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    body = m.group(1) if m else text
    return re.sub(r"\s+", " ", body.translate(TYPO).replace("\\", "")).strip().lower()


changed = subprocess.run(
    ["git", "-c", "core.quotepath=off", "diff", "--name-only", "-z", "--", "vault/AIM", "vault/PCG"],
    capture_output=True,
    text=True,
).stdout.split("\0")
typo, real = [], []
for path in changed:
    if not path.endswith(".md") or not Path(path).exists():
        continue
    old = subprocess.run(["git", "show", f"HEAD:{path}"], capture_output=True, text=True).stdout
    new = open(path, encoding="utf-8").read()
    (typo if official(old) == official(new) else real).append(path)
print(f"typography/case-only official-text changes: {len(typo)}")
print(f"wording changes: {len(real)}")
for path in real:
    print("WORDING", path)
for path in real[: int(sys.argv[1]) if len(sys.argv) > 1 else 40]:
    out = subprocess.run(
        ["git", "--no-pager", "diff", "--word-diff=plain", "-U0", "--", path],
        capture_output=True,
        text=True,
    ).stdout
    print("\n".join(line for line in out.splitlines() if "[-" in line or "{+" in line)[:3000])
