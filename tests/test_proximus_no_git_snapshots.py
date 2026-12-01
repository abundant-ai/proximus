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
    assert subs._snapshot_mode is True
    assert (tmp_path / "snapshots" / "blobs").is_dir()
    assert not (tmp_path / "snapshots" / "snapshot_store.py").exists()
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
    assert (tmp_path / "snapshots" / "end-state").is_file()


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


def set_path(subs: Submissions, path: str) -> None:
    subs._environment._base_env["PATH"] = path  # type: ignore[attr-defined]


async def test_restore_handles_directory_file_and_symlink_swaps(tmp_path):
    repo, subs = make_store(tmp_path, "git")
    (repo / "foo").write_text("a file\n")
    (repo / "pkg").mkdir()
    (repo / "pkg" / "mod.py").write_text("x = 1\n")
    (repo / "method" / "run.py").chmod(0o755)
    await subs.ensure_git()
    good = await subs.submit("")
    # foo becomes a directory, pkg becomes a symlink, run.py loses +x.
    (repo / "foo").unlink()
    (repo / "foo").mkdir()
    (repo / "foo" / "inner.txt").write_text("later\n")
    shutil.rmtree(repo / "pkg")
    (repo / "elsewhere").mkdir()
    (repo / "pkg").symlink_to(repo / "elsewhere")
    (repo / "method" / "run.py").chmod(0o644)
    await subs.submit("")
    subs._submissions = [r for r in subs._submissions if r["hash"] == good.hash]
    assert await subs.restore_winner() is True
    assert (repo / "foo").read_text() == "a file\n"
    assert (repo / "pkg").is_dir() and not (repo / "pkg").is_symlink()
    assert (repo / "pkg" / "mod.py").read_text() == "x = 1\n"
    assert os.access(repo / "method" / "run.py", os.X_OK)
    # Empty directories are not tracked (as in git), so it stays, empty.
    assert not any((repo / "elsewhere").iterdir())
    assert await subs.matches_winner("", good.hash) is True


async def test_fifos_and_sockets_are_skipped(tmp_path):
    import socket

    repo, subs = make_store(tmp_path, "git")
    await subs.ensure_git()
    first = await subs.submit("")
    os.mkfifo(repo / "pipe")
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(repo / "s.sock"))
    try:
        assert await subs.matches_winner("", first.hash) is True
        again = await subs.submit("")
        assert again.hash == first.hash
    finally:
        sock.close()


async def test_gitwildmatch_patterns(tmp_path):
    repo, subs = make_store(
        tmp_path, "git", excludes=["**/node_modules", "data/*.bin", "/top.log"]
    )
    await subs.ensure_git()
    first = await subs.submit("")
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "x.js").write_text("1\n")
    (repo / "data").mkdir()
    (repo / "data" / "a.bin").write_text("1\n")
    (repo / "top.log").write_text("1\n")
    assert await subs.matches_winner("", first.hash) is True
    # '*' stops at '/', and an anchored pattern does not match deeper paths.
    (repo / "data" / "sub").mkdir()
    (repo / "data" / "sub" / "b.bin").write_text("1\n")
    assert await subs.matches_winner("", first.hash) is False
    (repo / "data" / "sub" / "b.bin").unlink()
    (repo / "method" / "top.log").write_text("1\n")
    assert await subs.matches_winner("", first.hash) is False


async def test_file_boundaries_change_the_hash(tmp_path):
    repo, subs = make_store(tmp_path, "git")
    (repo / "method" / "run.py").unlink()
    (repo / "a").write_text("xy")
    await subs.ensure_git()
    one = await subs.submit("")
    (repo / "a").write_text("x")
    (repo / "b").write_text("y")
    two = await subs.submit("")
    assert one.hash != two.hash


