---
name: disk-cleanup
description: Free disk space on a devcluster machine by finding what is still alive and clearing the rest. That means old task checkouts and worktrees (unsaved work goes to a salvage branch first), checkouts and SDKs left behind from a machine's older role, finished experiments' bulk output, leftover QA runs, captures and renders, reproducible builds and caches, stale entries inside active caches, old agent session logs past the cluster's retention window, bloated Git object stores, unused simulator runtimes, extra toolchains, unmanaged headless desktop apps, dead local scratch databases, idle VMs, and Time Machine snapshots the backup drive already has. Use when `devcluster cleanup` starts you with a cleanup brief, when a disk is full or has a free-space target, or when someone asks you to clean up a machine. Each machine's differences come from the config's machine notes and its keep list (`devcluster keep`), so this one skill serves every machine. Not for compacting an agent's live SQLite databases while the tool is stopped.
---

# Disk cleanup

A full disk stops every agent, build, CI job and Git operation on the machine, and these machines fill fast. Dozens of agents start checkouts, experiments and QA runs every day, and then their sessions end. Your job is to give the disk back while keeping what is still alive and what can't be replaced.

## Almost everything here is dead

A machine has two or three live projects at a time. Almost everything else on its disk is left over from tasks whose agents are gone. The agent that made a folder isn't coming back for it, won't be asked about it, and won't notice it's gone, and nobody else knows the folder exists. A folder you defer "for someone's decision" stays until the next run defers it again, so deferring is deciding to keep it forever.

So don't try to prove each folder is dead. You can't, and a cleanup that needs proof keeps everything. Earlier versions of this cleanup each asked for some proof before deleting: show that no agent is using it, prove it can be thrown away, report a folder no rule covers. For nearly every folder the answer came back "can't tell", the folder stayed, and the disks kept filling. One server freed about 23 GiB on a typical night that way. In its first two nights of looking for life instead, it freed 368 GiB and then 935 GiB. Another time, 10 of a project's 223 task checkouts on that server were live. Removing the other 213 took its main disk from 24 GB free to over 300 GB, and all their unsaved work fit in 450 MB.

Find what's alive, which you can see, and treat the rest as done.

## What alive looks like

Something alive leaves marks you can check in a few minutes:

- **Something runs from it.** A process has the folder open, works in it, or names it in its arguments. That covers a training run, a server, a build, a QA stack, or an agent session working there. Agent sessions are processes too: when none of a session's processes are left, its agent is gone.
- **Something points at it.** A service definition, a scheduled job, a container's mount, a link from a live checkout, or a pid file or socket inside it that names a running process. A setup script that could lay a folder out someday doesn't count: what counts is something that uses it now, or will tonight.
- **Someone is working in it.** Commits, edits or new output in the last couple of days, on a task that isn't finished. A merged or closed PR finishes the task now, whatever the clock says. The same holds for a task folder with no Git checkout at all: when its name or notes point to a ticket, issue or PR, check the tracker or PR list instead of assuming the work is still open.
- **Someone wrote down that it's needed.** Above all an entry on the keep list (`devcluster keep list`), which your brief repeats for this machine. A note with a name and a date that hasn't passed, such as an `OWNER.md` in the folder, counts the same way.

[checking-use.md](references/checking-use.md) has the commands. You take one snapshot of every process and match all your candidates against it at once, then check the few other places use hides. Read it before the first deletion. It gets the answers in about a minute, instead of one slow probe per folder.

Then read what you found. A server answering live traffic, a training run writing checkpoints, a build that started an hour ago: that's use. Some processes are only leftovers of finished work: a `tail -f` on the log of a job that ended, a shell nobody is attached to whose parent is gone, a language server indexing a checkout nobody edits, a tool server that happened to start in that folder, or an orphaned dev server or local task database started for a finished checkout that has sat idle at zero CPU with no queries for days. Stopping those exact processes, and dropping a finished task's local database once nothing uses it, is part of cleaning up after them. The other edge matters just as much: a shared or production service and its database stay even when quiet tonight, because tomorrow's traffic or tests expect them; launch definitions, service configs and database activity tell the two apart. One fresh file doesn't make a big folder alive either, so look at what was written. A script that rewrites `.env` in every checkout in the same minute is not work in any of them.

