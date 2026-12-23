"""The served data must survive a save swap, a dead parse worker and a bad file."""

import asyncio
import json
import os
import queue
import typing as t
from pathlib import Path

import arkparser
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
                pass

            def kill(self) -> None:
                pass

        return Proc()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(exporter, "monotonic", fake, raising=False)
    monkeypatch.setattr(exporter, "map_missing_since", None, raising=False)
    return fake


@pytest.fixture
def workers(monkeypatch: pytest.MonkeyPatch) -> Workers:
    fake = Workers()
    monkeypatch.setattr(exporter.multiprocessing, "get_context", lambda _: fake)
    monkeypatch.setattr(exporter, "apply_child_limits", lambda *_: None)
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
    assert served() == "newer"

    write_export(stuck, "stale", str(box))  # the survivor finally writes
    cycle()
    asyncio.run(exporter.load_outputs())
    assert served() == "newer" and on_disk() == "newer"

    new_save(box, 400)
    cycle()
    assert stuck.exists(), "a live worker's folder must be left alone"

    (stuck / "owner.pid").write_text(str(DEAD_PID))
    new_save(box, 500)
    cycle()
    assert not stuck.exists()
    assert not [p for p in cache.output_dir.iterdir() if p.is_dir()]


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
