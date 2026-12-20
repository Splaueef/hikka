"""The userbot must stop on SIGTERM (systemctl stop) and save its state first."""

import inspect
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

with mock.patch("sys.argv", ["rotkern-tests"]):
    import rotkern.main  # noqa: F401 - mirror the application's bootstrap order

from rotkern.inline.core import InlineManager

ROOT = pathlib.Path(__file__).resolve().parent.parent

CHILD = textwrap.dedent("""
    import asyncio, atexit, pathlib, sys, threading, time, types
    from unittest import mock

    with mock.patch("sys.argv", ["rotkern-tests"]):
        import rotkern.main
    from rotkern import database

    marker, scenario = pathlib.Path(sys.argv[1]), sys.argv[2]
    rotkern.main.STOP_TIMEOUT = 1

    class Client:
        tg_id = 1

    db = database.Database(Client())
    db._db_file = marker

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    rotkern.main.Rotkern._handle_stop_signal(
        types.SimpleNamespace(loop=loop, _stopping=False)
    )

    async def idle():
        await asyncio.sleep(60)

    async def blocking():
        # A module blocking the event loop
        time.sleep(60)

    async def main():
        db.set("Test", "saved", True)  # Written only after SAVE_DELAY
        if scenario == "thread":
            # A module's non-daemon thread, which Python waits for at exit
            threading.Thread(target=time.sleep, args=(60,)).start()
        print("ready", flush=True)
        await (blocking() if scenario == "blocked" else idle())

    loop.run_until_complete(main())
    """)


class ShutdownTest(unittest.TestCase):
    def _stop(self, scenario: str) -> tuple:
        marker = pathlib.Path(tempfile.mkdtemp()) / "config-1.json"
        child = subprocess.Popen(
            [sys.executable, "-c", CHILD, str(marker), scenario],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), "ready")
            started = time.monotonic()
            os.kill(child.pid, signal.SIGTERM)
            code = child.wait(timeout=30)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()

        return code, time.monotonic() - started, marker

    def _assert_stopped(self, scenario: str, max_seconds: float):
        code, elapsed, marker = self._stop(scenario)
        self.assertEqual(code, 0)
        self.assertLess(elapsed, max_seconds)
        self.assertIn('"saved":true', marker.read_text().replace(" ", ""))

    def test_sigterm_exits_and_saves_the_database(self):
        self._assert_stopped("idle", 5)

    def test_sigterm_exits_while_a_module_blocks_the_loop(self):
        self._assert_stopped("blocked", 5)

    def test_sigterm_exits_despite_a_hanging_module_thread(self):
        # The normal exit waits for the thread; the forced exit comes after
        # STOP_TIMEOUT (1 s here) and still saves the database
        self._assert_stopped("thread", 8)

    def test_inline_bot_does_not_take_over_signals(self):
        source = inspect.getsource(InlineManager.register_manager)
        self.assertIn("handle_signals=False", source)


if __name__ == "__main__":
    unittest.main()
