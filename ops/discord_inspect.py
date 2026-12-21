#!/usr/bin/env python3
"""Read-only Discord Server Inspector for ONM cross-plane operations.

Uses GET-only Discord REST API v10 requests with the existing bot credentials
in secrets/.env to inspect:
  - Onboarding prompts, self-assigned roles, and live member adoption counts
  - Channel hierarchy, forum tags, active threads, and last-activity dates
  - Recent channel messages (read-only)
  - Member search / entity glossary reconciliation

Never mutates Discord state and never prints bot tokens.
"""

import argparse
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
import config  # noqa: E402
from services.entity_lookup import resolve_discord_author  # noqa: E402

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_EPOCH_MS = 1420070400000

CHANNEL_TYPES = {
    0: "text",
    2: "voice",
    4: "category",
    5: "announcement",
    10: "news_thread",
    11: "public_thread",
    12: "private_thread",
    13: "stage",
    15: "forum",
    16: "media",
}

PERM_FLAGS = {
    1 << 0: "CREATE_INSTANT_INVITE",
    1 << 1: "KICK_MEMBERS",
    1 << 2: "BAN_MEMBERS",
    1 << 3: "ADMINISTRATOR",
    1 << 4: "MANAGE_CHANNELS",
    1 << 5: "MANAGE_GUILD",
    1 << 10: "VIEW_CHANNEL",
    1 << 11: "SEND_MESSAGES",
    1 << 13: "MANAGE_MESSAGES",
    1 << 16: "READ_MESSAGE_HISTORY",
    1 << 17: "MENTION_EVERYONE",
    1 << 28: "MANAGE_ROLES",
    1 << 29: "MANAGE_WEBHOOKS",
    1 << 34: "MANAGE_THREADS",
    1 << 35: "CREATE_PUBLIC_THREADS",
    1 << 36: "CREATE_PRIVATE_THREADS",
    1 << 38: "SEND_MESSAGES_IN_THREADS",
    1 << 40: "MODERATE_MEMBERS",
}
HIGH_IMPACT_PERMS = {
    "ADMINISTRATOR",
    "MANAGE_GUILD",
    "MANAGE_CHANNELS",
    "MANAGE_ROLES",
    "MANAGE_MESSAGES",
    "MANAGE_THREADS",
    "KICK_MEMBERS",
    "BAN_MEMBERS",
    "MENTION_EVERYONE",
    "MODERATE_MEMBERS",
    "MANAGE_WEBHOOKS",
}


def decode_permissions(bitmask_str: str | int | None) -> list[str]:
    val = int(bitmask_str or 0)
    return [name for bit, name in PERM_FLAGS.items() if val & bit]


def snowflake_to_iso(snowflake_id: str | int | None) -> str | None:
    if not snowflake_id:
        return None
    try:
        ms = (int(snowflake_id) >> 22) + DISCORD_EPOCH_MS
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return None


def days_since_snowflake(snowflake_id: str | int | None) -> int | None:
    if not snowflake_id:
        return None
    try:
        ms = (int(snowflake_id) >> 22) + DISCORD_EPOCH_MS
        dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
        return max(0, (datetime.now(timezone.utc) - dt).days)
    except (ValueError, TypeError):
        return None


def fmt_emoji(emoji: dict | None) -> str:
    if not emoji:
        return ""
    name = emoji.get("name") or ""
    eid = emoji.get("id")
    return f":{name}:" if eid and name else name


def _load_candidate_tokens() -> list[tuple[str, str]]:
    load_dotenv(REPO_ROOT / "secrets" / ".env")
    found: list[tuple[str, str]] = []
    for var in ("DISCORD_TOKEN_SCRIBE", "DISCORD_TOKEN_CONTENT_OPS", "DISCORD_TOKEN_RESEARCH", "DISCORD_BOT_TOKEN"):
        val = os.getenv(var)
        if val:
            found.append((var, val))
    if not found:
        raise RuntimeError("No Discord bot token found in secrets/.env or environment.")
    return found


