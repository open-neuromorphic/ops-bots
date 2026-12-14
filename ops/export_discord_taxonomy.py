#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path
import requests
from dotenv import load_dotenv

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import config

DISCORD_API_BASE = "https://discord.com/api/v10"
OUT_JSON = Path("tmp/discord_taxonomy_export.json")
OUT_MD = Path("tmp/discord_taxonomy_export.md")

CHANNEL_TYPES = {
    0: "text",
    2: "voice",
    4: "category",
    5: "announcement",
    13: "stage",
    15: "forum",
    16: "media",
}


def get_bot_token() -> str:
    load_dotenv(Path("secrets/.env"))
    for var in ("DISCORD_TOKEN_SCRIBE", "DISCORD_TOKEN_CONTENT_OPS", "DISCORD_TOKEN_RESEARCH", "DISCORD_BOT_TOKEN"):
        token = os.getenv(var)
        if token:
            return token
    raise RuntimeError("No Discord bot token found in secrets/.env or environment.")


def api_get(session: requests.Session, path: str) -> tuple[int, dict | list | None]:
    resp = session.get(f"{DISCORD_API_BASE}{path}", timeout=20)
    if resp.status_code == 200:
        return 200, resp.json()
    try:
        return resp.status_code, resp.json()
    except Exception:
        return resp.status_code, None


def fmt_emoji(emoji: dict | None) -> str:
    if not emoji:
        return ""
    name = emoji.get("name") or ""
    eid = emoji.get("id")
    return f":{name}:" if eid and name else name


