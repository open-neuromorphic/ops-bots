import argparse
import csv
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
import requests
import config

API_URL = config.FIREFLIES_API_URL
API_KEY = os.environ.get("FIREFLIES_API_KEY") or config.FIREFLIES_API_KEY or "YOUR_API_KEY_HERE"
OUTPUT_DIR = Path(config.FIREFLIES_LEGACY_EXPORT_DIR)

LIST_TRANSCRIPTS_QUERY = """
query ListTranscripts($limit: Int, $skip: Int) {
  transcripts(limit: $limit, skip: $skip) {
    id
    title
    dateString
    duration
    host_email
    organizer_email
    meeting_info {
      fred_joined
      silent_meeting
      summary_status
    }
  }
}
"""

GET_TRANSCRIPT_QUERY = """
query GetTranscript($transcriptId: String!) {
  transcript(id: $transcriptId) {
    id
    title
    dateString
    date
    duration
    transcript_url
    meeting_link
    calendar_id
    host_email
    organizer_email
    fireflies_users
    participants
    meeting_info {
      fred_joined
      silent_meeting
      summary_status
    }
    meeting_attendees {
      displayName
      email
      name
      location
    }
    speakers {
      id
      name
    }
    sentences {
      index
      speaker_name
      speaker_id
      text
      raw_text
      start_time
      end_time
    }
    summary {
      overview
      short_summary
      short_overview
      gist
      bullet_gist
      shorthand_bullet
      action_items
      outline
      keywords
      meeting_type
      topics_discussed
      transcript_chapters
    }
  }
}
"""

DELETE_TRANSCRIPT_MUTATION = """
mutation DeleteTranscript($id: String!) {
  deleteTranscript(id: $id) {
    id
    title
    dateString
    duration
  }
}
"""


def graphql_request(session: requests.Session, query: str, variables: dict) -> dict:
    """Send a GraphQL request with Retry-After / retryAfter handling on 429s."""
    while True:
        resp = session.post(API_URL, json={"query": query, "variables": variables}, timeout=60)
        if resp.status_code == 429:
            wait_seconds = int(resp.headers.get("Retry-After", 60))
            print(f"Rate limited (429). Waiting {wait_seconds + 1}s before retrying...")
            time.sleep(wait_seconds + 1)
            continue

        resp.raise_for_status()
        payload = resp.json()

        if "errors" in payload:
            first_err = payload["errors"][0]
            code = (first_err.get("extensions") or {}).get("code")
            if code == "too_many_requests":
                retry_ms = ((first_err.get("extensions") or {}).get("metadata") or {}).get("retryAfter")
                wait_seconds = 60
                if retry_ms:
                    wait_seconds = max(1, int((retry_ms / 1000) - time.time()) + 1)
                print(f"Rate limited (too_many_requests). Waiting {wait_seconds}s...")
                time.sleep(wait_seconds)
                continue
            raise RuntimeError(json.dumps(payload["errors"]))

        remaining = resp.headers.get("X-RateLimit-Remaining")
        if remaining is not None and int(remaining) <= 1:
            reset_in = int(resp.headers.get("X-RateLimit-Reset", 5))
            time.sleep(min(reset_in + 1, 65))

        return payload["data"]


def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:"<>|]+', "_", name).strip()
    return cleaned[:80] or "untitled"


def meeting_paths(stub: dict) -> tuple[Path, Path]:
    tid = stub["id"]
    date_prefix = (stub.get("dateString") or "unknown-date")[:10]
    safe_title = sanitize_filename(stub.get("title") or "Untitled")
    base_name = f"{date_prefix}_{safe_title}_{tid}"
    return OUTPUT_DIR / f"{base_name}.json", OUTPUT_DIR / f"{base_name}.md"


def format_timestamp(value) -> str:
    try:
        total_seconds = int(float(value))
        mins, secs = divmod(total_seconds, 60)
        hours, mins = divmod(mins, 60)
        return f"{hours:02d}:{mins:02d}:{secs:02d}" if hours else f"{mins:02d}:{secs:02d}"
    except (TypeError, ValueError):
        return str(value or "00:00")


