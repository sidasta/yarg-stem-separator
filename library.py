"""Library state, bulk queue, and commit / skip / undo for staged splits.

State lives in staging/state.json, keyed by song folder path:
  pending    found by a scan, waiting to be split
  split      staged and waiting for review
  failed     splitting raised an error (see "error")
  committed  stems written into the song folder (song.<ext> backed up as song.<ext>.orig)
  skipped    reviewed and rejected; song folder untouched

Committing writes stemsplit-commit.json into the song folder listing the files it added,
so undo removes exactly those and restores the original song audio from the backup.
Songs may start as song.ogg, .opus, .mp3 or .wav; the new tracks are always .ogg.
"""

import contextlib
import hashlib
import json
import os
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

import rbcon as con
import stemsplit

RECORD_NAME = "stemsplit-commit.json"
TMP_SUFFIX = ".stemsplit-tmp"


def state_path(staging):
    return Path(staging) / "state.json"


@contextlib.contextmanager
def _lock(staging, timeout=30):
    """Cross-process lock so the queue and the review server can both update state."""
    lock = Path(staging) / "state.lock"
    deadline = time.time() + timeout
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            with contextlib.suppress(OSError):
                if time.time() - lock.stat().st_mtime > 60:  # left behind by a crashed process
                    lock.unlink()
                    continue
            if time.time() > deadline:
                raise TimeoutError(f"state is locked: {lock}")
            time.sleep(0.05)
    try:
        yield
    finally:
        os.close(fd)
        with contextlib.suppress(OSError):
            lock.unlink()


def load_state(staging):
    try:
        return json.loads(state_path(staging).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"songs": {}}


def _save_state(staging, state):
    path = state_path(staging)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, path)


@contextlib.contextmanager
def edit_state(staging):
    """Load, let the caller modify, and atomically save the state under the lock."""
    Path(staging).mkdir(parents=True, exist_ok=True)
    with _lock(staging):
        state = load_state(staging)
        yield state
        _save_state(staging, state)


def _now():
    return datetime.now().isoformat(timespec="seconds")


def set_song(state, source, **fields):
    entry = state["songs"].setdefault(str(source), {"name": Path(source).name})
    entry.update(fields, updated=_now())
    return entry


def staged_folders(staging, source=None, kinds=("split",)):
    """{folder name: manifest} for staged splits (or other kinds, e.g. "vocals"), optionally for one song."""
    out = {}
    for m in sorted(Path(staging).glob("*/manifest.json")):
        data = stemsplit.read_manifest(m.parent)
        if data and data.get("kind") in kinds and (source is None or data.get("source") == str(source)):
            out[m.parent.name] = data
    return out


def sync_staged(staging):
    """Adopt staged splits that the state file doesn't know about (e.g. made with `split`)."""
    with edit_state(staging) as state:
        for folder, m in staged_folders(staging).items():
            if m.get("variant_of"):
                continue
            entry = state["songs"].get(m["source"])
            if entry is None or entry.get("status") in ("pending", "failed"):
                set_song(state, m["source"], status="split", staged=folder, flags=m.get("flags", []))


# Files that are never CON packages, so scans don't open them.
NOT_CON_EXTS = {".ogg", ".opus", ".mp3", ".wav", ".flac", ".mid", ".midi", ".chart", ".ini", ".png", ".jpg",
                ".jpeg", ".webm", ".mp4", ".avi", ".mkv", ".txt", ".json", ".bak", ".orig", ".dta", ".mogg",
                ".sng", ".zip", ".rar", ".7z", ".exe", ".dll", ".lnk", ".url", ".tmp"}


def con_backup_dir(staging):
    """Where committed CON files are moved: outside the library, next to the staging folder."""
    return Path(staging).resolve().parent / "con-backups"


def con_work_dir(staging):
    return Path(staging) / "_con"


def find_cons(roots):
    """Rock Band CON packages under roots (detected by their file header, not their name)."""
    for root in map(Path, roots):
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for f in filenames:
                p = Path(dirpath) / f
                if p.suffix.lower() in NOT_CON_EXTS or f.lower() == "desktop.ini":
                    continue
                try:
                    if p.stat().st_size < 64 * 1024:
                        continue
                except OSError:
                    continue
                if con.looks_like_con(p):
                    yield p.resolve()


