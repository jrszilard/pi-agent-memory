#!/usr/bin/env python3
"""Check the exact Git index (default) or commit payload for public-release hygiene."""
import argparse
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = re.compile(
    r"(?:\.gitignore|README\.md|SECURITY\.md|LICENSE|package\.json|"
    r"scripts/check-release\.py|"
    r"tests/[a-z0-9.-]+\.mjs|"
    r"extensions/agent-memory/(?:index\.ts|memory-helper\.mjs|memory_engine\.py))"
)
RULES = {
    "absolute home path": r"(?:/(?:home|Users)/[A-Za-z0-9_.-]+|[A-Z]:\\Users\\[A-Za-z0-9_.-]+)",
    "private network address": r"(?<![\d.])(?:10\.\d+|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(?![\d.])",
    "private hostname in URL": r"(?i)https?://(?:[\w-]+\.)+(?:lan|local|internal|home)(?=[:/\s\x22\x27])",
    "credentials in URL": r"(?i)https?://[^\s/@\x22\x27]+:[^\s/@\x22\x27]+@",
    "private key material": r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----",
    "provider credential": r"(?:\bgh[pousr]_[A-Za-z0-9]{25,}|\bgithub_pat_[A-Za-z0-9_]{40,}|\bAKIA[A-Z0-9]{16}\b|\bsk-(?:ant-|or-|proj-)?[A-Za-z0-9_-]{24,})",
}
PATTERNS = {k: re.compile(v) for k, v in RULES.items()}


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=ROOT)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("commit", nargs="?")
    args = parser.parse_args()
    if args.commit:
        ref = git("rev-parse", "--verify", "--end-of-options", args.commit + "^{commit}").strip().decode()
        rows = git("ls-tree", "-rz", "--full-tree", ref)
    else:
        rows = git("ls-files", "--stage", "-z")

    errors: list[str] = []
    paths: set[str] = set()
    for row in rows.split(b"\0"):
        if not row:
            continue
        head, raw_path = row.split(b"\t", 1)
        path = raw_path.decode("utf8", "backslashreplace")
        mode, a, b = head.decode().split()
        oid, normal = (b, a == "blob") if args.commit else (a, b == "0")
        paths.add(path)
        if not FILES.fullmatch(path) or not normal or mode not in ("100644", "100755"):
            errors.append(f"{path!r}: unexpected path, mode or unmerged entry")
            continue
        if int(git("cat-file", "-s", oid)) > 256 * 1024:
            errors.append(f"{path}: oversized blob")
            continue
        data = git("cat-file", "blob", oid)
        if data.startswith(b"SQLite " b"format 3\x00"):
            errors.append(f"{path}: sqlite database file")
            continue
        try:
            text = data.decode("utf8")
        except UnicodeDecodeError:
            errors.append(f"{path}: non-text data")
            continue
        if b"\0" in data:
            errors.append(f"{path}: binary data")
            continue
        for label, pattern in PATTERNS.items():
            for match in pattern.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                errors.append(f"{path}:{line}: {label}")

    for needed in (
        "package.json",
        "README.md",
        "LICENSE",
        "SECURITY.md",
        "extensions/agent-memory/index.ts",
        "extensions/agent-memory/memory-helper.mjs",
        "extensions/agent-memory/memory_engine.py",
    ):
        if needed not in paths:
            errors.append(f"missing release file: {needed}")

    for error in errors:
        print(error)
    print(f"Release payload: {len(paths)} paths; {len(errors)} finding(s).")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
