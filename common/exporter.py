import asyncio
import logging
import multiprocessing
import os
import shutil
from dataclasses import dataclass
from hashlib import md5
from logging.handlers import QueueListener
from pathlib import Path
from time import monotonic, perf_counter, time_ns

import psutil
from pydantic_core import from_json

from common.constants import IS_WINDOWS
from common.models import cache  # noqa
from common.parse_worker import (
    OWNER_FILE,
    PARSE_STATS_FILE,
    read_parse_stats,
    run_export,
)

log = logging.getLogger("arkview.exporter")

# Hard ceiling on a single parse. Slow boxes need over 800 s, and 1500 still ends
# a stuck one before the next save that ARK writes 30 minutes later.
EXPORT_TIMEOUT: int = 1500

# ARK swaps its save file while saving, so a missing map file only counts as
# gone once it has stayed missing this many seconds.
MAP_MISSING_GRACE: int = 60
map_missing_since: float | None = None

# A parse worker that outlived its parse is ended again this often, and after
# this long exports go on without it: each has its own folder and only this
# process publishes, so it can do no harm to the results.
WORKER_KILL_RETRY: int = 60
WORKER_GIVE_UP: int = 30 * 60


@dataclass
class Leftover:
    since: float
    next_kill: float
    given_up: bool = False


leftovers: dict[Path, Leftover] = {}

# Set once the wait for a leftover worker has been logged.
waiting_for_worker: bool = False

# Windows refuses to replace a file that another process has open.
REPLACE_ATTEMPTS: int = 10
REPLACE_RETRY_DELAY: float = 0.5


def record_parse_stats() -> None:
    """Publish the child's sidecar counts on ``cache`` and warn on any skip.

    A skipped sidecar drops a real player: they survive only as a tribe-file stub
    with a blank id, so nothing that matches on that id can see them. That has to
    be visible to an operator without a shell, hence both a WARNING and /stats.
    """
    stats = read_parse_stats(str(cache.output_dir))
    if not stats:
        return

    cache.player_data_source = str(stats.get("player_data_source", "none"))
    cache.profiles_loaded = int(stats.get("profiles_loaded", 0))
    cache.profiles_skipped = int(stats.get("profiles_skipped", 0))
    cache.tribes_loaded = int(stats.get("tribes_loaded", 0))
    cache.tribes_skipped = int(stats.get("tribes_skipped", 0))

    if cache.profiles_skipped or cache.tribes_skipped:
        skipped = stats.get("skipped", {})
        log.warning(
            "Parse skipped %s of %s profiles and %s of %s tribes; "
            "skipped players lose their id and go missing from id-matched features. First failures: %s",
            cache.profiles_skipped,
            cache.profiles_loaded + cache.profiles_skipped,
            cache.tribes_skipped,
            cache.tribes_loaded + cache.tribes_skipped,
            (skipped.get("profiles", []) + skipped.get("tribes", []))[:3],
        )


def apply_child_limits(pid: int, threads: int, priority: str) -> None:
    """Best-effort cap on the parse child so it can't starve the game server.

    Mirrors the old ``start /<priority> /AFFINITY`` (Windows) and ``taskset``
    (Linux) behaviour using psutil. Silently skips on any error -- the child
    may exit before we attach, and throttling is an optimisation, not a
    correctness requirement.
    """
    try:
        proc = psutil.Process(pid)
        cores = list(range(max(1, min(threads, os.cpu_count() or 1))))
        try:
            proc.cpu_affinity(cores)
        except (psutil.AccessDenied, NotImplementedError, AttributeError):
            pass
        if IS_WINDOWS:
            classes = {
                "LOW": psutil.IDLE_PRIORITY_CLASS,
                "BELOWNORMAL": psutil.BELOW_NORMAL_PRIORITY_CLASS,
                "NORMAL": psutil.NORMAL_PRIORITY_CLASS,
                "ABOVENORMAL": psutil.ABOVE_NORMAL_PRIORITY_CLASS,
                "HIGH": psutil.HIGH_PRIORITY_CLASS,
            }
            proc.nice(classes.get(priority, psutil.BELOW_NORMAL_PRIORITY_CLASS))
        else:
            proc.nice(10)
    except psutil.Error as e:
        log.debug("Could not apply child limits to pid %s: %s", pid, e)


