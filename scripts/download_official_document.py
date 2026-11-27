"""Explicit user-invoked download only: pinned source, SHA-256 check, no model imports."""

import argparse
import hashlib
import urllib.request
from pathlib import Path

URL = "https://raw.githubusercontent.com/BCC-HUB/ai-requirements-validator-task/928c1aa364265426105b69ba7a3444eac11b22db/docs/requirements.md"
SHA256 = "e7dae55e5453a250d93e335f5ff9c7f775f4457ccddd333f4a67e47b20d74381"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("private-input/requirements.md"))
    args = parser.parse_args()
    if args.output.exists() or any(p.is_symlink() or p.is_junction() for p in args.output.parents):
        raise SystemExit("Use a new regular output path; existing files are preserved.")
    with urllib.request.urlopen(URL, timeout=30) as response:
        data = response.read(10_000_001)
    if len(data) > 10_000_000 or hashlib.sha256(data).hexdigest() != SHA256:
        raise SystemExit("Source fingerprint differs; nothing was saved.")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("xb") as output:
        output.write(data)
    print("Verified document saved locally. No document was sent to any model.")


if __name__ == "__main__":
    main()
