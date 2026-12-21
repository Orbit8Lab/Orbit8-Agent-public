"""Every built-in template file must be in git, not just on disk.

`.gitignore` excludes job-layout folder names (10-received/, 20-work/…),
which are exactly the project skeleton's folders, so a local test run
passed while the merged package shipped 3 of its 11 files (#56).
"""
import shutil
import subprocess
from pathlib import Path

import pytest

from orbit8.template_library import builtin_dir


def test_builtin_template_files_are_not_ignored_by_git():
    if shutil.which("git") is None:
        pytest.skip("git not available")
    root = Path(__file__).resolve().parent.parent
    files = [p.relative_to(root).as_posix()
             for p in builtin_dir().rglob("*") if p.is_file()
             and "__pycache__" not in p.parts]
    result = subprocess.run(["git", "check-ignore", "--no-index", *files], cwd=root,
                            capture_output=True, text=True)
    if result.returncode not in (0, 1):
        pytest.skip("not a git checkout")
    assert result.stdout.strip() == "", "ignored by git:\n" + result.stdout
