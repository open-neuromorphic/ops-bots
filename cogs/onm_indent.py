import asyncio
import logging
import time
import urllib.parse
import uuid
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands

import config
from models.meta import (
    EntityEntry,
    MetaLoadError,
    VerificationStatus,
    load_entity_glossary,
    save_entity_glossary,
)
from utils.checks import require_clearance
from utils.discord_utils import report_error, resolve_text_channel

logger = logging.getLogger(__name__)

IDENT_LINK_COOLDOWN_SECONDS = 300


def validate_platform_and_url(platform: str, url: str) -> tuple[str, str]:
    clean_platform = (platform or "").strip()
    if not clean_platform or len(clean_platform) > 40 or any(ord(ch) < 32 for ch in clean_platform):
        raise ValueError("Platform name must be 1-40 printable characters (e.g., GitHub, LinkedIn).")

    clean_url = (url or "").strip()
    if not clean_url or len(clean_url) > 500:
        raise ValueError("Profile URL must be between 1 and 500 characters.")

    parsed = urllib.parse.urlparse(clean_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or "." not in parsed.netloc:
        raise ValueError("Please provide a valid public `http://` or `https://` profile URL.")
    return clean_platform, clean_url


class IdentityValidationCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._last_link_request: dict[int, float] = {}
        logger.info("IdentityValidationCog loaded.")

    def _get_or_create_entry(self, glossary: dict, discord_handle: str) -> tuple[str, EntityEntry]:
        handle_lower = discord_handle.lower()
        for key, data in glossary.items():
            if isinstance(data, EntityEntry) and handle_lower in [h.lower() for h in data.discord_handles]:
                return key, data
        base_key = handle_lower.replace(" ", "_").replace(".", "_")
        # "john.doe" and "john_doe" are different members: never replace an entry that is already there.
        new_key, suffix = base_key, 2
        while new_key in glossary:
            new_key, suffix = f"{base_key}_{suffix}", suffix + 1
        new_entry = EntityEntry(discord_handles=[discord_handle])
        glossary[new_key] = new_entry
        return new_key, new_entry

    @app_commands.command(
        name="onm-ident-link",
        description="Request to link a social/professional profile to your ONM identity.",
    )
    @app_commands.describe(platform="e.g. GitHub, LinkedIn, Twitter", url="The URL to your public profile")
    async def ident_link(self, interaction: discord.Interaction, platform: str, url: str):
        try:
            try:
                clean_platform, clean_url = validate_platform_and_url(platform, url)
            except ValueError as ve:
                return await interaction.response.send_message(f"❌ {ve}", ephemeral=True)

            now_mono = time.monotonic()
            last_ts = self._last_link_request.get(interaction.user.id)
            if last_ts is not None and (now_mono - last_ts) < IDENT_LINK_COOLDOWN_SECONDS:
                wait_s = int(IDENT_LINK_COOLDOWN_SECONDS - (now_mono - last_ts))
                return await interaction.response.send_message(
                    f"⏳ Please wait {wait_s}s before submitting another identity link request.",
                    ephemeral=True,
                )

            glossary_path = Path(config.META_DIR) / "entity_glossary.json"

            def _initiate() -> tuple[bool, str]:
                glossary = load_entity_glossary(glossary_path, strict=True)
                _, entry = self._get_or_create_entry(glossary, interaction.user.name)
                verified_platforms = {p.lower() for p in entry.social_links}
                if entry.verification_status == VerificationStatus.VERIFIED and clean_platform.lower() in verified_platforms:
                    return False, ""

                token = f"ONM-VERIFY-{uuid.uuid4().hex[:6].upper()}"
                # Keep VERIFIED status intact when an already-verified member adds a new profile.
                if entry.verification_status != VerificationStatus.VERIFIED:
                    entry.verification_status = VerificationStatus.PENDING_CHALLENGE
                entry.verification_token = token
                entry.pending_social_links[clean_platform] = clean_url
                save_entity_glossary(glossary_path, glossary)
                return True, token

            try:
                created, token = await asyncio.to_thread(_initiate)
            except MetaLoadError:
                return await interaction.response.send_message(
                    "❌ Entity glossary could not be read safely. Please notify an admin to check `meta/entity_glossary.json`.",
                    ephemeral=True,
                )

            if not created:
                return await interaction.response.send_message(
                    f"✅ Your {clean_platform} account is already verified.", ephemeral=True
                )

            self._last_link_request[interaction.user.id] = now_mono

            msg = (
                "🔐 **Identity Linking Initiated**\n\n"
                f"To securely link your `{clean_platform}` account to your Discord identity, please follow these steps:\n"
                f"1. Temporarily add this code to your `{clean_platform}` bio/about section: **`{token}`**\n"
                "2. Notify a server Moderator (or they will see the alert).\n"
                "3. An Admin will run the `/onm-ident-verify` command to complete the link.\n"
                "4. Once verified, you may remove the code from your profile."
            )
            await interaction.response.send_message(msg, ephemeral=True)

            if interaction.guild:
                rev_channel = resolve_text_channel(interaction.guild, config.ONR_REVIEWERS_CHANNEL)
                if rev_channel:
                    await rev_channel.send(
                        f"🔔 **Verification Request:** {interaction.user.mention} wants to link their `{clean_platform}` account.\n"
                        f"URL: <{clean_url}>\nToken: `{token}`\n"
                        f"*Run `/onm-ident-verify member:{interaction.user.name}` once you've checked the bio.*"
                    )
        except Exception as e:
            await report_error(interaction, e, "Failed to initiate identity link")

    @app_commands.command(
        name="onm-ident-verify",
        description="Admin override to approve a pending identity challenge.",
    )
    @app_commands.describe(member="The Discord member to verify")
    @require_clearance("ec_admin", guild_only=True)
    async def ident_verify(self, interaction: discord.Interaction, member: discord.Member):
        try:
            glossary_path = Path(config.META_DIR) / "entity_glossary.json"

            def _verify() -> tuple[str, list[str]]:
                glossary = load_entity_glossary(glossary_path, strict=True)
                handle_lower = member.name.lower()
                target_entry = next(
                    (
                        data for data in glossary.values()
                        if isinstance(data, EntityEntry) and handle_lower in [h.lower() for h in data.discord_handles]
                    ),
                    None,
                )
                if not target_entry:
                    return "not_found", []

                has_pending = (
                    target_entry.verification_status == VerificationStatus.PENDING_CHALLENGE
                    or bool(target_entry.pending_social_links)
                )
                if not has_pending:
                    return "no_pending", []

                approved = list(target_entry.pending_social_links.keys())
                if target_entry.pending_social_links:
                    target_entry.social_links.update(target_entry.pending_social_links)
                    target_entry.pending_social_links.clear()
                target_entry.verification_status = VerificationStatus.VERIFIED
                target_entry.verification_token = None
                save_entity_glossary(glossary_path, glossary)
                return "verified", approved

            try:
                status, platforms = await asyncio.to_thread(_verify)
            except MetaLoadError:
                return await interaction.response.send_message(
                    "❌ Entity glossary failed validation; refusing to overwrite `meta/entity_glossary.json`.",
                    ephemeral=True,
                )

            if status == "not_found":
                return await interaction.response.send_message(
                    f"❌ User `{member.name}` not found in entity glossary.", ephemeral=True
                )
            if status == "no_pending":
                return await interaction.response.send_message(
                    f"⚠️ User `{member.name}` does not have a pending verification challenge.", ephemeral=True
                )

            plat_note = f" ({', '.join(platforms)})" if platforms else ""
            await interaction.response.send_message(
                f"✅ Successfully verified identity links{plat_note} for {member.mention}.", ephemeral=False
            )
        except Exception as e:
            await report_error(interaction, e, "Failed to verify identity")


async def setup(bot: commands.Bot):
    await bot.add_cog(IdentityValidationCog(bot))