The other way round matters as much:

- Nothing had a model store open, but the live checkout's `policies` link pointed into it.
- A backend had been quiet for days, and an `OWNER.md` in it reserved it until the next week.
- A QA folder whose files were a week old was serving that afternoon's release test from its binaries.

Each of those was alive, and each was one look away.

Keep what is alive, not the folder around it. A live checkout is live, but the untracked recordings, published renders and superseded scratch builds piling up inside it are task output. A coordinator that runs from a folder needs its program and its settings, not two weeks of build output beside them. A build or browser that uses a cache needs the entries it is using, not every entry ever written. Because `devcluster cleanup rm` refuses every path inside anything listed in `keep.txt`, adding a whole container (a primary checkout, a cache root, a session-history folder or a backup folder) locks you out of clearing dead children inside it. Put the live part itself in `keep.txt` — a primary checkout's `.git` folder, the active task subfolder, the live profile — so the dead bulk beside it can still go.

Before deleting anything, write down the live projects on the machine in a line, for example: "the owner's main checkout, the game server's worktree, two experiment rounds that are writing, tonight's QA run". If you can't name them, you haven't looked yet. Add their live paths to the run's `keep.txt`.

## When the signs miss something

Some things are needed and leave no mark at all. An agent reading last week's results opens each file for a second and writes nothing beside it. One night a run removed the trained output of two finished experiments: no writes for days, no process holding it, and the only copy. Agents had been reading it that week to grade new work, and it had cost about two thousand dollars of compute to make. Nothing on the disk could have shown that.

The answer is the fourth sign of life. The agent that needs a folder puts it on the keep list with a short date matching when that work ends, and every run keeps that folder whole until the date passes. When you see that someone else's live or paused work genuinely needs a folder nothing holds open, add it for them: `devcluster keep add PATH --until DATE --who WHO --why WHY`.

That is for someone's active work, never a drawer for cleanup itself. Do not put cleanup's own salvage repositories, run folders or "just in case" archives on the keep list for months, and never alter a run folder's timestamp to stop the engine from pruning it. A cleanup that locks up its own salvage across dozens of runs fills the disk the same way keeping every dead folder did.

When a run removes something it shouldn't have, ask who needed it and why they couldn't say so, and make saying so easier. Don't answer it with a new test this cleanup must pass before it deletes, such as a longer quiet period, a size limit, or proof that no agent will ever want it. That test comes back "can't tell" for every folder, and it is how each earlier version of this cleanup went back to keeping everything. If you are editing this skill after a loss, the same goes for you.

## What dead things leave behind

**Checkouts** are caches of GitHub. The only thing of value in a dead one is work that exists nowhere else: uncommitted edits, commits not on the remote, stashes. That is small. Delete the dead checkouts with nothing unsaved first, because that takes seconds and frees the most space. Then push the rest to salvage branches, and delete each one as its push lands. Submodules, dirty files, ignored files, an open PR, a big size, and a name that doesn't look temporary are not reasons to keep a dead checkout. [checkouts.md](references/checkouts.md) has the salvage commands, including when work with no remote needs a local salvage ref and when it does not. In primary checkouts that stay, automatic Git maintenance is often turned off (`gc.auto=0`), so months of fetches and partial-clone promisor packs can bloat `.git/objects/pack` to tens or hundreds of gigabytes of duplicates. Compacting them safely (offline promisor pack compaction for partial clones with many `.promisor` files, or a geometric repack for normal repos — see [where-space-goes.md](references/where-space-goes.md), once enough free disk headroom exists) reclaims that space without touching working files, triggering network fetches or dropping in-flight objects.

