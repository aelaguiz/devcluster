# Where space usually goes

These are leads, with paths relative to the home folder. They say where to look, not what to decide. The size pass in [checking-use.md](checking-use.md) shows where the space really is tonight. When the biggest folders are somewhere not listed here or in the machine notes, open them anyway: a cleanup that only looks in known places misses whatever grew somewhere new, and once missed more than 500 GB that way.

## Task checkouts, on every machine

| Where | What it is |
| --- | --- |
| `~/workspace/*-worktrees/`, `~/workspace/*-wt/` | Collections of task checkouts, often 2 to 5 GB each with their builds. |
| `~/workspace/<repo>-<task>` | Top-level task copies. Some are linked worktrees and some are standalone clones. |
| `.claude/worktrees/` inside a primary checkout | Agent worktrees nested in a checkout that stays. The worktree can go, and its parent stays. |
| `~/worktrees/`, `~/.codex/worktrees/`, `/tmp`, `/private/tmp` | Other places agents put checkouts. `git worktree list` from each primary repository shows more. |

A primary checkout is the working copy a project's live work runs from, and the snapshot shows which one that is. A folder named like a primary that nobody has worked in for months is a copy like any other. So are other people's projects cloned to read, and old copies of projects from before a move. Salvage the unsaved bits and they go.

## Build output and caches

