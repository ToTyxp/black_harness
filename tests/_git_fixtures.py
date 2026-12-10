"""Isolated Git repositories for contract and assembly tests."""

import atexit
from functools import cache
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], check=check, capture_output=True, text=True, timeout=30)


def commit(repo: Path, *args: str) -> str:
    git(repo, "commit", *args)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def _seed_repo(path: Path, files: tuple[tuple[str, str], ...]) -> str:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", "main", "--template=")
    with (path / ".git" / "config").open("a", encoding="utf-8") as config:
        config.write("[user]\n\tname = Smoke Tester\n\temail = smoke@example.com\n"
                     "[commit]\n\tgpgsign = false\n[maintenance]\n\tauto = false\n[gc]\n\tauto = 0\n")
    for rel, content in files:
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    git(path, "add", ".")
    return commit(path, "-m", "chore: initial commit")


@cache
def _repo_template(files: tuple[tuple[str, str], ...]) -> tuple[Path, str]:
    scratch = TemporaryDirectory(prefix="bbx10-git-")
    template = Path(scratch.name) / "repo"
    try:
        head = _seed_repo(template, files)
    except BaseException:
        scratch.cleanup()
        raise
    atexit.register(scratch.cleanup)
    return template, head


def init_repo(path: Path, files: dict[str, str] | None = None) -> str:
    """Create a mutable repo from a cached seed or commit existing source files in place."""
    seed = tuple((files or {"README.md": "# Target Repo\n"}).items())
    if path.exists() and any(path.iterdir()):
        return _seed_repo(path, seed)
    template, head = _repo_template(seed)
    shutil.copytree(template, path, dirs_exist_ok=True)
    return head
