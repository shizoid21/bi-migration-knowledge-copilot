import base64
import hashlib
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import security_scan


def _mock_index(tmp_path: Path, monkeypatch, paths: list[Path]):
    entries = []
    blobs = {}
    for index, path in enumerate(paths, start=1):
        object_id = f"{index:040x}"
        entry = security_scan.TrackedEntry(
            path=path,
            rel=path.relative_to(tmp_path).as_posix(),
            mode="100644",
            object_id=object_id,
            stage=0,
        )
        entries.append(entry)
        blobs[object_id] = path.read_bytes()
    monkeypatch.setattr(security_scan, "tracked_entries", lambda: entries)
    monkeypatch.setattr(security_scan, "_index_blob", lambda entry: blobs[entry.object_id])
    return entries


def _scan_paths(tmp_path: Path, monkeypatch, paths: list[Path], *, markers=None):
    monkeypatch.setattr(security_scan, "ROOT", tmp_path)
    _mock_index(tmp_path, monkeypatch, paths)
    monkeypatch.setattr(
        security_scan,
        "private_patterns",
        lambda **_kwargs: list(markers or []),
    )
    return security_scan.scan()


@pytest.mark.parametrize(
    ("name", "category"),
    [
        ("private.sqlite3", "forbidden tracked database"),
        ("knowledge.db-wal", "forbidden tracked database"),
        ("knowledge.db-journal", "forbidden tracked database"),
        ("knowledge.db.bak", "forbidden tracked database"),
        (".kb.db.building", "forbidden tracked database"),
        (".env.production", "forbidden environment file"),
        ("secrets.env.bak", "forbidden environment file"),
        (".mcp.json.backup", "forbidden MCP configuration"),
        ("account.session-journal", "forbidden secret, session, backup, or archive file"),
        (".intake_state.json.123.tmp", "forbidden intake state"),
        ("corpus.zip", "forbidden secret, session, backup, or archive file"),
        ("opaque.bin", "unapproved tracked file type"),
    ],
)
def test_scan_rejects_sensitive_and_unknown_tracked_names(tmp_path, monkeypatch, name, category):
    target = tmp_path / name
    target.write_bytes(b"placeholder")

    assert _scan_paths(tmp_path, monkeypatch, [target]) == [(name, category)]


def test_scan_rejects_invalid_utf8_and_nul_in_approved_text(tmp_path, monkeypatch):
    invalid = tmp_path / "invalid.txt"
    binary = tmp_path / "binary.json"
    invalid.write_bytes(b"\xff\xfe")
    binary.write_bytes(b'{"ok": true}\0private')

    assert _scan_paths(tmp_path, monkeypatch, [invalid, binary]) == [
        ("binary.json", "non-UTF-8 or binary tracked file"),
        ("invalid.txt", "non-UTF-8 or binary tracked file"),
    ]


def test_scan_keeps_explicit_public_text_types_allowed(tmp_path, monkeypatch):
    fixture = tmp_path / "sample.json"
    license_file = tmp_path / "LICENSE"
    gitignore = tmp_path / ".gitignore"
    gitattributes = tmp_path / ".gitattributes"
    fixture.write_text('{"synthetic": true}', encoding="utf-8")
    license_file.write_text("MIT", encoding="utf-8")
    gitignore.write_text("*.db", encoding="utf-8")
    gitattributes.write_text("* text=auto", encoding="utf-8")

    assert _scan_paths(
        tmp_path, monkeypatch, [fixture, license_file, gitignore, gitattributes]
    ) == []


def test_scan_rejects_local_agent_instruction_files(tmp_path, monkeypatch):
    root_instruction = tmp_path / "CLAUDE.md"
    nested_instruction = tmp_path / ".agents" / "reviewer.md"
    nested_instruction.parent.mkdir()
    root_instruction.write_text("private local instructions", encoding="utf-8")
    nested_instruction.write_text("private local agent", encoding="utf-8")

    assert _scan_paths(tmp_path, monkeypatch, [root_instruction, nested_instruction]) == [
        (".agents/reviewer.md", "forbidden local-agent artifact"),
        ("CLAUDE.md", "forbidden local-agent artifact"),
    ]


