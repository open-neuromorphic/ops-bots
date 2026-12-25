import ast
from collections import deque
from pathlib import Path

from core.manifest import BOTS, CORE_FILES
from generate_context import (
    PROJECT_ROOT,
    build_ai_directive,
    find_relevant_files,
    get_bot_allowed_paths,
    is_path_in_bot_scope,
    should_skip_content,
    walk_repo_files,
)


def _is_local_root(name: str) -> bool:
    return (PROJECT_ROOT / f"{name}.py").is_file() or (PROJECT_ROOT / name).is_dir()


def _resolve_local_imports_and_templates(file_path: Path) -> tuple[set[Path], set[str]]:
    source = file_path.read_text(encoding="utf-8", errors="ignore")
    tree = ast.parse(source, filename=str(file_path))
    resolved: set[Path] = set()
    templates: set[str] = set()

    pkg_parts = list(file_path.relative_to(PROJECT_ROOT).parts[:-1])

    def _add_module_path(mod_parts: list[str]) -> bool:
        if not mod_parts:
            return False
        mod_file = PROJECT_ROOT.joinpath(*mod_parts).with_suffix(".py")
        if mod_file.is_file():
            resolved.add(mod_file)
            return True
        pkg_init = PROJECT_ROOT.joinpath(*mod_parts, "__init__.py")
        if pkg_init.is_file():
            if pkg_init.stat().st_size > 0:
                resolved.add(pkg_init)
            return True
        return False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if _is_local_root(parts[0]):
                    for i in range(len(parts), 0, -1):
                        if _add_module_path(parts[:i]):
                            break
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                up = node.level - 1
                base = pkg_parts[: len(pkg_parts) - up] if up <= len(pkg_parts) else []
                mod_parts = base + (node.module.split(".") if node.module else [])
            else:
                if not node.module:
                    continue
                mod_parts = node.module.split(".")
                if not _is_local_root(mod_parts[0]):
                    continue

            _add_module_path(mod_parts)
            for alias in node.names:
                if alias.name != "*":
                    _add_module_path(mod_parts + [alias.name])
        elif isinstance(node, ast.Call):
            fn = node.func
            fn_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else None)
            if fn_name == "render_template" and node.args:
                first_arg = node.args[0]
                if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                    templates.add(first_arg.value)

    return resolved, templates


def test_all_manifest_paths_exist_and_nonempty():
    all_paths = list(CORE_FILES)
    for manifest in BOTS.values():
        all_paths.append(manifest.entrypoint)
        all_paths.extend(manifest.dependencies)
        for cog in manifest.cogs:
            cog_path = PROJECT_ROOT / (cog.replace(".", "/") + ".py")
            assert cog_path.is_file(), f"Missing cog file: {cog_path}"

    for rel in all_paths:
        target = PROJECT_ROOT / rel.rstrip("/")
        assert target.exists(), f"Missing manifest path: {rel}"
        if rel.endswith("/"):
            real_files = [p for p in target.rglob("*") if p.is_file() and p.name != "__init__.py"]
            assert real_files, f"Manifest directory has no real modules/assets: {rel}"


def test_all_repo_cogs_are_registered():
    registered = {cog for manifest in BOTS.values() for cog in manifest.cogs}
    disk_cogs = {
        f"cogs.{p.stem}"
        for p in (PROJECT_ROOT / "cogs").glob("*.py")
        if p.name != "__init__.py"
    }
    unregistered = disk_cogs - registered
    assert not unregistered, f"Unregistered cogs found on disk: {sorted(unregistered)}"


def test_bot_manifest_import_closure():
    all_repo_files = walk_repo_files(PROJECT_ROOT)

    for bot_name, manifest in BOTS.items():
        allowed_paths = get_bot_allowed_paths(bot_name)
        included_files = set(find_relevant_files(all_repo_files, bot_name=bot_name))

        seeds = [PROJECT_ROOT / manifest.entrypoint]
        seeds.extend(PROJECT_ROOT / (c.replace(".", "/") + ".py") for c in manifest.cogs)

        visited: set[Path] = set()
        queue = deque(seeds)
        discovered_templates: set[str] = set()

        while queue:
            current = queue.popleft()
            if current in visited:
                continue
            visited.add(current)

            assert is_path_in_bot_scope(current, allowed_paths), (
                f"{bot_name}: transitive dependency {current.relative_to(PROJECT_ROOT)} missing from manifest scope"
            )
            assert current in included_files, (
                f"{bot_name}: dependency {current.relative_to(PROJECT_ROOT)} omitted by find_relevant_files()"
            )

            imports, templates = _resolve_local_imports_and_templates(current)
            discovered_templates.update(templates)
            for dep in imports:
                if dep not in visited:
                    queue.append(dep)

        for tmpl in discovered_templates:
            tmpl_path = PROJECT_ROOT / "templates" / tmpl
            assert tmpl_path.is_file(), f"{bot_name}: missing template {tmpl}"
            assert tmpl_path in included_files, f"{bot_name}: template {tmpl} omitted from context dump"