# {file_name: last_modified}
last_file_states: dict[str, int] | None = None


async def scan_cluster_dir() -> bool:
    """Scan all ark data files in the cluster directory (they have no suffix)
    Returns:
        bool: True if any file in the cluster directory has been modified since the last scan
    """
    global cache
    global last_file_states
    if not cache.cluster_dir:
        return False
    if not cache.cluster_dir.exists():
        return False
    if last_file_states is None:
        # Initialize the last_file_states
        last_file_states = {}
        for file in cache.cluster_dir.glob("*"):
            if file.suffix:
                continue
            last_file_states[file.name] = int(file.stat().st_mtime)
        log.info(f"Initialized {len(last_file_states)} files in cluster directory")
        return False

    # Record every file's time in this one pass: a change that is not written
    # down here would be seen again at every scan.
    current: dict[str, int] = {}
    for file in cache.cluster_dir.glob("*"):
        if file.suffix:
            continue
        try:
            current[file.name] = int(file.stat().st_mtime)
        except FileNotFoundError:
            continue  # gone since the listing
    modified = current != last_file_states
    last_file_states = current
    return modified


async def export_loop():
    global cache
    global last_file_states
    if (
        cache.reprocess_on_arkdata_update
        and cache.cluster_dir
        and cache.cluster_dir.exists()
    ):
        # Initialize the last_file_states
        await scan_cluster_dir()

    while True:
        try:
            await process_export()
            await asyncio.sleep(5)
        except Exception as e:
            log.error("Export failed", exc_info=e)
            await asyncio.sleep(15)


async def process_export():
    global cache
    if cache.syncing:
        return
    try:
        cache.syncing = True
        await _process_export()
    finally:
        cache.syncing = False


async def wipe_output():
    global cache
    to_delete = list(cache.output_dir.glob("*.json"))
    if to_delete:
        log.info(f"Wiping {len(to_delete)} files from output directory")
    for file in to_delete:
        try:
            file.unlink(missing_ok=True)
        except Exception as e:
            log.error(f"Failed to delete {file.name}", exc_info=e)
    if cache.exports:
        cache.exports.clear()
        log.info("Cleared exports")


def worker_alive(owner_file: Path) -> bool:
    """Whether the parse child that wrote ``owner_file`` is still running."""
    try:
        proc = psutil.Process(int(owner_file.read_text()))
        # A process younger than the file is a new one that reused the pid.
        return proc.is_running() and proc.create_time() <= owner_file.stat().st_mtime + 1
    except psutil.AccessDenied:
        # A process that hangs while ending can answer this.
        return True
    except (OSError, ValueError, psutil.Error):
        return False


def end_worker(owner_file: Path) -> None:
    """Kill the parse child of ``owner_file``, only when it is certainly that one."""
    try:
        proc = psutil.Process(int(owner_file.read_text()))
        if proc.create_time() <= owner_file.stat().st_mtime + 1:
            proc.kill()
    except (OSError, ValueError, psutil.Error) as e:
        log.debug("Could not end the worker of %s: %s", owner_file, e)


def sweep_run_dirs() -> bool:
    """Delete the work folders of ended parse children and try to end the others.

    Returns True while one of them should still hold back the next parse.
    """
    blocking = False
    for run_dir in cache.output_dir.glob("run-*"):
        owner_file = run_dir / OWNER_FILE
        if not worker_alive(owner_file):
            shutil.rmtree(run_dir, ignore_errors=True)
            leftovers.pop(run_dir, None)
            continue
        now = monotonic()
        leftover = leftovers.setdefault(run_dir, Leftover(since=now, next_kill=now))
        if now >= leftover.next_kill:
            leftover.next_kill = now + WORKER_KILL_RETRY
            end_worker(owner_file)
        if not leftover.given_up and now - leftover.since >= WORKER_GIVE_UP:
            leftover.given_up = True
            log.error(
                "Parse worker PID %s could not be ended for %s minutes, exporting again without waiting for it",
                owner_file.read_text() if owner_file.exists() else "unknown",
                WORKER_GIVE_UP // 60,
            )
        blocking = blocking or not leftover.given_up
    # A save copy sitting directly in the output folder belongs to no worker.
    shutil.rmtree(cache.output_dir / "scratch", ignore_errors=True)
    return blocking


