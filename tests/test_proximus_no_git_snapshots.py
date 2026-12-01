"""Submissions on a task image WITHOUT git: the harness scripts fall back to
the tar snapshot store (snapshot_store.py). Runs the real scripts with bash
and a PATH that hides git, the way such a sandbox would."""

import logging
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from harbor.environments.base import ExecResult

from harbor_proximus.submissions import SubmissionError, Submissions

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(
        shutil.which("bash") is None or shutil.which("python3") is None,
        reason="requires bash and python3 on PATH",
    ),
]

logger = logging.getLogger(__name__)


def path_without(tmp_path: Path, *hidden: str) -> str:
    """A PATH holding every command on the real PATH except ``hidden``."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for d in os.environ["PATH"].split(os.pathsep):
        if not os.path.isdir(d):
            continue
        for name in os.listdir(d):
            src = os.path.join(d, name)
            dst = bin_dir / name
            if name in hidden or dst.exists() or not os.access(src, os.X_OK):
                continue
            dst.symlink_to(src)
    return str(bin_dir)


class LocalEnv:
    """Runs harness scripts for real: inputs as exec env vars."""

    def __init__(self, base_env: dict[str, str]):
        self._base_env = base_env

    async def exec(self, command, cwd=None, env=None, timeout_sec=None, user=None):
        result = subprocess.run(
            ["bash", "-c", command],
            capture_output=True,
            text=True,
            env={**self._base_env, **(env or {})},
            cwd=cwd,
            timeout=timeout_sec,
        )
        return ExecResult(
            stdout=result.stdout, stderr=result.stderr, return_code=result.returncode
        )


def make_store(tmp_path: Path, *hidden: str, excludes=None):
    repo = tmp_path / "app"
    (repo / "method").mkdir(parents=True)
    (repo / "method" / "run.py").write_text("print('v1')\n")
    env = {
        "PATH": path_without(tmp_path, *hidden),
        "HOME": str(tmp_path),
        "snapshot_dir": str(tmp_path / "snapshots"),
    }
    subs = Submissions(
        tmp_path / "logs",
        LocalEnv(env),  # type: ignore[arg-type]
        workdir=str(repo),
        elapsed_sec=lambda: 0.0,
        logger=logger,
        git_excludes=excludes,
    )
    return repo, subs


async def test_setup_without_git_uses_the_snapshot_store(tmp_path):
    repo, subs = make_store(tmp_path, "git")
    await subs.ensure_git()
    assert (tmp_path / "snapshots" / "snapshot_store.py").is_file()
    assert not (repo / ".git").exists()


async def test_setup_fails_without_git_and_python(tmp_path):
    _, subs = make_store(tmp_path, "git", "python3")
    with pytest.raises(RuntimeError, match="git is not installed"):
        await subs.ensure_git()


async def test_submit_match_and_reuse_without_git(tmp_path):
    repo, subs = make_store(tmp_path, "git")
    await subs.ensure_git()
    first = await subs.submit("")
    assert len(first.hash) == 64 and first.harness_committed
    assert subs.winner_hash() == first.hash
    again = await subs.submit("")
    assert again.hash == first.hash and not again.harness_committed
    assert await subs.matches_winner("", first.hash) is True
    (repo / "method" / "run.py").write_text("print('v2')\n")
    assert await subs.matches_winner("", first.hash) is False
    second = await subs.submit("")
    assert second.hash != first.hash
    explicit = await subs.submit(first.hash[:12])
    assert explicit.hash == first.hash
    assert await subs.matches_winner(first.hash, first.hash) is True
    with pytest.raises(SubmissionError, match="not a commit"):
        await subs.submit("deadbeef")


async def test_restore_puts_back_exactly_the_winner(tmp_path):
    repo, subs = make_store(tmp_path, "git", excludes=["cache/"])
    (repo / "method" / "helper.py").write_text("x = 1\n")
    (repo / "cache").mkdir()
    (repo / "cache" / "big.bin").write_text("checkpoint\n")
    await subs.ensure_git()
    good = await subs.submit("")
    # Later work breaks the method, adds and removes files.
    (repo / "method" / "run.py").write_text("raise SystemExit(1)\n")
    (repo / "method" / "helper.py").unlink()
    (repo / "method" / "stray.py").write_text("junk\n")
    (repo / "cache" / "big.bin").write_text("newer checkpoint\n")
    assert subs.winner_hash() == good.hash
    assert await subs.restore_winner() is True
    assert (repo / "method" / "run.py").read_text() == "print('v1')\n"
    assert (repo / "method" / "helper.py").read_text() == "x = 1\n"
    assert not (repo / "method" / "stray.py").exists()
    # Excluded paths are neither snapshotted nor touched by the restore.
    assert (repo / "cache" / "big.bin").read_text() == "newer checkpoint\n"
    assert (tmp_path / "snapshots" / "end-state.tar").is_file()


async def test_excluded_paths_do_not_change_the_hash(tmp_path):
    repo, subs = make_store(tmp_path, "git", excludes=["cache/", "*.ckpt"])
    await subs.ensure_git()
    first = await subs.submit("")
    (repo / "cache").mkdir()
    (repo / "cache" / "x").write_text("1\n")
    (repo / "model.ckpt").write_text("w\n")
    (repo / ".timer").mkdir()
    (repo / ".timer" / "left").write_text("100\n")
    assert await subs.matches_winner("", first.hash) is True