def to_markdown(t: dict) -> str:
    title = t.get("title") or "Untitled Meeting"
    date_str = t.get("dateString") or "Unknown date"
    duration = t.get("duration")
    participants = t.get("participants") or []
    summary = t.get("summary") or {}
    sentences = t.get("sentences") or []

    lines = [
        f"# {title}",
        "",
        f"- **ID:** `{t.get('id')}`",
        f"- **Date:** {date_str}",
        f"- **Duration (min):** {duration}",
        f"- **Host:** {t.get('host_email') or 'N/A'}",
        f"- **Participants:** {', '.join(participants) if participants else 'N/A'}",
        f"- **Fireflies URL:** {t.get('transcript_url') or 'N/A'}",
        "",
    ]

    overview = summary.get("overview") or summary.get("short_summary") or summary.get("gist")
    if overview:
        lines += ["## Summary", "", str(overview), ""]
    if summary.get("action_items"):
        lines += ["## Action Items", "", str(summary["action_items"]), ""]
    if summary.get("outline"):
        lines += ["## Outline", "", str(summary["outline"]), ""]
    if summary.get("keywords"):
        lines += ["## Keywords", "", str(summary["keywords"]), ""]

    lines += ["## Transcript", ""]
    for s in sentences:
        ts = format_timestamp(s.get("start_time"))
        speaker = s.get("speaker_name") or f"Speaker {s.get('speaker_id', '?')}"
        text = s.get("text") or ""
        lines.append(f"**[{ts}] {speaker}:** {text}  ")

    return "\n".join(lines)


def _has_verified_sentences(data: dict) -> bool:
    sentences = data.get("sentences") or []
    return any((s.get("text") or "").strip() for s in sentences if isinstance(s, dict))


def is_verified_archived(json_path: Path, md_path: Path, expected_id: str) -> bool:
    candidates = [(json_path, md_path)]
    verified_dir = OUTPUT_DIR / "known-good-verified"
    if verified_dir.exists():
        candidates.append((verified_dir / json_path.name, verified_dir / md_path.name))
    canonical_raw = Path(config.FIREFLIES_RAW_DIR) / f"{expected_id}.json"
    canonical_fmt = sorted(Path(config.FIREFLIES_FMT_DIR).glob(f"*_{expected_id}.txt")) if Path(config.FIREFLIES_FMT_DIR).exists() else []
    if canonical_raw.exists() and canonical_fmt:
        candidates.append((canonical_raw, canonical_fmt[0]))

    for jp, mp in candidates:
        if not (jp.exists() and mp.exists()):
            continue
        if jp.stat().st_size == 0 or mp.stat().st_size == 0:
            continue
        try:
            data = json.loads(jp.read_text(encoding="utf-8"))
            if data.get("id") == expected_id and _has_verified_sentences(data):
                return True
        except Exception:
            continue
    return False


def fetch_all_meeting_stubs(session: requests.Session) -> list[dict]:
    stubs = []
    limit = 50
    skip = 0

    while True:
        data = graphql_request(session, LIST_TRANSCRIPTS_QUERY, {"limit": limit, "skip": skip})
        batch = data.get("transcripts") or []
        stubs.extend(batch)
        print(f"Fetched {len(stubs)} meeting stubs...")
        if len(batch) < limit:
            break
        skip += limit

    return stubs


def write_index_csv(stubs: list[dict]) -> None:
    index_path = OUTPUT_DIR / "meetings_index.csv"
    with index_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["id", "date", "duration_min", "title", "host_email", "archived_locally", "json_file", "md_file"])
        for stub in stubs:
            json_path, md_path = meeting_paths(stub)
            archived = is_verified_archived(json_path, md_path, stub["id"])
            writer.writerow([
                stub.get("id"),
                stub.get("dateString"),
                stub.get("duration"),
                stub.get("title"),
                stub.get("host_email"),
                archived,
                json_path.name if json_path.exists() else "",
                md_path.name if md_path.exists() else "",
            ])
    print(f"Updated index: {index_path}")