def test_generate_context_secret_handling():
    assert should_skip_content(
        "generate_content.py",
        "client_secret refresh_token private_key"
    ) is False
    assert should_skip_content(
        "google_api_utils.py",
        "creds.refresh_token\nclient_secret = None"
    ) is False
    assert should_skip_content(
        "token.json",
        '{"refresh_token": "' + "a" * 20 + '"}'
    ) is True
    assert should_skip_content(
        "leaked.py",
        'client_secret = "' + "a" * 20 + '"'
    ) is True
    assert should_skip_content(
        "key.pem",
        "-----BEGIN " + "PRIVATE KEY-----"
    ) is True

    for rel in ("pipeline/pr_automation/generate_content.py", "utils/google_api_utils.py"):
        target = PROJECT_ROOT / rel
        if target.is_file():
            assert should_skip_content(target.name, target.read_text(encoding="utf-8")) is False


def test_generate_context_no_tests_excludes_test_suite():
    all_repo_files = walk_repo_files(PROJECT_ROOT)
    with_tests = find_relevant_files(all_repo_files, exclude_tests=False)
    without_tests = find_relevant_files(all_repo_files, exclude_tests=True)

    assert any(p.relative_to(PROJECT_ROOT).as_posix().startswith("tests/") for p in with_tests)
    assert not any(p.relative_to(PROJECT_ROOT).as_posix().startswith("tests/") for p in without_tests)
    assert (PROJECT_ROOT / "config.py") in without_tests
    assert "no-tests" in build_ai_directive(exclude_tests=True)


def test_generate_context_spec_mode_directive():
    spec_directive = build_ai_directive(bot_name="onm-scribe", exclude_tests=True, mode="spec")
    code_directive = build_ai_directive(bot_name="onm-scribe", exclude_tests=True, mode="code")

    assert "AGENT HANDOFF / ARCHITECTURAL SPEC MODE" in spec_directive
    assert "mode=`spec`" in spec_directive
    assert "Do NOT emit full-file rewrites" in spec_directive
    assert "AGENT HANDOFF / ARCHITECTURAL SPEC MODE" not in code_directive
    assert "ops/reconcile_entities.py" in code_directive


def test_generate_context_cli_v5_parity(tmp_path):
    from generate_context import create_context_file

    out_path = tmp_path / "bot-spec.md"
    written = create_context_file(
        bot_name="onm-scribe",
        exclude_tests=True,
        mode="spec",
        with_git_history=False,
        with_diagnostics=False,
        out_path=str(out_path),
        clipboard=False,
    )
    assert written == out_path.resolve()
    text = out_path.read_text(encoding="utf-8")
    assert "AGENT HANDOFF / ARCHITECTURAL SPEC MODE" in text
    assert "ops/reconcile_entities.py" in text
    assert "\n**tests/" not in text.split("## CODEBASE SOURCE FILES", 1)[1]


def test_cross_plane_state_and_partner_pipeline_xml(tmp_path, monkeypatch):
    import config
    from context_engine.builder import _get_cross_plane_state_xml, _get_partner_pipeline_xml
    from ops.sync_cross_plane import build_cross_plane_state

    (tmp_path / "cross_plane_state.json").write_text('{"schema_version": 1}', encoding="utf-8")
    (tmp_path / "partner_pipeline.json").write_text('{"partners": []}', encoding="utf-8")
    monkeypatch.setattr(config, "META_DIR", tmp_path)

    cp_xml = _get_cross_plane_state_xml()
    assert "<cross_plane_state>" in cp_xml and '"schema_version": 1' in cp_xml

    assert _get_partner_pipeline_xml("public") == ""
    assert "<partner_pipeline>" in _get_partner_pipeline_xml("ec")

    fake_site = tmp_path / "site"
    (fake_site / "content" / "neuromorphic-computing" / "hardware" / "chip-a").mkdir(parents=True)
    (fake_site / "content" / "neuromorphic-computing" / "hardware" / "chip-a" / "index.md").write_text("---\ntitle: Chip A\n---\n", encoding="utf-8")
    (fake_site / "content" / "ecosystem" / "directory" / "lab-a").mkdir(parents=True)
    (fake_site / "content" / "ecosystem" / "directory" / "lab-a" / "index.md").write_text(
        "---\ntitle: Lab A\ncollaboration_network:\n  enabled: true\n  status: active\n---\n",
        encoding="utf-8",
    )
    state = build_cross_plane_state(
        website_dir=fake_site,
        discord_snapshot={
            "captured_at": "2026-12-21T00:00:00Z",
            "guild": {"name": "ONM", "human_members_counted": 100, "bot_members_counted": 5, "humans_with_any_role": 80},
            "onboarding": {"prompts": []},
            "channels": [],
        },
    )
    assert state["schema_version"] == 2
    assert state["website"]["hardware_guides_count"] == 1
    assert state["website"]["ecosystem_directory"]["active_partners_count"] == 1
    assert state["website"]["canonical_routes"]["knowledge_graph"] == "/graph.json"
    assert state["discord"]["self_tagged_pct"] == 80.0
    assert isinstance(state["discord"]["scribe_monitored_channels"], dict)


