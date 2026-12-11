"""No personal data in the repo's committed files, and the facts file path comes from the environment.

The words to look for are personal themselves, so they live outside the repo: one per line in the file
named by MORROW_PRIVATE_WORDS, or else <MORROW_ROOT>/user/mcp/private-words.txt (Morrow's user/ folder
is git-ignored). Without that file the scan is skipped.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import morrow_mcp

REPO = Path(__file__).resolve().parent.parent


def _private_words():
    path = Path(os.environ.get("MORROW_PRIVATE_WORDS") or morrow_mcp.MORROW_ROOT / "user" / "mcp" / "private-words.txt")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]


@pytest.mark.skipif(shutil.which("git") is None or not (REPO / ".git").exists(), reason="needs the git checkout")
def test_no_personal_data_in_committed_files():
    words = _private_words()
    if not words:
        pytest.skip("no private word list (MORROW_PRIVATE_WORDS)")
    found = subprocess.run(["git", "grep", "-n", "-i", "-F"] + [arg for word in words for arg in ("-e", word)],
                           cwd=REPO, capture_output=True, text=True)
    assert found.returncode == 1, found.stdout  # 1: no match


def _facts_file(env):
    code = "from morrow_mcp import server; print(server.FACTS_FILE); print(str(server.FACTS_FILE) in server.INSTRUCTIONS)"
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    return out.stdout.split()


def test_facts_file_comes_from_morrow_facts_file(tmp_path):
    env = dict(os.environ, MORROW_FACTS_FILE=str(tmp_path / "facts.md"))
    assert _facts_file(env) == [str(tmp_path / "facts.md"), "True"]
    env.pop("MORROW_FACTS_FILE")
    assert _facts_file(env)[0] == "None"