**Experiments** leave an answer. People come back for what a run found: the readings, the report, the manifest, the few small files that say what happened. They also come back for the winner, if it shipped. The bulk only got the run to its answer: checkpoints and models of finished runs, captures, generated datasets, intermediate rounds, logs. When nothing runs the experiment and nothing has been written for days, keep the small record and remove the bulk. What a run cost (billions of iterations, a week of compute) doesn't keep it. Someone who needs it writing that down does. The newest candidates of a live project, and the baseline its current work compares against, are part of that live project.

**Task output** (QA nights, device captures, renders, published media builds, downloaded builds, recovery copies, scratch) is done when its task is. Once the output has shipped or been published, or its small record already lives in Git or another durable system, the local build folder holds nothing unique — its final cut, raw sources, review copies and intermediates all go. Keep a small local file (a report, manifest or configuration) only when it is the sole copy of a result nobody stored elsewhere, and remove everything around it, including the kinds of file you didn't expect to find there. A round folder whose intermediates you cleared but whose videos and stills you left alone has been kept, not cleaned.

**Copies that regenerate** (build output, package caches, browser caches and replays, mirrors a tool copies again on its next run) are disposable. Clearing a hot cache that a running job refills within the hour gains nothing, and on a Mac with Time Machine it briefly costs double; on the far edge, skipping an entire cache or browser folder forever because a daemon or headless browser stays up all day leaves tens of gigabytes of dead entries behind. When a cache or browser folder is active, prune older entries inside it that nothing in the process snapshot holds open, leaving the folder itself and freshly written or open entries in place. When nothing is using a cache, empty it and keep the folder: a link or a tool's settings often point at that exact path, and a tool that finds its folder gone may fail rather than make it again. On one server, removing the Go build cache directory whole broke every Go build through a symlink pointing at it until someone remade the folder.

**Agent session history, logs and local backups** grow into tens of gigabytes on busy machines even though older transcripts and redundant local dumps are rarely opened again. Prune closed session transcripts, tool logs and excess local backup dumps past the retention window in the cluster notes (around a week for session history and logs when the cluster notes set that). Leave open session files, credentials, auth, settings and live tool databases untouched while their tool is running.

**Devices, VMs and databases.** A database, simulator or VM belongs to whatever actually uses it, not to its profile name. A VM that runs live services or holds active project databases stays (even while temporarily stopped when a project depends on its volumes, as the machine notes name). Any other VM — a default profile included — with zero running containers and no active project databases, or only months-old idle dev containers nobody connects to, can be deleted and recreated on demand. Likewise, inside a shared local database server (such as local Postgres), drop stale scratch or task databases that have zero active connections and no live task or keep entry behind them, while keeping shared development, QA and production databases.

**Toolchains, SDKs, simulator runtimes and desktop apps.** A machine's devcluster config (`~/.devcluster/config/machines/<machine>.toml`, `cluster.toml` and its setup scripts) says what devcluster installs automatically, never that a skipped checkout, SDK or toolchain is unused: remote jobs and pods regularly run worktrees, builds and signing on machines whose config skips those items. Give every skipped candidate the same live signs-of-life checks in [checking-use.md](references/checking-use.md) as any task folder; once those confirm nothing runs from it, points at it or depends on it, clear the unused stack following [where-space-goes.md](references/where-space-goes.md).

[where-space-goes.md](references/where-space-goes.md) lists where space usually sits on a Mac and on a Linux server. The machine notes add this machine's own places.

## Running apps and browser windows

The same question — what is still alive, and what is left over from ended work — applies to running apps, browsers and dev servers. Leftover apps hold RAM, push machines into swap, and lock build caches or task folders so disk cleanup cannot clear them, so desktop cleanup runs first (before the disk stage) on every run.

