import discord
from discord import app_commands
import config


def _has_permission(member: discord.Member, operation: str = "ec_admin") -> bool:
    perms = getattr(member, "guild_permissions", None)
    if perms is None:
        return False
    if perms.administrator:
        return True
    if operation in ("ec_admin", "core_leadership"):
        allowed_role_ids = set(config.OPERATION_ROLES.get("core_leadership", [])) | set(
            config.OPERATION_ROLES.get("ec_admin", [])
        )
    else:
        allowed_role_ids = set(config.OPERATION_ROLES.get(operation, []))
    user_role_ids = {role.id for role in getattr(member, "roles", [])}
    return bool(allowed_role_ids.intersection(user_role_ids))


def resolve_member(interaction: discord.Interaction):
    user = interaction.user
    if getattr(user, "guild_permissions", None) is not None:
        return user
    guild_id = getattr(config, "DISCORD_GUILD_ID", 0)
    client = getattr(interaction, "client", None)
    if guild_id and client:
        guild = client.get_guild(guild_id)
        if guild:
            member = guild.get_member(user.id)
            if member:
                return member
    return user


def has_any_clearance(member, *operations: str) -> bool:
    return any(_has_permission(member, op) for op in operations)


def get_user_max_tier(interaction: discord.Interaction) -> str | None:
    member = resolve_member(interaction)
    if _has_permission(member, "ec_admin"):
        return "ec"
    if _has_permission(member, "onr_dev"):
        return "onr_dev"
    if _has_permission(member, "volunteer_technical") or _has_permission(member, "volunteer_content"):
        return "volunteer"
    return None


def require_clearance(operation: str = "ec_admin", guild_only: bool = True):
    def predicate(interaction: discord.Interaction) -> bool:
        if guild_only and interaction.guild is None:
            raise app_commands.NoPrivateMessage()
        return _has_permission(resolve_member(interaction), operation)
    return app_commands.check(predicate)


def require_any_clearance(*operations: str, guild_only: bool = True):
    def predicate(interaction: discord.Interaction) -> bool:
        if guild_only and interaction.guild is None:
            raise app_commands.NoPrivateMessage()
        return has_any_clearance(resolve_member(interaction), *operations)
    return app_commands.check(predicate)