class ReadOnlyDiscordClient:
    """Strictly GET-only Discord REST v10 client."""

    def __init__(self, token: str, guild_id: int | str):
        self.guild_id = str(guild_id)
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bot {token}",
            "User-Agent": "ONM-ReadOnly-Inspector (https://open-neuromorphic.org, 1.0)",
        })

    def get(self, path: str, params: dict[str, Any] | None = None) -> tuple[int, Any]:
        for _ in range(3):
            resp = self.session.get(f"{DISCORD_API_BASE}{path}", params=params, timeout=25)
            if resp.status_code == 429:
                retry_after = 1.5
                try:
                    retry_after = float(resp.json().get("retry_after", 1.5))
                except Exception:
                    pass
                time.sleep(min(retry_after + 0.2, 8.0))
                continue
            try:
                body = resp.json()
            except Exception:
                body = None
            return resp.status_code, body
        return 429, {"error": "rate_limited"}

    def get_guild(self) -> dict[str, Any]:
        status, data = self.get(f"/guilds/{self.guild_id}", params={"with_counts": "true"})
        if status != 200 or not isinstance(data, dict):
            raise RuntimeError(f"Failed to fetch guild {self.guild_id}: HTTP {status}")
        return data

    def get_roles(self) -> list[dict[str, Any]]:
        status, data = self.get(f"/guilds/{self.guild_id}/roles")
        return data if status == 200 and isinstance(data, list) else []

    def get_channels(self) -> list[dict[str, Any]]:
        status, data = self.get(f"/guilds/{self.guild_id}/channels")
        return data if status == 200 and isinstance(data, list) else []

    def get_onboarding(self) -> tuple[dict[str, Any] | None, str | None]:
        status, data = self.get(f"/guilds/{self.guild_id}/onboarding")
        if status == 200 and isinstance(data, dict):
            return data, None
        return None, f"HTTP {status}"

    def get_active_threads(self) -> list[dict[str, Any]]:
        status, data = self.get(f"/guilds/{self.guild_id}/threads/active")
        if status == 200 and isinstance(data, dict):
            return data.get("threads", [])
        return []

    def paginate_members(self, max_pages: int = 12) -> tuple[list[dict[str, Any]] | None, str | None]:
        """Paginates guild members (requires Server Members Intent on bot token)."""
        members: list[dict[str, Any]] = []
        after = "0"
        for _ in range(max_pages):
            status, batch = self.get(
                f"/guilds/{self.guild_id}/members",
                params={"limit": 1000, "after": after},
            )
            if status != 200 or not isinstance(batch, list):
                return None, f"HTTP {status}"
            if not batch:
                break
            members.extend(batch)
            if len(batch) < 1000:
                break
            after = batch[-1]["user"]["id"]
        return members, None

    def search_members(self, query: str, limit: int = 20) -> tuple[list[dict[str, Any]] | None, str | None]:
        status, data = self.get(
            f"/guilds/{self.guild_id}/members/search",
            params={"query": query, "limit": min(max(limit, 1), 100)},
        )
        if status == 200 and isinstance(data, list):
            return data, None
        return None, f"HTTP {status}"

    def get_messages(self, channel_id: str, limit: int = 25) -> tuple[list[dict[str, Any]] | None, str | None]:
        status, data = self.get(
            f"/channels/{channel_id}/messages",
            params={"limit": min(max(limit, 1), 100)},
        )
        if status == 200 and isinstance(data, list):
            return data, None
        return None, f"HTTP {status}"


def make_client(require_members_intent: bool = False) -> ReadOnlyDiscordClient:
    guild_id = config.DISCORD_GUILD_ID
    if not guild_id:
        raise RuntimeError("DISCORD_GUILD_ID is not set in bot_config.json.")
    tokens = _load_candidate_tokens()
    if not require_members_intent:
        return ReadOnlyDiscordClient(tokens[0][1], guild_id)

    # Pick the first configured bot token that has GUILD_MEMBERS access
    for _, tok in tokens:
        client = ReadOnlyDiscordClient(tok, guild_id)
        status, data = client.get(f"/guilds/{guild_id}/members", params={"limit": 1})
        if status == 200 and isinstance(data, list):
            return client
    return ReadOnlyDiscordClient(tokens[0][1], guild_id)


