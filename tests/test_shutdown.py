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
    import asyncio, atexit, pathlib, sys, types
    from unittest import mock

    with mock.patch("sys.argv", ["rotkern-tests"]):
        import rotkern.main

    marker = pathlib.Path(sys.argv[1])
    atexit.register(marker.write_text, "saved")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    rotkern.main.Rotkern._handle_stop_signal(types.SimpleNamespace(loop=loop))
    print("ready", flush=True)
    loop.run_until_complete(asyncio.sleep(60))
    """)


class ShutdownTest(unittest.TestCase):
    def test_sigterm_exits_and_runs_atexit_handlers(self):
        marker = pathlib.Path(tempfile.mkdtemp()) / "marker"
        child = subprocess.Popen(
            [sys.executable, "-c", CHILD, str(marker)],
            cwd=ROOT,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), "ready")
            started = time.monotonic()
            os.kill(child.pid, signal.SIGTERM)
            code = child.wait(timeout=20)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()

        self.assertEqual(code, 0)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(marker.read_text(), "saved")

    def test_inline_bot_does_not_take_over_signals(self):
        source = inspect.getsource(InlineManager.register_manager)
        self.assertIn("handle_signals=False", source)


if __name__ == "__main__":
    unittest.main()