def export_all(session: requests.Session) -> list[dict]:
    stubs = fetch_all_meeting_stubs(session)
    print(f"Total meetings accessible via API: {len(stubs)}")

    for i, stub in enumerate(stubs, start=1):
        tid = stub["id"]
        json_path, md_path = meeting_paths(stub)

        if is_verified_archived(json_path, md_path, tid):
            print(f"[{i}/{len(stubs)}] Already archived: {json_path.stem}")
            continue

        print(f"[{i}/{len(stubs)}] Exporting: {stub.get('title')} ({tid})")
        data = graphql_request(session, GET_TRANSCRIPT_QUERY, {"transcriptId": tid})
        transcript = data.get("transcript")
        if not transcript:
            print(f"  -> No transcript data returned for {tid}, skipping.")
            continue

        if not _has_verified_sentences(transcript):
            blanks_dir = OUTPUT_DIR / "blanks"
            blanks_dir.mkdir(parents=True, exist_ok=True)
            (blanks_dir / json_path.name).write_text(json.dumps(transcript, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"  -> Skipped archiving empty/untranscribed stub for {tid}.")
            time.sleep(1.2)
            continue

        json_path.write_text(json.dumps(transcript, indent=2, ensure_ascii=False), encoding="utf-8")
        md_path.write_text(to_markdown(transcript), encoding="utf-8")
        time.sleep(1.2)

    write_index_csv(stubs)
    return stubs


def delete_old_meetings(session: requests.Session, stubs: list[dict], before_date: str, execute: bool) -> None:
    datetime.strptime(before_date, "%Y-%m-%d")

    candidates = []
    skipped_unarchived = []

    for stub in stubs:
        date_str = (stub.get("dateString") or "")[:10]
        if not date_str or date_str >= before_date:
            continue
        json_path, md_path = meeting_paths(stub)
        if is_verified_archived(json_path, md_path, stub["id"]):
            candidates.append(stub)
        else:
            skipped_unarchived.append(stub)

    total_minutes = sum(float(s.get("duration") or 0) for s in candidates)
    print(f"\n--- Cleanup Summary (before {before_date}) ---")
    print(f"Verified archived & eligible to delete: {len(candidates)} meetings (~{total_minutes:.1f} minutes)")
    if skipped_unarchived:
        print(f"WARNING: Skipping {len(skipped_unarchived)} meetings that are NOT verified with sentences on disk.")

    for s in candidates[:15]:
        print(f"  - {(s.get('dateString') or '')[:10]} | {s.get('duration')}m | {s.get('title')} ({s['id']})")
    if len(candidates) > 15:
        print(f"  ... and {len(candidates) - 15} more.")

    if not candidates:
        return

    if not execute:
        print("\nDRY RUN ONLY — nothing was deleted.")
        print(f"To permanently delete these from Fireflies, re-run with: --delete-before {before_date} --execute")
        return

    confirm = input(f"\nType DELETE to permanently remove {len(candidates)} meetings from Fireflies: ")
    if confirm.strip() != "DELETE":
        print("Aborted. Nothing was deleted.")
        return

    log_path = OUTPUT_DIR / "deleted_log.jsonl"
    for i, s in enumerate(candidates, start=1):
        tid = s["id"]
        print(f"[{i}/{len(candidates)}] Deleting from Fireflies: {s.get('title')} ({tid})")
        try:
            res = graphql_request(session, DELETE_TRANSCRIPT_MUTATION, {"id": tid})
            entry = {
                "deleted_at_utc": datetime.now(timezone.utc).isoformat(),
                "result": res.get("deleteTranscript"),
            }
            with log_path.open("a", encoding="utf-8") as lf:
                lf.write(json.dumps(entry) + "\n")
        except Exception as exc:
            print(f"  -> Failed to delete {tid}: {exc}")

        time.sleep(6.5)

    print("\nCleanup complete! Prefer `python ops/fireflies_sync.py` for ongoing syncs.")


def main():
    parser = argparse.ArgumentParser(description="Export Fireflies transcripts and optionally prune archived history.")
    parser.add_argument("--delete-before", help="Prune verified-archived meetings strictly before YYYY-MM-DD.")
    parser.add_argument("--execute", action="store_true", help="Actually perform deletions (otherwise dry-run).")
    args = parser.parse_args()

    if API_KEY == "YOUR_API_KEY_HERE":
        raise ValueError("Set FIREFLIES_API_KEY environment variable first.")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers.update({
        "Content-Type": "application/json",
        "Authorization": f"Bearer {API_KEY}",
    })

    stubs = export_all(session)

    if args.delete_before:
        delete_old_meetings(session, stubs, args.delete_before, args.execute)


if __name__ == "__main__":
    main()
