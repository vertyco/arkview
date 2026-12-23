"""The served data must survive a save swap, a dead parse worker and a bad file."""

import asyncio
import json
import os
import queue
import subprocess
import sys
import typing as t
from pathlib import Path

import arkparser
import psutil
import pytest

from common import exporter, parse_worker
from common.models import cache

DEAD_PID = 2**31 - 8  # far above any pid Windows or Linux hands out


def envelope(tag: str) -> str:
    return json.dumps({"map": "The Island", "day": 1, "time": "00:00", "data": [{"tag": tag}]})


def write_export(folder: Path, tag: str, map_file: str, names: tuple[str, ...] = ("Tamed", "Tribes")) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / f"ASV_{name}.json").write_text(envelope(tag))
    (folder / parse_worker.PARSE_STATS_FILE).write_text(json.dumps({"map_file": map_file}))


def served(key: str = "tamed") -> str | None:
    dump: t.Any = cache.exports.get(key)
    return dump["data"][0]["tag"] if dump else None


def on_disk(name: str = "Tamed") -> str:
    return json.loads((cache.output_dir / f"ASV_{name}.json").read_text())["data"][0]["tag"]


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


class Workers:
    """Stands in for the spawn context. ``behaviour(map_file, folder)`` returns (alive, exitcode)."""

    def __init__(self) -> None:
        self.behaviour: t.Callable[[str, Path], tuple[bool, int | None]] = self.succeed("new")
        self.folders: list[Path] = []
        self.dies_on_terminate = False
        self.kills: list[int] = []

    @staticmethod
    def succeed(tag: str) -> t.Callable[[str, Path], tuple[bool, int | None]]:
        def run(map_file: str, folder: Path) -> tuple[bool, int | None]:
            write_export(folder, tag, map_file)
            return False, 0

        return run

    def Queue(self) -> t.Any:
        q: t.Any = queue.Queue()
        q.close = lambda: None
        return q

    def Process(self, args: tuple, **_: t.Any) -> t.Any:
        workers = self

        class Proc:
            pid = DEAD_PID
            exitcode: int | None = None
            alive = False

            def start(self) -> None:
                workers.folders.append(Path(args[1]))
                self.alive, self.exitcode = workers.behaviour(args[0], Path(args[1]))

            def join(self, timeout: float | None = None) -> None:
                pass

            def is_alive(self) -> bool:
                return self.alive

            def terminate(self) -> None:
                if workers.dies_on_terminate:
                    self.alive = False

            def kill(self) -> None:
                pass

        return Proc()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(exporter, "monotonic", fake, raising=False)
    monkeypatch.setattr(exporter, "map_missing_since", None, raising=False)
    monkeypatch.setattr(exporter, "waiting_for_worker", False, raising=False)
    monkeypatch.setattr(exporter, "leftovers", {}, raising=False)
    monkeypatch.setattr(exporter, "last_file_states", None)
    return fake


@pytest.fixture
def workers(monkeypatch: pytest.MonkeyPatch) -> Workers:
    fake = Workers()
    monkeypatch.setattr(exporter.multiprocessing, "get_context", lambda _: fake)
    monkeypatch.setattr(exporter, "apply_child_limits", lambda *_: None)
    # "Hung" workers borrow this process's pid, so a kill must only be recorded.
    monkeypatch.setattr(psutil.Process, "kill", lambda proc: fake.kills.append(proc.pid))
    return fake


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, workers: Workers) -> Path:
    """A viewer that has one finished export ("old") on disk and in the cache."""
    map_file = tmp_path / "TheIsland.ark"
    map_file.write_bytes(b"save")
    os.utime(map_file, (100, 100))
    output = tmp_path / "output"
    write_export(output, "old", str(map_file))
    monkeypatch.setattr(cache, "map_file", map_file)
    monkeypatch.setattr(cache, "output_dir", output)
    monkeypatch.setattr(cache, "cluster_dir", None)
    monkeypatch.setattr(cache, "map_last_modified", 100.0)
    monkeypatch.setattr(cache, "exports", {})
    asyncio.run(exporter.load_outputs())
    assert served() == "old"
    return map_file


def cycle() -> None:
    asyncio.run(exporter.process_export())


def new_save(map_file: Path, mtime: int) -> None:
    map_file.write_bytes(b"save")
    os.utime(map_file, (mtime, mtime))


def test_save_missing_for_a_moment_keeps_data(box: Path, clock: Clock, workers: Workers) -> None:
    box.unlink()
    cycle()
    clock.now += 5
    cycle()
    assert served() == "old" and on_disk() == "old"

    # The old data is still there while the new save is being parsed.
    def check_then_write(map_file: str, folder: Path) -> tuple[bool, int | None]:
        assert served() == "old" and on_disk() == "old"
        return workers.succeed("new")(map_file, folder)

    workers.behaviour = check_then_write
    new_save(box, 200)
    cycle()
    assert served() == "new" and on_disk() == "new"


