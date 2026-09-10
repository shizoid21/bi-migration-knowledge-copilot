"""Static contracts for the cross-platform one-command launchers."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_windows_launcher_checks_candidates_before_creating_venv():
    script = (ROOT / "run_demo.bat").read_text(encoding="utf-8")

    version_check = 'py -%%V -c "import sys;'
    create_venv = "!PYTHON_EXE! !PYTHON_ARGS! -m venv .venv"
    assert version_check in script
    assert create_venv in script
    assert script.index(version_check) < script.index(create_venv)
    assert "EnableDelayedExpansion" in script
    assert "for %%V in (3.12 3.11)" in script
    assert "< (3,13)" in script
    assert 'rmdir /s /q ".venv" || exit /b 1' in script


def test_posix_launcher_checks_candidates_before_creating_venv():
    script = (ROOT / "run_demo.sh").read_text(encoding="utf-8")

    candidate_check = 'python_is_supported "$candidate"'
    create_venv = '"$python_cmd" -m venv .venv'
    assert candidate_check in script
    assert create_venv in script
    assert script.index(candidate_check) < script.index(create_venv)
    assert "python3.12 python3.11 python3 python" in script
    assert "< (3, 13)" in script
    assert 'rm -rf -- ".venv"' in script


def test_launchers_keep_loopback_only_runtime_and_rebuild_synthetic_db():
    windows = (ROOT / "run_demo.bat").read_text(encoding="utf-8")
    posix = (ROOT / "run_demo.sh").read_text(encoding="utf-8")

    for script in (windows, posix):
        assert "tools" in script and "build_sample_db.py" in script
        assert "--host 127.0.0.1" in script
        assert "--port 8000" in script


def test_launchers_install_the_runtime_lock_wheel_only_and_with_hashes():
    windows = (ROOT / "run_demo.bat").read_text(encoding="utf-8")
    posix = (ROOT / "run_demo.sh").read_text(encoding="utf-8")
    expected = (
        "python -m pip install --only-binary=:all: --require-hashes "
        "-r requirements.txt"
    )

    assert expected in windows
    assert expected in posix


def test_web_framework_is_fixed_and_dev_graph_excludes_private_intake():
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8")
    development_requirements = (ROOT / "requirements-dev.txt").read_text(
        encoding="utf-8"
    )
    private_requirements = (ROOT / "requirements-private.txt").read_text(
        encoding="utf-8"
    )

    assert "fastapi==0.141.1 \\\n" in requirements
    assert "starlette==1.6.0 \\\n" in requirements
    assert "httpx2==2.12.0" not in requirements
    assert "httpx2==2.12.0 \\\n" in development_requirements
    assert "pip-audit==2.10.1 \\\n" in development_requirements
    assert "telethon==" not in requirements
    assert "telethon==" not in development_requirements
    assert "telethon==1.44.0 \\\n" in private_requirements