@pytest.mark.parametrize(
    "rel",
    [
        ".github/copilot-instructions.md",
        ".github/instructions/security.instructions.md",
        "nested/.github/prompts/release.prompt.md",
        ".github/chatmodes/reviewer.chatmode.md",
        ".github/agents/reviewer.agent.md",
        ".cursor/rules/release.mdc",
        ".cursorrules",
        ".cursorignore",
        "nested/.windsurf/rules/release.md",
        ".windsurfrules",
        ".roo/rules/release.md",
        ".rooignore",
        ".cline/rules/release.md",
        ".clinerules",
        ".clineignore",
        ".aider.conf.yml",
        "nested/.aider/reviewer.md",
        "GEMINI.md",
        "docs/CODEX.md",
        "nested/.ＧＩＴＨＵＢ/instructions/release.md",
        "AGENTS.override.md",
        "nested/AGENTS.local.security.md",
        ".amazonq/rules/security.md",
        ".continue/config.yaml",
        ".junie/guidelines.md",
        ".kiro/steering/project.md",
        "reviewer.agent.md",
        "security.instructions.md",
        "release.prompt.md",
        "review.chatmode.md",
    ],
)
def test_scan_rejects_modern_agent_instruction_artifacts(
    tmp_path, monkeypatch, rel
):
    target = tmp_path.joinpath(*rel.split("/"))
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("local assistant configuration", encoding="utf-8")

    assert _scan_paths(tmp_path, monkeypatch, [target]) == [
        (rel, "forbidden local-agent artifact")
    ]


@pytest.mark.parametrize(
    "name",
    [
        "historical-offline-agents.md",
        "agent-architecture.md",
        "instruction-history.md",
        "prompt-engineering.md",
        "chat-mode-history.md",
    ],
)
def test_scan_allows_ordinary_historical_offline_agent_documentation(
    tmp_path, monkeypatch, name
):
    target = tmp_path / "docs" / name
    target.parent.mkdir()
    target.write_text(
        "Historical offline agents were used to classify synthetic examples.",
        encoding="utf-8",
    )

    assert _scan_paths(tmp_path, monkeypatch, [target]) == []


@pytest.mark.parametrize(
    ("label", "secret"),
    [
        ("telegram-bot-token", "123456789:" + "A" * 35),
        ("telegram-api-hash", "telegram_api_hash = " + "a" * 32),
        ("telegram-session", "StringSession(" + "B" * 60 + ")"),
        ("github-token", "gh" + "p_" + "C" * 36),
        ("aws-access-key-id", "A" + "KIA" + "D" * 16),
        ("private-key", "-----BEGIN " + "ENCRYPTED " + "PRIVATE KEY-----"),
        ("openai-api-key", "sk-" + "Z" * 32),
        ("google-api-key", "AI" + "za" + "E" * 35),
        ("slack-token", "xo" + "xb-" + "1234567890-" + "F" * 30),
        (
            "credential-bearing-url",
            "postgresql://portfolio_user:" + "S" * 24 + "@db.example.invalid/app",
        ),
        (
            "credential-bearing-url",
            "https://portfolio_user:" + "T" * 24 + "@example.invalid/private",
        ),
        (
            "credential-assignment",
            "pass" + "word = " + "G" * 24,
        ),
        (
            "credential-assignment",
            "OPENAI_API_" + "KEY=" + "H" * 32,
        ),
        (
            "credential-assignment",
            "SERVICE_" + "SECRET=" + "J" * 32,
        ),
    ],
)
def test_scan_rejects_provider_credential_formats(tmp_path, monkeypatch, label, secret):
    target = tmp_path / "fixture.txt"
    target.write_text(secret, encoding="utf-8")

    assert ("fixture.txt", label) in _scan_paths(tmp_path, monkeypatch, [target])