async def publish_exports(run_dir: Path) -> None:
    """Move a finished parse's files over the served ones, each in one step.

    Only the parent calls this, and only for the child it just saw succeed, so
    a child that outlived its timeout can never overwrite newer results.
    """
    # The stats name the map these files came from, so they go last.
    for source in [*run_dir.glob("ASV_*.json"), run_dir / PARSE_STATS_FILE]:
        if not source.exists():
            continue
        for attempt in range(1, REPLACE_ATTEMPTS + 1):
            try:
                os.replace(source, cache.output_dir / source.name)
                break
            except PermissionError as e:
                if attempt == REPLACE_ATTEMPTS:
                    log.error(f"Could not replace {source.name}, keeping the old one", exc_info=e)
                else:
                    await asyncio.sleep(REPLACE_RETRY_DELAY)


async def _process_export():
    global cache
    global map_missing_since
    global waiting_for_worker
    map_file = cache.map_file
    try:
        map_file_modified = map_file.stat().st_mtime if map_file else None
    except FileNotFoundError:
        map_file_modified = None
    if map_file_modified is None:
        if map_missing_since is None:
            map_missing_since = monotonic()
            log.warning("No map file found, keeping the current data while waiting for it")
        elif monotonic() - map_missing_since >= MAP_MISSING_GRACE:
            await wipe_output()
            # Export again when the file returns, even with the same timestamp.
            cache.map_last_modified = 0.0
        return
    map_missing_since = None
    cluster_dir = cache.cluster_dir
    if cluster_dir and not cluster_dir.exists():
        log.warning("Cluster is set but the specified path does not exist")
    cache.output_dir.mkdir(exist_ok=True)
    # One parse at a time: one that survived its timeout, or was left by an
    # earlier run of the viewer, has to end first (or be given up on). Checked before the change
    # detection below so the pending change is picked up afterwards.
    if sweep_run_dirs():
        if not waiting_for_worker:
            waiting_for_worker = True
            log.warning("A parse worker is still running, not starting another until it ends")
        return
    waiting_for_worker = False

    if cache.map_last_modified:
        if int(cache.map_last_modified) == int(map_file_modified):
            # Map file hasnt updated yet, check if any of the cluster files have been updated
            if (
                cache.reprocess_on_arkdata_update
                and cache.cluster_dir
                and cache.cluster_dir.exists()
            ):
                updated = await scan_cluster_dir()
                if not updated:
                    return
                log.info("Cluster files have been updated, re-exporting")
            else:
                return
        else:
            log.info("Map file has been updated, re-exporting")

    cache.map_last_modified = map_file_modified

    # Threads + priority throttle the parse child so it can't starve the game server.
    available_cores = os.cpu_count() or 2
    threads = max(min(available_cores, cache.threads), 2)
    priority = cache.priority  # LOW, BELOWNORMAL, NORMAL, ABOVENORMAL, HIGH

    # Parse out-of-process: a spawn child writes ASV_*.json then exits, so the
    # multi-GB arkparser object graph is reclaimed by the OS and the long-lived
    # server process stays lean.
    cluster_arg = str(cluster_dir) if cluster_dir else None
    # The child writes into a folder of its own, so the served files are only
    # ever replaced by whole ones.
    run_dir = cache.output_dir / f"run-{time_ns()}"
    published = False
    ctx = multiprocessing.get_context("spawn")
    # The spawn child cannot configure logging itself without a second
    # RotatingFileHandler fighting this process over logs.log, so it ships its
    # records here and only this process writes the file.
    log_queue: multiprocessing.Queue = ctx.Queue()
    listener = QueueListener(
        log_queue, *logging.getLogger().handlers, respect_handler_level=True
    )
    listener.start()
    proc = ctx.Process(
        target=run_export,
        args=(str(map_file), str(run_dir), cluster_arg, priority, log_queue),
        name="arkview-parser",
        daemon=False,
    )
    start = perf_counter()
    proc.start()
    cache.parse_pid = proc.pid
    apply_child_limits(proc.pid, threads, priority)
    log.info("Parse worker started with PID %s", proc.pid)
    try:
        await asyncio.to_thread(proc.join, EXPORT_TIMEOUT)
        if proc.is_alive():
            log.warning("Parse timed out after %ss, stopping the worker", int(perf_counter() - start))
            proc.terminate()
            await asyncio.to_thread(proc.join, 5)
            if proc.is_alive():
                proc.kill()
                await asyncio.to_thread(proc.join, 5)
            # The pid in the owner file too: ending a launcher does not end its child.
            if proc.is_alive() or worker_alive(run_dir / OWNER_FILE):
                # A live worker may still hold the world save open; on Windows
                # that blocks ARK's tmp-then-rename save promote and the world
                # silently stops saving.
                log.error(
                    "Parse worker PID %s survived terminate AND kill; "
                    "it may be holding the map save open and blocking world saves",
                    proc.pid,
                )
        elif proc.exitcode != 0:
            log.error("Parse worker exited with code %s", proc.exitcode)
        else:
            log.info("Export completed in %s seconds", int(perf_counter() - start))
            await publish_exports(run_dir)
            shutil.rmtree(run_dir, ignore_errors=True)
            published = True
            record_parse_stats()
    except Exception as e:
        log.error("Parse worker failed", exc_info=e)
    finally:
        cache.parse_pid = None
        listener.stop()
        log_queue.close()

    if not published:
        return
    try:
        await load_outputs()
    except Exception as e:
        log.error("Failed to load outputs", exc_info=e)