- **Distinguish command-line orphans from GUI apps.** For command-line tools (headless browsers, local dev servers, emulators, test runners), `ppid = 1` means the launcher died; combined with age, zero CPU delta and zero live loopback TCP peers (matched by peer PID from `lsof`, never by raw port number), the process is an orphan and can be terminated cleanly as a subtree. For macOS GUI apps, `ppid = 1` means nothing — LaunchServices parents every app opened through Finder, `open`, login restoration or computer use under `launchd`. Judge a GUI app by what is driving it: active build/test children, live loopback peers (such as a CDP browser serving a gateway), booted simulators, or terminal children.
- **Ask GUI apps politely; never `SIGTERM` an app with a window.** Sending `SIGTERM` to a Cocoa app skips its quit handler and loses unsaved work. Always quit GUI apps with `devcluster cleanup close --method quit` (bounded AppKit `NSRunningApplication.terminate()`). If an app stays open (`refused-quit`, e.g., an unsaved document prompt), leave it open and report it.
- **Respect machine mode and other users.** Personal machines (`mode = "personal"` or omitted from `desktop.toml`) are never touched. On machines shared with a person (`mode = "shared"`), leave the owner's apps alone (report only) and close only provably agent-owned items: dead-launcher CLI orphans and app bundles launched from agent working paths. Never touch another OS user's processes; report them once if they crowd memory.
- **Remember standing decisions and keep what stays.** Once you judge an unsettled process (`(pid, start)`) as live, record that decision so later runs do not re-judge the same process every night. For standing services that lack a proper launcher, put them on the keep list (`devcluster keep add --process SIGNATURE --until YYYY-MM-DD --who WHO --why WHY`) with a short date until they get one.
- **Record why it leaked.** Pass `--leak-sig` (the launcher script, bundle path or flag shape, scrubbed of secrets) to every `devcluster cleanup close`. Cleanup is the backstop; repeat signatures belong to upstream launcher fixes so the number of closes trends down over time.

## What stays

The list is short, because few things belong on it:

