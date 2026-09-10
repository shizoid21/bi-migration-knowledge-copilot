from __future__ import annotations

from collections import Counter
import re
import tomllib
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LOCKS = {
    "runtime": ROOT / "requirements.txt",
    "private": ROOT / "requirements-private.txt",
    "dev": ROOT / "requirements-dev.txt",
    "build": ROOT / "requirements-build.txt",
}
_REQUIREMENT = re.compile(
    r"^([A-Za-z0-9_.-]+)==([^\s;\\]+)(?:\s*;[^\\]+)?\s*\\$"
)
_SHA256_HASH = re.compile(r"--hash=sha256:[0-9a-f]{64}")
_EXPECTED_ACTIONS = Counter(
    {
        (
            "actions/checkout",
            "3d3c42e5aac5ba805825da76410c181273ba90b1",
            "v7.0.1",
        ): 2,
        (
            "actions/setup-python",
            "5fda3b95a4ea91299a34e894583c3862153e4b97",
            "v7.0.0",
        ): 2,
    }
)


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _locked_versions(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    lines = path.read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines):
        if not line or line.startswith((" ", "#")):
            continue
        match = _REQUIREMENT.fullmatch(line)
        assert match, f"{path.name}:{index + 1} is not an exact hashed requirement"
        name, version = match.groups()
        block: list[str] = []
        for following in lines[index + 1 :]:
            if following and not following.startswith((" ", "#")):
                break
            block.append(following)
        hash_tokens = [
            token
            for value in block
            for token in re.findall(r"--hash=\S+", value)
        ]
        assert hash_tokens, f"{path.name}:{index + 1} has no artifact hash"
        assert all(_SHA256_HASH.fullmatch(token) for token in hash_tokens), (
            f"{path.name}:{index + 1} has a malformed or non-SHA-256 hash"
        )
        normalized = _normalized(name)
        if normalized in result:
            assert result[normalized] == version, (
                f"{path.name} locks {normalized} at conflicting versions"
            )
        result[normalized] = version
    return result


def _direct_pin(requirement: str) -> tuple[str, str]:
    name, separator, version = requirement.partition("==")
    assert separator and name and version and not any(
        marker in version for marker in ("<", ">", "~", "*", ";")
    ), f"direct dependency is not an exact pin: {requirement}"
    return _normalized(name.split("[", 1)[0]), version


def _assert_direct_pins(requirements: list[str], lock: dict[str, str]) -> None:
    for requirement in requirements:
        name, version = _direct_pin(requirement)
        assert lock[name] == version


def _official_install_sources() -> tuple[Path, ...]:
    return (
        ROOT / "run_demo.bat",
        ROOT / "run_demo.sh",
        ROOT / ".github" / "workflows" / "tests.yml",
        ROOT / "README.md",
        ROOT / "README.ru.md",
        ROOT / "SECURITY.md",
        ROOT / "CONTRIBUTING.md",
        *sorted((ROOT / "docs").rglob("*.md")),
    )


def _pip_install_lines(path: Path) -> list[str]:
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if "pip install" in line
    ]


def test_all_four_executable_dependency_graphs_are_exact_and_hash_locked():
    assert set(LOCKS) == {"runtime", "private", "dev", "build"}
    for lock in LOCKS.values():
        text = lock.read_text(encoding="utf-8")
        assert "C:\\" not in text
        assert "/Users/" not in text
        assert "file://" not in text
        assert "--index-url" not in text
        assert _locked_versions(lock)


def test_lock_profiles_cover_all_pyproject_direct_pins():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = config["project"]
    locked = {name: _locked_versions(path) for name, path in LOCKS.items()}

    for profile in ("runtime", "private", "dev"):
        _assert_direct_pins(project["dependencies"], locked[profile])
    _assert_direct_pins(project["optional-dependencies"]["private"], locked["private"])
    _assert_direct_pins(project["optional-dependencies"]["dev"], locked["dev"])
    _assert_direct_pins(config["dependency-groups"]["build"], locked["build"])


def test_shared_packages_have_one_version_across_all_lock_profiles():
    locked = {name: _locked_versions(path) for name, path in LOCKS.items()}
    all_names = set().union(*(profile.keys() for profile in locked.values()))

    for package in all_names:
        versions = {
            profile[package] for profile in locked.values() if package in profile
        }
        assert len(versions) == 1, f"{package} differs across lock profiles: {versions}"


def test_profiles_keep_runtime_private_dev_and_build_boundaries():
    locked = {name: _locked_versions(path) for name, path in LOCKS.items()}

    for name in ("pytest", "httpx2", "pip-audit"):
        assert name in locked["dev"]
        assert name not in locked["runtime"]
        assert name not in locked["private"]
        assert name not in locked["build"]

    for name in ("telethon", "pyaes"):
        assert name in locked["private"]
        assert name not in locked["runtime"]
        assert name not in locked["dev"]
        assert name not in locked["build"]

    assert set(locked["build"]) == {"packaging", "pip", "setuptools", "wheel"}


