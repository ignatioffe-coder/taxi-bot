"""Stage a reviewed plain-text draft outside the repository without publishing it."""

import argparse
import json
from pathlib import Path
import os
import re

DOCUMENTS = ("terms", "privacy", "geolocation", "ocr", "marketing")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("document", choices=DOCUMENTS)
    parser.add_argument("version")
    parser.add_argument("title")
    parser.add_argument("source", type=Path, help="UTF-8 text, reviewed and stripped of private details")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.version):
        parser.error("Invalid draft version")
    directory = args.directory.resolve()
    repository = Path(__file__).resolve().parents[1]
    if directory.is_relative_to(repository):
        parser.error("Use a directory outside the repository")
    if not directory.is_dir() or directory.stat().st_mode & 0o077:
        parser.error("Create a private directory with mode 0700 first")
    drafts = directory / "drafts"
    drafts.mkdir(mode=0o700, exist_ok=True)
    if drafts.is_symlink() or drafts.stat().st_mode & 0o077:
        parser.error("Draft directory must be private and must not be a symlink")
    destination = drafts / f"{args.document}-{args.version}.json"
    content = args.source.read_text(encoding="utf-8")
    if not content.strip():
        parser.error("Draft text must not be empty")
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump({"approved": False, "version": args.version, "title": args.title,
                   "effective_date": "", "text": content}, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(destination)


if __name__ == "__main__":
    main()