@pytest.mark.parametrize(
    "template",
    [
        '\"password\" = \"{sample}\"',
        "'api_key' = '{sample}'",
        'password := "{sample}"',
        '\"password\": \"{sample}\"',
        "password: |\n  {sample}\n",
        '\"api_key\": >-\n    {sample}\n',
        "- password: |2-\n    {sample}\n",
        '\"password\" = \"\"\"{sample}\"\"\"',
        "'api_key' = '''\n{sample}\n'''",
        'password: str = "{sample}"',
        'const password: string = "{sample}";',
        'let api_key: string | undefined = "{sample}";',
        "config['password'] = '{sample}'",
        'config["api_key"] = "{sample}"',
        "tool --password={sample}",
        'tool --api-key "{sample}"',
        'password: !!str "{sample}"',
        "password: !vault {sample}",
        'password: &value "{sample}"',
        "password: &value |-\n  {sample}\n",
        "password: !!str &value >\n  {sample}\n",
    ],
)
def test_scan_rejects_credential_assignment_variants_without_printing_value(
    tmp_path, monkeypatch, capsys, template
):
    sample_value = "fixture-value-" + ("Q" * 24)
    target = tmp_path / "fixture.txt"
    target.write_text(template.format(sample=sample_value), encoding="utf-8")

    assert _scan_paths(tmp_path, monkeypatch, [target]) == [
        ("fixture.txt", "credential-assignment")
    ]
    assert security_scan.main([]) == 1
    assert sample_value not in capsys.readouterr().out


@pytest.mark.parametrize(
    "contents",
    [
        '\"password\" = \"replace-with-local-value\"',
        "password := '${PASSWORD_FROM_ENV}'",
        "password: |\n  replace-with-local-value\n",
        '\"api_key\": >-\n  ${API_KEY_FROM_ENV}\n',
        '\"password\" = \"\"\"${PASSWORD_FROM_ENV}\"\"\"',
        "'api_key' = '''\nreplace-with-local-value\n'''",
        "password: |\n",
        "password_policy: >\n  Passwords must contain at least twelve characters.\n",
        "The offline agent documentation describes password rotation without a value.",
        'password: str = os.environ["PASSWORD"]',
        "const password: string = process.env.PASSWORD;",
        'config["password"] = configured_value',
        "tool --password=${PASSWORD_FROM_ENV}",
        "tool --password ${PASSWORD_FROM_ENV}",
        "password: !!str ${PASSWORD_FROM_ENV}",
        "password: &value *password_alias",
        "password: &value |\n  ${PASSWORD_FROM_ENV}\n",
        'parser.add_argument("--password", action="store_true")',
        "Use --password to select the password input interactively.",
    ],
)
def test_scan_allows_credential_placeholders_and_nearby_nonassignments(
    tmp_path, monkeypatch, contents
):
    target = tmp_path / "fixture.txt"
    target.write_text(contents, encoding="utf-8")

    assert _scan_paths(tmp_path, monkeypatch, [target]) == []


def test_release_mode_requires_ignored_private_marker_file(tmp_path, monkeypatch):
    target = tmp_path / "README.md"
    target.write_text("public", encoding="utf-8")
    monkeypatch.setattr(security_scan, "ROOT", tmp_path)
    _mock_index(tmp_path, monkeypatch, [target])

    assert security_scan.scan(require_private_patterns=True) == [
        (
            ".privacy-patterns.txt",
            "required private marker file missing or not configured",
        )
    ]


@pytest.mark.parametrize(
    "contents",
    [
        "",
        "# comments only\n",
        "CLIENT_NAME_TO_BLOCK\nINTERNAL_PROJECT_CODE_TO_BLOCK\n",
        "CLIENT\ufe0f_NAME_TO_BLOCK\n",
        "INTERNAL_PROJECT\u034f_CODE_TO_BLOCK\n",
    ],
)
def test_release_mode_rejects_empty_or_placeholder_marker_file(
    tmp_path, monkeypatch, contents
):
    target = tmp_path / "README.md"
    target.write_text("public", encoding="utf-8")
    (tmp_path / ".privacy-patterns.txt").write_text(contents, encoding="utf-8")
    monkeypatch.setattr(security_scan, "ROOT", tmp_path)
    _mock_index(tmp_path, monkeypatch, [target])

    assert security_scan.scan(require_private_patterns=True) == [
        (
            ".privacy-patterns.txt",
            "required private marker file missing or not configured",
        )
    ]


