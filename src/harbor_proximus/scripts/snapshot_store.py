"""Submission store for task images without git.

The shell scripts use git when the image has it. When it does not,
ensure_git.sh writes this file into the snapshot directory and every later
script hands its work to it, so a task image never has to install git for
Proximus. A submission is then a tar snapshot of the workspace, named by the
sha256 of its content (64 hex characters, which the harness already accepts
as a commit id). The command line contract matches the git scripts: the same
env vars in (wd, commit, idx, winner, exclude_patterns), the same stdout
lines and exit codes out.

Usage: python3 snapshot_store.py init|record|match|restore
Runs as root. Standard library only, Python 3.8 or newer.
"""

import fnmatch
import hashlib
import os
import sys
import tarfile

STORE = os.path.dirname(os.path.abspath(__file__))
OBJECTS = os.path.join(STORE, "objects")
REFS = os.path.join(STORE, "refs")
EXCLUDES = os.path.join(STORE, "excludes")
SUBJECT = "Proximus submission snapshot"
# Harness runtime state and any repository metadata, never the agent's work
# (the git path keeps .timer in .git/info/exclude and git never tracks .git).
ALWAYS_EXCLUDED = ("/.timer/", ".git/")


def fail(message, code):
    print(message, file=sys.stderr)
    sys.exit(code)


def workdir():
    wd = os.environ.get("wd", "")
    if not wd or not os.path.isdir(wd):
        fail("workspace directory missing", 3)
    return wd


def load_patterns():
    patterns = list(ALWAYS_EXCLUDED)
    if os.path.exists(EXCLUDES):
        with open(EXCLUDES) as f:
            patterns += [p.strip() for p in f if p.strip()]
    return patterns


def excluded(rel, is_dir, patterns):
    """A close reading of gitwildmatch, enough for task artifact excludes:
    a pattern with a slash before its end is anchored at the workspace root,
    otherwise it matches any path component; a trailing slash matches
    directories only; '*' and '**' match within the anchored path."""
    name = rel.rsplit("/", 1)[-1]
    for pattern in patterns:
        if pattern.startswith("#"):
            continue
        dir_only = pattern.endswith("/")
        p = pattern.rstrip("/")
        if not p or (dir_only and not is_dir):
            continue
        if "/" in p:
            if fnmatch.fnmatchcase(rel, p.lstrip("/")):
                return True
        elif fnmatch.fnmatchcase(name, p):
            return True
    return False


def entries(wd, patterns):
    """Sorted (relative path, absolute path) of every file and symlink the
    snapshot keeps. Excluded directories are not entered."""
    out = []
    for root, dirs, files in os.walk(wd):
        base = os.path.relpath(root, wd)
        base = "" if base == "." else base + "/"
        kept = []
        for d in sorted(dirs):
            full = os.path.join(root, d)
            if os.path.islink(full):
                if not excluded(base + d, False, patterns):
                    out.append((base + d, full))
            elif not excluded(base + d, True, patterns):
                kept.append(d)
        dirs[:] = kept
        for f in files:
            if not excluded(base + f, False, patterns):
                out.append((base + f, os.path.join(root, f)))
    out.sort()
    return out


def tree_hash(items):
    """sha256 over paths, link targets, exec bits and file bytes: equal
    trees give equal ids, like a git tree id."""
    h = hashlib.sha256()
    for rel, full in items:
        h.update(rel.encode("utf-8", "surrogateescape") + b"\0")
        if os.path.islink(full):
            h.update(b"L" + os.readlink(full).encode("utf-8", "surrogateescape"))
        else:
            h.update(b"X" if os.stat(full).st_mode & 0o111 else b"F")
            with open(full, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
        h.update(b"\0")
    return h.hexdigest()


def write_tar(items, path):
    tmp = path + ".part"
    with tarfile.open(tmp, "w") as tar:
        for rel, full in items:
            tar.add(full, arcname=rel, recursive=False)
    os.replace(tmp, path)


def is_live_ref(commit):
    return commit in ("", "HEAD", "head")


def owner_of(path):
    st = os.stat(path)
    return st.st_uid, st.st_gid


def cmd_init():
    for d in (STORE, OBJECTS, REFS):
        os.makedirs(d, exist_ok=True)
    os.chmod(STORE, 0o700)
    with open(EXCLUDES, "w") as f:
        f.write(os.environ.get("exclude_patterns", "").strip() + "\n")
    workdir()
    print("initialized")


def cmd_record():
    wd = workdir()
    commit = os.environ.get("commit", "")
    idx = os.environ.get("idx", "")
    made = False
    if is_live_ref(commit):
        items = entries(wd, load_patterns())
        full = tree_hash(items)
        obj = os.path.join(OBJECTS, full + ".tar")
        if not os.path.exists(obj):
            try:
                write_tar(items, obj)
            except OSError as e:
                fail(f"could not snapshot the current workspace: {e}", 5)
            made = True
    else:
        full = commit.strip().lower()
        if len(full) < 64 and os.path.isdir(OBJECTS):
            # A unique prefix, the way git accepts a short hash.
            hits = [
                n[:-4]
                for n in os.listdir(OBJECTS)
                if n.endswith(".tar") and n.startswith(full)
            ]
            full = hits[0] if len(hits) == 1 else full
        if not os.path.exists(os.path.join(OBJECTS, full + ".tar")):
            fail(
                f"'{commit}' is not a commit in the workspace repository. "
                "Pass a valid commit hash, or omit commit to snapshot "
                "the current workspace.",
                6,
            )
    try:
        with open(os.path.join(REFS, str(int(idx))), "w") as f:
            f.write(full + "\n")
    except (OSError, ValueError):
        fail(f"could not pin submission {idx}", 5)
    print(f"subject={SUBJECT}")
    print(f"hash={full}")
    if made:
        print("committed=1")


def cmd_match():
    wd = workdir()
    winner = os.environ.get("winner", "")
    commit = os.environ.get("commit", "")
    if not os.path.exists(os.path.join(OBJECTS, winner + ".tar")):
        sys.exit(1)
    if is_live_ref(commit):
        current = tree_hash(entries(wd, load_patterns()))
        if current != winner:
            sys.exit(1)
    elif commit.strip().lower() != winner:
        sys.exit(1)
    print("matched")


def cmd_restore():
    """Make the workspace hold the winning snapshot. As with git checkout -f,
    excluded paths are left alone. Kept files that are not in the winner are
    removed, so the graded tree is exactly the submitted one. The pre-restore
    state is saved first as end-state.tar."""
    wd = workdir()
    winner = os.environ.get("winner", "")
    obj = os.path.join(OBJECTS, winner + ".tar")
    if not os.path.exists(obj):
        fail("checkout failed: unknown snapshot", 4)
    patterns = load_patterns()
    current = entries(wd, patterns)
    try:
        write_tar(current, os.path.join(STORE, "end-state.tar"))
    except OSError:
        pass
    with tarfile.open(obj) as tar:
        members = tar.getmembers()
        keep = {m.name for m in members}
        for rel, full in current:
            if rel not in keep:
                os.unlink(full)
        uid, gid = owner_of(wd)
        for m in members:
            target = os.path.join(wd, m.name)
            if os.path.islink(target) or (
                os.path.exists(target) and not os.path.isdir(target)
            ):
                os.unlink(target)
            m.uid, m.gid, m.uname, m.gname = uid, gid, "", ""
        try:
            tar.extractall(wd, members=members, filter="tar")
        except TypeError:  # Python without extraction filters
            tar.extractall(wd, members=members)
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
    commands[sys.argv[1]]()
