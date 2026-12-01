"""Submission store for task images without git.

The shell scripts use git when the image has it at setup. When it does not,
ensure_git.sh runs this program's ``init`` and the harness remembers that
choice: every later script is called with ``submission_mode=snapshot`` and
this source in ``snapshot_helper``, and runs it with ``python3 -I -c`` (isolated: the workspace and PYTHON* variables never reach the import path). Nothing
is ever executed from the sandbox's disk, so the agent cannot plant code
that runs as root, and installing git mid-run does not switch paths. A task
image therefore never has to install git for Proximus.

The store lives in ``snapshot_dir`` (default /var/lib/proximus/snapshots).
When running as root, the store and its parent must be real directories
owned by root and not writable by others, or every command refuses to run.

A submission is a manifest of the workspace's regular files and symlinks,
named by the sha256 of that manifest (64 hex characters, which the harness
already accepts as a commit id). File contents are stored once each under
their own sha256 (``blobs/``), so repeated submissions only store what
changed, and a stat cache skips re-reading files whose size, mtime, inode and
mode are unchanged. The contract matches the git scripts: the same env vars
in (wd, commit, idx, winner, exclude_patterns), the same stdout lines and
exit codes out.

Semantics that differ from the git path, on purpose:
- Restore makes the kept part of the workspace exactly the submitted tree:
  kept files that are not in the winner are removed (git checkout -f would
  leave untracked files). Excluded paths are left alone, except inside a
  directory that the winner replaces with a file.
- Only regular files and symlinks are kept, like git. FIFOs, sockets and
  device files are skipped. Empty directories are not recorded.

Usage: python3 -I -c "$snapshot_helper" init|record|match|restore
Runs as root. Standard library only, Python 3.6 or newer.
"""

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import time

STORE = os.environ.get("snapshot_dir") or "/var/lib/proximus/snapshots"
BLOBS = os.path.join(STORE, "blobs")
TREES = os.path.join(STORE, "trees")
REFS = os.path.join(STORE, "refs")
EXCLUDES = os.path.join(STORE, "excludes")
STATCACHE = os.path.join(STORE, "statcache.json")
SUBJECT = "Proximus submission snapshot"
# Harness runtime state and any repository metadata, never the agent's work
# (the git path keeps .timer in .git/info/exclude and git never tracks .git).
ALWAYS_EXCLUDED = ["/.timer/", ".git/"]
CHUNK = 1 << 20
RACY_NS = 3 * 10**9


def fail(message, code):
    print(message, file=sys.stderr)
    sys.exit(code)


def check_store():
    """Refuse a store that the agent could have prepared: when running as
    root, the store and its parent must be real root-owned directories that
    no one else can write."""
    if not os.path.isdir(STORE):
        fail("the snapshot store in %s is missing (was it deleted?)" % STORE, 7)
    if os.geteuid() != 0:
        return
    for path in (os.path.dirname(STORE), STORE):
        st = os.lstat(path)
        if (
            stat.S_ISLNK(st.st_mode)
            or not stat.S_ISDIR(st.st_mode)
            or st.st_uid != 0
            or st.st_mode & 0o022
        ):
            fail("the snapshot store in %s is not safe to use" % STORE, 7)


def workdir():
    wd = os.environ.get("wd", "")
    if not wd or not os.path.isdir(wd):
        fail("workspace directory missing", 3)
    return os.path.realpath(wd)


def atomic_write(path, data):
    tmp = "%s.part-%d" % (path, os.getpid())
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


# ---------------------------------------------------------------- excludes


def compile_pattern(pattern):
    """gitwildmatch subset: '#' comments, '!' negation is not supported (such
    lines are ignored), a trailing '/' matches directories only, a slash
    before the end anchors the pattern at the root, '*' and '?' stay within
    one path component and '**' crosses components. Returns (regex,
    dir_only) or None."""
    pattern = pattern.strip()
    if not pattern or pattern.startswith("#") or pattern.startswith("!"):
        return None
    dir_only = pattern.endswith("/")
    p = pattern.rstrip("/")
    anchored = "/" in p
    p = p.lstrip("/")
    if not p:
        return None
    out = []
    i = 0
    while i < len(p):
        if p.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif p.startswith("/**", i) and i + 3 == len(p):
            out.append("/.*")
            i += 3
        elif p.startswith("**", i):
            out.append(".*")
            i += 2
        elif p[i] == "*":
            out.append("[^/]*")
            i += 1
        elif p[i] == "?":
            out.append("[^/]")
            i += 1
        elif p[i] == "[":
            j = p.find("]", i + 1)
            if j == -1:
                out.append(re.escape(p[i]))
                i += 1
            else:
                body = p[i + 1 : j].replace("\\", "\\\\")
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body + "]")
                i = j + 1
        else:
            out.append(re.escape(p[i]))
            i += 1
    body = "".join(out)
    prefix = "" if anchored else "(?:.*/)?"
    return re.compile("^" + prefix + body + "$"), dir_only