def test_release_mode_accepts_at_least_one_real_private_marker(
    tmp_path, monkeypatch
):
    target = tmp_path / "README.md"
    target.write_text("public fixture", encoding="utf-8")
    (tmp_path / ".privacy-patterns.txt").write_text(
        "CLIENT_NAME_TO_BLOCK\nreal-private-marker\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(security_scan, "ROOT", tmp_path)
    _mock_index(tmp_path, monkeypatch, [target])

    assert security_scan.scan(require_private_patterns=True) == []


def test_scan_accepts_only_the_content_addressed_reviewed_png(tmp_path, monkeypatch):
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
        "+A8AAQUBAScY42YAAAAASUVORK5CYII="
    )
    target = tmp_path / "docs" / "demo-ui.png"
    target.parent.mkdir()
    target.write_bytes(png)
    monkeypatch.setattr(
        security_scan,
        "APPROVED_BINARY_SHA256",
        {"docs/demo-ui.png": hashlib.sha256(png).hexdigest()},
    )

    assert _scan_paths(tmp_path, monkeypatch, [target]) == []

    target.write_bytes(png + b"tampered")
    assert _scan_paths(tmp_path, monkeypatch, [target]) == [
        ("docs/demo-ui.png", "approved binary hash mismatch")
    ]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def _git_output(repo: Path, *args: str, stdin: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        input=stdin,
    ).stdout


def test_scan_reads_staged_blob_when_worktree_copy_is_benign(
    tmp_path, monkeypatch, capsys
):
    _git(tmp_path, "init", "-q")
    target = tmp_path / "release.txt"
    secret = "password = " + "S" * 24
    target.write_text(secret, encoding="utf-8")
    _git(tmp_path, "add", "release.txt")
    target.write_text("public fixture", encoding="utf-8")
    monkeypatch.setattr(security_scan, "ROOT", tmp_path)

    assert ("release.txt", "credential-assignment") in security_scan.scan()
    assert security_scan.main([]) == 1
    assert secret not in capsys.readouterr().out


