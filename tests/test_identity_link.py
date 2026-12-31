import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import config
from cogs.onm_indent import IdentityValidationCog


def _link(cog, name, user_id):
    interaction = MagicMock(guild=None)
    interaction.user.name = name
    interaction.user.id = user_id
    interaction.response.send_message = AsyncMock()
    asyncio.run(IdentityValidationCog.ident_link.callback(cog, interaction, "GitHub", f"https://github.com/user{user_id}"))


def test_ident_link_never_replaces_another_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "META_DIR", str(tmp_path))
    glossary = Path(tmp_path) / "entity_glossary.json"
    glossary.write_text(json.dumps({
        "jane_doe": {"canonical_name": "Jane Doe", "role": "Lead", "discord_handles": ["jdoe"]},
    }), encoding="utf-8")
    cog = IdentityValidationCog(MagicMock())

    _link(cog, "jane.doe", 1)
    _link(cog, "jane_doe", 2)

    data = json.loads(glossary.read_text(encoding="utf-8"))
    assert data["jane_doe"]["canonical_name"] == "Jane Doe"
    assert data["jane_doe"]["discord_handles"] == ["jdoe"]
    assert data["jane_doe_2"]["discord_handles"] == ["jane.doe"]
    assert data["jane_doe_3"]["discord_handles"] == ["jane_doe"]
