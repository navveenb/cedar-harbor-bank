"""Secrets gate: no secret-like strings in the files git would commit.

    python3 -m scripts.quality.secrets_scan        # scans tracked and new files

Looks at every file git tracks or would add (``git ls-files --cached
--others --exclude-standard``), so a key pasted into a new file is caught
before the commit. Outside a git checkout it reads every file. Three kinds of finding:

1. Known formats: private key blocks, cloud access key ids, tokens of common
   code hosts and chat tools, URLs with a password in them.
2. A secret-sounding name (password, secret, token, api_key ...) assigned a
   long, random-looking literal (high entropy).
3. Files that should never be committed: .env, *.pem, *.key, id_rsa.

Demo values in this repo say what they are ("demo", "test", "change-me",
"not-a-secret", "example", "replace"), and references such as
"$CHB_REPLICATION_PASSWORD" read a value from the environment; neither is a
finding. Real secrets live in
environment variables or a secrets manager (README, Security table).
"""

from __future__ import annotations

import argparse
import math
import re
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from scripts.quality.complexity import ROOT

# Each pattern is written so that this file does not match itself.
KNOWN_FORMATS = [
    ("private key block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE" + r" KEY-----")),
    ("cloud access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("code host token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("chat tool token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("API secret key", re.compile(r"\bsk_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    ("password in a URL", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s:/@'\"]+:[^\s@/'\"]{6,}@")),
]
SECRET_NAME = re.compile(
    r"(?i)\b([a-z0-9_]*(?:password|passwd|secret|token|api_?key|private_?key|credential)"
    r"[a-z0-9_]*)\s*[:=]\s*[rbf]?['\"]([^'\"\s]{16,})['\"]")
DEMO_WORDS = re.compile(r"(?i)demo|test|example|change-?me|not-a-secret|placeholder|dummy|fake"
                        r"|pick-a-long|replace|your-|xxxx|^\$[A-Za-z_{]|\{\{")
NEVER_COMMIT = re.compile(r"(^|/)(\.env(\.[a-z]+)?|id_rsa|id_ed25519)$|\.(pem|key|p12|pfx)$")
ENV_TEMPLATES = re.compile(r"\.env\.(example|sample|template)$")
MIN_ENTROPY = 3.5   # bits per character; random keys score about 4 to 6
SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".pdf", ".ico", ".lock"}


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    kind: str

    def __str__(self) -> str:  # never print the value itself
        return f"{self.path}:{self.line} {self.kind}"


def entropy(text: str) -> float:
    counts = Counter(text)
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())


def scan_text(text: str, path: str) -> list[Finding]:
    findings = []
    for number, line in enumerate(text.splitlines(), start=1):
        for kind, pattern in KNOWN_FORMATS:
            if pattern.search(line) and not DEMO_WORDS.search(line):
                findings.append(Finding(path, number, kind))
        for match in SECRET_NAME.finditer(line):
            value = match.group(2)
            if not DEMO_WORDS.search(value) and entropy(value) >= MIN_ENTROPY:
                findings.append(Finding(path, number, f"high-entropy value for {match.group(1)}"))
    return findings


SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", "node_modules"}


def committed_files(root: Path = ROOT) -> list[str]:
    """What git would commit; outside a git checkout (an exported copy), every file."""
    result = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                            cwd=root, capture_output=True, text=True)
    if result.returncode == 0:
        return sorted(set(result.stdout.split()))
    return sorted(str(p.relative_to(root)) for p in root.rglob("*")
                  if p.is_file() and not SKIP_DIRS & set(p.relative_to(root).parts))


def scan(paths: list[str], root: Path = ROOT) -> list[Finding]:
    findings = []
    for relative in paths:
        if NEVER_COMMIT.search(relative) and not ENV_TEMPLATES.search(relative):
            findings.append(Finding(relative, 0, "a file that should never be committed"))
            continue
        path = root / relative
        if path.suffix in SKIP_SUFFIXES or not path.is_file():
            continue
        try:
            text = path.read_text()
        except UnicodeDecodeError:
            continue
        findings += scan_text(text, relative)
    return findings


def main() -> None:
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args()
    files = committed_files()
    findings = scan(files)
    for finding in findings:
        print(f"  {finding}")
    print(f"{len(files)} files scanned: {len(findings)} secret-like string(s)")
    raise SystemExit(1 if findings else 0)


if __name__ == "__main__":
    main()
