import subprocess
from pathlib import Path

from secret_scan import scan_secrets

PREFIX = "sk-ant" + "-"


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init")
    (tmp_path / ".gitignore").write_text(".env\n", encoding="utf-8")
    (tmp_path / "ok.py").write_text("print('hello')\n", encoding="utf-8")
    _git(tmp_path, "add", ".gitignore", "ok.py")
    return tmp_path


def test_gitignored_env_is_skipped_and_values_are_not_in_the_report(tmp_path):
    root = _repo(tmp_path)
    secret = PREFIX + "this-value-must-not-be-reported"
    (root / ".env").write_text(f"ANTHROPIC_API_KEY={secret}\n", encoding="utf-8")
    found = scan_secrets(root, markers=(PREFIX,))
    assert found == []
    report = "\n".join(found)
    assert secret not in report
    assert PREFIX not in report


def test_tracked_secret_is_reported_as_path_and_line_only(tmp_path):
    root = _repo(tmp_path)
    secret = PREFIX + "this-value-must-not-be-reported"
    (root / "secret.py").write_text(f"safe = 1\nTOKEN = '{secret}'\n", encoding="utf-8")
    _git(root, "add", "secret.py")
    found = scan_secrets(root, markers=(PREFIX,))
    assert found == ["secret.py:2"]
    assert secret not in found[0]
    assert "TOKEN" not in found[0]
