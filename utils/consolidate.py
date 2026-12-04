import argparse
import json
import re
import shutil
from pathlib import Path

BASE_DIR = Path("/home/iguana/Documents/onm-library/fireflies-export")
BLANKS_DIR = BASE_DIR / "blanks"
VERIFIED_DIR = BASE_DIR / "known-good-verified"

BLANK_PATTERN = re.compile(r"## Transcript\s*\Z")


def is_blank_markdown(md_path: Path) -> bool:
    text = md_path.read_text(encoding="utf-8", errors="replace")
    return bool(BLANK_PATTERN.search(text))


def json_sentence_count(json_path: Path) -> int | None:
    if not json_path.exists():
        return None
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
        return len(data.get("sentences") or [])
    except Exception:
        return None


def safe_move(src: Path, dest_dir: Path, apply: bool) -> None:
    dest = dest_dir / src.name
    if dest.exists():
        # Avoid overwriting if the same filename came from both root and a subfolder
        dest = dest_dir / f"{src.parent.name}__{src.name}"
    if apply:
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dest))


def main():
    parser = argparse.ArgumentParser(description="Sort local Fireflies exports into blanks/ and known-good-verified/.")
    parser.add_argument("--apply", action="store_true", help="Actually move files (default is dry-run).")
    args = parser.parse_args()

    skip_dirs = {BLANKS_DIR.resolve(), VERIFIED_DIR.resolve()}
    md_files = sorted(
        p for p in BASE_DIR.rglob("*.md")
        if not any(parent.resolve() in skip_dirs for parent in p.parents)
    )

    blanks = []
    verified = []

    for md_path in md_files:
        json_path = md_path.with_suffix(".json")
        blank = is_blank_markdown(md_path)
        s_count = json_sentence_count(json_path)

        if blank:
            blanks.append((md_path, json_path, s_count))
        else:
            verified.append((md_path, json_path, s_count))

    print(f"=== WOULD MOVE TO blanks/ ({len(blanks)} meetings) ===")
    for md_path, json_path, s_count in blanks:
        rel = md_path.relative_to(BASE_DIR)
        print(f"  [blank | json sentences={s_count}] {rel}")
        safe_move(md_path, BLANKS_DIR, args.apply)
        if json_path.exists():
            safe_move(json_path, BLANKS_DIR, args.apply)

    print(f"\n=== WOULD MOVE TO known-good-verified/ ({len(verified)} meetings) ===")
    for md_path, json_path, s_count in verified:
        rel = md_path.relative_to(BASE_DIR)
        print(f"  [verified | json sentences={s_count}] {rel}")
        safe_move(md_path, VERIFIED_DIR, args.apply)
        if json_path.exists():
            safe_move(json_path, VERIFIED_DIR, args.apply)

    if args.apply:
        print(f"\nDone! Moved {len(blanks)} blank pairs to {BLANKS_DIR} and {len(verified)} verified pairs to {VERIFIED_DIR}.")
    else:
        print("\nDRY RUN — no files were moved. Re-run with --apply to move them.")


if __name__ == "__main__":
    main()