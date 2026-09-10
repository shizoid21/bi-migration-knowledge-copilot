"""Fail closed when the staged publication tree is not demonstrably text-safe.

The stage-0 Git index is authoritative. Differing, existing worktree files are
also scanned as defense in depth, but can never replace the staged-object scan.
This remains a pre-publication guard, not a history-aware secret scanner or a
replacement for protected release approval.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import stat
import struct
import subprocess
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]

# Adding a type is a review decision: unknown, binary, archived, and unreadable
# files fail closed instead of being silently skipped.
PUBLIC_TEXT_SUFFIXES = {
    ".bat", ".css", ".csv", ".example", ".html", ".ini", ".js",
    ".json", ".md", ".py", ".sh", ".sql", ".toml", ".txt",
    ".yaml", ".yml",
}
PUBLIC_SPECIAL_NAMES = {".gitattributes", ".gitignore", "license"}

# Binary artifacts stay fail-closed. Reviewed portfolio screenshots are
# content-addressed, so replacing one requires an explicit
# code-review change rather than silently broadening the allowed file types.
APPROVED_BINARY_SHA256 = {
    "docs/demo-ui.png": "536734507ffad1ac61740d3997ec8b68619d34a147c12d980424327dfa207313",
    "docs/demo-ui-en.png": "8d82cfc8ed3bea34b792187bad6e10840082bb91bd17446190be202c410bf2e9",
}

FORBIDDEN_PATH_PARTS = {
    ".claude",
    ".agents",
    ".codex",
    ".cursor",
    ".windsurf",
    ".roo",
    ".cline",
    ".clinerules",
    ".amazonq",
    ".continue",
    ".junie",
    ".kiro",
}
FORBIDDEN_AGENT_NAMES = {
    "claude.md",
    "agents.md",
    "gemini.md",
    "codex.md",
    ".cursorrules",
    ".cursorignore",
    ".windsurfrules",
    ".rooignore",
    ".clineignore",
}
_GITHUB_AGENT_DIRECTORIES = {"instructions", "prompts", "chatmodes", "agents"}
_AGENT_CONFIG_NAME = re.compile(r"^agents(?:\.[a-z0-9_-]+)*\.md$", re.IGNORECASE)
_AGENT_CONFIG_SUFFIXES = (
    ".agent.md",
    ".instructions.md",
    ".prompt.md",
    ".chatmode.md",
)
FORBIDDEN_SUFFIXES = {
    ".7z", ".bak", ".backup", ".bz2", ".dump", ".gz", ".key",
    ".pem", ".pfx", ".rar", ".session", ".tgz", ".token", ".xz",
    ".zip",
}
DATABASE_NAME = re.compile(r"\.(?:db|sqlite|sqlite3|duckdb)(?:$|[-._])", re.IGNORECASE)
ENV_NAME = re.compile(r"(?:^|\.)env(?:$|\.)", re.IGNORECASE)
SESSION_NAME = re.compile(r"(?:^|[._-])(?:string)?session(?:$|[._-])", re.IGNORECASE)
STATE_NAME = re.compile(r"^\.?intake_state\.json(?:$|\.)", re.IGNORECASE)

_CREDENTIAL_NAME_PATTERN = (
    r"(?:[A-Za-z][A-Za-z0-9]*[_-])*(?:password|passwd|secret(?:[_-]?key)?|"
    r"aws[_-]?secret[_-]?access[_-]?key|"
    r"api[_-]?key|private[_-]?token|database[_-]?url|connection[_-]?string)"
)
_CREDENTIAL_KEY_PATTERN = (
    rf"(?:{_CREDENTIAL_NAME_PATTERN}|['\"]{_CREDENTIAL_NAME_PATTERN}['\"])"
)
_CREDENTIAL_PLACEHOLDER_PATTERN = (
    r"(?:replace[-_ ]with[-_ ]local[-_ ]value|"
    r"\$\{[A-Za-z_][A-Za-z0-9_]*\}|"
    r"\{\{\s*[A-Za-z_][A-Za-z0-9_.-]*\s*\}\}|"
    r"<[A-Za-z_][A-Za-z0-9_.-]*>|"
    r"\*[A-Za-z_][A-Za-z0-9_.-]*)"
)
_CREDENTIAL_VALUE_PATTERN = (
    rf"(?=[^\s'\";,]{{12,}})(?!(?:{_CREDENTIAL_PLACEHOLDER_PATTERN})"
    r"(?=['\"\s,;#]|$))"
    r"[^\s'\";,]{12,}"
)
_YAML_NODE_PROPERTY_PATTERN = (
    r"(?:!<[^>\r\n]+>|!{1,2}[A-Za-z0-9_.:/-]+|&[A-Za-z_][A-Za-z0-9_.-]*)"
)
_YAML_NODE_PROPERTIES_PATTERN = rf"(?:{_YAML_NODE_PROPERTY_PATTERN}[ \t]+)+"
_CREDENTIAL_BLOCK_HEADER = re.compile(
    rf"^(?P<indent>[ \t]*)(?:-\s+)?{_CREDENTIAL_KEY_PATTERN}\s*:\s*"
    rf"(?:{_YAML_NODE_PROPERTY_PATTERN}[ \t]+)*[|>]"
    r"(?:[1-9][+-]?|[+-][1-9]?)?\s*(?:#.*)?$",
    re.IGNORECASE,
)
_CREDENTIAL_TRIPLE_QUOTED_ASSIGNMENT = re.compile(
    rf"^[ \t]*{_CREDENTIAL_KEY_PATTERN}\s*=\s*"
    r"(?P<quote>\"{3}|'{3})(?P<value>.*?)(?P=quote)",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)

SECRET_PATTERNS = {
    "private-key": re.compile(
        r"-----BEGIN (?:ENCRYPTED |RSA |DSA |EC |OPENSSH )?PRIVATE KEY-----",
        re.IGNORECASE,
    ),
    "telegram-api-hash": re.compile(
        r"telegram[_-]?api[_-]?hash\s*[=:]\s*['\"]?[a-f0-9]{24,}",
        re.IGNORECASE,
    ),
    "telegram-session": re.compile(
        r"(?:telegram[_-]?)?(?:session(?:[_-]?string)?|string[_-]?session)"
        r"\s*[=:(]\s*['\"]?[A-Za-z0-9_+\-/=]{40,}",
        re.IGNORECASE,
    ),
    "telegram-bot-token": re.compile(
        r"(?<![A-Za-z0-9])\d{6,12}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])"
    ),
    "github-token": re.compile(
        r"(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{50,255})"
    ),
    "aws-access-key-id": re.compile(r"(?<![A-Z0-9])A(?:KIA|SIA)[A-Z0-9]{16}(?![A-Z0-9])"),
    "openai-api-key": re.compile(
        r"(?<![A-Za-z0-9])sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{20,}",
        re.IGNORECASE,
    ),
    "google-api-key": re.compile(r"(?<![A-Za-z0-9])AIza[A-Za-z0-9_-]{30,}"),
    "slack-token": re.compile(
        r"(?<![A-Za-z0-9])xox[baprs]-[A-Za-z0-9-]{20,}",
        re.IGNORECASE,
    ),
    "credential-bearing-url": re.compile(
        r"(?:https?|ftps?|ssh|git|postgres(?:ql)?|mysql|mariadb|mssql|sqlserver|"
        r"redis|mongodb(?:\+srv)?|amqps?)"
        r"://[^\s:/@'\"]{1,128}:[^\s/@'\"]{8,256}@",
        re.IGNORECASE,
    ),
    "credential-assignment": re.compile(
        rf"(?:"
        rf"(?<![A-Za-z0-9_-]){_CREDENTIAL_NAME_PATTERN}\s*(?::=|=|:)\s*"
        rf"['\"]?{_CREDENTIAL_VALUE_PATTERN}"
        rf"|['\"]{_CREDENTIAL_NAME_PATTERN}['\"]\s*(?::=|=)\s*"
        rf"['\"]?{_CREDENTIAL_VALUE_PATTERN}"
        rf"|['\"]{_CREDENTIAL_NAME_PATTERN}['\"]\s*:\s*['\"]"
        rf"{_CREDENTIAL_VALUE_PATTERN}"
        rf"|(?<![A-Za-z0-9_-]){_CREDENTIAL_NAME_PATTERN}\s*:\s*"
        rf"[A-Za-z_$][^=\r\n;'\"{{}}]{{0,127}}=\s*['\"]"
        rf"{_CREDENTIAL_VALUE_PATTERN}"
        rf"|\[\s*['\"]{_CREDENTIAL_NAME_PATTERN}['\"]\s*\]\s*=\s*"
        rf"['\"]{_CREDENTIAL_VALUE_PATTERN}"
        rf"|(?<![A-Za-z0-9_-])--{_CREDENTIAL_NAME_PATTERN}"
        rf"(?:=|[ \t]+)['\"]?{_CREDENTIAL_VALUE_PATTERN}"
        rf"|^[ \t]*(?:-\s+)?{_CREDENTIAL_KEY_PATTERN}\s*:\s*"
        rf"{_YAML_NODE_PROPERTIES_PATTERN}['\"]?{_CREDENTIAL_VALUE_PATTERN}"
        rf")",
        re.IGNORECASE | re.MULTILINE,
    ),
    "generic-secret": re.compile(
        r"(?:bot[_-]?token|api[_-]?token|access[_-]?token|client[_-]?secret)"
        r"\s*[=:]\s*['\"]?[A-Za-z0-9_+\-/:=]{24,}",
        re.IGNORECASE,
    ),
}

_DEFAULT_PRIVATE_MARKERS = {
    "client_name_to_block",
    "internal_project_code_to_block",
}


class PrivatePatternConfigurationError(ValueError):
    """Protected release markers are absent or still contain only examples."""


class TrackedInventoryError(RuntimeError):
    """The Git index cannot be represented as a safe publication inventory."""


@dataclass(frozen=True)
class TrackedEntry:
    path: Path
    rel: str
    mode: str
    object_id: str
    stage: int


_DEFAULT_IGNORABLE_RANGES = (
    (0x034F, 0x034F),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x2065, 0x2065),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)
_WINDOWS_FORBIDDEN_PATH_CHARACTERS = frozenset('<>:"\\|?*')
_WINDOWS_RESERVED_PATH_STEMS = {
    "aux", "con", "nul", "prn",
    *(f"com{number}" for number in range(1, 10)),
    *(f"lpt{number}" for number in range(1, 10)),
}
_WINDOWS_DEVICE_DIGIT_TRANSLATION = str.maketrans(
    {"¹": "1", "²": "2", "³": "3"}
)
_TEXT_LINE_SEPARATOR_TRANSLATION = str.maketrans(
    {
        "\r": "\n",
        "\v": "\n",
        "\f": "\n",
        "\x1c": "\n",
        "\x1d": "\n",
        "\x1e": "\n",
        "\u0085": "\n",
        "\u2028": "\n",
        "\u2029": "\n",
    }
)


def _is_default_ignorable(char: str) -> bool:
    if unicodedata.category(char) == "Cf":
        return True
    codepoint = ord(char)
    return any(start <= codepoint <= end for start, end in _DEFAULT_IGNORABLE_RANGES)


def _normalized_form(value: str) -> str:
    """Canonical security form without alternate line or invisible separators."""
    normalized_lines = value.replace("\r\n", "\n").translate(
        _TEXT_LINE_SEPARATOR_TRANSLATION
    )
    normalized = unicodedata.normalize("NFKC", normalized_lines)
    without_format_chars = "".join(
        char for char in normalized if not _is_default_ignorable(char)
    )
    return unicodedata.normalize("NFKC", without_format_chars)


def _has_unsafe_text_controls(value: str) -> bool:
    """Reject controls other than the canonical tab/newline text conventions."""
    return any(
        char not in {"\t", "\n"} and unicodedata.category(char) in {"Cc", "Cs"}
        for char in value
    )


def _matching_form(value: str) -> str:
    """Case-insensitive canonical form for path and private-marker matching."""
    return _normalized_form(value).casefold()


def _path_has_unsafe_characters(rel: str) -> bool:
    return any(
        _is_default_ignorable(char)
        or unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"}
        for char in rel
    )


def _validate_portable_git_path(rel: str) -> None:
    """Reject path syntax that Git platforms can interpret differently."""
    _validate_portable_path_form(rel)
    _validate_portable_path_form(_normalized_form(rel))


def _validate_portable_path_form(rel: str) -> None:
    """Validate one literal or security-canonical POSIX path form."""
    parts = rel.split("/")
    if (
        not rel
        or rel.startswith("/")
        or _path_has_unsafe_characters(rel)
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise ValueError("unsafe tracked pathname")
    for part in parts:
        windows_stem = part.split(".", 1)[0].translate(
            _WINDOWS_DEVICE_DIGIT_TRANSLATION
        ).casefold()
        if (
            any(char in _WINDOWS_FORBIDDEN_PATH_CHARACTERS for char in part)
            or part.endswith((" ", "."))
            or windows_stem in _WINDOWS_RESERVED_PATH_STEMS
        ):
            raise ValueError("non-portable tracked pathname")


def _validate_inventory_paths(entries: list[TrackedEntry]) -> None:
    """Reject paths that collapse to one portable, canonical identity."""
    seen: dict[str, str] = {}
    for entry in entries:
        identity = _matching_form(entry.rel)
        previous = seen.setdefault(identity, entry.rel)
        if previous != entry.rel:
            raise TrackedInventoryError("ambiguous canonical Git index paths")


def tracked_entries() -> list[TrackedEntry]:
    """Return every staged index entry without reading its worktree counterpart."""
    try:
        result = subprocess.run(
            ["git", "ls-files", "--stage", "-z"],
            cwd=ROOT,
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise TrackedInventoryError("unable to enumerate the Git index") from exc

    entries: list[TrackedEntry] = []
    try:
        for record in result.stdout.split(b"\0"):
            if not record:
                continue
            metadata, encoded_path = record.split(b"\t", 1)
            mode_bytes, object_id_bytes, stage_bytes = metadata.split(b" ", 2)
            rel = encoded_path.decode("utf-8")
            _validate_portable_git_path(rel)
            path = ROOT.joinpath(*rel.split("/"))
            try:
                path.relative_to(ROOT)
            except ValueError as exc:
                raise ValueError("unsafe tracked pathname") from exc
            mode = mode_bytes.decode("ascii")
            object_id = object_id_bytes.decode("ascii")
            stage = int(stage_bytes.decode("ascii"))
            if not re.fullmatch(r"[0-9a-fA-F]+", object_id):
                raise ValueError("invalid object id")
            entries.append(
                TrackedEntry(
                    path=path,
                    rel=rel,
                    mode=mode,
                    object_id=object_id,
                    stage=stage,
                )
            )
    except (UnicodeDecodeError, UnicodeEncodeError, ValueError) as exc:
        raise TrackedInventoryError("malformed Git index entry") from exc
    _validate_inventory_paths(entries)
    return entries


def tracked_files() -> list[Path]:
    """Compatibility view of the current Git index inventory."""
    return [entry.path for entry in tracked_entries()]


def _index_blob(entry: TrackedEntry) -> bytes:
    """Read the exact object selected by the index, never the worktree path."""
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", "cat-file", "blob", entry.object_id],
            cwd=ROOT,
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise TrackedInventoryError("unable to read staged Git blob") from exc
    return result.stdout


def private_patterns(*, required: bool = False) -> list[str]:
    """Load ignored organization-specific markers without ever printing them."""
    path = ROOT / ".privacy-patterns.txt"
    if not path.exists():
        if required:
            raise FileNotFoundError("required private marker file is missing")
        return []
    markers = []
    for line in path.read_text(encoding="utf-8").splitlines():
        marker = line.strip()
        normalized = _matching_form(marker)
        if normalized and not normalized.lstrip().startswith("#"):
            markers.append(marker)
    if required and (
        not markers
        or all(_matching_form(marker) in _DEFAULT_PRIVATE_MARKERS for marker in markers)
    ):
        raise PrivatePatternConfigurationError(
            "required private marker file has no non-placeholder markers"
        )
    return markers


def _classify_relative_path(rel: str) -> str | None:
    """Return a safe category without inspecting or exposing file contents."""
    matched_rel = _matching_form(rel)
    rel_parts = tuple(part for part in matched_rel.split("/") if part)
    matched_name = rel_parts[-1] if rel_parts else ""
    matched_suffix = PurePosixPath(matched_rel).suffix.casefold()
    literal_path = PurePosixPath(rel)
    literal_name = literal_path.name
    literal_suffix = literal_path.suffix
    if literal_name.isascii():
        literal_name = literal_name.lower()
    if literal_suffix.isascii():
        literal_suffix = literal_suffix.lower()

    github_agent_artifact = any(
        part == ".github"
        and index + 1 < len(rel_parts)
        and (
            rel_parts[index + 1] == "copilot-instructions.md"
            or rel_parts[index + 1] in _GITHUB_AGENT_DIRECTORIES
        )
        for index, part in enumerate(rel_parts)
    )
    if (
        set(rel_parts) & FORBIDDEN_PATH_PARTS
        or matched_name in FORBIDDEN_AGENT_NAMES
        or _AGENT_CONFIG_NAME.fullmatch(matched_name)
        or matched_name.endswith(_AGENT_CONFIG_SUFFIXES)
        or any(part.startswith(".aider") for part in rel_parts)
        or github_agent_artifact
    ):
        return "forbidden local-agent artifact"
    if matched_name != ".env.example" and ENV_NAME.search(matched_name):
        return "forbidden environment file"
    if matched_name.startswith(".mcp.json"):
        return "forbidden MCP configuration"
    if STATE_NAME.match(matched_name):
        return "forbidden intake state"
    if DATABASE_NAME.search(matched_name):
        return "forbidden tracked database"
    if SESSION_NAME.search(matched_name) or matched_suffix in FORBIDDEN_SUFFIXES:
        return "forbidden secret, session, backup, or archive file"
    if (
        rel not in APPROVED_BINARY_SHA256
        and literal_name not in PUBLIC_SPECIAL_NAMES
        and literal_suffix not in PUBLIC_TEXT_SUFFIXES
    ):
        return "unapproved tracked file type"
    return None


def classify_path(path: Path) -> str | None:
    """Compatibility wrapper for callers that already hold a worktree path."""
    return _classify_relative_path(path.relative_to(ROOT).as_posix())


def _approved_binary_finding(rel: str, raw: bytes) -> str | None:
    """Validate the exact reviewed binary plus a minimal PNG structure."""
    expected = APPROVED_BINARY_SHA256.get(rel)
    if expected is None:
        return "unapproved tracked file type"
    if hashlib.sha256(raw).hexdigest() != expected:
        return "approved binary hash mismatch"
    if not raw.startswith(b"\x89PNG\r\n\x1a\n") or raw[12:16] != b"IHDR":
        return "approved binary has invalid PNG header"
    if len(raw) < 24:
        return "approved binary is truncated"
    width, height = struct.unpack(">II", raw[16:24])
    if not (1 <= width <= 4096 and 1 <= height <= 4096):
        return "approved binary has invalid dimensions"
    return None


def _redacted_path_label(rel: str) -> str:
    digest = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:16]
    return f"<tracked-path-sha256:{digest}>"


def _safe_path_label(rel: str, *, redact: bool = False) -> str:
    if redact or _path_has_unsafe_characters(rel):
        return _redacted_path_label(rel)
    return rel


def _scan_bytes(
    rel: str,
    raw: bytes,
    local_markers: list[str],
) -> list[str]:
    if rel in APPROVED_BINARY_SHA256:
        binary_finding = _approved_binary_finding(rel, raw)
        return [binary_finding] if binary_finding else []
    if b"\0" in raw:
        return ["non-UTF-8 or binary tracked file"]
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return ["non-UTF-8 or binary tracked file"]

    normalized_text = _normalized_form(text)
    if _has_unsafe_text_controls(normalized_text):
        return ["unsafe control in tracked text"]
    findings = [
        label
        for label, pattern in SECRET_PATTERNS.items()
        if pattern.search(normalized_text)
    ]
    if (
        "credential-assignment" not in findings
        and (
            _has_credential_block_scalar(normalized_text)
            or _has_credential_triple_quoted_assignment(normalized_text)
        )
    ):
        findings.append("credential-assignment")
    matched_text = normalized_text.casefold()
    if any(_matching_form(marker) in matched_text for marker in local_markers):
        findings.append("private marker")
    return findings


def _is_placeholder_credential_value(value: str) -> bool:
    return bool(
        re.fullmatch(
            _CREDENTIAL_PLACEHOLDER_PATTERN,
            value.strip(),
            flags=re.IGNORECASE,
        )
    )


def _has_credential_block_scalar(text: str) -> bool:
    """Detect non-placeholder YAML credential block scalars without parsing values."""
    lines = text.split("\n")
    for index, line in enumerate(lines):
        header = _CREDENTIAL_BLOCK_HEADER.fullmatch(line)
        if header is None:
            continue
        parent_indent = len(header.group("indent"))
        value_lines: list[str] = []
        for candidate in lines[index + 1:]:
            if not candidate.strip():
                value_lines.append("")
                continue
            stripped = candidate.lstrip(" \t")
            indentation = len(candidate) - len(stripped)
            if indentation <= parent_indent:
                break
            value_lines.append(stripped)
        value = "\n".join(value_lines).strip()
        if (
            value
            and not _is_placeholder_credential_value(value)
            and len(re.sub(r"\s+", "", value)) >= 12
        ):
            return True
    return False


def _has_credential_triple_quoted_assignment(text: str) -> bool:
    """Detect single- or multiline TOML credential literals without exposing them."""
    for match in _CREDENTIAL_TRIPLE_QUOTED_ASSIGNMENT.finditer(text):
        value = match.group("value").strip()
        if (
            value
            and not _is_placeholder_credential_value(value)
            and len(re.sub(r"\s+", "", value)) >= 12
        ):
            return True
    return False


_WINDOWS_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _is_link_or_reparse(metadata) -> bool:
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0) & _WINDOWS_REPARSE_POINT
    )


def _read_open_regular_file(descriptor: int) -> tuple[bytes | None, str | None]:
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or _is_link_or_reparse(opened):
            return None, "worktree entry is not a regular file"
        chunks = []
        while chunk := os.read(descriptor, 1024 * 1024):
            chunks.append(chunk)
        return b"".join(chunks), None
    except OSError:
        return None, "unreadable differing worktree file"


def _can_open_relative_to_directory() -> bool:
    return (
        os.open in getattr(os, "supports_dir_fd", set())
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
    )


def _read_worktree_with_directory_handles(
    path: Path,
) -> tuple[bytes | None, str | None]:
    """Open every POSIX component relative to a held, no-follow directory fd."""
    try:
        relative_parts = path.relative_to(ROOT).parts
    except ValueError:
        return None, "worktree path escapes repository root"
    if not relative_parts:
        return None, "worktree entry is not a regular file"

    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory_flags |= getattr(os, "O_CLOEXEC", 0)
    descriptors = []
    try:
        try:
            current = os.open(ROOT, directory_flags)
        except OSError:
            return None, "worktree root cannot be opened safely"
        descriptors.append(current)
        for component in relative_parts[:-1]:
            try:
                current = os.open(component, directory_flags, dir_fd=current)
            except FileNotFoundError:
                return None, None
            except OSError:
                return None, "worktree path contains unsafe or unreadable ancestor"
            descriptors.append(current)
            metadata = os.fstat(current)
            if not stat.S_ISDIR(metadata.st_mode) or _is_link_or_reparse(metadata):
                return None, "worktree path contains unsafe or non-directory ancestor"

        file_flags = os.O_RDONLY | os.O_NOFOLLOW
        for optional_flag in ("O_BINARY", "O_CLOEXEC", "O_NONBLOCK"):
            file_flags |= getattr(os, optional_flag, 0)
        try:
            descriptor = os.open(
                relative_parts[-1], file_flags, dir_fd=descriptors[-1]
            )
        except FileNotFoundError:
            return None, None
        except OSError:
            return None, "worktree entry changed or cannot be read safely"
        descriptors.append(descriptor)
        return _read_open_regular_file(descriptor)
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _metadata_identity(metadata) -> tuple[int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        getattr(metadata, "st_file_attributes", 0),
    )


def _read_worktree_with_component_checks(
    path: Path,
) -> tuple[bytes | None, str | None]:
    """Windows fallback with explicit junction/reparse checks before and after."""
    try:
        relative_parts = path.relative_to(ROOT).parts
    except ValueError:
        return None, "worktree path escapes repository root"
    if not relative_parts:
        return None, "worktree entry is not a regular file"

    ancestors = []
    current = ROOT
    for component in relative_parts[:-1]:
        current /= component
        try:
            metadata = os.lstat(current)
        except FileNotFoundError:
            return None, None
        except OSError:
            return None, "unreadable worktree ancestor metadata"
        if _is_link_or_reparse(metadata):
            return None, "worktree path contains symbolic-link or reparse ancestor"
        if not stat.S_ISDIR(metadata.st_mode):
            return None, "worktree path contains non-directory ancestor"
        ancestors.append((current, _metadata_identity(metadata)))

    try:
        before = os.lstat(path)
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, "unreadable worktree entry metadata"
    if _is_link_or_reparse(before) or not stat.S_ISREG(before.st_mode):
        return None, "worktree entry is not a regular file"

    flags = os.O_RDONLY
    for optional_flag in (
        "O_BINARY", "O_CLOEXEC", "O_NOINHERIT", "O_NOFOLLOW", "O_NONBLOCK"
    ):
        flags |= getattr(os, optional_flag, 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, "worktree entry changed or cannot be read safely"

    try:
        opened = os.fstat(descriptor)
        if (
            _is_link_or_reparse(opened)
            or not stat.S_ISREG(opened.st_mode)
            or _metadata_identity(before) != _metadata_identity(opened)
        ):
            return None, "worktree entry changed or cannot be read safely"
        raw, finding = _read_open_regular_file(descriptor)
    finally:
        os.close(descriptor)
    if finding:
        return None, finding

    try:
        after = os.lstat(path)
        if _is_link_or_reparse(after) or _metadata_identity(after) != _metadata_identity(before):
            return None, "worktree entry changed during scan"
        for ancestor, identity in ancestors:
            metadata = os.lstat(ancestor)
            if _is_link_or_reparse(metadata) or _metadata_identity(metadata) != identity:
                return None, "worktree ancestor changed during scan"
    except OSError:
        return None, "worktree path changed during scan"
    return raw, None


def _read_regular_worktree_file(path: Path) -> tuple[bytes | None, str | None]:
    """Read a regular worktree node without traversing symlink ancestors."""
    if _can_open_relative_to_directory():
        return _read_worktree_with_directory_handles(path)
    return _read_worktree_with_component_checks(path)


def scan(*, require_private_patterns: bool = False) -> list[tuple[str, str]]:
    findings: list[tuple[str, str]] = []
    try:
        local_markers = private_patterns(required=require_private_patterns)
    except (FileNotFoundError, PrivatePatternConfigurationError):
        local_markers = []
        findings.append(
            (
                ".privacy-patterns.txt",
                "required private marker file missing or not configured",
            )
        )

    try:
        entries = tracked_entries()
        _validate_inventory_paths(entries)
    except TrackedInventoryError:
        findings.append(("<git-index>", "unreadable or malformed Git index"))
        return sorted(set(findings))

    normalized_markers = [
        normalized for marker in local_markers
        if (normalized := _matching_form(marker))
    ]

    for entry in entries:
        rel = entry.rel
        path_has_unsafe_characters = _path_has_unsafe_characters(rel)
        normalized_rel = _normalized_form(rel)
        matched_rel = normalized_rel.casefold()
        path_has_private_marker = any(
            marker in matched_rel for marker in normalized_markers
        )
        path_secret_labels = [
            f"{label} in tracked path"
            for label, pattern in SECRET_PATTERNS.items()
            if pattern.search(normalized_rel)
        ]
        if path_has_private_marker:
            path_secret_labels.append("private marker in tracked path")
        display_rel = _safe_path_label(
            rel,
            redact=bool(path_secret_labels) or path_has_unsafe_characters,
        )
        if path_has_unsafe_characters:
            findings.append((display_rel, "unsafe control or invisible tracked path"))
            continue
        if path_secret_labels:
            for label in path_secret_labels:
                findings.append((display_rel, label))
            continue
        if entry.stage != 0:
            findings.append((display_rel, "unmerged Git index entry"))
            continue
        if entry.mode == "120000":
            findings.append((display_rel, "tracked symbolic link"))
            continue
        if entry.mode == "160000":
            findings.append((display_rel, "tracked submodule"))
            continue
        if entry.mode not in {"100644", "100755"}:
            findings.append((display_rel, "non-regular Git index entry"))
            continue

        path_finding = _classify_relative_path(rel)
        if path_finding:
            findings.append((display_rel, path_finding))
            continue
        try:
            staged_raw = _index_blob(entry)
        except TrackedInventoryError:
            findings.append((display_rel, "unreadable staged Git blob"))
            continue
        for label in _scan_bytes(rel, staged_raw, local_markers):
            findings.append((display_rel, label))

        worktree_raw, worktree_finding = _read_regular_worktree_file(entry.path)
        if worktree_finding:
            findings.append((display_rel, worktree_finding))
            continue
        if worktree_raw is not None and worktree_raw != staged_raw:
            for label in _scan_bytes(rel, worktree_raw, local_markers):
                findings.append((display_rel, label))
    return sorted(set(findings))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--require-private-patterns",
        action="store_true",
        help="fail unless ignored .privacy-patterns.txt is present (protected release gate)",
    )
    args = parser.parse_args(argv)
    findings = scan(require_private_patterns=args.require_private_patterns)
    if findings:
        print("Publication scan failed. Values are intentionally not printed:")
        for path, label in findings:
            print(f"  {path}: {label}")
        return 1
    print("Publication scan passed: every tracked file is approved UTF-8 text and no disallowed material was detected.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