def find_songs(roots):
    """Song folders under roots that have a single song audio file and no separate stems yet."""
    for root in map(Path, roots):
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            names = {f.lower() for f in filenames}
            has_audio = any(f"song{ext}" in names for ext in stemsplit.SONG_EXTS)
            if not has_audio or not names & {"song.ini", "notes.mid", "notes.chart"}:
                continue
            song_dir = Path(dirpath).resolve()
            if not stemsplit.existing_stems(song_dir):
                yield song_dir


# ---------------------------------------------------------------- settings

DEFAULT_SETTINGS = {"roots": [], "model": stemsplit.DEFAULT_MODEL, "auto_variants": True, "retry_failed": False,
                    "charter_name": ""}  # added to song.ini's charter credits for charts made or fixed here


def load_settings(staging):
    try:
        saved = json.loads((Path(staging) / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = {}
    return {**DEFAULT_SETTINGS, **{k: v for k, v in saved.items() if k in DEFAULT_SETTINGS}}


def save_settings(staging, settings):
    path = Path(staging) / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(settings, indent=1), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- queue

def scan(roots, staging, retry_failed=False):
    """Register newly found songs (folders and convertible CONs) as pending.

    Returns (found count, list of sources to split, {CON status: count},
    {status: [names]} for found songs that won't be split, e.g. ones you skipped)."""
    sync_staged(staging)
    found = list(find_songs(roots))
    cons = {}
    for path in find_cons(roots):  # inspect each CON once; re-inspect only if the file changes
        st = path.stat()
        cons[str(path)] = (st.st_size, int(st.st_mtime))
    with edit_state(staging) as state:
        cache = state.setdefault("cons", {})
    for key, (size, mtime) in cons.items():
        c = cache.get(key)
        if not c or c.get("size") != size or c.get("mtime") != mtime:
            cache[key] = {**con.inspect(key), "size": size, "mtime": mtime}
    con_counts = {}
    with edit_state(staging) as state:
        state["cons"] = {k: v for k, v in cache.items() if k in cons}
        for song_dir in found:
            if str(song_dir) not in state["songs"]:
                set_song(state, song_dir, status="pending")
        for key, info in state["cons"].items():
            con_counts[info["status"]] = con_counts.get(info["status"], 0) + 1
            if info["status"] == "convertible" and key not in state["songs"]:
                set_song(state, key, status="pending", kind="con", name=f"{info['artist']} - {info['name']}")
        todo = [Path(s) for s, e in state["songs"].items()
                if e["status"] == "pending" or (retry_failed and e["status"] == "failed")]
        # Found this time but not going to be split: say why, so the count isn't a mystery.
        found_keys = [str(d) for d in found] + [k for k, v in state["cons"].items() if v["status"] == "convertible"]
        held = {}
        for key in found_keys:
            e = state["songs"].get(key, {})
            if e.get("status") in ("skipped", "split", "failed") and Path(key) not in todo:
                held.setdefault(e["status"], []).append(e.get("name", Path(key).name))
    todo = [s for s in todo if (s.is_file() if str(s) in cons else stemsplit.song_audio(s))]
    return len(found) + con_counts.get("convertible", 0), todo, con_counts, held


def describe_held(held):
    labels = {"skipped": ("you skipped earlier", "un-skip under Skipped on the left to split it"),
              "split": ("already split and waiting for your review", ""),
              "failed": ("failed before", "tick “Retry songs that failed before” to try again")}
    parts = []
    for status, names in sorted(held.items()):
        label, hint = labels[status]
        parts.append(f"{len(names)} {label} ({', '.join(sorted(names))})" + (f", {hint}" if hint else ""))
    return "; ".join(parts)


def _split_source(source, model, staging, entry):
    """Split a song folder, or extract a CON into staging and split that."""
    if entry.get("kind") != "con":
        return stemsplit.split_song(source, model, staging)
    key = hashlib.sha1(str(source).encode()).hexdigest()[:8]
    work = con_work_dir(staging) / key / con.safe_folder_name(entry["name"])
    if work.parent.exists():
        shutil.rmtree(work.parent)
    con.extract(source, work)
    extra = {"con": {"path": str(source), "sha1": _sha1(source), "work_dir": str(work), "folder_name": work.name}}
    return stemsplit.split_song(work, model, staging, source=str(source), extra=extra)


def suggested_fill(report):
    """Charted stems the model mostly missed, in fill priority order."""
    low = {stem for stem, e in report["stems"].items()
           if report["charted"].get(stem) and e.get("chart_coverage") is not None
           and e["chart_coverage"] < stemsplit.FLAG_COVERAGE}
    return [s for s in stemsplit.FILL_ORDER if s in low]


def run_queue(roots, staging, model=stemsplit.DEFAULT_MODEL, retry_failed=False, limit=0, auto_variants=True,
              log=print, progress=None, should_stop=lambda: False):
    """Split every pending song under roots. Safe to interrupt; re-running carries on.

    auto_variants: for flagged songs, also build a "fill from other + gated song" variant.
    progress(dict) is called before each song and at the end; should_stop() is checked between songs.
    """
    staging = Path(staging)
    found, todo, con_counts, held = scan(roots, staging, retry_failed)
    if limit:
        todo = todo[:limit]
    names = {s: e.get("name", Path(s).name) for s, e in load_state(staging)["songs"].items()}
    log(f"Found {found} single-file songs; {len(todo)} to split now.")
    if held:
        log("Not splitting: " + describe_held(held))
    if con_counts:
        log("CON files: " + describe_cons(con_counts))
    stats = {"total": len(todo), "done": 0, "flagged": 0, "failed": 0, "current": None, "eta_min": None}
    t0 = time.time()
    for i, song_dir in enumerate(todo, 1):
        if should_stop():
            log("Stopped. Start again any time to carry on where it left off.")
            break
        if stats["done"] + stats["failed"]:
            per_song = (time.time() - t0) / (stats["done"] + stats["failed"])
            stats["eta_min"] = round(per_song * (len(todo) - i + 1) / 60)
        name = names.get(str(song_dir), song_dir.name)
        stats["current"] = name
        if progress:
            progress(dict(stats))
        eta = f", ~{stats['eta_min']} min left" if stats["eta_min"] is not None else ""
        log(f"[{i}/{len(todo)}{eta}] {name}")
        try:
            entry = load_state(staging)["songs"].get(str(song_dir), {})
            folder, report = _split_source(song_dir, model, staging, entry)
        except Exception as e:  # keep going; the song is marked failed with the reason
            stats["failed"] += 1
            log(f"   FAILED: {e}")
            with edit_state(staging) as state:
                set_song(state, song_dir, status="failed", error=f"{type(e).__name__}: {e}")
            continue
        stats["done"] += 1
        kept = [e["file"] for e in report["stems"].values() if e.get("kept") and e["file"] != "song"]
        log(f"   {report['seconds']}s, stems: {', '.join(kept) or 'none'}")
        for flag in report["flags"]:
            log(f"   ! {flag}")
        stats["flagged"] += bool(report["flags"])
        with edit_state(staging) as state:
            set_song(state, song_dir, status="split", staged=folder, flags=report["flags"], error=None)
        fill = suggested_fill(report) if auto_variants and report["flags"] else []
        if fill:
            try:
                stemsplit.remix(staging / folder, fill, -15.0)
                log(f"   prepared variant: {'+'.join(stemsplit.FILL_LABEL[s] for s in fill)} from other, song gated")
            except Exception as e:
                log(f"   (could not prepare variant: {e})")
    stats["current"] = None
    if progress:
        progress(dict(stats))
    log(f"Split {stats['done']} songs ({stats['flagged']} flagged for a closer listen), {stats['failed']} failed.")
    return stats


def describe_cons(counts):
    labels = {"convertible": "single-mix, will be split", "encrypted": "encrypted audio, skipped",
              "multitrack": "already have separate tracks, skipped", "pack": "multi-song packs, skipped",
              "unsupported": "unreadable, skipped"}
    return "; ".join(f"{n} {labels.get(k, k)}" for k, n in sorted(counts.items()))


def cmd_queue(args):
    try:
        run_queue(args.roots, args.staging, args.model, args.retry_failed, args.limit,
                  auto_variants=not args.no_variants, log=lambda m: print(m, flush=True))
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to carry on where it left off.")


def vocals_undecided(entry, manifest):
    """True when a staged split has no vocals charted and it hasn't been marked as an instrumental."""
    return bool(manifest) and manifest.get("charted", {}).get("vocals") is False and not entry.get("instrumental")


def set_instrumental(staging, source, value):
    with edit_state(staging) as state:  # not set_song: for a committed song, "updated" is when it was committed
        state["songs"][str(source)]["instrumental"] = bool(value)


def commit_ready(staging):
    """Commit the plain split of every unflagged song waiting for review. Returns (committed, errors).

    Songs with no vocals charted are left for review too, unless marked as instrumentals."""
    committed, errors = [], []
    manifests = staged_folders(staging)
    for source, e in list(load_state(staging)["songs"].items()):
        if e.get("status") != "split" or e.get("flags") or not e.get("staged"):
            continue
        if vocals_undecided(e, manifests.get(e["staged"])):
            continue
        try:
            commit(staging, e["staged"])
            committed.append(e["name"])
        except (ValueError, OSError) as err:
            errors.append(f"{e['name']}: {err}")
    return committed, errors


# ---------------------------------------------------------------- commit / skip / undo

def _sha1(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _remove_staged(staging, source):
    for folder, m in staged_folders(staging, source, kinds=("split", "vocals")).items():
        shutil.rmtree(Path(staging) / folder, ignore_errors=True)
        work = Path((m.get("con") or {}).get("work_dir", ""))
        if m.get("con") and con_work_dir(staging).resolve() in work.resolve().parents:
            shutil.rmtree(work.parent, ignore_errors=True)


def commit(staging, folder):
    """Write a staged split (base or variant) into its song folder."""
    staging = Path(staging)
    staged = staging / folder
    m = stemsplit.read_manifest(staged)
    if not m or m.get("kind") != "split":
        raise ValueError("not a staged split")
    if m.get("con"):
        return _commit_con(staging, staged, m)
    song_dir = Path(m["source"])
    song_file = m.get("song_file", "song.ogg")
    song = song_dir / song_file
    backup = song_file + ".orig"
    if not song.exists():
        raise ValueError(f"{song} no longer exists")
    if list(song_dir.glob("song.*.orig")) or (song_dir / RECORD_NAME).exists():
        raise ValueError(f"{song_dir.name} already has a backup or commit record; undo or tidy it first")
    if _sha1(song) != _sha1(staged / m.get("original_file", "original.ogg")):
        raise ValueError(f"{song_file} has changed since it was split; re-split it first")
    new_files = sorted(p.name for p in staged.glob("*.ogg") if not p.name.startswith("original."))
    # song.ogg may only be overwritten when it is the file being replaced
    clash = [n for n in new_files if n != song_file and (song_dir / n).exists()]
    if clash or stemsplit.existing_stems(song_dir):
        raise ValueError(f"song folder already has files that would be overwritten: {', '.join(clash or stemsplit.existing_stems(song_dir))}")
    chart = _generated_chart(m)
    if chart:
        _check_chart_source(song_dir, m["vocals_chart"], chart)

    # Copy to temporary names first, so a failure part-way leaves the song folder as it was.
    tmp = []
    try:
        for name in new_files:
            shutil.copy2(staged / name, song_dir / (name + TMP_SUFFIX))
            tmp.append(name)
        for name, src in chart:
            shutil.copy2(src, song_dir / (name + TMP_SUFFIX))
            tmp.append(name)
        song.rename(song_dir / backup)
    except Exception:
        for name in tmp:
            (song_dir / (name + TMP_SUFFIX)).unlink(missing_ok=True)
        raise
    chart_backups = _back_up_chart(song_dir, m["vocals_chart"], chart) if chart else {}
    for name in tmp:
        os.replace(song_dir / (name + TMP_SUFFIX), song_dir / name)
    record = {"committed": _now(), "variant": _variant_label(m), "model": m.get("model"),
              "files": [n for n in new_files if n != song_file], "replaced": song_file, "backup": backup}
    if chart:
        record["chart_backups"] = chart_backups
        record["files"] += [n for n, _ in chart if n not in chart_backups]
    (song_dir / RECORD_NAME).write_text(json.dumps(record, indent=2), encoding="utf-8")
    with edit_state(staging) as state:
        set_song(state, song_dir, status="committed", staged=None, variant=record["variant"],
                 files=record["files"], flags=m.get("flags", []))
    _remove_staged(staging, song_dir)
    return record


CHART_FILES = ("notes.mid", "song.ini")
# A notes.chart is converted to notes.mid when vocals are added, and kept only as a backup:
# with both files in the folder, the game would pick one of them.
RETIRED_CHART = "notes.chart"


def _check_chart_source(song_dir, vocals_chart, chart):
    """Refuse to commit a generated chart if the song's own chart changed or a backup is in the way."""
    source = vocals_chart.get("source_file", "notes.mid")
    if not (song_dir / source).exists() or _sha1(song_dir / source) != vocals_chart["source_sha1"]:
        raise ValueError(f"{source} has changed since the vocals were charted; add the vocals again")
    names = [n for n, _ in chart] + ([RETIRED_CHART] if source == RETIRED_CHART else [])
    old = [n + ".orig" for n in names if (song_dir / (n + ".orig")).exists()]
    if old:
        raise ValueError(f"{song_dir.name} already has {', '.join(old)}; move it out of the way first")


def _back_up_chart(song_dir, vocals_chart, chart):
    """Keep the song's own chart files as .orig (like the audio). Returns {file: backup}."""
    backups = {}
    names = [n for n, _ in chart] + ([RETIRED_CHART] if vocals_chart.get("source_file") == RETIRED_CHART else [])
    for name in names:
        if (song_dir / name).exists():
            os.replace(song_dir / name, song_dir / (name + ".orig"))
            backups[name] = name + ".orig"
    return backups


def _generated_chart(m):
    """[(file name, staged path)] of a chart made on the review page (vocals added), else []."""
    if not m.get("vocals_chart"):
        return []
    files = [(n, Path(m["chart_dir"]) / n) for n in CHART_FILES if (Path(m["chart_dir"]) / n).exists()]
    if not files:
        raise ValueError("the generated vocal chart is missing; add the vocals again")
    return files


def _variant_label(m):
    variant = m.get("variant") or "plain split"
    if not m.get("variant") and m.get("variant_of"):  # variants made before the label was stored
        variant = m["song"][len(m["variant_of"]):].strip().strip("[]") or variant
    return variant


def _commit_con(staging, staged, m):
    """Create a song folder next to the CON from the staged split, then move the CON to the backup folder."""
    info = m["con"]
    con_path = Path(info["path"])
    work = Path(info["work_dir"])
    if not con_path.is_file():
        raise ValueError(f"{con_path.name} no longer exists")
    if _sha1(con_path) != info["sha1"]:
        raise ValueError(f"{con_path.name} has changed since it was split; re-split it first")
    target = con_path.parent / info["folder_name"]
    # A CON with no extension is often named exactly "Artist - Title", so the folder's name is the CON's own:
    # that's fine, as the CON is moved out of the way before the folder takes its place.
    if target.exists() and not target.samefile(con_path):
        raise ValueError(f"a folder named \"{target.name}\" already exists next to the CON file")
    building = target.with_name(target.name + TMP_SUFFIX)
    shutil.rmtree(building, ignore_errors=True)
    building.mkdir()
    created, chart = [], dict(_generated_chart(m))
    try:
        for extra in ("notes.mid", "song.ini", "album.png"):
            src = chart.get(extra, work / extra)
            if src.exists():
                shutil.copy2(src, building / extra)
                created.append(extra)
        for p in sorted(staged.glob("*.ogg")):
            if not p.name.startswith("original."):
                shutil.copy2(p, building / p.name)
                created.append(p.name)
        backup_dir = con_backup_dir(staging) / hashlib.sha1(str(con_path).encode()).hexdigest()[:8]
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = backup_dir / con_path.name
        shutil.move(str(con_path), str(backup))
    except Exception:
        shutil.rmtree(building, ignore_errors=True)
        raise
    try:
        os.replace(building, target)
    except Exception:
        shutil.move(str(backup), str(con_path))
        shutil.rmtree(building, ignore_errors=True)
        raise
    record = {"committed": _now(), "variant": _variant_label(m), "model": m.get("model"), "files": created,
              "con": {"original": str(con_path), "backup": str(backup)}}
    (target / RECORD_NAME).write_text(json.dumps(record, indent=2), encoding="utf-8")
    with edit_state(staging) as state:
        set_song(state, con_path, status="committed", staged=None, variant=record["variant"], files=created,
                 flags=m.get("flags", []), folder=str(target), con_backup=str(backup))
    _remove_staged(staging, con_path)
    return record


def _undo_con(staging, folder, record):
    original, backup = Path(record["con"]["original"]), Path(record["con"]["backup"])
    # the folder took the CON's own name (an extensionless CON named "Artist - Title"): it must go first
    in_place = original.exists() and original.samefile(folder)
    if original.exists() and not in_place:
        raise ValueError(f"{original.name} already exists again in the library; not overwriting it")
    if not backup.is_file():
        raise ValueError(f"the backed-up CON file is missing: {backup}")
    # the folder came from the CON, so chart backups from adding vocals later go too
    ours = {n for n in record["files"] + [b for b in record.get("chart_backups", {}).values() if b.endswith(".orig")]
            if Path(n).name == n} | {RECORD_NAME}
    if in_place:
        extra = sorted(p.name for p in folder.iterdir() if p.name not in ours)
        if extra:
            raise ValueError(f"{folder.name} has files added since the commit ({', '.join(extra)}); move them out "
                             "first, as the CON file goes back in the folder's place")
    else:
        shutil.move(str(backup), str(original))
    for name in ours - {RECORD_NAME}:
        (folder / name).unlink(missing_ok=True)
    (folder / RECORD_NAME).unlink()
    if in_place:
        folder.rmdir()
        shutil.move(str(backup), str(original))
    else:
        with contextlib.suppress(OSError):
            folder.rmdir()  # only removed if nothing else was added to it since
    with contextlib.suppress(OSError):
        backup.parent.rmdir()
    with edit_state(staging) as state:
        set_song(state, original, status="pending", staged=None, variant=None, files=None, flags=[],
                 folder=None, con_backup=None, needs_vocals=False, vocals_added=False, vocals_checked=None)
    _remove_staged(staging, original)  # a vocal chart staged for the committed song
    return record


def undo(staging, source):
    """Remove the files a commit added and restore the original song audio (or CON file).

    source: a song folder, or a CON file path that was converted."""
    entry = load_state(staging)["songs"].get(str(source), {})
    if entry.get("kind") == "con" and entry.get("folder"):
        source = entry["folder"]
    song_dir = Path(source)
    record_path = song_dir / RECORD_NAME
    if record_path.exists():
        record = json.loads(record_path.read_text(encoding="utf-8"))
        if record.get("con"):
            return _undo_con(staging, song_dir, record)
    if not record_path.exists():
        raise ValueError(f"no commit to undo in {song_dir.name}")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    backup, replaced = record.get("backup", "song.ogg.orig"), record.get("replaced", "song.ogg")
    if Path(backup).name != backup or Path(replaced).name != replaced or not (song_dir / backup).exists():
        raise ValueError(f"the backup of the original audio is missing in {song_dir.name}")
    chart_backups = {n: b for n, b in record.get("chart_backups", {}).items()
                     if n in CHART_FILES + (RETIRED_CHART,) and b == n + ".orig"}
    missing = [b for b in chart_backups.values() if not (song_dir / b).exists()]
    if missing:
        raise ValueError(f"the backup of the original chart is missing in {song_dir.name}: {', '.join(missing)}")
    for name in record["files"]:
        if Path(name).name == name:  # only plain file names from our own record
            (song_dir / name).unlink(missing_ok=True)
    os.replace(song_dir / backup, song_dir / replaced)
    for name, bak in chart_backups.items():
        os.replace(song_dir / bak, song_dir / name)
    record_path.unlink()
    with edit_state(staging) as state:
        set_song(state, song_dir, status="pending", staged=None, variant=None, files=None, flags=[],
                 needs_vocals=False, vocals_added=False, vocals_checked=None)
    _remove_staged(staging, song_dir)  # a vocal chart staged for the committed song
    return record


# ---------------------------------------------------------------- vocals for songs committed earlier
# Songs split before their chart could be read (e.g. notes.chart songs) may have a vocals.ogg
# but no vocal part. Their vocals are charted from that vocals.ogg and staged as kind "vocals";
# committing writes only the chart (notes.mid, song.ini) and records it in the commit record,
# so undoing the whole commit still restores everything.

def _song_folder(source, entry):
    return Path(entry.get("folder") or source)  # CON songs live in the folder made from the CON


def _read_record(song_dir):
    try:
        return json.loads((Path(song_dir) / RECORD_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_record(song_dir, record):
    (Path(song_dir) / RECORD_NAME).write_text(json.dumps(record, indent=2), encoding="utf-8")


_vocals_check = threading.Lock()


def check_committed_vocals(staging):
    """Mark committed songs that have a vocals.ogg but no vocals in their chart (needs_vocals).

    Each chart is read again only when it changes; the first run reads every committed
    song's chart (a few minutes for a large library), so the review page runs this in the
    background. Results are saved as it goes. Returns how many songs need vocals, or None
    if a check is already running."""
    if not _vocals_check.acquire(blocking=False):
        return None
    try:
        found = {}

        def save():
            with edit_state(staging) as state:  # not set_song: "updated" is when the song was committed
                for source, (needs, key) in found.items():
                    e = state["songs"].get(source)
                    if e and e.get("status") == "committed":
                        e.update(needs_vocals=needs, vocals_checked=key)
            found.clear()

        songs = {s: dict(e) for s, e in load_state(staging)["songs"].items() if e.get("status") == "committed"}
        read = 0
        for source, e in songs.items():
            song_dir = _song_folder(source, e)
            chart = stemsplit.chart_file(song_dir) if song_dir.is_dir() else None
            if chart is None or not (song_dir / "vocals.ogg").exists() or _read_record(song_dir) is None:
                if e.get("needs_vocals") or e.get("vocals_checked"):
                    found[source] = (False, None)
                continue
            st = chart.stat()
            key = [chart.name, st.st_size, st.st_mtime_ns]
            if e.get("vocals_checked") != key:
                charted = stemsplit.charted_from_mid(song_dir)
                found[source] = (charted is not None and charted["vocals"] is False, key)
                read += 1
                if read % 25 == 0:
                    save()
        save()
        return sum(1 for e in load_state(staging)["songs"].values()
                   if e.get("status") == "committed" and e.get("needs_vocals"))
    finally:
        _vocals_check.release()


def vocals_check_running():
    return _vocals_check.locked()


def stage_committed_vocals(staging, source, lyrics, log=print):
    """Chart vocals for a committed song from its vocals.ogg, staged for review. Returns the folder name."""
    import vocals
    entry = load_state(staging)["songs"].get(str(source), {})
    if entry.get("status") != "committed":
        raise ValueError("this song isn't committed")
    song_dir = _song_folder(source, entry)
    record = _read_record(song_dir)
    if record is None:
        raise ValueError(f"{song_dir.name} has no commit record")
    if record.get("vocals"):
        raise ValueError("vocals were already added to this song; remove them first")
    with edit_state(staging) as state:  # kept so they can be offered again
        state["songs"][str(source)].update(lyrics=lyrics, instrumental=False)
    folder = next(iter(staged_folders(staging, source, kinds=("vocals",))), None)
    if folder is None:
        folder = f"{song_dir.name} [vocals]"
        if (Path(staging) / folder).exists():
            folder = f"{song_dir.name} ~{hashlib.sha1(str(source).encode()).hexdigest()[:6]} [vocals]"
    backup = record.get("backup")
    original = song_dir / backup if backup and Path(backup).name == backup else None
    vocals.stage_committed(song_dir, Path(staging) / folder, lyrics, source=str(source), original=original, log=log,
                           credit=load_settings(staging)["charter_name"])
    return folder


def _staged_vocals(staging, folder):
    staged = Path(staging) / folder
    m = stemsplit.read_manifest(staged)
    if not m or m.get("kind") != "vocals":
        raise ValueError("not a staged vocal chart")
    return staged, m


def commit_vocals(staging, folder):
    """Write a vocal chart staged for a committed song into its folder; its own chart files become .orig."""
    staged, m = _staged_vocals(staging, folder)
    song_dir = Path(m["song_dir"])
    record = _read_record(song_dir)
    if record is None:
        raise ValueError(f"{song_dir.name} has no commit record any more")
    chart = _generated_chart(m)
    _check_chart_source(song_dir, m["vocals_chart"], chart)
    tmp = []
    try:
        for name, src in chart:
            shutil.copy2(src, song_dir / (name + TMP_SUFFIX))
            tmp.append(name)
    except Exception:
        for name in tmp:
            (song_dir / (name + TMP_SUFFIX)).unlink(missing_ok=True)
        raise
    backups = _back_up_chart(song_dir, m["vocals_chart"], chart)
    for name in tmp:
        os.replace(song_dir / (name + TMP_SUFFIX), song_dir / name)
    added = [n for n, _ in chart if n not in backups]
    record["vocals"] = {"added": _now(), "files": added, "chart_backups": backups}
    record["files"] = record.get("files", []) + [n for n in added if n not in record.get("files", [])]
    record["chart_backups"] = {**record.get("chart_backups", {}), **backups}
    _write_record(song_dir, record)
    with edit_state(staging) as state:
        e = state["songs"].get(m["source"])
        if e:
            e.update(needs_vocals=False, vocals_added=True, files=record["files"])
    shutil.rmtree(staged, ignore_errors=True)
    return record


def discard_vocals(staging, folder):
    staged, _ = _staged_vocals(staging, folder)
    shutil.rmtree(staged)


def undo_vocals(staging, source):
    """Take back vocals added to a committed song: its own chart and song.ini come back."""
    entry = load_state(staging)["songs"].get(str(source), {})
    song_dir = _song_folder(source, entry)
    record = _read_record(song_dir) or {}
    added = record.get("vocals")
    if not added:
        raise ValueError("no vocals were added to this song after it was committed")
    backups = {n: b for n, b in added.get("chart_backups", {}).items()
               if n in CHART_FILES + (RETIRED_CHART,) and b == n + ".orig"}
    missing = [b for b in backups.values() if not (song_dir / b).exists()]
    if missing:
        raise ValueError(f"the backup of the original chart is missing in {song_dir.name}: {', '.join(missing)}")
    for name in added.get("files", []):
        if name in CHART_FILES:
            (song_dir / name).unlink(missing_ok=True)
    for name, bak in backups.items():
        os.replace(song_dir / bak, song_dir / name)
    record["files"] = [f for f in record.get("files", []) if f not in added.get("files", [])]
    record["chart_backups"] = {n: b for n, b in record.get("chart_backups", {}).items() if n not in backups}
    if not record["chart_backups"]:
        del record["chart_backups"]
    del record["vocals"]
    _write_record(song_dir, record)
    with edit_state(staging) as state:
        e = state["songs"].get(str(source))
        if e:
            # its own chart is back, which had no vocals; the next check confirms it
            e.update(vocals_added=False, needs_vocals=True, files=record["files"], vocals_checked=None)


def skip(staging, source):
    with edit_state(staging) as state:
        set_song(state, source, status="skipped", staged=None)
    _remove_staged(staging, source)


def requeue(staging, source):
    """Un-skip or retry: the next queue run will split it again."""
    with edit_state(staging) as state:
        set_song(state, source, status="pending", error=None)
