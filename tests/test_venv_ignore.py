"""Protect local virtualenv paths without relying on the developer's Git excludes."""
import os
import shutil
import subprocess
from pathlib import Path


def test_virtualenv_directories_and_symlinks_are_ignored(tmp_path):
    repo = tmp_path / "checkout"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", f"core.excludesFile={os.devnull}", *args], cwd=repo, text=True
        )

    git("init", "--quiet", "--template=")
    shutil.copyfile(Path(__file__).resolve().parents[1] / ".gitignore", repo / ".gitignore")
    target = tmp_path / "external"
    target.mkdir()
    nested = repo / "nested"
    nested.mkdir()
    for name in (".venv", "venv"):
        (repo / name).symlink_to(target, target_is_directory=True)
        (nested / name).mkdir()
        (nested / name / "pyvenv.cfg").touch()
    (repo / "venv_notes.txt").touch()
    visible = git("ls-files", "--others", "--exclude-standard").splitlines()
    assert visible == [".gitignore", "venv_notes.txt"]
