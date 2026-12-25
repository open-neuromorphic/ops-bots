from pathlib import Path
from datetime import datetime, timezone, timedelta
import config
from context_engine.library_index import ContextLibrary
from context_engine.formatter import escape_xml, cdata_wrap, normalize_crlf


def fetch_transcripts(
    library: ContextLibrary,
    tags: str | None,
    since: str | None,
    profile: str = "full",
    max_tier: str = "ec",
) -> tuple[str, int]:
    tag_list = tags.split(",") if tags and tags != "all" else None
    matches = library.query(
        category_tags=tag_list,
        source_type="meeting_transcript",
        since=since,
        max_tier=max_tier,
    )
    matches.extend(
        library.query(
            category_tags=tag_list,
            source_type="ec_transcript",
            since=since,
            max_tier=max_tier,
        )
    )
    matches.sort(key=lambda e: e.date, reverse=True)
    if not matches:
        return "", 0

    bundle_content = []
    file_count = 0
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=30)).strftime("%Y-%m-%d")

    for entry in matches:
        if entry.excluded:
            continue
        use_summary = (profile == "compact") or (profile == "hybrid" and entry.date < cutoff)

        series_slug = escape_xml(entry.category_tag)
        urn_date = escape_xml(entry.date)
        transcript_id = f"transcript:{series_slug}:{urn_date}"
        src_id_attr = escape_xml(entry.id)
        title_attr = escape_xml(entry.title)
        tier_attr = escape_xml(entry.audience_tier)

        if use_summary and entry.summary_path and Path(entry.summary_path).exists():
            content = normalize_crlf(Path(entry.summary_path).read_text(encoding="utf-8"))
            pv_attr = escape_xml(entry.summary_prompt_version or "v1")
            bundle_content.append(
                f'<transcript id="{transcript_id}" source_id="{src_id_attr}" title="{title_attr}" '
                f'date="{urn_date}" category="{series_slug}" tier="{tier_attr}" prompt_version="{pv_attr}">\n'
                f'  <summary>{cdata_wrap(content)}</summary>\n</transcript>'
            )
            file_count += 1
        else:
            file_path = Path(entry.source_path) if entry.source_path else None

            if (not file_path or not file_path.exists()) and entry.id.startswith("fathom:"):
                possible_files = list(Path(config.FATHOM_FMT_DIR).glob(f"*{entry.id.replace('fathom:', '')}*.txt"))
                if possible_files:
                    file_path = possible_files[0]
            elif (not file_path or not file_path.exists()) and entry.id.startswith("fireflies:"):
                possible_files = list(Path(config.FIREFLIES_FMT_DIR).glob(f"*{entry.id.replace('fireflies:', '')}*.txt"))
                if possible_files:
                    file_path = possible_files[0]

            if file_path and file_path.exists():
                content = normalize_crlf(file_path.read_text(encoding="utf-8"))
                bundle_content.append(
                    f'<transcript id="{transcript_id}" source_id="{src_id_attr}" title="{title_attr}" '
                    f'date="{urn_date}" category="{series_slug}" tier="{tier_attr}" prompt_version="raw">'
                )
                bundle_content.append(f'  <raw_transcript>{cdata_wrap(content.strip())}</raw_transcript>')
                bundle_content.append('</transcript>')
                file_count += 1

    return "\n".join(bundle_content), file_count