def test_launchers_and_ci_use_only_reviewed_install_recipes():
    windows = (ROOT / "run_demo.bat").read_text(encoding="utf-8")
    posix = (ROOT / "run_demo.sh").read_text(encoding="utf-8")
    workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(
        encoding="utf-8"
    )
    runtime_install = (
        "python -m pip install --only-binary=:all: --require-hashes "
        "-r requirements.txt"
    )
    dev_install = (
        "python -m pip install --only-binary=:all: --require-hashes "
        "-r requirements-dev.txt"
    )
    build_install = (
        "python -m pip install --only-binary=:all: --require-hashes "
        "-r requirements-build.txt"
    )
    private_install = (
        "python -m pip install --no-cache-dir --only-binary=:all: --no-binary=pyaes "
        "--no-build-isolation --require-hashes -r requirements-private.txt"
    )

    assert runtime_install in windows
    assert runtime_install in posix
    assert dev_install in workflow
    assert build_install in workflow
    assert private_install in workflow
    assert workflow.index(build_install) < workflow.index(private_install)


def test_every_documented_or_executable_lock_install_is_fail_closed():
    found_profiles: set[str] = set()
    for path in _official_install_sources():
        install_lines = _pip_install_lines(path)
        for line in install_lines:
            lock_match = re.search(r"-r\s+(requirements(?:-(\w+))?\.txt)\b", line)
            assert lock_match, f"unreviewed pip install path in {path}: {line}"
            lock_name, suffix = lock_match.groups()
            profile = suffix or "runtime"
            assert profile in LOCKS, f"unknown lock profile in {path}: {line}"
            assert lock_name == LOCKS[profile].name
            assert "--require-hashes" in line, f"hash bypass in {path}: {line}"
            assert "--only-binary=:all:" in line, (
                f"binary-policy bypass in {path}: {line}"
            )
            if profile == "private":
                assert "--no-cache-dir" in line
                assert "--no-binary=pyaes" in line
                assert "--no-build-isolation" in line
                build_line = next(
                    (
                        candidate
                        for candidate in install_lines
                        if "-r requirements-build.txt" in candidate
                    ),
                    None,
                )
                assert build_line is not None, (
                    f"private build bootstrap missing in {path}"
                )
                assert install_lines.index(build_line) < install_lines.index(line)
            else:
                assert "--no-binary" not in line
                assert "--no-build-isolation" not in line
            found_profiles.add(profile)

    assert found_profiles == set(LOCKS)


def test_ci_audits_all_reviewed_lock_profiles_in_one_fail_closed_run():
    workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(
        encoding="utf-8"
    )
    assert workflow.count("python -m pip_audit") == 1
    start = workflow.index("python -m pip_audit")
    end = workflow.find("\n      - ", start)
    audit = workflow[start:] if end == -1 else workflow[start:end]

    for flag in ("--strict", "--require-hashes", "--disable-pip"):
        assert flag in audit
    for lock in LOCKS.values():
        assert f"-r {lock.name}" in audit


def test_github_actions_are_exact_node24_releases_with_visible_versions():
    workflow = (ROOT / ".github" / "workflows" / "tests.yml").read_text(
        encoding="utf-8"
    )
    action_pattern = re.compile(
        r"^\s*-\s+uses:\s+([^@\s]+)@([0-9a-f]{40})\s+#\s+(\S+)\s*$",
        re.MULTILINE,
    )
    actions = Counter(action_pattern.findall(workflow))

    assert workflow.count("uses:") == sum(actions.values())
    assert actions == _EXPECTED_ACTIONS


def test_lock_regeneration_documents_all_profiles_and_binary_policy():
    guide = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    compile_lines = [
        line.strip()
        for line in guide.splitlines()
        if "python -m uv pip compile" in line
    ]
    assert len(compile_lines) == 4

    expected = {
        "requirements.txt": (),
        "requirements-private.txt": ("--extra private", "--no-binary=pyaes"),
        "requirements-dev.txt": ("--extra dev",),
        "requirements-build.txt": ("--group build",),
    }
    for output, profile_flags in expected.items():
        line = next(
            candidate for candidate in compile_lines if f"-o {output}" in candidate
        )
        for common_flag in (
            "--universal",
            "--generate-hashes",
            "--no-header",
            "--only-binary=:all:",
        ):
            assert common_flag in line
        for profile_flag in profile_flags:
            assert profile_flag in line

    assert "regenerate all four" in guide.lower()
    assert "requirements-build.txt" in guide


def test_declared_and_launcher_python_range_is_exactly_311_to_312():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]
    windows = (ROOT / "run_demo.bat").read_text(encoding="utf-8")
    posix = (ROOT / "run_demo.sh").read_text(encoding="utf-8")

    assert project["requires-python"] == ">=3.11,<3.13"
    assert "(3,11) <= sys.version_info[:2] < (3,13)" in windows
    assert "(3, 11) <= sys.version_info[:2] < (3, 13)" in posix
