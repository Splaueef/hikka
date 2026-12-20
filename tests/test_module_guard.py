"""Tests for per-module CPU limits and permission checks."""

import asyncio
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

with mock.patch("sys.argv", ["hikka-tests"]):
    import rotkern.main  # noqa: F401 - mirror the application's bootstrap order

from telethon.tl.functions.account import DeleteAccountRequest, UpdateStatusRequest
from telethon.tl.functions.messages import DeleteHistoryRequest

from rotkern import guard

FAKE_FILE = "<external rotkern.modules.fake_guard_mod>"
OWNER = "FakeGuardMod"

MODULE_SOURCE = """
import asyncio
import os
import subprocess
import threading
import time


def burn(seconds):
    end = time.thread_time() + seconds
    while time.thread_time() < end:
        pass


async def busy(steps, seconds, log):
    for _ in range(steps):
        burn(seconds)
        log.append(time.monotonic())
        await asyncio.sleep(0)


async def sleeper():
    await asyncio.sleep(3600)


def write(path):
    with open(path, "w") as f:
        f.write("x")


def read(path):
    with open(path) as f:
        return f.read()


def db_get(db, section):
    return db.get(section, "key")


def db_set(db, section):
    return db.set(section, "key", 1)


def check_request(request):
    from rotkern import guard

    guard.check_tg_request(request, depth=1)


def run_process():
    return subprocess.run([sys.executable, "-c", "pass"], check=True)


def start_thread(seconds):
    thread = threading.Thread(target=burn, args=(seconds,))
    thread.start()
    return thread


class FakeGuardMod:
    strings = {"name": "FakeGuard"}

    async def loop_body(self):
        pass


async def offload(seconds):
    await asyncio.to_thread(burn, seconds)


async def run_busy_process(seconds):
    # Blocks the event loop until the process is done, as many modules do
    code = f"import time\\nend = time.process_time() + {seconds}\\n"
    code += "while time.process_time() < end: pass"
    subprocess.run([sys.executable, "-c", code], check=True)


def submit_to_new_executor(executor, seconds):
    return executor.submit(burn, seconds)
"""


def _load_fake_module() -> dict:
    namespace = {"sys": sys}
    exec(compile(MODULE_SOURCE, FAKE_FILE, "exec"), namespace)
    return namespace


class _DB(dict):
    def get(self, owner, key, default=None):
        guard.check_db(owner, False)
        return self.setdefault(owner, {}).get(key, default)

    def set(self, owner, key, value):
        guard.check_db(owner, True)
        self.setdefault(owner, {})[key] = value
        return True


class GuardTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        guard.install()
        guard.register_code(FAKE_FILE, OWNER)
        self.mod = _load_fake_module()
        self._settings = guard.settings.export()
        guard.settings.mode = guard.AUDIT
        guard.settings.grants = {}
        guard.settings.limits = {}
        guard.settings.default_limit = 50
        guard.settings.cpu_enabled = True
        guard.clear_records()
        guard.limiter.reset()

    def tearDown(self):
        guard.settings.load(self._settings)
        guard.settings.grants = {}
        guard.clear_records()
        guard.limiter.reset()

    async def asyncSetUp(self):
        guard.install_loop()


class AttributionTest(GuardTestCase):
    def test_module_code_is_attributed_to_module(self):
        frame_owner = eval(
            compile("guard.attribute()", FAKE_FILE, "eval"),
            {"guard": guard},
        )
        self.assertEqual(frame_owner, OWNER)

    def test_core_code_is_not_attributed(self):
        self.assertIsNone(guard.attribute())

    def test_owner_of_instance_of_module_without_file(self):
        instance = self.mod["FakeGuardMod"]()
        guard.register_module(instance, FAKE_FILE)
        self.assertEqual(guard.owner_of(instance), OWNER)
        self.assertEqual(guard.owner_of(instance.loop_body), OWNER)
        self.assertIn("FakeGuard", guard._own_db_keys[OWNER])

    def test_owner_of_function_and_core(self):
        self.assertEqual(guard.owner_of(self.mod["burn"]), OWNER)
        self.assertIsNone(guard.owner_of(guard.attribute))


