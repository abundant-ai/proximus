# Check out the winning submission so grading and the end-of-run workspace
# capture see the submitted tree, not whatever the last turn left behind. The
# pre-restore HEAD is pinned under refs/proximus/end-state first so the
# kill-time committed state stays reachable in the repository. checkout -f
# rewrites TRACKED files only: untracked files survive the restore.
# Inputs as exec env vars: wd, winner. stdout contract: `restored`.
# Runs as root (see record_commit.sh).
cd "$wd" || { echo "workspace directory missing" >&2; exit 3; }
# Snapshot mode is chosen once, at setup (ensure_git.sh), and kept for the
# whole run, even if git appears later: see snapshot_store.py.
store="${snapshot_dir:-/tmp/proximus/snapshots}"
if [ -f "$store/mode" ] && [ -f "$store/snapshot_store.py" ]; then
    exec python3 "$store/snapshot_store.py" restore
fi
if ! command -v git >/dev/null 2>&1; then
    echo "git is not installed in the task image, and the snapshot store" \
        "in $store is missing (was it deleted?)" >&2
    exit 7
fi
git update-ref refs/proximus/end-state HEAD || true
git checkout -q -f "$winner" || { echo "checkout failed" >&2; exit 4; }
echo "restored"