def test_replacement_ref_cannot_hide_secret_staged_blob(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    target = tmp_path / "release.txt"
    secret = b"password = " + b"R" * 24
    benign = b"public fixture"
    target.write_bytes(secret)
    _git(tmp_path, "add", "release.txt")
    staged_id = _git_output(tmp_path, "rev-parse", ":release.txt").strip().decode()
    replacement_id = _git_output(
        tmp_path,
        "hash-object",
        "-w",
        "--stdin",
        stdin=benign,
    ).strip().decode()
    _git(tmp_path, "replace", staged_id, replacement_id)
    target.write_bytes(benign)
    monkeypatch.setattr(security_scan, "ROOT", tmp_path)

    assert _git_output(tmp_path, "cat-file", "blob", staged_id) == benign
    assert ("release.txt", "credential-assignment") in security_scan.scan()


def test_scan_also_reads_differing_worktree_copy(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    target = tmp_path / "release.txt"
    target.write_text("public fixture", encoding="utf-8")
    _git(tmp_path, "add", "release.txt")
    target.write_text("password = " + "W" * 24, encoding="utf-8")
    monkeypatch.setattr(security_scan, "ROOT", tmp_path)

    assert ("release.txt", "credential-assignment") in security_scan.scan()


@pytest.mark.parametrize(
    ("mode", "stage", "label"),
    [
        ("100644", 2, "unmerged Git index entry"),
        ("120000", 0, "tracked symbolic link"),
        ("160000", 0, "tracked submodule"),
        ("100600", 0, "non-regular Git index entry"),
    ],
)
def test_scan_rejects_non_publishable_index_entries(
    tmp_path, monkeypatch, mode, stage, label
):
    target = tmp_path / "fixture.txt"
    target.write_text("public", encoding="utf-8")
    monkeypatch.setattr(security_scan, "ROOT", tmp_path)
    entry = security_scan.TrackedEntry(
        path=target,
        rel="fixture.txt",
        mode=mode,
        object_id="a" * 40,
        stage=stage,
    )
    monkeypatch.setattr(security_scan, "tracked_entries", lambda: [entry])
    monkeypatch.setattr(
        security_scan,
        "_index_blob",
        lambda _entry: pytest.fail("rejected entries must not be read"),
    )

    assert security_scan.scan() == [("fixture.txt", label)]


def test_private_marker_matches_nfkc_normalized_nested_filename_without_echo(
    tmp_path, monkeypatch, capsys
):
    marker = "private-client"
    target = tmp_path / "nested" / "ｐｒｉｖａｔｅ-client" / "notes.txt"
    target.parent.mkdir(parents=True)
    target.write_text("public fixture", encoding="utf-8")
    findings = _scan_paths(tmp_path, monkeypatch, [target], markers=[marker])

    assert findings[0][0].startswith("<tracked-path-sha256:")
    assert findings[0][1] == "private marker in tracked path"
    assert marker not in repr(findings).casefold()
    assert security_scan.main([]) == 1
    assert marker not in capsys.readouterr().out.casefold()


def test_secret_bearing_filename_is_detected_and_redacted(
    tmp_path, monkeypatch, capsys
):
    secret = "password=" + "P" * 24
    target = tmp_path / "nested" / f"{secret}.txt"
    target.parent.mkdir()
    target.write_text("public fixture", encoding="utf-8")
    findings = _scan_paths(tmp_path, monkeypatch, [target])

    assert findings[0][0].startswith("<tracked-path-sha256:")
    assert findings[0][1] == "credential-assignment in tracked path"
    assert secret not in repr(findings)
    assert security_scan.main([]) == 1
    assert secret not in capsys.readouterr().out


def test_bom_before_first_line_password_does_not_bypass_matching(tmp_path, monkeypatch):
    target = tmp_path / "fixture.txt"
    target.write_text("\ufeffpassword = " + "B" * 24, encoding="utf-8")

    assert ("fixture.txt", "credential-assignment") in _scan_paths(
        tmp_path, monkeypatch, [target]
    )


def test_zero_width_format_character_does_not_split_private_marker(
    tmp_path, monkeypatch
):
    target = tmp_path / "fixture.txt"
    target.write_text("confidential\u200b-client", encoding="utf-8")

    assert _scan_paths(
        tmp_path,
        monkeypatch,
        [target],
        markers=["confidential-client"],
    ) == [("fixture.txt", "private marker")]


@pytest.mark.parametrize("name", ["payload\u2024py", "ＬＩＣＥＮＳＥ", "LICENſE"])
def test_nfkc_equivalent_path_does_not_gain_positive_allowlisting(
    tmp_path, monkeypatch, name
):
    target = tmp_path / name
    target.write_text("public fixture", encoding="utf-8")

    assert _scan_paths(tmp_path, monkeypatch, [target]) == [
        (name, "unapproved tracked file type")
    ]


def test_nfkc_equivalent_forbidden_suffix_is_still_denied(tmp_path, monkeypatch):
    target = tmp_path / "private\u2024db"
    target.write_text("not a database", encoding="utf-8")

    assert _scan_paths(tmp_path, monkeypatch, [target]) == [
        ("private\u2024db", "forbidden tracked database")
    ]


@pytest.mark.parametrize("ignorable", ["\u034f", "\ufe0f"])
def test_default_ignorable_does_not_split_password_name(
    tmp_path, monkeypatch, ignorable
):
    target = tmp_path / "fixture.txt"
    target.write_text(
        f"pass{ignorable}word = " + "I" * 24,
        encoding="utf-8",
    )

    assert ("fixture.txt", "credential-assignment") in _scan_paths(
        tmp_path, monkeypatch, [target]
    )


def test_matching_canonicalization_preserves_ordinary_combining_accents():
    assert security_scan._normalized_form("cafe\u0301") == "café"


@pytest.mark.parametrize(
    "line_separator",
    ["\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\u0085", "\u2028", "\u2029"],
)
def test_alternate_yaml_line_separator_does_not_hide_password(
    tmp_path, monkeypatch, line_separator
):
    target = tmp_path / "fixture.yaml"
    target.write_text(
        "public: fixture" + line_separator + "password: " + "Y" * 24,
        encoding="utf-8",
    )

    assert ("fixture.yaml", "credential-assignment") in _scan_paths(
        tmp_path, monkeypatch, [target]
    )


@pytest.mark.parametrize("control", ["\x07", "\x08", "\x1f", "\x7f"])
def test_residual_text_control_cannot_hide_credential(
    tmp_path, monkeypatch, control
):
    target = tmp_path / "fixture.txt"
    target.write_text(
        f"pass{control}word = " + "C" * 24,
        encoding="utf-8",
    )

    assert _scan_paths(tmp_path, monkeypatch, [target]) == [
        ("fixture.txt", "unsafe control in tracked text")
    ]


def test_ordinary_newline_and_tab_remain_valid_text(tmp_path, monkeypatch):
    target = tmp_path / "fixture.txt"
    target.write_text("public fixture\n\tcontinued", encoding="utf-8")

    assert _scan_paths(tmp_path, monkeypatch, [target]) == []


@pytest.mark.parametrize(
    "unsafe",
    ["line\nbreak", "vertical\vbreak", "escape\x1b[31m", "bidi\u202etxt"],
)
def test_unsafe_tracked_path_is_rejected_without_rendering_controls(
    tmp_path, monkeypatch, capsys, unsafe
):
    target = tmp_path / "placeholder.txt"
    target.write_text("public fixture", encoding="utf-8")
    rel = f"nested/{unsafe}.txt"
    entry = security_scan.TrackedEntry(
        path=target,
        rel=rel,
        mode="100644",
        object_id="a" * 40,
        stage=0,
    )
    monkeypatch.setattr(security_scan, "ROOT", tmp_path)
    monkeypatch.setattr(security_scan, "tracked_entries", lambda: [entry])
    monkeypatch.setattr(
        security_scan,
        "_index_blob",
        lambda _entry: pytest.fail("unsafe paths must be rejected before blob reads"),
    )

    findings = security_scan.scan()
    assert findings[0][0].startswith("<tracked-path-sha256:")
    assert findings[0][1] == "unsafe control or invisible tracked path"
    assert rel not in repr(findings)
    assert security_scan.main([]) == 1
    rendered = capsys.readouterr().out
    assert rel not in rendered
    assert "\x1b" not in rendered
    assert "\u202e" not in rendered


@pytest.mark.parametrize(
    "rel",
    [
        r"public\.agents\payload.py",
        r"safe\..\outside.py",
        "C:/outside.py",
        "safe/CON.txt",
        "safe/trailing./payload.py",
        "safe/line\nbreak.py",
        "safe/escape\x1b[31m.py",
        "safe/bidi\u202etxt.py",
        "safe／..／outside.txt",
    ],
)
def test_nonportable_git_path_is_rejected_before_native_path_construction(
    monkeypatch, rel
):
    record = f"100644 {'a' * 40} 0\t{rel}".encode("utf-8") + b"\0"
    monkeypatch.setattr(
        security_scan.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(stdout=record),
    )

    class RootThatMustNotJoin:
        def joinpath(self, *_parts):
            pytest.fail("nonportable path reached native Path construction")

    monkeypatch.setattr(security_scan, "ROOT", RootThatMustNotJoin())

    with pytest.raises(security_scan.TrackedInventoryError):
        security_scan.tracked_entries()


def test_real_git_inventory_rejects_casefold_path_collision(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    object_id = _git_output(
        tmp_path, "hash-object", "-w", "--stdin", stdin=b"public fixture"
    ).strip()
    records = b"".join(
        b"100644 " + object_id + b"\t" + rel + b"\0"
        for rel in (b"README.md", b"readme.md")
    )
    _git_output(tmp_path, "update-index", "-z", "--index-info", stdin=records)
    monkeypatch.setattr(security_scan, "ROOT", tmp_path)

    assert security_scan.scan() == [
        ("<git-index>", "unreadable or malformed Git index")
    ]


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("README.md", "readme.md"),
        ("café.md", "cafe\u0301.md"),
    ],
)
def test_scan_revalidates_mocked_inventory_for_canonical_collisions(
    tmp_path, monkeypatch, capsys, left, right
):
    target = tmp_path / "fixture.md"
    target.write_text("public fixture", encoding="utf-8")
    entries = [
        security_scan.TrackedEntry(
            path=target,
            rel=rel,
            mode="100644",
            object_id=str(index) * 40,
            stage=0,
        )
        for index, rel in enumerate((left, right), start=1)
    ]
    monkeypatch.setattr(security_scan, "ROOT", tmp_path)
    monkeypatch.setattr(security_scan, "tracked_entries", lambda: entries)
    monkeypatch.setattr(
        security_scan,
        "_index_blob",
        lambda _entry: pytest.fail("colliding inventory must not read blobs"),
    )

    findings = security_scan.scan()
    assert findings == [("<git-index>", "unreadable or malformed Git index")]
    assert left not in repr(findings)
    assert right not in repr(findings)
    assert security_scan.main([]) == 1
    rendered = capsys.readouterr().out
    assert left not in rendered
    assert right not in rendered


@pytest.mark.parametrize(
    "name",
    [
        f"{prefix}{digit}{suffix}"
        for prefix in ("COM", "LPT")
        for digit in ("¹", "²", "³")
        for suffix in ("", ".txt")
    ],
)
def test_win32_superscript_device_alias_is_nonportable_with_optional_extension(
    name,
):
    with pytest.raises(ValueError, match="non-portable tracked pathname"):
        security_scan._validate_portable_git_path(f"nested/{name}")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="mkfifo is unavailable")
