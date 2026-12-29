"""Check the pinned public distributions against PyPI release metadata."""
import json
import re
import sys
from pathlib import Path
from urllib.request import urlopen


def check(root):
    failures = []
    for filename in ("requirements.txt", "requirements-dev.txt"):
        for line in (root / filename).read_text(encoding="utf-8").splitlines():
            if line == "-r requirements.txt" or not line.strip():
                continue
            fields = line.split()
            if not re.fullmatch(r"[a-z0-9-]+==[0-9.]+", fields[0]) or len(fields) < 2:
                raise ValueError("Unexpected dependency syntax")
            name, version = fields[0].split("==")
            with urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=20) as response:
                data = json.load(response)
            published = {"--hash=sha256:" + item["digests"]["sha256"]
                         for item in data["urls"] if not item["yanked"]}
            if not set(fields[1:]) <= published or any(
                not entry.get("withdrawn") for entry in data["vulnerabilities"]
            ):
                failures.append(name)
    return failures


if __name__ == "__main__":
    failures = check(Path(__file__).resolve().parent.parent)
    if failures:
        sys.exit("Review required: " + ", ".join(failures))
    print("Dependency metadata check passed")