def test_sync_cross_plane_compiled_ssots_and_reconcile_entities(tmp_path):
    import json
    from ops.sync_cross_plane import build_cross_plane_state
    from ops.reconcile_entities import reconcile_entities

    site = tmp_path / "site"
    (site / "data").mkdir(parents=True)
    (site / "data" / "site_graph.json").write_text(json.dumps({
        "meta": {"schema_version": 1, "counts": {"contributors": 2, "organizations": 1}},
        "initiatives": {"onr": {"state": "active"}},
        "stewardship": {"neuromorphic-computing/hardware": {}},
        "contributors": {
            "by_slug": {"alice-smith": {}, "jens-e-pedersen": {}},
            "directory": [
                {"slug": "alice-smith", "title": "alice smith"},
                {"slug": "jens-e-pedersen", "title": "jens e. pedersen"},
            ],
            "directory_counts": {"all": 2},
            "voting_members": ["alice-smith", "jens-e-pedersen"],
        },
    }), encoding="utf-8")
    (site / "data" / "organizations.toml").write_text(
        '[[organizations]]\nslug = "lab-one"\nname = "Lab One"\nkind = "research-lab"\nwebsite = "https://example.org"\n',
        encoding="utf-8",
    )
    (site / "data" / "governance.toml").write_text(
        '[[core_leadership_team]]\nslug = "alice-smith"\nrole = "Governance Chair"\nsince = "2026-02-08"\n'
        '[[voting_members]]\nslug = "jens-e-pedersen"\n'
        '[[voting_members]]\nname = "Bob Jones"\n',
        encoding="utf-8",
    )
    (site / "data" / "schema.toml").write_text(
        '[enums]\ninitiative_statuses = ["active", "paused"]\norganization_kinds = ["research-lab"]\n'
        'governance_sources = ["core_leadership_team"]\n[[deprecated_keys]]\nkey = "active_product"\n',
        encoding="utf-8",
    )

    comms = tmp_path / "comms"
    (comms / "docs" / "policies").mkdir(parents=True)
    (comms / "docs" / "ONM-Organisational-Charter.md").write_text("# Charter\n", encoding="utf-8")
    (comms / "docs" / "policies" / "open-definition.md").write_text("# Open\n", encoding="utf-8")

    state = build_cross_plane_state(website_dir=site, skip_discord=True, communications_dir=comms)
    assert state["website"]["site_graph"]["initiatives_by_state"] == {"active": ["onr"]}
    assert state["website"]["organizations"]["count"] == 1
    assert state["website"]["governance"]["voting_members_count"] == 2
    assert state["website"]["schema"]["deprecated_keys"] == ["active_product"]
    assert state["communications"]["charter_present"] is True
    assert state["communications"]["policy_docs"] == ["docs/policies/open-definition.md"]

    meta = tmp_path / "meta"
    meta.mkdir()
    (meta / "entity_glossary.json").write_text(json.dumps({
        "known_non_persons": ["ONM Bot"],
        "alice-smith": {"canonical_name": "Alice Smith", "role": "Chair", "notes": "alice.private@example.com"},
        "jens-egholm-pedersen": {"canonical_name": "Jens E. Pedersen", "transcript_aliases": ["Jens E. Pedersen"]},
        "bob-jones": {"canonical_name": "Bob Jones"},
    }), encoding="utf-8")
    (meta / "partner_pipeline.json").write_text(json.dumps({
        "partners": [
            {"slug": "lab-one", "organization": "Lab One", "stage": "active", "website_status": "live"},
            {"slug": "lab-two", "organization": "Lab Two", "stage": "warm", "website_status": "not_listed"},
        ]
    }), encoding="utf-8")

    report = reconcile_entities(website_dir=site, meta_dir=meta)
    assert report["pii_boundary"]["private_email_leaks"] == 0
    assert report["governance"]["entries_without_slug"][0]["glossary_match"] == "bob-jones"
    assert report["governance"]["slug_mismatches"][0]["website_slug"] == "jens-e-pedersen"
    assert report["governance"]["slug_mismatches"][0]["glossary_slug"] == "jens-egholm-pedersen"
    assert report["organizations"]["partners_missing_in_organizations_toml"][0]["slug"] == "lab-two"

    # Explicit website_slug mapping clears the slug mismatch cleanly
    (meta / "entity_glossary.json").write_text(json.dumps({
        "known_non_persons": ["ONM Bot"],
        "alice-smith": {"canonical_name": "Alice Smith", "role": "Chair"},
        "jens-egholm-pedersen": {
            "canonical_name": "Jens E. Pedersen",
            "website_slug": "jens-e-pedersen",
        },
        "bob-jones": {"canonical_name": "Bob Jones"},
    }), encoding="utf-8")
    report2 = reconcile_entities(website_dir=site, meta_dir=meta)
    assert report2["governance"]["slug_mismatches"] == []
    assert report2["contributors"]["glossary_to_site_slug_mismatches"] == []