class CpuLimiterTest(GuardTestCase):
    async def test_task_factory_meters_module_coroutines(self):
        task = asyncio.ensure_future(self.mod["sleeper"]())
        try:
            self.assertIsInstance(task.get_coro(), guard._Metered)
        finally:
            task.cancel()

    async def test_core_coroutines_are_not_metered(self):
        task = asyncio.ensure_future(asyncio.sleep(0))
        self.assertNotIsInstance(task.get_coro(), guard._Metered)
        await task

    async def test_cpu_is_charged_to_module(self):
        log = []
        await asyncio.ensure_future(self.mod["busy"](3, 0.01, log))
        self.assertGreaterEqual(guard.limiter.stats()[OWNER]["total"], 0.025)

    async def test_module_over_limit_is_slowed_down(self):
        guard.settings.limits[OWNER] = 10
        log = []
        with mock.patch.object(guard, "BURST_SECONDS", 0.05):
            guard.limiter.reset()
            started = time.monotonic()
            await asyncio.ensure_future(self.mod["busy"](4, 0.02, log))
            elapsed = time.monotonic() - started

        # 0.08 s of CPU at 10% of a core needs roughly 0.75 s of wall time
        self.assertGreater(elapsed, 0.4)
        stats = guard.limiter.stats()[OWNER]
        self.assertGreaterEqual(stats["throttled"], 1)
        self.assertEqual(guard.limiter.notifications[-1][0], OWNER)

    async def test_throttled_module_does_not_block_others(self):
        guard.settings.limits[OWNER] = 5
        with mock.patch.object(guard, "BURST_SECONDS", 0.01):
            guard.limiter.reset()
            busy = asyncio.ensure_future(self.mod["busy"](50, 0.01, []))
            started = time.monotonic()
            ticks = 0
            while time.monotonic() - started < 0.3:
                await asyncio.sleep(0.01)
                ticks += 1
            busy.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await busy

        self.assertGreater(ticks, 10)

    async def test_unlimited_module_is_not_slowed_down(self):
        guard.settings.limits[OWNER] = 0
        with mock.patch.object(guard, "BURST_SECONDS", 0.01):
            guard.limiter.reset()
            started = time.monotonic()
            await asyncio.ensure_future(self.mod["busy"](3, 0.02, []))

        self.assertLess(time.monotonic() - started, 0.3)

    async def test_metered_returns_value_and_propagates_errors(self):
        async def ok():
            return 42

        async def fail():
            raise ValueError("boom")

        self.assertEqual(await guard.metered(ok(), OWNER), 42)
        with self.assertRaises(ValueError):
            await guard.metered(fail(), OWNER)

    async def test_threads_started_by_module_are_charged(self):
        thread = self.mod["start_thread"](0.05)
        await asyncio.to_thread(thread.join)
        self.assertGreaterEqual(guard.limiter.stats()[OWNER]["total"], 0.04)

    async def test_executor_jobs_of_module_are_charged(self):
        await self.mod["offload"](0.05)
        self.assertGreaterEqual(guard.limiter.stats()[OWNER]["total"], 0.04)

    def test_subprocess_of_module_is_paused_over_limit(self):
        guard.settings.limits[OWNER] = 1
        guard.limiter.reset()
        guard.limiter.charge(OWNER, 1)
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
        try:
            guard.limiter.add_process(OWNER, process.pid)
            guard.limiter._sample_procs()
            self.assertTrue(guard.limiter._procs[process.pid][3])
            # The signal is delivered asynchronously
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                state = open(f"/proc/{process.pid}/stat").read().split()[2]
                if state == "T":
                    break
                time.sleep(0.01)
            self.assertEqual(state, "T")
        finally:
            guard.limiter.resume_all()
            process.kill()
            process.wait()


