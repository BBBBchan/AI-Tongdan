"""Inspect staged Git source for runtime artifacts and credential-shaped text."""
from __future__ import annotations

from pathlib import PurePosixPath
import re
import subprocess
import sys

SECRET_PATTERNS = {
    "github_token": re.compile(rb"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
    "private_key": re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    "session_cookie": re.compile(rb"\b(?:SESSDATA|bili_jct)\s*=\s*[A-Za-z0-9%_-]{24,}", re.I),
    "personal_storage_path": re.compile(rb"/(?:volume|mnt)/[^\s\"'<>]+/users/[^/\s\"'<>]+"),
    "private_node_name": re.compile(rb"\b[a-z]+-g\d+-10-\d+-\d+-\d+\b"),
}
RUNTIME_SUFFIXES = {".cookie", ".sqlite", ".sqlite3", ".db", ".pem", ".key", ".p12", ".pfx",
                    ".mp4", ".flv", ".wav", ".mp3", ".m3u8", ".zip", ".safetensors", ".pt", ".pth", ".onnx"}


def inspect(path, content):
    name = PurePosixPath(path)
    problems = []
    if (any(part in {"data", "secrets", "private", "runtime", "cache", "node_modules", ".venv"}
            for part in name.parts) or name.suffix.lower() in RUNTIME_SUFFIXES
            or name.name == ".env" or name.name.endswith("_endpoint.json")):
        problems.append("runtime_or_private_artifact")
    for label, pattern in SECRET_PATTERNS.items():
        if pattern.search(content):
            problems.append(label)
    return problems


def main():
    names = subprocess.check_output(["git", "ls-files", "-z"]).split(b"\0")
    failures, count = [], 0
    for raw in names:
        if not raw:
            continue
        path = raw.decode("utf-8")
        content = subprocess.check_output(["git", "show", ":" + path])
        count += 1
        for reason in inspect(path, content):
            failures.append((path, reason))
    for path, reason in failures:
        print(path + ": " + reason)
    print("Staged files checked:", count, "; findings:", len(failures))
    print("This check complements review; it cannot prove the absence of every kind of private data.")
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