def collect_snapshot(include_members: bool = True) -> dict[str, Any]:
    guild_id = config.DISCORD_GUILD_ID
    if not guild_id:
        raise RuntimeError("DISCORD_GUILD_ID is not set in bot_config.json.")

    tokens = _load_candidate_tokens()
    clients = [ReadOnlyDiscordClient(tok, guild_id) for _, tok in tokens]
    primary = clients[0]

    guild = primary.get_guild()
    roles = primary.get_roles()

    # Merge channels & active threads across all configured read-only bot tokens for widest visibility
    channels_by_id: dict[str, dict[str, Any]] = {}
    threads_by_id: dict[str, dict[str, Any]] = {}
    for c in clients:
        for ch in c.get_channels():
            channels_by_id[ch["id"]] = ch
        for th in c.get_active_threads():
            threads_by_id[th["id"]] = th
    channels = list(channels_by_id.values())
    active_threads = list(threads_by_id.values())

    onboarding, onboarding_err = primary.get_onboarding()

    client = make_client(require_members_intent=include_members)

    role_counts: dict[str, int] = {}
    human_count: int | None = None
    bot_count: int | None = None
    members_with_any_role: int | None = None
    members_err: str | None = None

    if include_members:
        members, members_err = client.paginate_members()
        if members is not None:
            counter: Counter[str] = Counter()
            humans = 0
            bots = 0
            tagged_humans = 0
            for m in members:
                user = m.get("user", {})
                if user.get("bot"):
                    bots += 1
                    continue
                humans += 1
                m_roles = m.get("roles", [])
                if m_roles:
                    tagged_humans += 1
                for rid in m_roles:
                    counter[rid] += 1
            role_counts = dict(counter)
            human_count = humans
            bot_count = bots
            members_with_any_role = tagged_humans

    role_map = {r["id"]: r for r in roles}
    chan_map = {c["id"]: c for c in channels}

    enriched_roles = []
    for r in sorted(roles, key=lambda x: x.get("position", 0), reverse=True):
        if r.get("name") == "@everyone":
            continue
        enriched_roles.append({
            "id": r["id"],
            "name": r.get("name"),
            "position": r.get("position", 0),
            "managed": bool(r.get("managed", False)),
            "member_count": role_counts.get(r["id"]) if human_count is not None else None,
        })

    onboarding_role_ids: set[str] = set()
    onboarding_summary: dict[str, Any] | None = None
    if onboarding is not None:
        prompts_out = []
        for p in onboarding.get("prompts", []):
            opts_out = []
            for opt in p.get("options", []):
                r_ids = opt.get("role_ids", [])
                c_ids = opt.get("channel_ids", [])
                for rid in r_ids:
                    onboarding_role_ids.add(rid)
                opt_member_count = None
                if human_count is not None and r_ids:
                    # Single-role options have exact count; multi-role takes max mapped role count
                    opt_member_count = max(role_counts.get(rid, 0) for rid in r_ids)
                opts_out.append({
                    "title": opt.get("title"),
                    "description": opt.get("description") or "",
                    "emoji": fmt_emoji(opt.get("emoji")),
                    "roles": [role_map[rid]["name"] for rid in r_ids if rid in role_map],
                    "role_ids": r_ids,
                    "channels": [chan_map[cid]["name"] if cid in chan_map else f"unresolved:{cid}" for cid in c_ids],
                    "member_count": opt_member_count,
                })
            prompts_out.append({
                "title": p.get("title"),
                "required": bool(p.get("required", False)),
                "single_select": bool(p.get("single_select", False)),
                "in_onboarding": bool(p.get("in_onboarding", False)),
                "options": opts_out,
            })
        onboarding_summary = {
            "enabled": bool(onboarding.get("enabled", False)),
            "mode": onboarding.get("mode"),
            "default_channels": [chan_map[cid]["name"] if cid in chan_map else f"unresolved:{cid}" for cid in onboarding.get("default_channel_ids", [])],
            "prompts": prompts_out,
        }

    for er in enriched_roles:
        er["in_onboarding"] = er["id"] in onboarding_role_ids

    threads_by_parent: dict[str, list[dict[str, Any]]] = {}
    for th in active_threads:
        pid = th.get("parent_id")
        if not pid:
            continue
        threads_by_parent.setdefault(pid, []).append({
            "id": th["id"],
            "name": th.get("name"),
            "message_count": th.get("message_count"),
            "member_count": th.get("member_count"),
            "applied_tags": th.get("applied_tags", []),
            "last_activity": snowflake_to_iso(th.get("last_message_id")),
        })

    categories = {c["id"]: c.get("name") for c in channels if c.get("type") == 4}
    enriched_channels = []
    for c in sorted(channels, key=lambda x: (x.get("position", 0), x.get("name", ""))):
        ctype = CHANNEL_TYPES.get(c.get("type"), str(c.get("type")))
        tag_map = {t["id"]: t.get("name") for t in c.get("available_tags", [])}
        c_threads = threads_by_parent.get(c["id"], [])
        for th in c_threads:
            th["applied_tag_names"] = [tag_map.get(tid, tid) for tid in th.get("applied_tags", [])]
        enriched_channels.append({
            "id": c["id"],
            "name": c.get("name"),
            "type": ctype,
            "category": categories.get(c.get("parent_id")) if c.get("parent_id") else None,
            "topic": (c.get("topic") or "").strip(),
            "last_activity": snowflake_to_iso(c.get("last_message_id")),
            "days_since_activity": days_since_snowflake(c.get("last_message_id")),
            "available_tags": [t.get("name") for t in c.get("available_tags", [])],
            "active_threads_count": len(c_threads),
            "active_threads": c_threads,
        })

    return {
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "guild": {
            "id": guild.get("id"),
            "name": guild.get("name"),
            "approximate_member_count": guild.get("approximate_member_count"),
            "approximate_presence_count": guild.get("approximate_presence_count"),
            "human_members_counted": human_count,
            "bot_members_counted": bot_count,
            "humans_with_any_role": members_with_any_role,
            "members_error": members_err,
        },
        "onboarding": onboarding_summary,
        "onboarding_error": onboarding_err,
        "roles": enriched_roles,
        "channels": enriched_channels,
    }


