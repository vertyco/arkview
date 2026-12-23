"""The title bar is set in this process, and a missing console breaks nothing."""

import asyncio
import os
import subprocess
import sys
import typing as t
from pathlib import Path

import pytest

from common import statusbar
from common.models import cache
from common.version import VERSION

ROOT = Path(__file__).resolve().parent.parent


def test_title_is_set_without_starting_a_process(monkeypatch: pytest.MonkeyPatch) -> None:
    titles: list[str] = []

    def no_process(*_: t.Any, **__: t.Any) -> None:
        raise AssertionError("the title bar started a process")

    async def sleep(seconds: float) -> None:
        if len(titles) == 1:
            cache.syncing = True
        if len(titles) == 2:
            raise asyncio.CancelledError

    fake = type("Windll", (), {"kernel32": type("K", (), {"SetConsoleTitleW": staticmethod(titles.append)})})
    monkeypatch.setattr(os, "system", no_process)
    monkeypatch.setattr(subprocess, "Popen", no_process)
    monkeypatch.setattr(statusbar, "ctypes", type("C", (), {"windll": fake}), raising=False)
    monkeypatch.setattr(statusbar.asyncio, "sleep", sleep)
    monkeypatch.setattr(statusbar, "total_rss", lambda _: 3 * 1024 * 1024)
    monkeypatch.setattr(cache, "map_file", Path("saves/TheIsland.ark"))
    monkeypatch.setattr(cache, "syncing", False)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(statusbar.status_bar())
    start = f"ArkViewer {VERSION} - TheIsland [RAM 3.0MB]"
    assert titles == [f"{start} {statusbar.BAR[0]}", f"{start} {statusbar.BAR[1]} [Syncing...]"]


# Runs the real loop against a real (hidden) console, then takes the console away.
CHILD = """
import asyncio, ctypes
from common.statusbar import status_bar

kernel = ctypes.windll.kernel32
real_sleep = asyncio.sleep

def title():
    text = ctypes.create_unicode_buffer(512)
    kernel.GetConsoleTitleW(text, 512)
    return text.value

async def main():
    asyncio.sleep = lambda _: real_sleep(0.05)
    bar = asyncio.create_task(status_bar())
    await real_sleep(0.3)
    assert title().startswith("ArkViewer ") and "[RAM " in title(), title()
    assert kernel.FreeConsole()
    await real_sleep(0.3)
    assert not bar.done(), bar.exception()
    print("ok")

asyncio.run(main())
"""


@pytest.mark.skipif(sys.platform != "win32", reason="Windows console")
def test_real_console_and_then_none() -> None:
    result = subprocess.run(
        [sys.executable, "-c", CHILD],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.stdout.strip() == "ok", result.stderr
