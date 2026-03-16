#!/usr/bin/env python3
"""Scan repository text files for likely sensitive data before git push."""

from __future__ import annotations

import argparse
import os
import re
from pathlib import Path
from typing import Iterable, List, Tuple


SKIP_DIRS = {
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
}

SKIP_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".pdf",
    ".docx",
    ".xlsx",
    ".pptx",
    ".zip",
    ".exe",
    ".dll",
    ".so",
}

PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("tenant_token", re.compile(r"\bt-[A-Za-z0-9]{20,}\b")),
    ("app_secret_assignment", re.compile(r"FEISHU_APP_SECRET\s*=\s*[\"'][^\"']{8,}[\"']")),
    ("app_id", re.compile(r"\bcli_[A-Za-z0-9]{8,}\b")),
    ("feishu_doc_url", re.compile(r"https://[A-Za-z0-9.-]*feishu\.cn/docx/[A-Za-z0-9]{10,}")),
    ("feishu_drive_url", re.compile(r"https://[A-Za-z0-9.-]*feishu\.cn/drive/folder/[A-Za-z0-9]{10,}")),
    ("windows_user_path", re.compile(r"[A-Za-z]:\\Users\\[^\\\r\n]+\\")),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
]


def _iter_files(root: Path) -> Iterable[Path]:
    for current_root, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            path = Path(current_root) / name
            if path.suffix.lower() in SKIP_SUFFIXES:
                continue
            yield path


def _scan_text(path: Path) -> List[Tuple[str, int, str]]:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        try:
            text = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            return []
    except OSError:
        return []

    hits: List[Tuple[str, int, str]] = []
    lines = text.splitlines()
    for line_no, line in enumerate(lines, start=1):
        for label, pattern in PATTERNS:
            if pattern.search(line):
                snippet = line.strip()
                if len(snippet) > 180:
                    snippet = snippet[:180] + "..."
                hits.append((label, line_no, snippet))
    return hits


def main() -> int:
    parser = argparse.ArgumentParser(description="Scan repo files for likely sensitive strings.")
    parser.add_argument("--root", default=".", help="Repository root path (default: current dir).")
    parser.add_argument(
        "--allow",
        action="append",
        default=[],
        help="Regex allowlist for file paths to skip (can repeat).",
    )
    args = parser.parse_args()

    root = Path(args.root).expanduser().resolve()
    if not root.exists():
        print(f"ERROR: root not found: {root}")
        return 2

    allow_patterns = [re.compile(item) for item in args.allow]
    findings: List[Tuple[Path, str, int, str]] = []
    for file_path in _iter_files(root):
        rel = file_path.relative_to(root).as_posix()
        if any(pattern.search(rel) for pattern in allow_patterns):
            continue
        for label, line_no, snippet in _scan_text(file_path):
            findings.append((file_path, label, line_no, snippet))

    if not findings:
        print("OK: no obvious sensitive strings found.")
        return 0

    print("Sensitive-looking content detected:")
    for path, label, line_no, snippet in findings:
        rel = path.relative_to(root).as_posix()
        print(f"- [{label}] {rel}:{line_no}: {snippet}")

    print("\nAction: redact or remove these values before git push.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