def render_onboarding_md(snap: dict[str, Any]) -> str:
    g = snap["guild"]
    humans = g.get("human_members_counted")
    lines = [
        f"# Discord Live Onboarding & Self-Tagging Report — {g['name']}",
        f"- **Captured:** {snap['captured_at'][:19]}Z",
        f"- **Members:** {g.get('approximate_member_count')} approx ({humans} humans, {g.get('bot_members_counted')} bots counted)" if humans is not None else f"- **Members:** {g.get('approximate_member_count')} approx (member list unavailable: {g.get('members_error')})",
    ]
    if humans and g.get("humans_with_any_role") is not None:
        pct = 100.0 * g["humans_with_any_role"] / humans
        lines.append(f"- **Humans with >=1 role:** {g['humans_with_any_role']} / {humans} ({pct:.1f}%)")
    lines.append("")

    ob = snap.get("onboarding")
    if not ob:
        lines.append(f"Onboarding unavailable: {snap.get('onboarding_error')}")
        return "\n".join(lines)

    lines.append(f"- **Onboarding Enabled:** `{ob['enabled']}` | **Default Channels ({len(ob['default_channels'])}):** {', '.join('#' + c for c in ob['default_channels'])}")
    lines.append("")

    for idx, p in enumerate(ob["prompts"], start=1):
        lines.append(f"## Prompt {idx}: {p['title']} (required={p['required']}, single_select={p['single_select']})")
        opts = sorted(p["options"], key=lambda o: (o.get("member_count") or -1), reverse=True)
        tagged = g.get("humans_with_any_role") or humans
        for o in opts:
            cnt = o.get("member_count")
            if cnt is not None and tagged and humans:
                cnt_str = f" — **{cnt} members** ({100.0 * cnt / tagged:.1f}% of self-tagged; {100.0 * cnt / humans:.1f}% of server)"
            else:
                cnt_str = ""
            roles_str = ", ".join(f"@{r}" for r in o["roles"]) if o["roles"] else "none"
            chans_str = ", ".join(f"#{c}" for c in o["channels"]) if o["channels"] else "none"
            lines.append(f"- **{o['title']}**{cnt_str} | Roles: {roles_str} | Channels: {chans_str}")
        lines.append("")

    lines.append("## Top Server Roles by Member Count")
    tagged = g.get("humans_with_any_role") or humans
    for r in sorted([r for r in snap["roles"] if not r["managed"]], key=lambda x: (x.get("member_count") or -1), reverse=True)[:35]:
        cnt = r.get("member_count")
        tag = " `[onboarding]`" if r.get("in_onboarding") else ""
        cnt_str = f"**{cnt}** ({100.0 * cnt / tagged:.1f}% self-tagged / {100.0 * cnt / humans:.1f}% total)" if (cnt is not None and tagged and humans) else "n/a"
        lines.append(f"- `@{r['name']}`: {cnt_str}{tag}")
    return "\n".join(lines)