def test_save_missing_for_good_is_wiped_after_the_wait(box: Path, clock: Clock) -> None:
    box.unlink()
    cycle()
    clock.now += 59
    cycle()
    assert served() == "old"
    clock.now += 2
    cycle()
    assert not cache.exports
    assert not list(cache.output_dir.glob("*.json"))

    # The same file coming back (same timestamp) is exported again.
    new_save(box, 100)
    cycle()
    assert served() == "new"


def test_each_gap_gets_its_own_wait(box: Path, clock: Clock) -> None:
    box.unlink()
    cycle()
    new_save(box, 100)
    cycle()
    box.unlink()
    clock.now += 120
    cycle()
    assert served() == "old"


def test_another_map_never_serves_old_data(box: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = box.with_name("Ragnarok.ark")
    new_save(other, 300)
    monkeypatch.setattr(cache, "map_file", other)
    monkeypatch.setattr(cache, "exports", {})
    asyncio.run(exporter.load_outputs())  # what startup does
    assert not cache.exports
    assert not list(cache.output_dir.glob("*.json"))


def test_worker_killed_mid_write_leaves_whole_old_file(box: Path, workers: Workers) -> None:
    def die_writing(map_file: str, folder: Path) -> tuple[bool, int | None]:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "ASV_Tamed.json").write_text(envelope("new")[:20])
        return False, -9

    workers.behaviour = die_writing
    new_save(box, 200)
    cycle()
    assert on_disk() == "old" and served() == "old"


def test_old_worker_finishing_late_changes_nothing(box: Path, workers: Workers) -> None:
    def hang(map_file: str, folder: Path) -> tuple[bool, int | None]:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "owner.pid").write_text(str(os.getpid()))  # a pid that stays alive
        return True, None

    workers.behaviour = hang
    new_save(box, 200)
    cycle()
    stuck = workers.folders[-1]

    workers.behaviour = workers.succeed("newer")
    new_save(box, 300)
    cycle()
    assert len(workers.folders) == 1, "no second parse while the first still runs"
    assert stuck.exists() and served() == "old"

    write_export(stuck, "stale", str(box))  # the survivor finally writes
    cycle()
    asyncio.run(exporter.load_outputs())
    assert served() == "old" and on_disk() == "old"

    (stuck / "owner.pid").write_text(str(DEAD_PID))  # and ends
    cycle()
    assert served() == "newer" and on_disk() == "newer"
    assert not [p for p in cache.output_dir.iterdir() if p.is_dir()]


def test_hung_worker_is_killed_again_and_then_given_up(
    box: Path, clock: Clock, workers: Workers, caplog: pytest.LogCaptureFixture
) -> None:
    def hang(map_file: str, folder: Path) -> tuple[bool, int | None]:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "owner.pid").write_text(str(os.getpid()))
        return True, None

    workers.behaviour = hang
    new_save(box, 200)
    cycle()
    stuck = workers.folders[-1]
    workers.behaviour = workers.succeed("newer")
    new_save(box, 300)

    cycle()
    clock.now += 30
    cycle()
    assert workers.kills == [os.getpid()], "once a minute, not at every look"
    clock.now += 31
    cycle()
    assert len(workers.kills) == 2

    clock.now += 30 * 60 - 62
    cycle()
    assert len(workers.folders) == 1 and served() == "old"
    clock.now += 2
    cycle()
    assert served() == "newer" and stuck.exists()

    new_save(box, 400)
    cycle()
    assert len(workers.folders) == 3, "a worker given up on holds nothing back"
    given_up = [r for r in caplog.records if "without waiting for it" in r.getMessage()]
    assert len(given_up) == 1 and given_up[0].levelname == "ERROR"
    assert f"PID {os.getpid()} " in given_up[0].getMessage()


def test_access_denied_counts_as_alive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(_: psutil.Process) -> float:
        raise psutil.AccessDenied()

    owner = tmp_path / "owner.pid"
    owner.write_text(str(os.getpid()))
    monkeypatch.setattr(psutil.Process, "create_time", denied)
    assert exporter.worker_alive(owner)


@pytest.mark.parametrize("survives, launcher_only", [(False, False), (True, False), (True, True)])
def test_timeout_is_always_logged(
    box: Path, workers: Workers, caplog: pytest.LogCaptureFixture, survives: bool, launcher_only: bool
) -> None:
    def hang(map_file: str, folder: Path) -> tuple[bool, int | None]:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "owner.pid").write_text(str(os.getpid() if survives else DEAD_PID))
        return True, None

    workers.behaviour = hang
    # A launcher dies on terminate while the python child it started lives on.
    workers.dies_on_terminate = launcher_only or not survives
    new_save(box, 200)
    cycle()
    assert caplog.text.count("Parse timed out after") == 1
    assert ("survived terminate AND kill" in caplog.text) is survives