class FreezeRegressionTest(GuardTestCase):
    """A throttled module must never be able to stop the whole event loop"""

    async def test_process_the_loop_waits_for_is_not_paused(self):
        guard.settings.limits[OWNER] = 5
        guard.limiter.reset()
        guard.limiter.charge(OWNER, 5)  # Deep in debt already
        self.assertTrue(guard.limiter.in_debt(OWNER))

        # The process needs 0.5s of CPU. Paused at 5% of a core while the loop
        # waits for it, it would take ten times that or more
        with mock.patch.object(guard, "MAX_STEP_DELAY", 0.1):
            start = time.monotonic()
            await guard.metered(self.mod["run_busy_process"](0.5), OWNER)
            took = time.monotonic() - start

        # The old code needed about 100 seconds here
        self.assertLess(took, 5)
        self.assertFalse(
            any(state[3] for state in guard.limiter._procs.values()),
            "a process the event loop waits for was paused",
        )

    async def test_sync_process_on_loop_thread_is_not_pausable(self):
        recorded = []
        with mock.patch.object(
            guard.limiter,
            "add_process",
            side_effect=lambda owner, pid, pausable=True: recorded.append(pausable),
        ):
            self.mod["run_process"]()

        self.assertEqual(recorded, [False])

    async def test_asyncio_process_is_pausable(self):
        code = "<external rotkern.modules.fake_guard_mod_async>"
        guard.register_code(code, OWNER)
        namespace = {}
        exec(
            compile(
                "import asyncio, sys\n"
                "async def spawn():\n"
                "    process = await asyncio.create_subprocess_exec(\n"
                "        sys.executable, '-c', 'pass')\n"
                "    await process.wait()\n",
                code,
                "exec",
            ),
            namespace,
        )
        recorded = []
        with mock.patch.object(
            guard.limiter,
            "add_process",
            side_effect=lambda owner, pid, pausable=True: recorded.append(pausable),
        ):
            await namespace["spawn"]()

        self.assertEqual(recorded[-1], True)

    def test_debt_is_capped(self):
        guard.settings.limits[OWNER] = 50
        guard.limiter.reset()
        guard.limiter.charge(OWNER, 10_000)
        self.assertLessEqual(guard.limiter.delay(OWNER), guard.MAX_STEP_DELAY)
        tokens = guard.limiter._buckets[OWNER].tokens
        self.assertGreaterEqual(tokens, -0.5 * guard.MAX_DEBT_SECONDS - 0.01)

    def test_executor_worker_is_not_owned_by_module(self):
        import concurrent.futures

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            # The module's job starts the worker thread
            self.mod["submit_to_new_executor"](executor, 0.01).result()
            # A later job of the core runs on the same worker
            owner = executor.submit(guard.current_owner.get).result()
            idents = executor.submit(threading.get_ident).result()
        finally:
            executor.shutdown()

        self.assertIsNone(owner)
        self.assertNotIn(idents, guard.limiter._threads)

    def test_shared_threads_are_never_niced(self):
        guard.settings.limits[OWNER] = 1
        guard.limiter.reset()
        guard.limiter.charge(OWNER, 5)
        done = threading.Event()
        release = threading.Event()

        def job():
            guard.limiter.thread_enter(OWNER)  # As an executor job does
            done.set()
            release.wait(5)

        worker = threading.Thread(target=job)
        worker.start()
        try:
            done.wait(5)
            with mock.patch.object(guard.os, "setpriority") as setpriority:
                guard.limiter._sample_threads()
            setpriority.assert_not_called()
        finally:
            release.set()
            worker.join()
            guard.limiter._threads.pop(worker.ident, None)


