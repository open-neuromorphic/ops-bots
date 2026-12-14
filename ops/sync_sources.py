import sys
import os
import json
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
import config
from context_engine.library_index import ContextLibrary
from pipeline.ingest.fireflies import (
    classify_fireflies_meeting,
    find_formatted_file,
    has_verified_sentences,
    load_fireflies_overrides,
)
from services.cache import is_stale, hash_of


def _load_reconciled() -> tuple[set[str], set[str]]:
    path = Path(config.META_DIR) / "reconciled_transcripts.json"
    if not path.exists():
        return set(), set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return (
            set(data.get("superseded_ec_meetings", [])),
            set(data.get("superseded_drafts_transcripts", [])),
        )
    except Exception:
        return set(), set()


def _extract_date_from_filename(stem: str, fallback: str = "1970-01-01") -> str:
    import re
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
    return fallback


def _unlink_orphan_summary(entry) -> None:
    if not entry or not getattr(entry, "summary_path", None):
        return
    try:
        sum_p = Path(entry.summary_path).resolve()
        sums_root = Path(config.SUMMARIES_DIR).resolve()
        if sum_p.is_relative_to(sums_root) and sum_p.exists():
            sum_p.unlink()
    except OSError:
        pass


def sync_all_sources() -> tuple[int, int, str]:
    logs = []

    def log(msg):
        print(msg)
        logs.append(msg)

    log(">>> Unified Library Source Sync <<<")
    lib = ContextLibrary()
    updated_count = 0
    skipped_count = 0

    superseded_ec, superseded_drafts = _load_reconciled()
    channel_tiers = {c.key: c.audience_tier for c in config.DISCORD_CHANNELS}

    with lib.batch():
        ec_dir = Path(config.EC_MEETINGS_DIR)
        log("\nScanning Legacy EC Meetings...")
        if ec_dir.exists():
            for txt_file in sorted(ec_dir.glob("*.txt")):
                date_str = txt_file.stem
                entry_id = f"ec:{date_str}"

                if txt_file.name in superseded_ec:
                    existing = lib.get(entry_id)
                    if existing:
                        _unlink_orphan_summary(existing)
                        lib.delete(entry_id)
                        updated_count += 1
                        log(f"  ~ Pruned superseded: {entry_id}")
                    else:
                        skipped_count += 1
                    continue

                existing = lib.get(entry_id)
                if existing and not is_stale(existing, txt_file) and not existing.excluded:
                    skipped_count += 1
                    continue

                lib.add_or_update(
                    entry_id=entry_id,
                    title=f"EC Meeting Notes ({date_str})",
                    date=date_str,
                    source_type="ec_transcript",
                    category_tag="ec-meeting",
                    source_path=str(txt_file),
                    content_hash=hash_of(txt_file),
                    excluded=False,
                    audience_tier="ec",
                )
                updated_count += 1
                log(f"  + Added/Updated: {entry_id}")

        ff_raw_dir = Path(config.FIREFLIES_RAW_DIR)
        log("\nScanning Fireflies Transcripts...")
        if ff_raw_dir.exists():
            overrides = load_fireflies_overrides()
            for json_file in sorted(ff_raw_dir.glob("*.json")):
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                    rec_id = str(data.get("id") or json_file.stem)
                    entry_id = f"fireflies:{rec_id}"
                    if not has_verified_sentences(data):
                        existing = lib.get(entry_id)
                        if existing:
                            _unlink_orphan_summary(existing)
                            lib.delete(entry_id)
                            updated_count += 1
                        else:
                            skipped_count += 1
                        log(f"  ! Skipping untranscribed/noise Fireflies stub: {rec_id}")
                        continue

                    fmt_file = find_formatted_file(rec_id)
                    if not fmt_file or not fmt_file.exists():
                        skipped_count += 1
                        continue

                    title = data.get("title") or f"Fireflies Meeting {rec_id}"
                    date_str = (data.get("dateString") or "1970-01-01")[:10]
                    source_type, category_tag, audience_tier, tagged_by = classify_fireflies_meeting(
                        title, rec_id, overrides
                    )
                    ov = overrides.get(rec_id)
                    is_excluded = bool(ov and ov.excluded)

                    existing = lib.get(entry_id)
                    needs_meta_refresh = (
                        existing is None
                        or existing.audience_tier != audience_tier
                        or existing.category_tag != category_tag
                        or existing.source_type != source_type
                        or existing.external_id != rec_id
                        or existing.excluded != is_excluded
                    )
                    if existing and not is_stale(existing, fmt_file) and not needs_meta_refresh:
                        skipped_count += 1
                        continue

                    lib.add_or_update(
                        entry_id=entry_id,
                        title=title,
                        date=date_str,
                        source_type=source_type,
                        category_tag=category_tag,
                        tagged_by=tagged_by,
                        external_id=rec_id,
                        source_path=str(fmt_file),
                        content_hash=hash_of(fmt_file),
                        excluded=is_excluded,
                        exclusion_reason="Manual override exclusion" if is_excluded else None,
                        audience_tier=audience_tier,
                    )
                    updated_count += 1
                    log(f"  + Added/Updated: {entry_id} [{audience_tier} | {category_tag}]")
                except Exception as e:
                    log(f"  ⚠️ Error processing Fireflies {json_file.name}: {e}")

        onr_dirs = [
            (Path(config.ONR_TRANSCRIPTS_DIR), "onr_canonical"),
            (Path(config.DRAFTS_RESEARCH_TRANSCRIPTS_DIR), "onr_drafts"),
        ]
        log("\nScanning ONR Research Transcripts...")
        seen_onr_names: set[str] = set()
        for onr_dir, origin in onr_dirs:
            if not onr_dir.exists():
                continue
            for file_path in sorted(onr_dir.iterdir()):
                if not file_path.is_file() or file_path.suffix.lower() not in {".txt", ".md"}:
                    continue
                if file_path.name in superseded_drafts or file_path.name in seen_onr_names:
                    skipped_count += 1
                    continue
                seen_onr_names.add(file_path.name)

                slug = file_path.stem.lower().replace(" ", "_")
                entry_id = f"onr_transcript:{slug}"
                existing = lib.get(entry_id)
                if existing and not is_stale(existing, file_path) and existing.audience_tier == "onr_dev":
                    skipped_count += 1
                    continue

                lib.add_or_update(
                    entry_id=entry_id,
                    title=file_path.stem,
                    date=_extract_date_from_filename(file_path.stem),
                    source_type="meeting_transcript",
                    category_tag="onr-meeting",
                    tagged_by=f"sync:{origin}",
                    source_path=str(file_path),
                    content_hash=hash_of(file_path),
                    audience_tier="onr_dev",
                )
                updated_count += 1
                log(f"  + Added/Updated: {entry_id} [onr_dev]")

        fathom_raw = Path(config.FATHOM_RAW_DIR)
        fathom_fmt = Path(config.FATHOM_FMT_DIR)
        log("\nScanning Fathom Transcripts...")
        if fathom_raw.exists():
            for json_file in sorted(fathom_raw.glob("*.json")):
                try:
                    data = json.loads(json_file.read_text(encoding="utf-8"))
                    meta = data.get("meeting_metadata", {})

                    rec_id = str(meta.get("recording_id", json_file.stem))
                    title = meta.get("title", f"Meeting {rec_id}")
                    date_str = meta.get("created_at", "1970-01-01").split("T")[0]

                    entry_id = f"fathom:{rec_id}"
                    is_excluded = rec_id in config.FATHOM_EXCLUDED_RECORDING_IDS

                    txt_files = list(fathom_fmt.glob(f"*{rec_id}*.txt"))
                    source_path = str(txt_files[0]) if txt_files else None
                    if not source_path:
                        continue

                    source_p = Path(source_path)
                    existing = lib.get(entry_id)
                    if existing and not is_stale(existing, source_p):
                        if existing.excluded != is_excluded:
                            lib.add_or_update(
                                entry_id,
                                excluded=is_excluded,
                                exclusion_reason="Legacy config exclusion" if is_excluded else None,
                            )
                            updated_count += 1
                        else:
                            skipped_count += 1
                        continue

                    lib.add_or_update(
                        entry_id=entry_id,
                        title=title,
                        date=date_str,
                        source_type="meeting_transcript",
                        category_tag="uncategorized",
                        external_id=rec_id,
                        source_path=source_path,
                        content_hash=hash_of(source_p),
                        excluded=is_excluded,
                        exclusion_reason="Legacy config exclusion" if is_excluded else None,
                        audience_tier="ec",
                    )
                    updated_count += 1
                    log(f"  + Added/Updated: {entry_id}")
                except Exception as e:
                    log(f"  ⚠️ Error processing {json_file.name}: {e}")

        discord_dir = Path(config.DISCORD_LOGS_DIR)
        log("\nScanning Discord History Caches...")
        if discord_dir.exists():
            for channel_dir in sorted(discord_dir.iterdir()):
                if not channel_dir.is_dir():
                    continue
                channel_key = channel_dir.name
                tier = channel_tiers.get(channel_key, "ec")

                for txt_file in sorted(channel_dir.glob("*.txt")):
                    month_str = txt_file.stem
                    entry_id = f"discord:{channel_key}:{month_str}"
                    raw_preview = txt_file.read_text(encoding="utf-8", errors="ignore")
                    is_empty_period = "*No messages found for this period.*" in raw_preview

                    existing = lib.get(entry_id)
                    if is_empty_period:
                        if existing:
                            _unlink_orphan_summary(existing)
                            lib.delete(entry_id)
                            updated_count += 1
                            log(f"  ~ Pruned empty Discord period: {entry_id}")
                        else:
                            skipped_count += 1
                        continue

                    if existing and not is_stale(existing, txt_file) and existing.audience_tier == tier and not existing.excluded:
                        skipped_count += 1
                        continue

                    lib.add_or_update(
                        entry_id=entry_id,
                        title=f"Discord History: #{channel_key} ({month_str})",
                        date=f"{month_str}-01",
                        source_type="discord_history",
                        category_tag=channel_key,
                        source_path=str(txt_file),
                        content_hash=hash_of(txt_file),
                        excluded=False,
                        audience_tier=tier,
                    )
                    updated_count += 1
                    log(f"  + Added/Updated: {entry_id} [{tier}]")

        # Garbage-collect entries whose source_path has been moved or deleted from disk
        gc_types = {"ec_transcript", "meeting_transcript", "discord_history", "event_digest"}
        pruned_missing = 0
        for entry_id, entry in list(lib.entries.items()):
            if entry.source_type in gc_types and entry.source_path and not Path(entry.source_path).exists():
                _unlink_orphan_summary(entry)
                lib.delete(entry_id)
                pruned_missing += 1
        if pruned_missing:
            updated_count += pruned_missing
            log(f"\n🧹 Pruned {pruned_missing} stale entries missing source files on disk.")

    log(f"\n✅ Sync Complete. Updated {updated_count} files, skipped {skipped_count} unchanged files.")
    return updated_count, skipped_count, "\n".join(logs)
