# Salvaging and removing checkouts, and measuring the result

Quote every path, and work from a saved list of checkouts rather than a glob.

Open the machine notes linked in the `devcluster cleanup` brief. They name any
repository with a scheduled worktree remover and where it keeps recovery bundles.
Leave the linked worktrees it owns, including their build caches and recovery copies,
to that remover. Look in its local salvage folder as well as the remote salvage
branches when recovering a checkout. Apply the rules below to copies outside its scope.

## Delete first what has nothing unsaved

A dead checkout has nothing unsaved when all of these are true:

- `git status --porcelain` is empty;
- `git rev-list --count HEAD --not --remotes` prints `0` after a pruning fetch;
- it has no nested repository with its own unsaved work.

A standalone clone, which is not a linked worktree, also needs no local branch and no stash that the remote lacks. Remove these checkouts right away: they free most of the space and need no backup. Then salvage the others in a batch.

To tell a linked worktree from a standalone clone, run `git -C "$wt" rev-parse --path-format=absolute --git-common-dir`. A linked worktree reports its primary repository's `.git` and appears in that repository's `git worktree list --porcelain`. Linked worktrees share branches and stashes with their primary repository. A standalone clone keeps its own.

## Salvage unsaved work

Build the commit with Git's plumbing, through a copy of the checkout's index, so the task's own branch, its staging area and its hooks are all left alone. If the push fails and the checkout stays, nothing in it has changed:

```sh
name="salvage/$(basename "$(dirname "$wt")")-$(basename "$wt")-$(date +%Y%m%d)"
git -C "$wt" fetch --prune --quiet origin
idx="$(mktemp -d)/index"
cp "$(git -C "$wt" rev-parse --path-format=absolute --git-path index)" "$idx" 2>/dev/null || true   # none yet is fine
export GIT_INDEX_FILE="$idx"                              # every git command below uses the copy
commit=""
if git -C "$wt" add -A -- . ':(exclude)<nested-repo-path>'; then   # .gitignore keeps ignored files out
  git -C "$wt" diff --cached --stat HEAD 2>/dev/null || git -C "$wt" ls-files | head -100   # look before anything leaves the machine
  tree=$(git -C "$wt" write-tree) && commit=$(git -C "$wt" commit-tree "$tree" -p HEAD -m "salvage: unsaved work from $wt [skip ci]") || commit=""
else
  echo "add failed, so nothing is saved: keep $wt this run"   # an unreadable file, say; the edits are still only here
fi
# no commits yet (HEAD doesn't resolve): leave out -p HEAD to make a root commit
# clean, with unpushed commits: commit=$(git -C "$wt" commit-tree "$(git -C "$wt" rev-parse 'HEAD^{tree}')" -p HEAD -m "salvage: unpushed commits from $wt [skip ci]")
[ -n "$commit" ] && git -C "$wt" push --no-verify origin "$commit:refs/heads/$name"      # an empty id would delete the branch instead
[ -n "$commit" ] && [ "$(git -C "$wt" ls-remote origin "refs/heads/$name" | cut -f1)" = "$commit" ] && echo saved
unset GIT_INDEX_FILE
```

The checkout can go only when the last line prints `saved`. An empty `$commit`, a failed `add`, a rejected push or an `ls-remote` that doesn't match means nothing was saved. Every pushed salvage head carries `[skip ci]` in its message, because a salvage branch never needs CI. One cleanup's pushes without it once started 475 CI jobs.

Before pushing, read that file list. Take credentials and large generated files (APKs, videos, archives, model files) out with `git -C "$wt" rm -r --cached --quiet -- <path>` while `GIT_INDEX_FILE` is still set, then build the tree again. Those files go with the checkout. If a push is rejected for a secret or a file's size, unstage the file it names and build the commit again.

For a standalone clone, also push each local branch the remote lacks and each stash, wrapped the same way. Give them names that can't collide with `$name`:

```sh
tip=$(git -C "$wt" rev-parse "refs/heads/$branch")   # or "stash@{$n}"
c=$(git -C "$wt" commit-tree "$(git -C "$wt" rev-parse "$tip^{tree}")" -p "$tip" -m "salvage: $branch from $wt [skip ci]")
git -C "$wt" push --no-verify origin "$c:refs/heads/$name-$branch"   # or $name-stash-$n
```

Nested repositories and submodules with their own unsaved work get the same salvage inside each one, against its own remote. Find them by looking for `.git` below the top level, because a nested clone that the parent ignores never shows up in `status`:

```sh
find "$wt" -maxdepth 6 \( -path "$wt/.git" -o -name node_modules -o -name target -o -name .venv \) -prune -o -name .git -print
```

Don't commit onto, push to or rewrite the task's own branch, which may back an open PR, and don't delete branches.

## Work with no remote

A checkout whose origin is a bundle or a local path, a repository with no origin, and a source folder with no Git at all may still hold small, irreplaceable source or unique local commits. Use a local salvage repository only for that — never for generated media, renders, build output, QA captures, or task records that already live in Git or another system.