| Where | What it is |
| --- | --- |
| A task checkout's `build/`, `.dart_tool/`, `ios/Pods/`, `target/`, `node_modules/`, `.venv/` | These go with the checkout. In a checkout that stays, see [checkouts.md](checkouts.md) on build output. |
| `~/Library/Developer/Xcode/DerivedData/` (Mac) | Xcode build output. Clear whole project subfolders not open in `lsof` or written recently; leave an active build's subfolder alone rather than skipping `DerivedData` forever. |
| `~/Library/Caches/go-build/`, `~/.cache/go-build`, `~/.gradle/caches/`, `~/.npm/_cacache/`, `~/Library/Caches/Homebrew/`, `~/Library/Caches/CocoaPods/`, `~/.cargo/registry` | Download and build caches. Use the tool's own cleaner (`go clean -cache`, `brew cleanup -s`) when no build is running. When a daemon or build stays up all day, prune old unopened leaf entries inside the cache (such as old Gradle `transforms/` or stale build buckets older than a day or two with zero `lsof` hits) while keeping the parent folder and fresh/open entries intact. CI refills hot caches within the hour, so clearing entries written today on a busy CI box gains little. |
| `~/.cache/uv/` | Python environments and wheels. Tools may start straight from it all day. `uv cache prune` waits while any uv process runs, and often frees little, so check before counting on it. |
| Docker images and build cache | `docker system df` shows them. `docker image prune` and `docker builder prune` clear what no container uses. Volumes hold databases and stay with whatever owns them. |
| Primary checkouts' `.git/objects/pack/` | When `gc.auto=0` is set or partial clones accumulate hundreds of duplicate `.promisor` packfiles, `.git/objects/pack` can grow to tens or hundreds of gigabytes. Once free disk space can hold the compacted pack (at least ~30 GiB or the pack dir's size), handle partial clones with `>50` `*.promisor` packs offline rather than via `git repack -A -d` (with `GIT_NO_LAZY_FETCH=1`, `repack -A -d`'s second phase can spin for >30 minutes in `promisor_remote_get_direct` scanning every pack for unfetched blobs, and fails when stale remote reflogs point to pruned commits): snapshot the existing `*.promisor` list, extract unique OIDs with `git -C "$repo" show-index < "$base.idx"`, pack them into one pack with `GIT_NO_LAZY_FETCH=1 git -C "$repo" pack-objects --delta-base-offset --threads=4 -q "$pdir/pack"`, write `.promisor` and `git verify-pack` BEFORE removing stale `multi-pack-index` and ONLY the snapshotted old promisor packs, then run `git -C "$repo" multi-pack-index write` and `--geometric=2 --write-midx` (on Git 2.53+). For normal (non-promisor) repos, `git -C "$repo" repack -d -q --geometric=2 --write-midx` is enough. Avoid `git gc --prune=now` beside concurrent Git writers. |

## Toolchains, SDKs, simulator runtimes and desktop apps

Check `~/.devcluster/config/machines/<machine>.toml` (`skip` list), `cluster.toml` (`on` lists) and the setup scripts to see which stacks belong on this machine versus leftovers from an older role.

| Where | What to do |
| --- | --- |
| iOS Simulator runtimes (`/System/Library/AssetsV2/com_apple_MobileAsset_iOSSimulatorRuntime`, `xcrun simctl runtime list -v`) | On machines that do not build mobile apps, delete all runtimes (`xcrun simctl runtime delete all`). On mobile-build machines, keep at most one current runtime matching the active Xcode and delete older or duplicate builds. Always check `/System/Library/AssetsV2/com_apple_MobileAsset_iOSSimulatorRuntime` afterwards: macOS often unregisters a runtime while leaving its 8 GB MobileAsset behind (`SimDiskImageError code=30`) — run `xcrun simctl runtime scan-and-mount` and delete again. On machines with no Xcode, orphaned SIP-protected MobileAssets cannot be deleted with `rm`; report them in `problems`. |
| `/Applications/Xcode*.app` and `~/Library/Developer/Xcode/iOS DeviceSupport` | On machines keeping Xcode, remove secondary `/Applications/Xcode*.app` bundles other than `xcode-select -p` (using `devcluster cleanup rm --sudo`). On machines that skip Xcode, remove unused `Xcode*.app` installs only after confirming that `/Library/Developer/CommandLineTools` or Homebrew `git` provides a modern Git (older CLT Git breaks modern sync scripts). `iOS DeviceSupport` symbols regenerate on reconnect and go on non-mobile machines. |
| `~/Library/Android/sdk` and `~/fvm/versions/` | On machines skipping `android-sdk`, confirm standalone `adb` on PATH (for USB Android phone hosts) and preserve any AVDs/system-images named in machine notes before removing the SDK or `~/.gradle`. On machines keeping `android-sdk`, prune NDKs, platforms, build-tools, CMake versions and unused system images outside `setup/android-sdk.sh`'s pinned list. In `~/fvm/versions/`, keep only the version pinned in the primary repo's `.fvmrc` (or remove `~/fvm` whole where mobile builds are skipped). |
| `~/.rustup/toolchains/` | Keep the active/default toolchain (matching `default` in `rustup toolchain list`, including `(active, default)`) plus any channel pinned by a live checkout's `rust-toolchain.toml` on this machine; uninstall older unused toolchains with `rustup toolchain uninstall`. |
| Unmanaged desktop GUI apps (`/Applications/*.app`) | On headless agent Macs (never on a personal laptop), uninstall desktop GUIs that are neither managed by `setup/apps.sh` nor needed by active workflows via `brew uninstall --cask --force`, keeping required headless browsers and tools named in the cluster notes. |
| Local database servers (e.g. Homebrew `postgresql@17`) | Inspect database sizes and `pg_stat_activity`. Drop stale task or experiment scratch databases that have zero active connections and no live task or keep entry behind them; keep shared development, QA and production databases. |

## Devices and VMs

- **iOS simulators.** `xcrun simctl list devices --json` lists them with their state and last boot. A task simulator nobody is using goes with `xcrun simctl delete <udid>`, once no test runner, `idb` or Flutter session has it open. A booted device with no app or test activity can be shut down and then deleted. Never shut down all devices or kill the simulator services.
- **Android emulators.** Each lives in `~/.android/avd/<name>.avd`, at 3 to 17 GB, often named for the task that made it. A running one shows up as a `qemu-system-*` process with its files open. A finished task's emulator goes with `avdmanager delete avd -n <name>`. Keep the system images that the remaining emulators use.
- **Colima and other VMs.** `colima list` shows each profile and whether it runs, and `~/.colima/_lima/_disks/<profile>` shows each disk's size and last change. A profile (including `default`) stays when it runs live services or holds active project databases named in the machine notes. Any profile with zero running containers and no active project databases, or only months-old idle dev containers nobody connects to, goes with `colima stop --profile <name>` and `colima delete --profile <name> --force`. Inside a running VM that stays, prune through Docker and leave volumes alone.

## Agent and tool state

- **Agent session history and logs.** Closed transcripts and tool logs (such as Codex `sessions/` and `archived_sessions/`, Claude `projects/`, `file-history/`, `debug/`, `paste-cache/`, and agent-manager session logs) accumulate tens of gigabytes on busy machines. Prune closed files and dated folders older than the retention window in the cluster notes (around a week when set) that nothing in `lsof` holds open. Leave open session files, credentials, auth, configuration, skills and live SQLite databases untouched while their tool runs (a tool's own database compactor handles SQLite compaction when the tool is stopped).
- **Credential backups.** Timestamped backup copies of an agent manager's credential files, older than a week, can go. Never read their contents.
- **Browsers.** Caches under `~/Library/Caches/<browser>` or `~/.cache/<browser>` can go while that browser isn't running. When a headless or shared browser stays running continuously, prune stale cache entries, old replays and old screenshots inside its data and cache directories that nothing in `lsof` holds open, keeping the parent folders intact. Profiles hold logins and stay.
- **Logs.** A text log over 128 MiB that a process appends to can be cut to its last 4 MiB in place, keeping the file: `tail -c 4194304 "$f" > "$f.tail" && cat "$f.tail" > "$f" && rm "$f.tail"`. Rotated logs older than a week can go. A writer that rewrites its log needs its own rotation.
- **Local backup dumps.** Local database or service backup folders often pile up uncompressed hourly dumps or legacy-named snapshots even when daily or remote backups already cover them. Trim excess hourly dumps and stale legacy-named files to the retention described in the cluster notes.
- **Trash.** A desktop trash folder on a data drive (`.Trash-1000`) or on macOS (`~/.Trash`) holds nothing in use. Clear `~/.Trash` through `devcluster cleanup rm` on its entries when readable; if macOS privacy controls (`Operation not permitted`) block a background cleanup run from reading or clearing `~/.Trash`, report that explicitly in `problems` rather than ignoring it.
- **This cleanup's own records** under `~/.devcluster/state/cleanup/` are pruned by the engine according to `keep_days`. Never store `salvage.git` or `records.git` inside run folders or bump folder mtimes to evade pruning; remove leftover salvage archives inside older run folders once they are no longer on the keep list. Older cleanup records elsewhere, from before devcluster ran the cleanup, can go once they are two weeks old.

## Models and data drives

Trained models, policies and datasets usually live on a data drive, with links into them from the checkouts that use them. A model store on an internal disk is often a copy that belongs on a drive: if nothing links to it, no process reads it and the keep list doesn't name it, it goes. Two folders with similar names and sizes aren't necessarily duplicates, and a hard link or an APFS clone holds no second copy, so deleting one of two hard-linked copies frees nothing while the other remains.

## Everything else

When these places don't explain the disk, the size pass over the rest of the home folder, `/tmp` (`/private/tmp` and `/private/var/folders` on a Mac), `/Library` and `/opt` will. The owner's own folders (Documents, Desktop, Downloads, Pictures, Movies, Games, and their personal projects) are theirs: count them, and leave them. When deleting doesn't raise free space on a Mac, Time Machine's local snapshots are almost always the reason ([time-machine.md](time-machine.md)).