def load_patterns():
    lines = list(ALWAYS_EXCLUDED)
    if os.path.exists(EXCLUDES):
        with open(EXCLUDES) as f:
            lines += f.read().splitlines()
    return [c for c in (compile_pattern(p) for p in lines) if c]


def excluded(rel, is_dir, patterns):
    for regex, dir_only in patterns:
        if dir_only and not is_dir:
            continue
        if regex.match(rel):
            return True
    return False


# ---------------------------------------------------------------- snapshot


def walk(wd, patterns):
    """Sorted (rel, absolute, lstat) of every kept regular file and symlink.
    Excluded directories are not entered and symlinks are never followed."""
    out = []
    for root, dirs, files in os.walk(wd):
        base = os.path.relpath(root, wd)
        base = "" if base == "." else base + "/"
        kept = []
        for name in sorted(dirs) + sorted(files):
            full = os.path.join(root, name)
            rel = base + name
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                if not excluded(rel, True, patterns):
                    kept.append(name)
            elif stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
                if not excluded(rel, False, patterns):
                    out.append((rel, full, st))
        dirs[:] = kept
    out.sort(key=lambda e: e[0])
    return out


def store_blob(full):
    """Copy a file into blobs/ while hashing it (one read); returns sha256."""
    h = hashlib.sha256()
    tmp = os.path.join(BLOBS, ".incoming-%d" % os.getpid())
    with open(full, "rb") as src, open(tmp, "wb") as dst:
        for chunk in iter(lambda: src.read(CHUNK), b""):
            h.update(chunk)
            dst.write(chunk)
    digest = h.hexdigest()
    dest = os.path.join(BLOBS, digest)
    if os.path.exists(dest):
        os.unlink(tmp)
    else:
        os.replace(tmp, dest)
    return digest