class DisabledGuardTest(unittest.TestCase):
    def test_env_turns_guard_off(self):
        code = (
            "import asyncio, sys\n"
            "from unittest import mock\n"
            "with mock.patch('sys.argv', ['t']):\n"
            "    import rotkern.main\n"
            "from rotkern import guard\n"
            "import threading\n"
            "assert guard.DISABLED\n"
            "guard.install()\n"
            "assert threading.Thread.start.__name__ == 'start'\n"
            "assert not getattr(threading.Thread.start, '_guard', False)\n"
            "assert guard.limiter.rate('Any') is None\n"
            "async def coro():\n"
            "    pass\n"
            "c = coro()\n"
            "assert guard.metered(c, 'Any') is c\n"
            "c.close()\n"
            "assert guard.check('Any', 'subprocess') is True\n"
            "print('ok')\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "ROTKERN_GUARD": "0"},
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ok", result.stdout)


class PermissionTest(GuardTestCase):
    def test_write_outside_allowed_dirs_is_recorded(self):
        path = os.path.join(os.getcwd(), "guard-test-file.txt")
        try:
            self.mod["write"](path)
        finally:
            if os.path.exists(path):
                os.remove(path)

        record = guard.records(OWNER)[0]
        self.assertEqual((record.perm, record.detail), ("fs_write", path))
        self.assertFalse(record.blocked)

    def test_write_to_temp_dir_is_allowed(self):
        with tempfile.TemporaryDirectory() as directory:
            self.mod["write"](os.path.join(directory, "file"))

        self.assertEqual(guard.records(OWNER), [])

    def test_enforce_mode_blocks_and_grant_allows(self):
        guard.settings.mode = guard.ENFORCE
        path = os.path.join(os.getcwd(), "guard-test-file.txt")
        with self.assertRaises(guard.GuardPermissionError):
            self.mod["write"](path)
        self.assertFalse(os.path.exists(path))

        guard.settings.grants[OWNER] = {"fs_write"}
        try:
            self.mod["write"](path)
        finally:
            os.remove(path)

    def test_reading_secrets_is_recorded(self):
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(guard.settings, "base_dir", directory):
                path = os.path.join(directory, "hikka-1.session")
                with open(path, "w") as f:
                    f.write("secret")
                self.mod["read"](path)

        self.assertEqual(guard.records(OWNER)[0].perm, "secrets")

    def test_subprocess_is_recorded(self):
        self.mod["run_process"]()
        self.assertIn("subprocess", {r.perm for r in guard.records(OWNER)})

    def test_database_access(self):
        db = _DB()
        self.mod["db_get"](db, OWNER)
        self.mod["db_set"](db, OWNER)
        self.mod["db_get"](db, "OtherMod")
        self.assertEqual(guard.records(OWNER), [])

        self.mod["db_set"](db, "OtherMod")
        self.mod["db_get"](db, "rotkern.inline")
        perms = {(r.perm, r.detail) for r in guard.records(OWNER)}
        self.assertEqual(
            perms,
            {("db_foreign", "write OtherMod"), ("secrets", "db rotkern.inline")},
        )

    def test_core_database_access_is_not_checked(self):
        _DB().set("rotkern.inline", "bot_token", "x")
        self.assertEqual(guard.records(), [])

    def test_dangerous_telegram_requests(self):
        self.mod["check_request"](UpdateStatusRequest(offline=False))
        self.assertEqual(guard.records(OWNER), [])

        self.mod["check_request"](DeleteAccountRequest(reason="x"))
        self.mod["check_request"](
            DeleteHistoryRequest(peer="me", max_id=0, just_clear=False)
        )
        self.assertEqual(
            {r.perm for r in guard.records(OWNER)},
            {"tg_account", "tg_destructive"},
        )

    def test_violation_is_logged_once(self):
        with self.assertLogs(guard.logger, "WARNING") as logs:
            for _ in range(3):
                guard.check(OWNER, "network", "example.com:443")

        self.assertEqual(len(logs.records), 1)
        self.assertEqual(guard.records(OWNER)[0].count, 3)

    def test_settings_round_trip(self):
        guard.settings.mode = guard.ENFORCE
        guard.settings.grants = {OWNER: {"network", "subprocess"}}
        guard.settings.limits = {OWNER: 25}
        exported = guard.settings.export()

        restored = guard._Settings()
        restored.load({**exported, "grants": {OWNER: ["network", "bogus"]}})
        self.assertEqual(restored.mode, guard.ENFORCE)
        self.assertEqual(restored.limits, {OWNER: 25})
        self.assertEqual(restored.grants, {OWNER: {"network"}})


if __name__ == "__main__":
    unittest.main()