def test_two_calls_at_once_start_one_worker(box: Path, workers: Workers) -> None:
    async def both() -> None:
        await asyncio.gather(exporter.process_export(), exporter.process_export())

    new_save(box, 200)
    asyncio.run(both())
    assert len(workers.folders) == 1


def test_worker_alive_follows_a_real_process(tmp_path: Path) -> None:
    owner = tmp_path / "owner.pid"
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        owner.write_text(str(child.pid))
        assert exporter.worker_alive(owner)
        os.utime(owner, (100, 100))  # the file is older than the process: a reused pid
        assert not exporter.worker_alive(owner)
        exporter.end_worker(owner)
        assert child.poll() is None, "a stranger with a reused pid is never killed"
        owner.write_text(str(child.pid))
        exporter.end_worker(owner)
        child.wait(10)
    finally:
        child.kill()
        child.wait()
    assert not exporter.worker_alive(owner)  # ended, though its handle is still open


@pytest.mark.parametrize("change", ["rewritten", "added", "removed"])
def test_one_cluster_change_exports_once(
    box: Path, workers: Workers, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    cluster = box.with_name("cluster")
    cluster.mkdir()
    for name in ("111", "222", "333"):
        new_save(cluster / name, 100)
    monkeypatch.setattr(cache, "cluster_dir", cluster)
    monkeypatch.setattr(cache, "reprocess_on_arkdata_update", True)
    cycle()  # first look at the folder
    assert not workers.folders

    if change == "removed":
        (cluster / "111").unlink()
    else:
        new_save(cluster / ("111" if change == "rewritten" else "444"), 200)
    for _ in range(4):
        cycle()
    assert len(workers.folders) == 1


def test_cluster_file_vanishing_during_the_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("111", "222"):
        new_save(tmp_path / name, 100)
    monkeypatch.setattr(cache, "cluster_dir", tmp_path)
    monkeypatch.setattr(exporter, "last_file_states", {"111": 100, "222": 100})
    real_stat = Path.stat

    def stat(path: Path, **kwargs: t.Any) -> os.stat_result:
        if path.name == "111":
            raise FileNotFoundError(path)
        return real_stat(path, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    assert [asyncio.run(exporter.scan_cluster_dir()) for _ in range(3)] == [True, False, False]


def test_broken_file_keeps_old_cache_of_that_type(box: Path) -> None:
    (cache.output_dir / "ASV_Tamed.json").write_text(envelope("new")[:20])
    (cache.output_dir / "ASV_Tribes.json").write_text(envelope("new"))
    asyncio.run(exporter.load_outputs())
    assert served("tamed") == "old" and served("tribes") == "new"


def test_unreadable_file_does_not_stop_the_others(box: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_export(cache.output_dir, "new", str(box))
    real_read = Path.read_bytes

    def read(path: Path) -> bytes:
        if path.name == "ASV_Tamed.json":
            raise PermissionError("locked")
        return real_read(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    asyncio.run(exporter.load_outputs())
    assert served("tamed") == "old" and served("tribes") == "new"


@pytest.mark.parametrize("failures, expected", [(3, "new"), (10_000, "old")])
def test_target_held_open_is_retried(
    box: Path, monkeypatch: pytest.MonkeyPatch, failures: int, expected: str
) -> None:
    real_replace = os.replace
    left = {"ASV_Tamed.json": failures}

    def replace(src: t.Any, dst: t.Any) -> None:
        if left.get(Path(dst).name, 0):
            left[Path(dst).name] -= 1
            raise PermissionError("in use")
        real_replace(src, dst)

    async def no_sleep(_: float) -> None:
        pass

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(exporter.asyncio, "sleep", no_sleep)
    new_save(box, 200)
    cycle()
    assert on_disk("Tamed") == expected and served("tamed") == expected
    assert on_disk("Tribes") == "new"
    assert left["ASV_Tamed.json"] < failures


def test_real_worker_writes_only_into_its_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Save:
        profiles: list = []
        tribes: list = []

        def read_embedded_store(self) -> t.Any:
            return type("Store", (), {"errors": [], "profiles": [], "tribes": []})()

    def export_to_files(save: t.Any, folder: str, *_: t.Any, **__: t.Any) -> list[Path]:
        path = Path(folder) / "ASV_Tamed.json"
        path.write_text(envelope("new"))
        return [path]

    monkeypatch.setattr(arkparser.WorldSave, "load", lambda *_, **__: Save())
    monkeypatch.setattr(arkparser, "export_to_files", export_to_files)
    monkeypatch.setattr(parse_worker, "lower_own_priority", lambda _: None)
    map_file = tmp_path / "TheIsland.ark"
    map_file.write_bytes(b"save")
    folder = tmp_path / "output" / "run-1"

    parse_worker.run_export(str(map_file), str(folder), None)

    assert (folder / "owner.pid").read_text() == str(os.getpid())
    assert parse_worker.read_parse_stats(str(folder))["map_file"] == str(map_file)
    assert sorted(p.name for p in folder.parent.iterdir()) == ["run-1"]