def load_statcache():
    try:
        with open(STATCACHE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def snapshot(wd):
    """Store the live tree; returns (tree id, newly stored?)."""
    patterns = load_patterns()
    cache = load_statcache()
    new_cache = {}
    now = time.time_ns() if hasattr(time, "time_ns") else int(time.time() * 1e9)
    entries = []
    for rel, full, st in walk(wd, patterns):
        if stat.S_ISLNK(st.st_mode):
            entries.append([rel, "link", 0, os.readlink(full)])
            continue
        key = [st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, st.st_mode]
        hit = cache.get(rel)
        if hit and hit[:5] == key and os.path.exists(os.path.join(BLOBS, hit[5])):
            digest = hit[5]
        else:
            try:
                digest = store_blob(full)
            except OSError:
                continue  # unreadable or vanished mid-walk: git would skip it too
        # Like git's racy-clean rule: a file changed within the last few
        # seconds may change again without a visible timestamp change.
        if now - st.st_mtime_ns > RACY_NS and now - st.st_ctime_ns > RACY_NS:
            new_cache[rel] = key + [digest]
        entries.append([rel, "file", stat.S_IMODE(st.st_mode), digest])
    manifest = json.dumps(entries, separators=(",", ":"), sort_keys=True).encode(
        "utf-8", "surrogateescape"
    )
    tree = hashlib.sha256(manifest).hexdigest()
    path = os.path.join(TREES, tree)
    made = not os.path.exists(path)
    if made:
        atomic_write(path, manifest)
    atomic_write(STATCACHE, json.dumps(new_cache).encode("utf-8", "surrogateescape"))
    return tree, made


def resolve(ref):
    """A full tree id, or a unique prefix of one (like a short git hash)."""
    ref = ref.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{4,64}", ref) or not os.path.isdir(TREES):
        return None
    if os.path.exists(os.path.join(TREES, ref)):
        return ref
    hits = [n for n in os.listdir(TREES) if n.startswith(ref)]
    return hits[0] if len(hits) == 1 else None


def is_live_ref(commit):
    return commit.strip() in ("", "HEAD", "head")


# ---------------------------------------------------------------- commands


def cmd_init():
    os.makedirs(os.path.dirname(STORE), mode=0o755, exist_ok=True)
    os.makedirs(STORE, mode=0o700, exist_ok=True)
    os.chmod(STORE, 0o700)
    check_store()
    for d in (BLOBS, TREES, REFS):
        os.makedirs(d, exist_ok=True)
    patterns = os.environ.get("exclude_patterns", "").strip()
    atomic_write(EXCLUDES, (patterns + "\n").encode())
    workdir()
    print("snapshot")


def cmd_record():
    wd = workdir()
    commit = os.environ.get("commit", "")
    idx = os.environ.get("idx", "")
    made = False
    if is_live_ref(commit):
        try:
            full, made = snapshot(wd)
        except OSError as e:
            fail("could not snapshot the current workspace: %s" % e, 5)
    else:
        full = resolve(commit)
        if full is None:
            fail(
                "'%s' is not a commit in the workspace repository. Pass a valid "
                "commit hash, or omit commit to snapshot the current workspace."
                % commit,
                6,
            )
    try:
        atomic_write(os.path.join(REFS, str(int(idx))), (full + "\n").encode())
    except (OSError, ValueError):
        fail("could not pin submission %s" % idx, 5)
    print("subject=" + SUBJECT)
    print("hash=" + full)
    if made:
        print("committed=1")


def cmd_match():
    wd = workdir()
    winner = os.environ.get("winner", "")
    commit = os.environ.get("commit", "")
    if resolve(winner) != winner:
        sys.exit(1)
    if is_live_ref(commit):
        current, _ = snapshot(wd)
        if current != winner:
            sys.exit(1)
    elif resolve(commit) != winner:
        sys.exit(1)
    print("matched")


def safe_rel(rel):
    parts = rel.split("/")
    return (
        bool(rel)
        and not rel.startswith("/")
        and all(p not in ("", ".", "..") for p in parts)
    )


def chown(path, owner):
    if os.geteuid() == 0:
        try:
            os.lchown(path, *owner)
        except OSError:
            pass


def make_parents(wd, rel, owner):
    """Create the parent directories of rel as real directories, replacing a
    file or symlink in the way, and give new ones the workspace owner."""
    cur = wd
    for part in rel.split("/")[:-1]:
        cur = os.path.join(cur, part)
        if os.path.islink(cur) or (os.path.exists(cur) and not os.path.isdir(cur)):
            os.unlink(cur)
        if not os.path.exists(cur):
            os.mkdir(cur)
            chown(cur, owner)


def remove_path(path):
    if os.path.islink(path) or not os.path.isdir(path):
        os.unlink(path)
    else:
        shutil.rmtree(path)


def prune_empty_dirs(wd, dirs):
    """Remove directories left empty by the restore, deepest first."""
    for d in sorted(dirs, key=lambda p: -p.count("/")):
        while d:
            full = os.path.join(wd, d)
            if os.path.islink(full) or not os.path.isdir(full):
                break
            try:
                os.rmdir(full)  # only succeeds when empty
            except OSError:
                break
            d = d.rsplit("/", 1)[0] if "/" in d else ""


def cmd_restore():
    """Make the kept part of the workspace exactly the winning tree. Every
    write goes through validated relative paths whose parents are real
    directories, so nothing is written outside the workspace. The
    pre-restore state is recorded first as the tree named in end-state."""
    wd = workdir()
    winner = resolve(os.environ.get("winner", ""))
    if winner is None:
        fail("checkout failed: unknown snapshot", 4)
    with open(os.path.join(TREES, winner), "rb") as f:
        entries = json.loads(f.read().decode("utf-8", "surrogateescape"))
    if not all(safe_rel(e[0]) for e in entries):
        fail("checkout failed: snapshot holds an unsafe path", 4)
    missing = [
        e[0]
        for e in entries
        if e[1] == "file" and not os.path.isfile(os.path.join(BLOBS, e[3]))
    ]
    if missing:
        fail("checkout failed: stored content missing for %s" % missing[0], 4)
    try:
        end_state, _ = snapshot(wd)
        atomic_write(os.path.join(STORE, "end-state"), (end_state + "\n").encode())
    except OSError:
        pass
    st = os.stat(wd)
    owner = (st.st_uid, st.st_gid)
    wanted = {e[0] for e in entries}
    touched = set()
    for rel, _full, _st in walk(wd, load_patterns()):
        if rel not in wanted:
            os.unlink(os.path.join(wd, rel))
            if "/" in rel:
                touched.add(rel.rsplit("/", 1)[0])
    for rel, kind, mode, value in entries:
        make_parents(wd, rel, owner)
        target = os.path.join(wd, rel)
        tmp = target + ".proximus-restore"
        if os.path.lexists(tmp):
            remove_path(tmp)
        # The new content is complete on disk before the old path goes away.
        if kind == "link":
            os.symlink(value, tmp)
        else:
            shutil.copyfile(os.path.join(BLOBS, value), tmp)
            os.chmod(tmp, mode)
        if os.path.isdir(target) and not os.path.islink(target):
            shutil.rmtree(target)
        os.replace(tmp, target)
        chown(target, owner)
    prune_empty_dirs(wd, touched)
    print("restored")


if __name__ == "__main__":
    commands = {
        "init": cmd_init,
        "record": cmd_record,
        "match": cmd_match,
        "restore": cmd_restore,
    }
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        fail("usage: snapshot_store.py init|record|match|restore", 2)
    if sys.argv[1] != "init":
        check_store()
    commands[sys.argv[1]]()