def render_channels_md(snap: dict[str, Any]) -> str:
    g = snap["guild"]
    lines = [
        f"# Discord Channels, Forum Tags & Activity — {g['name']}",
        f"- **Captured:** {snap['captured_at'][:19]}Z",
        "",
    ]
    by_cat: dict[str, list[dict[str, Any]]] = {}
    for c in snap["channels"]:
        if c["type"] == "category":
            continue
        by_cat.setdefault(c["category"] or "(Uncategorized)", []).append(c)

    for cat, chs in by_cat.items():
        lines.append(f"## {cat}")
        for c in chs:
            act = f"last msg {c['last_activity']} ({c['days_since_activity']}d ago)" if c["last_activity"] else "no messages"
            extra = []
            if c["available_tags"]:
                extra.append(f"tags=[{', '.join(c['available_tags'])}]")
            if c["active_threads_count"]:
                extra.append(f"active_threads={c['active_threads_count']}")
            extra_s = f" | {' | '.join(extra)}" if extra else ""
            lines.append(f"- `#{c['name']}` (`{c['type']}`, `{c['id']}`) — {act}{extra_s}")
        lines.append("")
    return "\n".join(lines)


def cmd_messages(channel_ref: str, limit: int, as_json: bool) -> None:
    client = make_client(require_members_intent=False)
    channel_id = channel_ref
    if not channel_ref.isdigit():
        channels = client.get_channels()
        norm = channel_ref.lstrip("#").lower()
        match = next((c for c in channels if (c.get("name") or "").lower() == norm), None)
        if not match:
            match = next((c for c in channels if norm in (c.get("name") or "").lower()), None)
        if not match:
            raise SystemExit(f"Channel not found: {channel_ref}")
        channel_id = match["id"]

    msgs, err = client.get_messages(channel_id, limit=limit)
    if msgs is None:
        raise SystemExit(f"Failed to read messages for {channel_id}: {err}")

    rows = []
    for m in reversed(msgs):
        author = m.get("author", {})
        uname = author.get("username", "unknown")
        gname = author.get("global_name") or uname
        canonical = resolve_discord_author(uname)
        if canonical.startswith("[UNMAPPED:"):
            canonical = resolve_discord_author(gname)
        rows.append({
            "id": m.get("id"),
            "timestamp": (m.get("timestamp") or "")[:19],
            "username": uname,
            "global_name": gname,
            "canonical": canonical,
            "content": (m.get("content") or "").strip(),
        })
    if as_json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    else:
        for r in rows:
            snippet = r["content"].replace("\n", " ")[:240]
            print(f"[{r['timestamp']}] {r['canonical']} (@{r['username']}): {snippet}")