async def load_outputs(target: str = ""):
    global cache

    # The output folder outlives a restart, so it may hold another map's export.
    source = read_parse_stats(str(cache.output_dir)).get("map_file")
    if source and cache.map_file and os.path.normcase(source) != os.path.normcase(cache.map_file):
        log.warning("Discarding the export of another map: %s", source)
        await wipe_output()
        return

    asv_players = cache.output_dir / "ASV_Players.json"
    if asv_players.exists():
        cache.last_export = asv_players.stat().st_mtime

    # ASV_*.json only: every export the key derivation below expects is
    # ASV-prefixed, and the parse child drops a _parse_stats.json sidecar here
    # that must not be served as if it were an export.
    files = list(cache.output_dir.glob("ASV_*.json"))
    for export_file in files:
        key = export_file.stem.replace("ASV_", "").lower().strip()
        if target and target.lower() != key:
            continue

        log.debug(f"Loading {export_file.name}")
        try:
            dump = from_json(export_file.read_bytes())
        except Exception as e:
            log.error(f"Failed to load {export_file.name}", exc_info=e)
            continue

        if not dump:
            log.error(f"No data found in {export_file.name}")
            continue

        def _precache(data: dict):
            first_run = not cache.tribelog_buffer
            new_tribelog_payload = []
            for i in data["data"]:
                if "logs" not in i:
                    continue
                tribe_id = i.get("tribeid")
                if not tribe_id:
                    continue
                new_logs = []
                for entry in i["logs"]:
                    key = md5(f"{tribe_id}{entry}".encode()).hexdigest()
                    if key in cache.tribelog_buffer:
                        continue
                    cache.tribelog_buffer.add(key)
                    if not first_run:
                        new_logs.append(entry)
                if new_logs:
                    i["logs"] = new_logs
                    new_tribelog_payload.append(i)
            if first_run:
                log.info(
                    f"First run, pre-cached {len(cache.tribelog_buffer)} tribe logs"
                )
            data["data"] = new_tribelog_payload
            return data

        if key == "tribelogs":
            dump = await asyncio.to_thread(_precache, dump)

        try:
            cache.exports[key] = dump
        except Exception as e:
            log.error(f"Failed to cache export: {type(dump)}", exc_info=e)
