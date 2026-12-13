import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/validate-commit-messages.sh"


@pytest.mark.parametrize("subject,expected", [
    ("[feat] new feature", 0),
    ("Missing prefix", 1),
])
def test_new_branch_checks_only_commits_after_default_branch(tmp_path, subject, expected):
    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    git("commit", "--allow-empty", "-m", "Legacy subject")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("switch", "-c", "feature")
    git("commit", "--allow-empty", "-m", subject)

    result = subprocess.run(
        [str(SCRIPT)], cwd=tmp_path, check=False, capture_output=True, text=True,
        env={**os.environ, "BASE_SHA": "0" * 40, "HEAD_SHA": "HEAD",
             "DEFAULT_BRANCH_REF": "refs/remotes/origin/main"},
    )
    assert result.returncode == expected, result.stderr
    assert "Legacy subject" not in result.stderr
    if expected:
        assert subject in result.stderr
