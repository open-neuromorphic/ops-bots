#!/usr/bin/env python3
"""
Stdlib-only verification & migration script for ~/Documents/onm-library.
Dry-run by default; pass --apply to copy verified Fireflies transcripts,
unique ONR transcripts, pending stubs, and reconciled_transcripts.json.
Never deletes original files.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_library_base_dir(cli_dir: str | None) -> Path:
    if cli_dir:
        return Path(os.path.expanduser(cli_dir)).resolve()
    env_path = PROJECT_ROOT / "secrets" / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.strip().startswith("LIBRARY_BASE_DIR="):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                if val:
                    return Path(os.path.expanduser(val)).resolve()
    return Path(os.path.expanduser("~/Documents/onm-library")).resolve()


def load_rules() -> list[dict]:
    cfg_path = PROJECT_ROOT / "bot_config.json"
    if cfg_path.exists():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            return data.get("fireflies", {}).get("classification_rules", [])
        except Exception:
            pass
    return []


def classify_title(title: str, rules: list[dict]) -> tuple[str, str, str]:
    clean_title = (title or "").strip()
    for r in rules:
        pat = r.get("pattern")
        if pat and re.search(pat, clean_title):
            return (
                r.get("source_type", "meeting_transcript"),
                r.get("category_tag", "uncategorized"),
                r.get("audience_tier", "ec"),
            )
    return "meeting_transcript", "uncategorized", "ec"


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]+', "_", name).strip()
    return cleaned[:80] or "untitled"


def format_timestamp(value) -> str:
    try:
        total_seconds = int(float(value))
        mins, secs = divmod(total_seconds, 60)
        hours, mins = divmod(mins, 60)
        return f"{hours:02d}:{mins:02d}:{secs:02d}" if hours else f"{mins:02d}:{secs:02d}"
    except (TypeError, ValueError):
        return str(value or "00:00")


def has_verified_sentences(data: dict) -> bool:
    sentences = data.get("sentences") or []
    return any((s.get("text") or "").strip() for s in sentences if isinstance(s, dict))


def format_fireflies_text(t: dict, source_type: str, category_tag: str, tier: str) -> str:
    title = t.get("title") or "Untitled Meeting"
    date_str = t.get("dateString") or "Unknown date"
    duration = t.get("duration")
    participants = t.get("participants") or []
    summary = t.get("summary") or {}
    sentences = t.get("sentences") or []

    lines = [
        "--- MEETING METADATA ---",
        f"Title: {title}",
        f"Date: {date_str}",
        f"Duration (min): {duration}",
        f"Recording ID: {t.get('id')}",
        f"Classification: {source_type} | category={category_tag} | tier={tier}",
        f"Host: {t.get('host_email') or 'N/A'}",
        f"Participants: {', '.join(participants) if participants else 'N/A'}",
        f"Fireflies URL: {t.get('transcript_url') or 'N/A'}",
        "--------------------------",
        "",
    ]
    overview = summary.get("overview") or summary.get("short_summary") or summary.get("gist")
    if overview:
        lines += ["## Summary", str(overview).strip(), ""]
    if summary.get("action_items"):
        lines += ["## Action Items", str(summary["action_items"]).strip(), ""]
    if summary.get("keywords"):
        kw = summary["keywords"]
        lines += ["## Keywords", ", ".join(kw) if isinstance(kw, list) else str(kw), ""]

    lines += ["## Transcript", ""]
    cur_speaker = None
    first_ts = "00:00"
    buf: list[str] = []
    for s in sentences:
        text = (s.get("text") or "").strip()
        if not text:
            continue
        spk = s.get("speaker_name") or f"Speaker {s.get('speaker_id', '?')}"
        ts = format_timestamp(s.get("start_time"))
        if spk != cur_speaker:
            if cur_speaker and buf:
                lines.append(f"[{first_ts}] {cur_speaker}: {' '.join(buf)}\n")
            cur_speaker = spk
            first_ts = ts
            buf = [text]
        else:
            buf.append(text)
    if cur_speaker and buf:
        lines.append(f"[{first_ts}] {cur_speaker}: {' '.join(buf)}\n")
    return "\n".join(lines)


def tokenize_for_compare(text: str) -> list[str]:
    text = re.sub(r"\[?\d{1,2}:\d{2}(?::\d{2})?\]?", " ", text.lower())
    return [w for w in re.findall(r"[a-z]{4,}", text)]


def similarity_scores(legacy_text: str, ff_text: str) -> tuple[float, float]:
    lw = tokenize_for_compare(legacy_text)
    fw = tokenize_for_compare(ff_text)
    if not lw or not fw:
        return 0.0, 0.0
    l_set, f_set = set(lw), set(fw)
    containment = len(l_set & f_set) / max(1, len(l_set))
    l_tri = set(zip(lw, lw[1:], lw[2:])) if len(lw) >= 3 else set()
    f_tri = set(zip(fw, fw[1:], fw[2:])) if len(fw) >= 3 else set()
    trigram_cont = (len(l_tri & f_tri) / len(l_tri)) if l_tri and f_tri else 0.0
    return containment, trigram_cont


def extract_date_hint(stem: str) -> str | None:
    m = re.search(r"(20\d{2}-\d{2}-\d{2})", stem)
    if m:
        return m.group(1)
    m2 = re.match(r"^(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[-_\s](\d{1,2})\b", stem, re.IGNORECASE)
    if m2:
        months = {
            "jan": "01", "feb": "02", "mar": "03", "apr": "04",
            "may": "05", "jun": "06", "jul": "07", "aug": "08",
            "sep": "09", "oct": "10", "nov": "11", "dec": "12",
        }
        return f"2026-{months[m2.group(1).lower()]}-{int(m2.group(2)):02d}"
    return None


def within_days(d1: str | None, d2: str | None, max_days: int = 3) -> bool:
    if not d1 or not d2:
        return True
    try:
        dt1 = datetime.strptime(d1[:10], "%Y-%m-%d")
        dt2 = datetime.strptime(d2[:10], "%Y-%m-%d")
        return abs((dt1 - dt2).days) <= max_days
    except ValueError:
        return True


def best_fireflies_match(legacy_path: Path, ff_corpus: dict[str, dict]) -> tuple[str | None, float, float]:
    legacy_text = legacy_path.read_text(encoding="utf-8", errors="ignore")
    date_hint = extract_date_hint(legacy_path.stem)
    best_id = None
    best_cont = 0.0
    best_tri = 0.0
    for rid, info in ff_corpus.items():
        if not within_days(date_hint, info["date"], max_days=3):
            continue
        cont, tri = similarity_scores(legacy_text, info["plain_text"])
        if (tri > best_tri) or (tri == best_tri and cont > best_cont):
            best_id, best_cont, best_tri = rid, cont, tri
    return best_id, best_cont, best_tri


def main():
    parser = argparse.ArgumentParser(description="Verify & migrate fireflies-export and ONR transcripts into canonical onm-library layout.")
    parser.add_argument("--library-dir", type=str, default=None, help="Override LIBRARY_BASE_DIR.")
    parser.add_argument("--apply", action="store_true", help="Copy files and update meta/state (default: dry-run).")
    args = parser.parse_args()

    base_dir = load_library_base_dir(args.library_dir)
    legacy_ff = base_dir / "fireflies-export"
    ec_dir = base_dir / "sources" / "ec_meetings"
    drafts_tr_dir = base_dir / "drafts" / "research" / "transcripts"
    ff_raw_dir = base_dir / "sources" / "fireflies" / "raw"
    ff_fmt_dir = base_dir / "sources" / "fireflies" / "formatted"
    ff_blanks_dir = base_dir / "sources" / "fireflies" / "blanks"
    onr_dir = base_dir / "sources" / "onr_transcripts"
    meta_dir = base_dir / "meta"
    ff_state_dir = base_dir / "state" / "fireflies"

    rules = load_rules()

    print(f"Library Base Dir: {base_dir}")
    print(f"Mode:             {'APPLY (copy + index metadata)' if args.apply else 'DRY RUN (no files modified)'}\n")

    verified_by_id: dict[str, dict] = {}
    blanks_by_id: dict[str, dict] = {}
    duplicate_paths: list[Path] = []

    if legacy_ff.exists():
        search_dirs = [legacy_ff, legacy_ff / "known-good-verified", legacy_ff / "blanks"]
        for d in search_dirs:
            if not d.exists():
                continue
            for jp in sorted(d.glob("*.json")):
                try:
                    data = json.loads(jp.read_text(encoding="utf-8"))
                    rid = str(data.get("id") or "")
                    if not rid:
                        continue
                    if has_verified_sentences(data):
                        if rid in verified_by_id:
                            duplicate_paths.append(jp)
                            continue
                        plain = " ".join((s.get("text") or "") for s in (data.get("sentences") or []))
                        src_type, cat, tier = classify_title(data.get("title") or "", rules)
                        verified_by_id[rid] = {
                            "id": rid,
                            "title": data.get("title") or "Untitled",
                            "date": (data.get("dateString") or "1970-01-01")[:10],
                            "duration": float(data.get("duration") or 0.0),
                            "json_path": jp,
                            "data": data,
                            "plain_text": plain,
                            "source_type": src_type,
                            "category_tag": cat,
                            "audience_tier": tier,
                        }
                    else:
                        if rid not in verified_by_id and rid not in blanks_by_id:
                            blanks_by_id[rid] = {"id": rid, "json_path": jp, "data": data}
                except Exception as e:
                    print(f"  ⚠️ Failed to parse {jp}: {e}")

    for rid in list(blanks_by_id):
        if rid in verified_by_id:
            blanks_by_id.pop(rid)

    print(f"=== 1. FIREFLIES CORPUS AUDIT ===")
    print(f"Verified recordings (sentences > 0): {len(verified_by_id)}")
    print(f"Duplicate JSON files skipped:        {len(duplicate_paths)}")
    print(f"Empty/untranscribed stubs:           {len(blanks_by_id)}\n")

    for rid, info in sorted(verified_by_id.items(), key=lambda kv: kv[1]["date"]):
        print(f"  [VERIFIED] {info['date']} | {info['audience_tier']:7s} | {info['category_tag']:17s} | {info['title']} ({rid})")
    for rid, binfo in sorted(blanks_by_id.items()):
        bdata = binfo["data"]
        print(f"  [EMPTY]    {(bdata.get('dateString') or '')[:10]} | sentences=0 | {bdata.get('title')} ({rid}) <- from {binfo['json_path'].relative_to(base_dir)}")

    superseded_ec: list[str] = []
    print(f"\n=== 2. LEGACY ec_meetings VERIFICATION ({ec_dir}) ===")
    if ec_dir.exists():
        for txt_p in sorted(ec_dir.glob("*.txt")):
            mid, cont, tri = best_fireflies_match(txt_p, verified_by_id)
            is_match = mid is not None and (tri >= 0.12 or cont >= 0.55)
            if is_match:
                superseded_ec.append(txt_p.name)
                m_info = verified_by_id[mid]
                print(f"  [SUPERSEDED] {txt_p.name} -> {m_info['date']} {m_info['title']} ({mid}) | word_cont={cont:.2f} tri={tri:.2f}")
            else:
                best_note = f"(closest={mid} cont={cont:.2f} tri={tri:.2f})" if mid else "(no date match)"
                print(f"  [KEEP]       {txt_p.name} {best_note}")

    superseded_drafts: list[str] = []
    unique_drafts: list[Path] = []
    pdf_drafts: list[Path] = []
    print(f"\n=== 3. DRAFTS ONR TRANSCRIPTS VERIFICATION ({drafts_tr_dir}) ===")
    if drafts_tr_dir.exists():
        for f_p in sorted(drafts_tr_dir.iterdir()):
            if not f_p.is_file():
                continue
            if f_p.suffix.lower() == ".pdf":
                pdf_drafts.append(f_p)
                print(f"  [PDF -> EXTRACT] {f_p.name}")
                continue
            if f_p.suffix.lower() not in {".txt", ".md"}:
                continue
            mid, cont, tri = best_fireflies_match(f_p, verified_by_id)
            is_match = mid is not None and (tri >= 0.12 or cont >= 0.55)
            if is_match:
                superseded_drafts.append(f_p.name)
                m_info = verified_by_id[mid]
                print(f"  [SUPERSEDED]     {f_p.name} -> {m_info['date']} {m_info['title']} ({mid}) | word_cont={cont:.2f} tri={tri:.2f}")
            else:
                unique_drafts.append(f_p)
                best_note = f"(closest={mid} cont={cont:.2f} tri={tri:.2f})" if mid else "(no date match)"
                print(f"  [KEEP -> ONR]    {f_p.name} {best_note}")

    if not args.apply:
        print("\nDRY RUN COMPLETE — review matches above, then run with --apply to migrate safely.")
        return

    ff_raw_dir.mkdir(parents=True, exist_ok=True)
    ff_fmt_dir.mkdir(parents=True, exist_ok=True)
    ff_blanks_dir.mkdir(parents=True, exist_ok=True)
    onr_dir.mkdir(parents=True, exist_ok=True)
    meta_dir.mkdir(parents=True, exist_ok=True)
    ff_state_dir.mkdir(parents=True, exist_ok=True)

    for rid, info in verified_by_id.items():
        (ff_raw_dir / f"{rid}.json").write_text(
            json.dumps(info["data"], indent=2, ensure_ascii=False), encoding="utf-8"
        )
        fmt_name = f"{info['date']}_{sanitize_filename(info['title'])}_{rid}.txt"
        (ff_fmt_dir / fmt_name).write_text(
            format_fireflies_text(info["data"], info["source_type"], info["category_tag"], info["audience_tier"]),
            encoding="utf-8",
        )

    pending_items = {}
    now_iso = datetime.now().isoformat()
    for rid, binfo in blanks_by_id.items():
        bdata = binfo["data"]
        (ff_blanks_dir / f"{rid}.json").write_text(
            json.dumps(bdata, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        pending_items[rid] = {
            "recording_id": rid,
            "title": bdata.get("title") or "Untitled",
            "date": (bdata.get("dateString") or "")[:10],
            "duration_minutes": float(bdata.get("duration") or 0.0),
            "summary_status": (bdata.get("meeting_info") or {}).get("summary_status"),
            "silent_meeting": (bdata.get("meeting_info") or {}).get("silent_meeting"),
            "fred_joined": (bdata.get("meeting_info") or {}).get("fred_joined"),
            "transcript_url": bdata.get("transcript_url"),
            "first_seen_at": now_iso,
            "last_checked_at": now_iso,
        }
    (ff_state_dir / "pending_transcription.json").write_text(
        json.dumps({"items": pending_items}, indent=2), encoding="utf-8"
    )

    for p in unique_drafts:
        shutil.copy2(p, onr_dir / p.name)

    pdftotext_bin = shutil.which("pdftotext")
    for pdf_p in pdf_drafts:
        if pdftotext_bin:
            date_hint = extract_date_hint(pdf_p.stem.replace("_", "-")) or "2026-10-20"
            out_txt = onr_dir / f"{date_hint}_{sanitize_filename(pdf_p.stem)}.txt"
            subprocess.run([pdftotext_bin, "-layout", str(pdf_p), str(out_txt)], check=True)
            print(f"Extracted PDF -> {out_txt}")
        else:
            print(f"⚠️ pdftotext not found; skipped PDF extraction for {pdf_p.name}")

    reconciled_path = meta_dir / "reconciled_transcripts.json"
    reconciled_path.write_text(
        json.dumps(
            {
                "superseded_ec_meetings": sorted(superseded_ec),
                "superseded_drafts_transcripts": sorted(superseded_drafts),
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    print(f"\n✅ Migration applied cleanly. Next run: `python -c 'from ops.sync_sources import sync_all_sources; sync_all_sources()'`")


if __name__ == "__main__":
    main()
