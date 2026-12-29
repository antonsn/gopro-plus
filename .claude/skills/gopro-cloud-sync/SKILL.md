---
name: gopro-cloud-sync
description: Copy the operator's whole GoPro cloud library (gopro.com media library) to I:\HOME_MEDIA\Gopro with sync.py - the run, the login renewal from his Chrome, watching that files really land, restarting a hung run, and what it does not do. Use when he asks to sync / copy / check the GoPro cloud, when the GoPro sync log shows http 403 or exit code 3, or when the GoPro folder is not growing.
---

# GoPro cloud sync (gopro-plus, this fork)

Master copy of this skill: `H:\r2d2\GitHub\gopro-plus\.claude\skills\gopro-cloud-sync\SKILL.md` (committed in git).
Copies: `H:\r2d2\GitHub\video-library\.claude\skills\gopro-cloud-sync\SKILL.md` and `C:\Users\anton\.claude\skills\gopro-cloud-sync\SKILL.md`
(PC care). Edit the master, then copy it; the others never get edited by hand.

## What it does
- `sync.py` (repo `H:\r2d2\GitHub\gopro-plus`, git remote `antonsn/gopro-plus`, branch `master`) downloads the ORIGINAL of
  every cloud item, newest first (`todo.sort(... reverse=True)`, sync.py line 332), into `I:\HOME_MEDIA\Gopro\<year>\<year-month>\`.
- Records each finished file in `I:\HOME_MEDIA\Gopro\_sync\synced.sqlite`, so a rerun skips it. Resumes a broken file (`.part` + Range).
- Only reads the cloud. It never deletes or changes anything there, and deletes nothing locally.
- Log: `I:\HOME_MEDIA\Gopro\_sync\sync.log`. Status: `I:\HOME_MEDIA\Gopro\_sync\status.json`. Stop cleanly: create `_sync\STOP`.
- Proxies and telemetry side files (gpmf / gpx) are not downloaded (by design).

## Start / restart (one run at a time)
```
cd /h/r2d2/GitHub/gopro-plus && nohup .venv/Scripts/python -I sync.py --dest "I:/HOME_MEDIA/Gopro" --auth .auth.json --workers 4 > /tmp/gopro_sync_<HHMM>.out 2>&1 &
```
Before starting, list `sync.py` processes (Get-CimInstance Win32_Process, CommandLine like `*sync.py*`). Never start a second copy.
Stop a hung run only by its PID (taskkill /T /F /PID), never by name.

## The login (`.auth.json`, git-ignored - never commit, never print)
- Two cookies: `gp_access_token`, `gp_user_id`. Exit code 3 or `download answered http 403` in the log = token expired.
- Renew: open `https://gopro.com/login?redirect_uri=https%3A%2F%2Fgopro.com%2Fmedia-library` in his Chrome (browser-use,
  `new_tab`). The browser may keep the email; the password field can be filled by the browser's saved login. Read the field
  values by length with `js()` before pressing LOGIN. If the password field is empty, he types it in his Chrome; never guess one.
- After LOGIN: `cdp("Network.getCookies", urls=[...])`, take the two values, write `.auth.json` as
  `{"gp_access_token": "...", "gp_user_id": "..."}`. Never print them.
- Trap (26 Dec 2026): the first LOGIN click did nothing because the fields had been reloaded empty; the second try worked
  after Tab from the email field into the password field (the autofill fills on focus, not in the DOM read).

## Watch that files really land (not only that a process runs)
A run is working only when the folder grows. Each check:
1. Process count (`*sync.py*`) and the log's last line time.
2. Files in `I:\HOME_MEDIA\Gopro` newer than the previous check (`find ... -newer <previous status.json>`) and the
   `synced.sqlite` row count.
3. Silent log for 60 min with no new file = hung. Stop its PID, restart it. It resumes from `synced.sqlite`.
4. Report: new files and GB since the last check, and the folder count.
First run after a restart can spend several minutes listing the cloud before its first log line: not a hang before 60 min.

## Known facts (26 Dec 2026)
- 14 Dec 2026 run: 7 errors on one hyperlapse (`http 403`) with an expired token; that is why the status file is old.
- 26 Dec 2026 run after re-login: first OK lines came after about 1 h (2026-12 files: GX010493, GX010494, GX010340).
- The folder listing `I:\HOME_MEDIA\Gopro` had 26 entries then (years and months).

## Not covered
- Proxies, telemetry side files, the Spain film project (its own skill: spain-movie-workflow in `~/.claude/skills`).

## 30 Dec 2026: what was fixed and how errors are handled now
- Bug fixed in `sync.py` (commit on master, test in `tests/test_parts_of.py`): 2015 MultiClipEdit items have no variations, only
  `files`; the old `parts_of` found nothing and failed with "no original offered". Now the usual list comes first and the other
  list is used when it is empty. Test: fails on the old code (2 failures), passes on the new (4 ok).
- A part the cloud refuses with HTTP 403 on every retry no longer fails the whole item: the item is `partial` in the database
  and the other parts go on; the next run retries it. Hyperlapse `17270001_hyperlapse_8x_adv.mp4` (13 parts, part 13 refused
  on every link) is the case.
- An item the cloud offers no original for is recorded as `unavailable` (not an error). `GX010399.MP4`, `GX010400.MP4` and the
  two `.json` sidecars of the 2024 edits are checked this way (their originals are not offered by the cloud, 30 Dec 2026).
- Token: every run starts with `/media/user`; a 401 stops the run with exit code 3. Renew `.auth.json` from the logged-in browser:
  `new_tab("https://gopro.com/media-library/")`, then `cdp("Network.getCookies", urls=["https://gopro.com/","https://api.gopro.com/"])`,
  write `gp_access_token` and `gp_user_id` into `.auth.json`. Never print them.
- Rule for errors (30 Dec 2026, the operator): fix what can be fixed, rerun, and report only what remains and why. Errors are not sent
  as a list.
