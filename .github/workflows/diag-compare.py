"""TEMP: classify AIM/PCG vault changes as typography-only or wording changes."""
import re
import subprocess
import sys

TYPO = str.maketrans({"’": "'", "‘": "'", "−": "-", "‐": "-", "–": "-", "—": "-", "“": '"', "”": '"', "\xa0": " "})


def official(text: str) -> str:
    m = re.search(r"^## Official Text\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    body = m.group(1) if m else text
    return re.sub(r"\s+", " ", body.translate(TYPO).replace("\\", "")).strip().lower()


changed = subprocess.run(
    ["git", "diff", "--name-only", "--", "vault/AIM", "vault/PCG"], capture_output=True, text=True
).stdout.split()
typo, real = [], []
for path in changed:
    if not path.endswith(".md"):
        continue
    old = subprocess.run(["git", "show", f"HEAD:{path}"], capture_output=True, text=True).stdout
    new = open(path, encoding="utf-8").read()
    (typo if official(old) == official(new) else real).append(path)
print(f"typography/case-only official-text changes: {len(typo)}")
print(f"wording changes: {len(real)}")
for path in real:
    print("WORDING", path)
for path in real[: int(sys.argv[1]) if len(sys.argv) > 1 else 40]:
    subprocess.run(["git", "--no-pager", "diff", "--word-diff=plain", "-U0", "--", path])
