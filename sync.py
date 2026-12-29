"""GoPro cloud -> local folder sync (originals, one file at a time).

What it does
- lists the whole GoPro cloud library (api.gopro.com, the same API the web Media Library uses);
- downloads the ORIGINAL of every item (label "source"; every chapter of a multi-part video,
  every photo of a burst) into <dest>/<year>/<year-month>/;
- records every finished file in <dest>/_sync/synced.sqlite, so the next run skips it;
- resumes a broken file from where it stopped (<name>.part + HTTP Range);
- checks the size of every file against the server's, and the MD5 where the server gives one.

It never deletes or changes anything in the cloud: only GET requests.

Usage
  python sync.py --dest I:/HOME_MEDIA/Gopro --auth .auth.json
  .auth.json = {"gp_access_token": "...", "gp_user_id": "..."}  (the two cookies of gopro.com)
Stop it cleanly: create the file <dest>/_sync/STOP.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import requests

API = "https://api.gopro.com"
HEADERS = {
    "Accept": "application/vnd.gopro.jk.media+json; version=2.0.0",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) gopro-sync",
}
FIELDS = "id,captured_at,created_at,filename,file_extension,file_size,type,item_count,ready_to_view"
VIDEO_TYPES = ("Video", "TimeLapseVideo", "MultiClipEdit")
SOURCE_LABELS = ("source", "baked_source")
CHUNK = 1 << 20
MIN_FREE = 20 * 10**9  # stop when the target disk has less than this free


class AuthError(Exception):
    pass


class Stop(Exception):
    pass


class Sync:
    def __init__(self, args):
        self.args = args
        self.dest = os.path.abspath(args.dest)
        self.meta = os.path.join(self.dest, "_sync")
        os.makedirs(self.meta, exist_ok=True)
        a = json.load(open(args.auth))
        self.cookies = {"gp_access_token": a["gp_access_token"], "gp_user_id": a["gp_user_id"]}
        self.lock = threading.Lock()
        self.db = sqlite3.connect(os.path.join(self.meta, "synced.sqlite"), check_same_thread=False)
        self.db.execute(
            "create table if not exists files (media_id text, item integer, path text, size integer, etag text,"
            " status text, captured_at text, done_at text, note text, primary key (media_id, item))"
        )
        self.db.execute(
            "create table if not exists media (media_id text primary key, type text, filename text,"
            " captured_at text, item_count integer, parts integer, status text, done_at text, note text)"
        )
        self.db.commit()
        self.paths = {
            r[0].lower(): (r[1], r[2]) for r in self.db.execute("select path, media_id, item from files")
        }
        self.logf = open(os.path.join(self.meta, "sync.log"), "a", encoding="utf-8")
        self.stop_file = os.path.join(self.meta, "STOP")
        self.stopping = False
        self.n = {"files": 0, "bytes": 0, "skipped": 0, "errors": 0, "media_done": 0}
        self.t0 = time.time()

    # ---------- small helpers
    def row(self, key):
        with self.lock:  # one sqlite connection shared by the worker threads: never use it unlocked
            return self.db.execute(
                "select path, size, status from files where media_id=? and item=?", key
            ).fetchone()

    def log(self, *a):
        line = datetime.now().strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(x) for x in a)
        with self.lock:
            self.logf.write(line + "\n")
            self.logf.flush()
        if self.args.verbose:
            print(line, flush=True)

    def api(self, path, **params):
        for attempt in range(5):
            try:
                r = requests.get(API + path, params=params, headers=HEADERS, cookies=self.cookies, timeout=90)
            except requests.RequestException as e:
                err = repr(e)
            else:
                if r.status_code == 200:
                    return r.json()
                if r.status_code in (401, 403):
                    raise AuthError("GoPro answered %d: the login token is no longer valid" % r.status_code)
                err = "http %d %s" % (r.status_code, r.text[:200])
            time.sleep(5 * (attempt + 1))
        raise RuntimeError("api %s failed: %s" % (path, err))

    def check_stop(self):
        if self.stopping or os.path.exists(self.stop_file):
            self.stopping = True
            raise Stop()

    # ---------- listing
    def list_library(self):
        items, page = [], 1
        while True:
            j = self.api("/media/search", per_page=100, page=page, fields=FIELDS)
            items += j["_embedded"]["media"]
            if page >= j["_pages"]["total_pages"]:
                break
            page += 1
        seen, out = set(), []
        for x in items:  # the paged list can repeat an item when the library changes while it is read
            if x["id"] not in seen:
                seen.add(x["id"])
                out.append(x)
        json.dump(out, open(os.path.join(self.meta, "library.json"), "w"))
        return out

    # ---------- what to download for one media item
    @staticmethod
    def parts_of(x, emb):
        # The list the type normally uses comes first; the other list is used when it offers nothing
        # (2015 MultiClipEdit items: the cloud offers them under "files" only, 26-29 Dec 2026 errors).
        src = [v for v in emb.get("variations", []) if v.get("label") in SOURCE_LABELS]
        files = emb.get("files") or []
        ps = (src or files) if x["type"] in VIDEO_TYPES else (files or src)
        out = {}
        for i, v in enumerate(ps):
            if v.get("available") and v.get("url"):
                out[int(v.get("item_number") or (i + 1))] = v
        return out

    def assign_path(self, x, item, n_parts, served_name, ext_hint=None):
        """Pick the file's place once; a name already taken by another item gets the media id added."""
        cap = x.get("captured_at") or x.get("created_at") or "0000-00"
        folder = os.path.join(cap[:4], cap[:7])
        name = served_name or x.get("filename") or ""
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
        if not name:
            ext = (ext_hint or x.get("file_extension") or "mp4").lower()
            name = "%s_%s.%s" % (x["type"], x["id"], ext)
        stem, ext = os.path.splitext(name)
        cands = [name, "%s_%s%s" % (stem, x["id"][-8:], ext), "%s_%s_%d%s" % (stem, x["id"], item, ext)]
        for c in cands:
            rel = os.path.join(folder, c)
            owner = self.paths.get(rel.lower())
            full = os.path.join(self.dest, rel)
            if owner == (x["id"], item):
                return rel
            if owner is None and not os.path.exists(full) and not os.path.exists(full + ".part"):
                return rel
        raise RuntimeError("no free name for %s item %d" % (x["id"], item))

    # ---------- one file
    def fetch_file(self, x, item, n_parts, emb=None):
        key = (x["id"], item)
        row = self.row(key)
        if row and row[2] == "done":
            full = os.path.join(self.dest, row[0])
            if os.path.exists(full) and os.path.getsize(full) == row[1]:
                return "skip", 0
            self.log("RECORDED BUT MISSING OR CHANGED ON DISK, downloading again:", row[0])
        last = None
        for attempt in range(6):
            self.check_stop()
            try:
                if emb is None:  # a retry, or a later part: ask for a fresh signed link
                    emb = self.api("/media/%s/download" % x["id"])["_embedded"]
                v, emb = self.parts_of(x, emb).get(item), None
                if not v:
                    raise RuntimeError("the original of item %d is not offered" % item)
                return self.download(x, item, n_parts, v["url"], row, v.get("type"))
            except (AuthError, Stop):
                raise
            except Exception as e:
                last = repr(e)
                self.log("retry", attempt + 1, x["id"], item, last)
                time.sleep(min(60, 5 * 2**attempt))
                row = self.row(key)
        raise RuntimeError(last)

    def download(self, x, item, n_parts, url, row, ext_hint=None):
        key = (x["id"], item)
        rel = row[0] if row else None
        part = os.path.join(self.dest, rel) + ".part" if rel else None
        have = os.path.getsize(part) if part and os.path.exists(part) else 0
        r = requests.get(url, headers={"Range": "bytes=%d-" % have}, stream=True, timeout=(30, 120))
        try:
            if r.status_code == 416 and have:  # the .part does not fit the server's file: start again
                r.close()
                os.remove(part)
                raise RuntimeError("stale partial file removed")
            if r.status_code != 206:
                raise RuntimeError("download answered http %d" % r.status_code)
            m = re.match(r"bytes (\d+)-(\d+)/(\d+)", r.headers.get("Content-Range", ""))
            if not m or int(m.group(1)) != have:
                raise RuntimeError("unexpected Content-Range %r" % r.headers.get("Content-Range"))
            total = int(m.group(3))
            etag = r.headers.get("ETag", "").strip('"')
            if row and row[1] and row[1] != total and have:  # the cloud file changed since the partial
                r.close()
                os.remove(part)
                with self.lock:
                    self.db.execute("update files set size=? where media_id=? and item=?", (total, *key))
                    self.db.commit()
                raise RuntimeError("size changed in the cloud, partial removed")
            if not rel:
                cd = re.search(r'filename="?([^";]+)', r.headers.get("Content-Disposition", ""))
                with self.lock:
                    rel = self.assign_path(x, item, n_parts, cd.group(1).strip() if cd else None, ext_hint)
                    self.paths[rel.lower()] = key
                    self.db.execute(
                        "insert or replace into files values (?,?,?,?,?,?,?,?,?)",
                        (x["id"], item, rel, total, etag, "partial", x.get("captured_at"), None, None),
                    )
                    self.db.commit()
                part = os.path.join(self.dest, rel) + ".part"
                os.makedirs(os.path.dirname(part), exist_ok=True)
            if shutil.disk_usage(self.dest).free < MIN_FREE + (total - have):
                self.stopping = True
                raise Stop("target disk is nearly full")
            got = 0
            with open(part, "ab") as f:
                for chunk in r.iter_content(CHUNK):
                    f.write(chunk)
                    got += len(chunk)
                    with self.lock:
                        self.n["bytes"] += len(chunk)
                    if self.stopping or (got % (64 * CHUNK) < CHUNK and os.path.exists(self.stop_file)):
                        self.stopping = True
                        raise Stop()
        finally:
            r.close()
        size = os.path.getsize(part)
        if size != total:
            raise RuntimeError("got %d of %d bytes" % (size, total))
        if re.fullmatch(r"[0-9a-f]{32}", etag):  # a plain MD5 (single-part upload): check the content
            h = hashlib.md5()
            with open(part, "rb") as f:
                for b in iter(lambda: f.read(CHUNK), b""):
                    h.update(b)
            if h.hexdigest() != etag:
                os.remove(part)
                raise RuntimeError("MD5 does not match the server's, file removed")
        full = os.path.join(self.dest, rel)
        os.replace(part, full)
        try:
            ts = datetime.fromisoformat((x.get("captured_at") or "").replace("Z", "+00:00")).timestamp()
            if ts > 0:
                os.utime(full, (ts, ts))
        except (ValueError, OSError, OverflowError):
            pass
        with self.lock:
            self.db.execute(
                "update files set status='done', size=?, etag=?, done_at=? where media_id=? and item=?",
                (total, etag, datetime.now(timezone.utc).isoformat(timespec="seconds"), *key),
            )
            self.db.commit()
            self.n["files"] += 1
        self.log("OK", rel, total)
        return "done", total

    # ---------- one media item (1..n files)
    def fetch_media(self, x):
        self.check_stop()
        emb = self.api("/media/%s/download" % x["id"])["_embedded"]
        parts = self.parts_of(x, emb)
        if not parts:
            # The cloud offers no original at all: a fact to record, not an error. Retried on each run (one API call).
            note = "unavailable: the cloud offers no original (checked %s)" % datetime.now().isoformat(timespec="seconds")
            self.log("UNAVAILABLE", x["id"], x.get("filename"), "the cloud offers no original")
            with self.lock:
                self.db.execute(
                    "insert or replace into media values (?,?,?,?,?,?,?,?,?)",
                    (x["id"], x["type"], x.get("filename"), x.get("captured_at"), x.get("item_count"), 0,
                     "unavailable", datetime.now(timezone.utc).isoformat(timespec="seconds"), note),
                )
                self.db.commit()
                self.n["unavailable"] = self.n.get("unavailable", 0) + 1
            return
        note = None
        if x.get("item_count") and len(parts) != x["item_count"]:
            note = "cloud lists %s items, %d originals offered" % (x["item_count"], len(parts))
            self.log("NOTE", x["id"], x.get("filename"), note)
        refused = []
        for item in sorted(parts):
            try:
                res, _ = self.fetch_file(x, item, len(parts), emb if item == min(parts) else None)
            except RuntimeError as e:
                if "http 403" not in str(e):
                    raise
                # The cloud refused this part on every try with a fresh link: the other parts still go on.
                refused.append(item)
                self.log("REFUSED by cloud (403) after retries:", x["id"], x.get("filename"), "part", item)
                continue
            if res == "skip":
                with self.lock:
                    self.n["skipped"] += 1
        status = "partial" if refused else "done"
        if refused:
            note = ((note + "; ") if note else "") + "refused by cloud (403): parts %s; retried on the next run" % refused
        with self.lock:
            self.db.execute(
                "insert or replace into media values (?,?,?,?,?,?,?,?,?)",
                (x["id"], x["type"], x.get("filename"), x.get("captured_at"), x.get("item_count"), len(parts),
                 status, datetime.now(timezone.utc).isoformat(timespec="seconds"), note),
            )
            self.db.commit()
            if not refused:
                self.n["media_done"] += 1

    # ---------- the run
    def status(self, todo_n, todo_bytes, final=False):
        el = max(1, time.time() - self.t0)
        s = dict(self.n, todo_media=todo_n, todo_gb=round(todo_bytes / 1e9, 1), gb=round(self.n["bytes"] / 1e9, 2),
                 mb_s=round(self.n["bytes"] / 1e6 / el, 1), minutes=round(el / 60, 1), final=final,
                 at=datetime.now().isoformat(timespec="seconds"))
        json.dump(s, open(os.path.join(self.meta, "status.json"), "w"))
        print(json.dumps(s), flush=True)

    def run(self):
        a = self.args
        if os.path.exists(self.stop_file):
            os.remove(self.stop_file)
        self.api("/media/user")
        lib = self.list_library()
        done = {r[0] for r in self.db.execute("select media_id from media where status='done'")}
        todo, not_ready = [], 0
        for x in lib:
            if a.type and x["type"] not in a.type:
                continue
            if a.month and not (x.get("captured_at") or "").startswith(tuple(a.month)):
                continue
            if a.max_size and (x.get("file_size") or 0) > a.max_size:
                continue
            if x.get("ready_to_view") not in ("ready", None) and x["type"] != "Photo":
                if x.get("ready_to_view") == "uploading":
                    not_ready += 1
                    continue
            if x["id"] in done and not a.verify:
                continue
            todo.append(x)
        todo.sort(key=lambda x: x.get("captured_at") or "", reverse=True)  # newest first
        if a.limit:
            todo = todo[: a.limit]
        todo_bytes = sum(x.get("file_size") or 0 for x in todo)
        self.log("RUN library", len(lib), "recorded done", len(done), "to do", len(todo), "GB", round(todo_bytes / 1e9, 1),
                 "still uploading", not_ready)
        print("library %d items, already recorded %d, to do %d (%.1f GB), still uploading %d"
              % (len(lib), len(done), len(todo), todo_bytes / 1e9, not_ready), flush=True)
        code, last = 0, time.time()
        self.t0 = time.time()
        with ThreadPoolExecutor(a.workers) as ex:
            futs = {ex.submit(self.fetch_media, x): x for x in todo}
            left = len(todo)
            for f in as_completed(futs):
                x = futs[f]
                left -= 1
                try:
                    f.result()
                except Stop:
                    code = code or 2
                except AuthError as e:
                    self.stopping = True
                    code = 3
                    self.log("AUTH", e)
                except Exception as e:
                    with self.lock:
                        self.n["errors"] += 1
                        self.db.execute(
                            "insert or replace into media values (?,?,?,?,?,?,?,?,?)",
                            (x["id"], x["type"], x.get("filename"), x.get("captured_at"), x.get("item_count"), None,
                             "error", datetime.now(timezone.utc).isoformat(timespec="seconds"), repr(e)[:500]),
                        )
                        self.db.commit()
                    self.log("ERROR", x["id"], x.get("filename"), repr(e))
                if time.time() - last > 60:
                    last = time.time()
                    self.status(left, todo_bytes - self.n["bytes"])
        self.status(0, 0, final=True)
        print({0: "finished", 2: "stopped (STOP file or disk nearly full)", 3: "login token expired: renew .auth.json"}[code])
        return code


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dest", required=True, help="target folder")
    p.add_argument("--auth", default=".auth.json", help="json file with gp_access_token and gp_user_id")
    p.add_argument("--workers", type=int, default=4, help="parallel downloads")
    p.add_argument("--limit", type=int, default=0, help="only the first N items (a trial)")
    p.add_argument("--type", nargs="*", help="only these types: Photo Video TimeLapseVideo Burst MultiClipEdit")
    p.add_argument("--month", nargs="*", help="only items captured in these months / years, e.g. 2026-08 2025")
    p.add_argument("--max-size", type=int, default=0, help="skip items larger than this many bytes")
    p.add_argument("--verify", action="store_true", help="also re-check recorded items against the disk")
    p.add_argument("--verbose", action="store_true")
    sys.exit(Sync(p.parse_args()).run())


if __name__ == "__main__":
    main()