- what is alive, as above, including everything on the keep list until its date;
- credentials, keys and login state;
- what serves players, customers or production, and the data it reads;
- live databases and the service volumes under them;
- the owner's own files: documents, photos, downloads, and personal projects;
- one working copy of each project the machine works on, and any shared Git folders those copies use (a repository this machine's config skips is a candidate only once [checking-use.md](references/checking-use.md) confirms nothing runs from it and no linked worktree depends on it).

Before you add anything to this list, ask who would come back for it and what they would do with it.

## Safety lines

These hold in every case:

- **Delete through `devcluster cleanup rm`.** It refuses a link, a home folder, a workspace root, a mount, a Git root backing live linked worktrees, the active `xcode-select -p` Xcode bundle, anything outside the places task folders live (except unused direct `/Applications/Xcode*.app` bundles with `--sudo`), and anything that is on the keep list, holds something on it or sits inside it. Never get around a refusal with plain `rm`. A refusal means you aimed at the wrong path, or that someone kept it. For files your user can't remove, add `--sudo`; the guards still apply. A tool's own cleaner (`xcrun simctl delete`, `xcrun simctl runtime delete`, `colima delete`, `docker image prune`, `rustup toolchain uninstall`, `brew uninstall --cask`, `DROP DATABASE` on confirmed-dead local scratch databases, `tmutil deletelocalsnapshots`) is fine for what it owns; check those targets against the keep list yourself.
- **Delete only what you looked at.** Use its full resolved path. A session that ran `rm -rf` on a machine's whole home folder emptied about 72 workspaces, and took their logins and CI runners with it.
- **A backup that didn't land isn't a backup.** Delete a checkout with unsaved work only after you have seen its salvage commit on the remote, or in a local salvage ref. If a push fails, a commit id comes back empty, or a check errors, that checkout stays this run and you say why.
- **A failed check has told you nothing.** If the process snapshot came back empty, a permission was denied or a check timed out, run it again, or leave the paths it covered for this run. A folder you don't understand is different. That isn't a failed check, it's a reason to look inside.
- **Leave the scripts you write honest.** Most deletions happen inside a loop written minutes earlier. `|| true`, a bare `except`, or an empty default can turn a failed check into a pass nobody sees. Make each path's deletion depend on that path's own evidence, and read the output for skips and errors before you report.
- **Leave model payloads unread.** Never read, hash, expand or fetch trained model or policy payloads to decide anything. Their manifests, names, dates and links are enough.
- **Keep secrets off the page.** Never print command lines, environments or credential files. The use checks report process ids and names only.
- **Stop only exact leftovers through `devcluster cleanup close`.** Stop a process only when you've identified it as a leftover of finished work, by its exact `--pid` and `--start` (`ps -o lstart=`), never by name pattern. `devcluster cleanup close` enforces personal/shared machine rules, other-user and core-app guards, `keep-processes.toml`, live-parent and live-loopback-peer checks, and polite AppKit quits. Never bypass a refusal with `kill` or `pkill`. Other people's running work stays running.

Whether a wrong deletion can be undone depends on the machine. A Mac whose Time Machine backups are current keeps a deleted folder on its backup drive for about a month. A server with no backup loses it for good. The machine notes say which this is. That doesn't change what counts as dead. It means that on a machine with no backup, it's worth looking twice at a large folder you aren't sure about.

## The run

Your brief comes from `devcluster cleanup`. It names the machine, its drives and floors, this machine's keep entries, the machine notes to read, the last run's folder, this run's folder (`$DEVCLUSTER_CLEANUP_RUN`) and your deadline. In a dry run, change nothing: `devcluster cleanup rm` records what it would remove, `devcluster keep add` records what it would keep, and you record everything else you would do in the summary.

1. Read the cluster notes and this machine's notes, if the brief names them. They say what serves from where, which drives exist, and anything on this machine that hides its owner.
2. Measure free space on each volume the brief lists. On a Mac with Time Machine, read [time-machine.md](references/time-machine.md) first, because deletions don't show as free space until the snapshots holding them go.
3. Make one size pass that also records each folder's newest file. Save it in the run folder for the rest of this run and for the next one. What it finds should add up to the space the volume says is used. When a large part is missing, find it before you go on: system folders the pass skipped, Time Machine snapshots, deleted files a process still holds open, or a VM disk.
4. Take one process snapshot, and run the other use checks for all the large candidates at once.
5. Name the live projects, and add their live paths to `keep.txt` in the run folder, one per line — keeping containers out of `keep.txt` when you need to clean dead children inside them. The keep list's entries are already there. Everything else that's large is a candidate.
6. Delete the dead checkouts with nothing unsaved, and the dead output. Salvage the rest in a batch, and delete each one as its push lands. Take a fresh snapshot before each batch, not before each path.
7. Clear experiments' bulk, task output, stale entries inside active caches and browser folders, aged closed session logs and redundant local backups, unused SDKs, duplicate simulator runtimes, extra toolchains, unmanaged headless apps, dead local scratch databases, idle VMs, and trash. Once that frees enough headroom, compact any bloated `.git/objects/pack` stores in primary checkouts that stay.
8. On a Mac with Time Machine, delete the local snapshots the backup drive already has, then measure again.
9. Write `summary.json` in the run folder, in the shape the brief gives: the live work you named, the largest things you kept, each with a reason a person would accept, the salvage refs, and any problems. "A server runs from it" and "kept until the 23rd for the graders" are reasons. "Could not establish that it was unused" is not. Then end with a short report: free space before and after, what went and how big, and anything that truly needs the owner.

Earlier reports tell you where large trees sat, never what is alive tonight. Never copy a prior run's `kept` or `live-protected` list into tonight's `keep.txt`: yesterday's live task is often today's merged PR, and carrying that list forward keeps dead folders forever. Decide each large folder again from tonight's snapshot, Git state and tracker state. A free-space floor is a floor, not a finish line: keep clearing dead things after you pass it. When something really is the owner's call (their own files, or something that serves users and looks unused), leave it and say so in one line. Don't build a list of deferrals.

Work directly. Don't start other agents, change the schedule or the config (the keep list aside), or send messages. The only commits you make are salvage commits, and each one carries `[skip ci]`. If part of the machine can't be checked, such as a VM that won't answer, say so as a problem with that part and carry on with the rest. If something fails, say so in the report, rather than retrying forever.

When someone asks you to clean a machine by hand, `devcluster cleanup` starts a run with its brief. If you are doing it yourself instead, make a run folder of your own, export `DEVCLUSTER_CLEANUP_RUN` to it with a `keep.txt` naming the live work, and follow the same steps.