def cmd_members(query: str, limit: int, as_json: bool) -> None:
    client = make_client(require_members_intent=True)
    roles = {r["id"]: r["name"] for r in client.get_roles()}
    members, err = client.search_members(query, limit=limit)
    if members is None:
        raise SystemExit(f"Member search failed: {err}")

    rows = []
    for m in members:
        u = m.get("user", {})
        uname = u.get("username", "")
        gname = u.get("global_name") or ""
        nick = m.get("nick") or ""
        canonical = resolve_discord_author(uname)
        if canonical.startswith("[UNMAPPED:") and gname:
            canonical = resolve_discord_author(gname)
        rows.append({
            "id": u.get("id"),
            "username": uname,
            "global_name": gname,
            "nick": nick,
            "canonical": canonical,
            "roles": [roles.get(rid, rid) for rid in m.get("roles", [])],
        })
    if as_json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    else:
        for r in rows:
            print(f"@{r['username']} (global={r['global_name']!r}, nick={r['nick']!r}) -> {r['canonical']} | roles={r['roles']}")


def cmd_permissions(as_json: bool) -> None:
    guild_id = config.DISCORD_GUILD_ID
    if not guild_id:
        raise RuntimeError("DISCORD_GUILD_ID is not set in bot_config.json.")
    tokens = _load_candidate_tokens()
    clients = [(var.replace("DISCORD_TOKEN_", ""), ReadOnlyDiscordClient(tok, guild_id)) for var, tok in tokens]
    primary = clients[0][1]

    roles = primary.get_roles()
    role_map = {r["id"]: r["name"] for r in roles}
    onboarding, _ = primary.get_onboarding()

    all_ch: dict[str, dict[str, Any]] = {}
    vis: dict[str, list[str]] = {}
    bots_info = []
    for short, c in clients:
        chs = c.get_channels()
        for ch in chs:
            all_ch[ch["id"]] = ch
            vis.setdefault(ch["id"], []).append(short)
        st, me = c.get("/users/@me")
        b_roles: list[str] = []
        if st == 200 and isinstance(me, dict):
            mst, mem = c.get(f"/guilds/{guild_id}/members/{me['id']}")
            if mst == 200 and isinstance(mem, dict):
                b_roles = [role_map.get(rid, rid) for rid in mem.get("roles", [])]
            bots_info.append({"token_key": short, "username": me.get("username"), "roles": b_roles, "visible_channels": len(chs)})

    # Probe any onboarding channel IDs missing from merged channel list
    ob_ids: set[str] = set()
    if onboarding:
        ob_ids.update(onboarding.get("default_channel_ids", []))
        for p in onboarding.get("prompts", []):
            for o in p.get("options", []):
                ob_ids.update(o.get("channel_ids", []))
    unresolved_probes = []
    for cid in sorted(ob_ids - set(all_ch.keys())):
        statuses = {}
        for short, c in clients:
            st, body = c.get(f"/channels/{cid}")
            code = body.get("code") if isinstance(body, dict) else None
            statuses[short] = {"http": st, "code": code}
        diagnosis = "deleted_or_invalid (HTTP 404)" if all(v["http"] == 404 for v in statuses.values()) else "exists_but_hidden_from_bots (HTTP 403)"
        unresolved_probes.append({"channel_id": cid, "diagnosis": diagnosis, "statuses": statuses})

    elevated_roles = []
    for r in sorted(roles, key=lambda x: x.get("position", 0), reverse=True):
        perms = decode_permissions(r.get("permissions"))
        elev = [p for p in perms if p in HIGH_IMPACT_PERMS]
        if elev:
            elevated_roles.append({"name": r.get("name"), "id": r["id"], "position": r.get("position", 0), "managed": bool(r.get("managed", False)), "elevated_permissions": elev})

    cats = {cid: ch.get("name") for cid, ch in all_ch.items() if ch.get("type") == 4}
    everyone_id = str(guild_id)
    channel_audit = []
    for cid, ch in sorted(all_ch.items(), key=lambda kv: (cats.get(kv[1].get("parent_id"), "zzz"), kv[1].get("position", 0))):
        if ch.get("type") == 4:
            continue
        ows = ch.get("permission_overwrites", [])
        ev_ow = next((o for o in ows if o["id"] == everyone_id), None)
        ev_deny = decode_permissions(ev_ow["deny"]) if ev_ow else []
        user_ows = [o["id"] for o in ows if o.get("type") == 1]
        role_ows = [role_map.get(o["id"], o["id"]) for o in ows if o.get("type") == 0 and o["id"] != everyone_id]
        channel_audit.append({
            "id": cid,
            "name": ch.get("name"),
            "category": cats.get(ch.get("parent_id")) or "(Uncategorized)",
            "access": "PRIVATE" if "VIEW_CHANNEL" in ev_deny else "PUBLIC",
            "visible_to_bots": sorted(vis.get(cid, [])),
            "role_overwrites": role_ows,
            "user_overwrite_count": len(user_ows),
        })

    payload = {
        "bots": bots_info,
        "elevated_roles": elevated_roles,
        "unresolved_onboarding_channels": unresolved_probes,
        "channels": channel_audit,
    }
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    print("# Discord Roles, Permissions & Bot Visibility Audit\n")
    print("## Bots & Channel Visibility")
    for b in bots_info:
        print(f"- `{b['token_key']}` (@{b['username']}): **{b['visible_channels']}** visible channels | roles={b['roles']}")
    print("\n## Roles With Elevated Permissions")
    for r in elevated_roles:
        m = " [managed]" if r["managed"] else ""
        print(f"- `@{r['name']}` (pos {r['position']}){m}: {', '.join(r['elevated_permissions'])}")
    print("\n## Unresolved Onboarding Channel IDs")
    for u in unresolved_probes:
        print(f"- `{u['channel_id']}` -> **{u['diagnosis']}**")
    print("\n## Channels With Per-User Overwrite Sprawl (>=3 user overwrites)")
    for ch in channel_audit:
        if ch["user_overwrite_count"] >= 3:
            print(f"- [{ch['category']}] `#{ch['name']}` ({ch['access']}): **{ch['user_overwrite_count']}** individual user overwrites | roles={ch['role_overwrites']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="ONM Read-Only Discord Inspector")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_snap = sub.add_parser("snapshot", help="Full live snapshot of onboarding, role counts, channels, and active threads")
    p_snap.add_argument("--out", help="Optional path to write JSON snapshot")
    p_snap.add_argument("--no-members", action="store_true", help="Skip paginating guild members")

    p_ob = sub.add_parser("onboarding", help="Live onboarding prompts and role adoption counts")
    p_ob.add_argument("--json", action="store_true")

    p_ch = sub.add_parser("channels", help="Channel hierarchy, forum tags, active threads, and recency")
    p_ch.add_argument("--json", action="store_true")

    p_msg = sub.add_parser("messages", help="Read recent messages from a channel or thread")
    p_msg.add_argument("channel", help="Channel name (e.g. research) or numeric channel/thread ID")
    p_msg.add_argument("--limit", type=int, default=20)
    p_msg.add_argument("--json", action="store_true")

    p_mem = sub.add_parser("members", help="Search server members by handle or display name")
    p_mem.add_argument("query", help="Search string")
    p_mem.add_argument("--limit", type=int, default=20)
    p_mem.add_argument("--json", action="store_true")

    p_perm = sub.add_parser("permissions", help="Audit elevated roles, bot visibility, and per-user channel overwrites")
    p_perm.add_argument("--json", action="store_true")

    args = parser.parse_args()

    if args.cmd == "snapshot":
        snap = collect_snapshot(include_members=not args.no_members)
        if args.out:
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(snap, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"Wrote snapshot to {out_p}")
        else:
            print(json.dumps(snap, indent=2, ensure_ascii=False))
    elif args.cmd == "onboarding":
        snap = collect_snapshot(include_members=True)
        print(json.dumps(snap, indent=2, ensure_ascii=False) if args.json else render_onboarding_md(snap))
    elif args.cmd == "channels":
        snap = collect_snapshot(include_members=False)
        print(json.dumps(snap, indent=2, ensure_ascii=False) if args.json else render_channels_md(snap))
    elif args.cmd == "messages":
        cmd_messages(args.channel, args.limit, args.json)
    elif args.cmd == "members":
        cmd_members(args.query, args.limit, args.json)
    elif args.cmd == "permissions":
        cmd_permissions(args.json)


if __name__ == "__main__":
    main()