def main():
    guild_id = config.DISCORD_GUILD_ID
    if not guild_id:
        raise RuntimeError("DISCORD_GUILD_ID is not set in bot_config.json.")

    token = get_bot_token()
    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bot {token}",
        "User-Agent": "ONM-Taxonomy-Export (https://open-neuromorphic.org, 1.0)",
    })

    g_status, guild = api_get(session, f"/guilds/{guild_id}")
    if g_status != 200 or not isinstance(guild, dict):
        raise RuntimeError(f"Failed to fetch guild {guild_id} (HTTP {g_status}): {guild}")

    r_status, roles = api_get(session, f"/guilds/{guild_id}/roles")
    roles = roles if r_status == 200 and isinstance(roles, list) else []
    role_map = {r["id"]: r for r in roles}

    c_status, channels = api_get(session, f"/guilds/{guild_id}/channels")
    channels = channels if c_status == 200 and isinstance(channels, list) else []
    chan_map = {c["id"]: c for c in channels}

    o_status, onboarding = api_get(session, f"/guilds/{guild_id}/onboarding")
    if o_status != 200 or not isinstance(onboarding, dict):
        onboarding_err = f"HTTP {o_status}: {onboarding}"
        onboarding = None
    else:
        onboarding_err = None

    raw_export = {
        "guild": {"id": guild.get("id"), "name": guild.get("name")},
        "onboarding": onboarding if onboarding is not None else {"error": onboarding_err},
        "roles": sorted(roles, key=lambda r: r.get("position", 0), reverse=True),
        "channels": sorted(channels, key=lambda c: (c.get("position", 0), c.get("name", ""))),
    }

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(raw_export, indent=2), encoding="utf-8")

    # Build AI-friendly Markdown summary
    md = [f"# Discord Server Taxonomy & Onboarding Export: {guild.get('name')} (`{guild_id}`)\n"]

    onboarding_role_ids: set[str] = set()
    md.append("## 1. Onboarding Configuration & Prompts")
    if onboarding is None:
        md.append(f"> Could not fetch onboarding ({onboarding_err}). Ensure onboarding is enabled or the bot has `Manage Server`.\n")
    else:
        mode_str = "advanced (default channels + questions)" if onboarding.get("mode") == 1 else "default (default channels only)"
        md.append(f"- **Enabled:** `{onboarding.get('enabled')}`")
        md.append(f"- **Mode:** `{mode_str}`")
        default_chans = [f"#{chan_map[cid]['name']}" if cid in chan_map else cid for cid in onboarding.get("default_channel_ids", [])]
        md.append(f"- **Default Channels ({len(default_chans)}):** {', '.join(default_chans) or 'None'}\n")

        prompts = onboarding.get("prompts", [])
        if not prompts:
            md.append("*No onboarding prompts configured.*\n")
        for idx, p in enumerate(prompts, start=1):
            ptype = "Dropdown" if p.get("type") == 1 else "Multiple Choice"
            flags = [
                f"type={ptype}",
                f"required={p.get('required', False)}",
                f"single_select={p.get('single_select', False)}",
                f"in_onboarding={p.get('in_onboarding', False)}",
            ]
            md.append(f"### Prompt {idx}: {p.get('title')}")
            md.append(f"*Flags: {', '.join(flags)}*\n")
            for opt in p.get("options", []):
                emoji_s = fmt_emoji(opt.get("emoji"))
                prefix = f"{emoji_s} " if emoji_s else ""
                desc = f" — {opt['description']}" if opt.get("description") else ""
                mapped_roles = []
                for rid in opt.get("role_ids", []):
                    onboarding_role_ids.add(rid)
                    mapped_roles.append(f"@{role_map[rid]['name']}" if rid in role_map else rid)
                mapped_chans = [f"#{chan_map[cid]['name']}" if cid in chan_map else cid for cid in opt.get("channel_ids", [])]
                targets = []
                if mapped_roles:
                    targets.append(f"Roles: [{', '.join(mapped_roles)}]")
                if mapped_chans:
                    targets.append(f"Channels: [{', '.join(mapped_chans)}]")
                target_str = f" -> {' | '.join(targets)}" if targets else " -> (no role/channel mapped)"
                md.append(f"- **{prefix}{opt.get('title')}**{desc}{target_str}")
            md.append("")

    md.append("## 2. Forum & Media Channel Tags")
    forum_channels = [c for c in channels if c.get("type") in (15, 16)]
    if not forum_channels:
        md.append("*No Forum or Media channels found.*\n")
    for fc in sorted(forum_channels, key=lambda c: c.get("name", "")):
        ctype = CHANNEL_TYPES.get(fc.get("type"), "forum")
        tags = fc.get("available_tags", [])
        md.append(f"### #{fc.get('name')} ({ctype}, {len(tags)} tags)")
        if not tags:
            md.append("- *(no tags)*")
        for t in tags:
            emoji_s = fmt_emoji(t.get("emoji_name") and {"name": t.get("emoji_name"), "id": t.get("emoji_id")})
            prefix = f"{emoji_s} " if emoji_s else ""
            mod_note = " *(mod-only)*" if t.get("moderated") else ""
            md.append(f"- {prefix}`{t.get('name')}`{mod_note}")
        md.append("")

    md.append("## 3. Server Roles")
    for r in sorted(roles, key=lambda x: x.get("position", 0), reverse=True):
        if r.get("name") == "@everyone":
            continue
        tags = []
        if r["id"] in onboarding_role_ids:
            tags.append("in-onboarding")
        if r.get("managed"):
            tags.append("managed/bot")
        tag_str = f" [{', '.join(tags)}]" if tags else ""
        md.append(f"- `@{r.get('name')}` (`{r.get('id')}`){tag_str}")
    md.append("")

    md.append("## 4. Channel Hierarchy")
    categories = {c["id"]: c for c in channels if c.get("type") == 4}
    uncat = [c for c in channels if c.get("type") != 4 and not c.get("parent_id")]
    if uncat:
        md.append("### (No Category)")
        for c in sorted(uncat, key=lambda x: x.get("position", 0)):
            ctype = CHANNEL_TYPES.get(c.get("type"), str(c.get("type")))
            topic = f" — {c['topic']}" if c.get("topic") else ""
            md.append(f"- #{c.get('name')} (`{ctype}`){topic}")
        md.append("")

    for cat in sorted(categories.values(), key=lambda x: x.get("position", 0)):
        md.append(f"### {cat.get('name')}")
        children = [c for c in channels if c.get("parent_id") == cat["id"]]
        for c in sorted(children, key=lambda x: x.get("position", 0)):
            ctype = CHANNEL_TYPES.get(c.get("type"), str(c.get("type")))
            topic = f" — {c['topic']}" if c.get("topic") else ""
            md.append(f"- #{c.get('name')} (`{ctype}`){topic}")
        md.append("")

    OUT_MD.write_text("\n".join(md), encoding="utf-8")
    print(f"Exported Markdown: {OUT_MD}")
    print(f"Exported JSON:     {OUT_JSON}")


if __name__ == "__main__":
    main()