def test_worktree_fifo_is_rejected_without_opening_it(tmp_path, monkeypatch):
    target = tmp_path / "fifo.txt"
    os.mkfifo(target)
    entry = security_scan.TrackedEntry(
        path=target,
        rel="fifo.txt",
        mode="100644",
        object_id="a" * 40,
        stage=0,
    )
    monkeypatch.setattr(security_scan, "ROOT", tmp_path)
    monkeypatch.setattr(security_scan, "tracked_entries", lambda: [entry])
    monkeypatch.setattr(security_scan, "_index_blob", lambda _entry: b"public fixture")

    assert security_scan.scan() == [
        ("fifo.txt", "worktree entry is not a regular file")
    ]


def test_worktree_directory_is_rejected_as_non_regular(tmp_path, monkeypatch):
    target = tmp_path / "node.txt"
    target.mkdir()
    entry = security_scan.TrackedEntry(
        path=target,
        rel="node.txt",
        mode="100644",
        object_id="a" * 40,
        stage=0,
    )
    monkeypatch.setattr(security_scan, "ROOT", tmp_path)
    monkeypatch.setattr(security_scan, "tracked_entries", lambda: [entry])
    monkeypatch.setattr(security_scan, "_index_blob", lambda _entry: b"public fixture")

    assert security_scan.scan() == [
        ("node.txt", "worktree entry is not a regular file")
    ]