On a Mac whose Time Machine backups are healthy and current ([time-machine.md](time-machine.md)), skip local bare-repo archiving for abandoned non-Git task output altogether; only salvage genuine unique local Git commits that exist nowhere else (pushing them to a primary repository's `refs/salvage/<name>` when one exists, or to one shared `~/.local/share/disk-cleanup/salvage.git`).

Never create `salvage.git` or `records.git` inside `$DEVCLUSTER_CLEANUP_RUN`, never register cleanup's own salvage repositories in `devcluster keep`, and never bump folder timestamps to prevent run-folder pruning. Keep any local salvage repository small and source-only:

```sh
salvage_repo=~/.local/share/disk-cleanup/salvage.git
[ -d "$salvage_repo" ] || git init --bare --quiet "$salvage_repo"
ref="refs/salvage/$(basename "$wt")-$(date +%Y%m%d)"
# a checkout with Git but no remote: build $commit as above, then
[ -n "$commit" ] && git -C "$wt" push --quiet --no-verify "$salvage_repo" "$commit:$ref/work" "refs/heads/*:$ref/heads/*"   # the work and its local branches; stashes as above
[ -n "$commit" ] && [ "$(git --git-dir="$salvage_repo" rev-parse --verify --quiet "$ref/work")" = "$commit" ] && echo saved
```

The work goes under `$ref/work` and the branches under `$ref/heads/`, because a ref can't also be a folder of refs.

When the same project has a primary checkout on this machine, pushing to it works too: `git -C "$wt" push --no-verify "$primary" "$commit:refs/salvage/<name>"`.

On an unbacked-up machine, commit an abandoned source folder with no Git at all straight from its source files, through a private index, so nothing in the folder changes. The index must be a path that doesn't exist yet, because Git rejects an empty file:

```sh
idx="$(mktemp -d)/index"
G() { GIT_INDEX_FILE="$idx" git --git-dir="$salvage_repo" --work-tree="$dir" "$@"; }
G add -A -- . ':(exclude,glob)**/node_modules/**' ':(exclude,glob)**/target/**' ':(exclude,glob)**/build/**' \
  ':(exclude,glob)**/.venv/**' ':(exclude)*.zip' ':(exclude)*.apk' ':(exclude)*.mp4' ':(exclude)*.mov' ':(exclude)*.wav'
G ls-files --stage | awk '{print $4}' | head -50                 # look at what went in before committing
commit=$(G commit-tree "$(G write-tree)" -m "salvage: $dir") || commit=""
[ -n "$commit" ] && G update-ref "$ref/work" "$commit" "" && [ "$(git --git-dir="$salvage_repo" rev-parse --verify --quiet "$ref/work")" = "$commit" ] && echo saved   # "" refuses to overwrite an existing ref
```

The folder's own `.gitignore` files are honoured. The salvage repository is for small source and notes only. If it grows large, something big went in: find it and leave it out. A folder can't be salvaged only when the commit itself fails, and then it stays this run, with the reason.

## Remove the checkout

Every checkout, linked worktree or standalone clone, and every folder that isn't a checkout at all, goes through `devcluster cleanup rm`. Then let Git forget a linked worktree:

```sh
devcluster cleanup rm "$wt"                        # prints "removed PATH (SIZE)", or "refused, REASON: PATH" and removes nothing
git --git-dir="$common_gitdir" worktree prune       # only for a linked worktree, once its folder is gone
```

Don't use `git worktree remove` for this: it doesn't know the keep list. Before removing anything, be sure which kind of checkout it is. A path missing from `git worktree list` is a standalone clone, and it needs the standalone salvage, with its branches and stashes, first. For a primary checkout or shared `.git` root, clear any dead linked worktrees first as [checking-use.md](checking-use.md) describes.

`devcluster cleanup rm` resolves the path and enforces the guards listed in `SKILL.md` against this machine's config keep list plus the run's `keep.txt`, so add the live work you named there first. If a link itself is what should go, remove it with `rm -- "$link"` (no `-r`, no trailing slash). On Linux it removes with `--one-file-system`, so it never crosses into a drive mounted inside the folder. In a dry run it records the path and its size and removes nothing. Every removal is written to `removed.jsonl` in the run folder. Because `devcluster cleanup rm` measures each argument separately (`du -skx`), pass the highest dead folder whose entire subtree can go (a dated session day folder, a finished piece's directory, an inactive cache subfolder) rather than listing tens of thousands of individual leaf files; target individual files only inside a mixed folder that holds live or recent items.

A worktree whose `.git` file points at an admin folder that no longer exists breaks every Git command inside it. If its repository still lists it, `git -C <repository> worktree repair "$wt"` fixes it and the usual salvage applies. If the repository is gone, salvage it as a folder with no Git.

After each batch, check four things: the paths are gone, the registrations are pruned, every salvage ref resolves to its recorded commit, and the checkouts you kept are intact. Record each removal with its original path, HEAD, salvage ref and a line about what was discarded. To recreate one:

```sh
git --git-dir="$common_gitdir" fetch origin "refs/heads/$name:refs/heads/$name"
git --git-dir="$common_gitdir" worktree add "$original_path" "$name"
```

Dependencies, builds and ignored files don't come back. Rebuild them with the project's normal setup.

## Build output in checkouts that stay

A live checkout keeps the build output it is using. A checkout kept for another reason can lose inactive build output: Flutter `build/`, `.dart_tool/`, Pods, a virtual environment with `pyvenv.cfg`, or Cargo `target/debug` and `target/release`. Before removing a leaf, confirm it holds no tracked files (`git ls-files -- <relative-path>` prints nothing) and that no process uses it. A `target/` folder can hold tracked configuration or research alongside the build, so remove its build leaves, not the whole folder, with `devcluster cleanup rm`.

## Measuring

`df -k` on the volume is the free space that tools see. Measure before and after with the same command. `du` totals are estimates: APFS clones, hard links, sparse files and snapshots all make them differ from what deleting frees. Moving files to Trash or to another folder on the same disk frees nothing. When a deletion doesn't show as free space, the cause is almost always Time Machine's local snapshots ([time-machine.md](time-machine.md)), and occasionally a deleted file a process still holds open, which `lsof +L1` lists.