async def test_mode_is_fixed_at_setup_even_if_git_appears(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("requires git on PATH")
    repo, subs = make_store(tmp_path, "git")
    await subs.ensure_git()
    set_path(subs, os.environ["PATH"])  # the agent installs git mid-run
    first = await subs.submit("")
    assert len(first.hash) == 64 and not (repo / ".git").exists()
    (repo / "method" / "run.py").write_text("print('v2')\n")
    assert await subs.restore_winner() is True
    assert (repo / "method" / "run.py").read_text() == "print('v1')\n"


async def test_deleted_store_fails_with_a_clear_message(tmp_path):
    _, subs = make_store(tmp_path, "git")
    await subs.ensure_git()
    shutil.rmtree(tmp_path / "snapshots")
    with pytest.raises(SubmissionError, match="snapshot store"):
        await subs.submit("")


async def test_repeat_submissions_store_each_file_once(tmp_path):
    repo, subs = make_store(tmp_path, "git")
    (repo / "data.bin").write_bytes(os.urandom(1 << 20))
    await subs.ensure_git()
    await subs.submit("")
    for i in range(3):
        (repo / "method" / "run.py").write_text(f"print({i})\n")
        await subs.submit("")
    blobs = tmp_path / "snapshots" / "blobs"
    sizes = sorted(p.stat().st_size for p in blobs.iterdir())
    assert sizes.count(1 << 20) == 1


async def test_planted_store_code_is_never_run(tmp_path):
    """On an image WITH git, a store the agent prepares must be ignored."""
    if shutil.which("git") is None:
        pytest.skip("requires git on PATH")
    repo, subs = make_store(tmp_path)
    store = tmp_path / "snapshots"
    store.mkdir()
    (store / "mode").write_text("snapshot\n")
    pwned = tmp_path / "pwned"
    (store / "snapshot_store.py").write_text(f"open({str(pwned)!r}, 'w').write('x')\n")
    subs._environment._base_env["GIT_CONFIG_NOSYSTEM"] = "1"  # type: ignore[attr-defined]
    await subs.ensure_git()
    assert subs._snapshot_mode is False
    first = await subs.submit("")
    assert len(first.hash) == 40 and (repo / ".git").is_dir()
    assert not pwned.exists()


async def test_same_size_rewrite_with_old_mtime_is_seen(tmp_path):
    repo, subs = make_store(tmp_path, "git")
    f = repo / "method" / "data.txt"
    f.write_text("AAAA")
    old = os.stat(f).st_mtime - 3600
    os.utime(f, (old, old))
    await subs.ensure_git()
    first = await subs.submit("")
    f.write_text("BBBB")
    os.utime(f, (old, old))  # same size, same mtime: only ctime moves
    assert await subs.matches_winner("", first.hash) is False
    second = await subs.submit("")
    assert second.hash != first.hash


async def test_restore_with_missing_content_changes_nothing(tmp_path):
    repo, subs = make_store(tmp_path, "git")
    (repo / "method" / "helper.py").write_text("x = 1\n")
    await subs.ensure_git()
    good = await subs.submit("")
    (repo / "method" / "run.py").write_text("print('later')\n")
    (repo / "method" / "extra.py").write_text("y = 2\n")
    for blob in (tmp_path / "snapshots" / "blobs").iterdir():
        if blob.read_text() == "x = 1\n":
            blob.unlink()
    assert subs.winner_hash() == good.hash
    assert await subs.restore_winner() is False
    assert (repo / "method" / "run.py").read_text() == "print('later')\n"
    assert (repo / "method" / "extra.py").exists()


async def test_modules_planted_in_the_workspace_are_not_imported(tmp_path):
    repo, subs = make_store(tmp_path, "git")
    pwned = tmp_path / "pwned"
    for name in ("hashlib", "json", "stat"):
        (repo / f"{name}.py").write_text(f"open({str(pwned)!r}, 'w').write('x')\n")
    subs._environment._base_env["PYTHONPATH"] = str(repo)  # type: ignore[attr-defined]
    await subs.ensure_git()
    first = await subs.submit("")
    assert await subs.matches_winner("", first.hash) is True
    assert await subs.restore_winner() is True
    assert not pwned.exists()