def test_worktree_symlink_ancestor_is_rejected(tmp_path, monkeypatch):
    real_directory = tmp_path / "real"
    real_directory.mkdir()
    target = real_directory / "fixture.txt"
    target.write_text("public fixture", encoding="utf-8")
    linked_directory = tmp_path / "linked"
    try:
        linked_directory.symlink_to(real_directory, target_is_directory=True)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"directory symlinks are unavailable: {exc}")
    entry = security_scan.TrackedEntry(
        path=linked_directory / "fixture.txt",
        rel="linked/fixture.txt",
        mode="100644",
        object_id="a" * 40,
        stage=0,
    )
    monkeypatch.setattr(security_scan, "ROOT", tmp_path)
    monkeypatch.setattr(security_scan, "tracked_entries", lambda: [entry])
    monkeypatch.setattr(security_scan, "_index_blob", lambda _entry: b"public fixture")

    findings = security_scan.scan()
    assert len(findings) == 1
    assert findings[0][0] == "linked/fixture.txt"
    assert "ancestor" in findings[0][1]


def test_windows_reparse_attribute_on_ancestor_is_rejected(tmp_path, monkeypatch):
    ancestor = tmp_path / "junction"
    ancestor.mkdir()
    target = ancestor / "fixture.txt"
    target.write_text("public fixture", encoding="utf-8")
    entry = security_scan.TrackedEntry(
        path=target,
        rel="junction/fixture.txt",
        mode="100644",
        object_id="a" * 40,
        stage=0,
    )
    real_lstat = os.lstat

    def reparse_lstat(path):
        metadata = real_lstat(path)
        if Path(path) == ancestor:
            return SimpleNamespace(
                st_mode=metadata.st_mode,
                st_dev=metadata.st_dev,
                st_ino=metadata.st_ino,
                st_file_attributes=security_scan._WINDOWS_REPARSE_POINT,
            )
        return metadata

    monkeypatch.setattr(security_scan, "ROOT", tmp_path)
    monkeypatch.setattr(security_scan, "tracked_entries", lambda: [entry])
    monkeypatch.setattr(security_scan, "_index_blob", lambda _entry: b"public fixture")
    monkeypatch.setattr(security_scan, "_can_open_relative_to_directory", lambda: False)
    monkeypatch.setattr(security_scan.os, "lstat", reparse_lstat)

    assert security_scan.scan() == [
        (
            "junction/fixture.txt",
            "worktree path contains symbolic-link or reparse ancestor",
        )
    ]
