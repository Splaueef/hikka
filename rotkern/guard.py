"""Module guard: per-module CPU limits and permission checks.

Every third-party module runs in the same process as the core, so nothing here
is a sandbox: a determined module can still get around these checks. What the
guard gives is accounting and control over the ordinary ways modules use
resources:

* CPU. Work done by a module (its coroutines on the event loop, the threads it
  starts or hands to an executor, the subprocesses it spawns) is charged to the
  module. Each module has a budget, a share of one core. When a module overspends
  it, its coroutines are delayed between steps, its executor jobs wait before
  they start, its threads lose priority and its subprocesses are paused with
  SIGSTOP until the budget recovers. A subprocess the event loop waits for is
  never paused, since that would stop the whole userbot. Core modules are never
  limited. ``ROTKERN_GUARD=0`` in the environment turns the guard off.

* Permissions. Actions a module takes outside of its own area are checked
  against the permissions the owner has granted it: running processes, writing
  files, reading secrets, network access, native code, signals, dangerous
  Telegram methods, other modules' database keys and invoking core commands. In
  ``audit`` mode a missing permission is only recorded and logged; in
  ``enforce`` mode the action fails with :class:`GuardPermissionError`.
"""

# This file is a part of Hikka Userbot
# You can redistribute it and/or modify it under the terms of the GNU AGPLv3
# 🔑 https://www.gnu.org/licenses/agpl-3.0.html

import asyncio
import collections
import collections.abc
import concurrent.futures
import contextlib
import contextvars
import functools
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import typing
import weakref

logger = logging.getLogger(__name__)

DB_KEY = f"{__package__}.guard"

# ROTKERN_GUARD=0 turns the guard off entirely, e.g. to rule it out when the
# userbot misbehaves: no hooks, no CPU limits, no permission checks
DISABLED = os.environ.get("ROTKERN_GUARD", "").strip().lower() in {
    "0",
    "off",
    "false",
    "no",
}

AUDIT = "audit"
ENFORCE = "enforce"

DEFAULT_CPU_LIMIT = 50  # Percent of one core
# A module may spend this many seconds of its budget at once before it is
# slowed down, so short bursts (a heavy command once in a while) stay fast
BURST_SECONDS = 4
MAX_STEP_DELAY = 10
# A module never owes more than this many seconds of waiting, however long it
# blocked the event loop, so one bad call doesn't slow it down for minutes
MAX_DEBT_SECONDS = 30
SAMPLE_INTERVAL = 0.2
NOTIFY_COOLDOWN = 600

PERMISSIONS = (
    "subprocess",
    "fs_write",
    "secrets",
    "network",
    "native",
    "process_control",
    "tamper",
    "tg_account",
    "tg_destructive",
    "tg_payments",
    "db_foreign",
    "invoke_core",
)

# Telegram requests, by "<namespace>.<RequestName>", that can take over, lock out
# or destroy the account, its chats or its money
TG_ACCOUNT = {
    "account.DeleteAccountRequest",
    "account.GetAuthorizationsRequest",
    "account.ResetAuthorizationRequest",
    "account.ChangeAuthorizationSettingsRequest",
    "account.GetWebAuthorizationsRequest",
    "account.ResetWebAuthorizationRequest",
    "account.ResetWebAuthorizationsRequest",
    "account.GetPasswordSettingsRequest",
    "account.UpdatePasswordSettingsRequest",
    "account.ResetPasswordRequest",
    "account.DeclinePasswordResetRequest",
    "account.SendChangePhoneCodeRequest",
    "account.ChangePhoneRequest",
    "account.SetAccountTTLRequest",
    "account.InvalidateSignInCodesRequest",
    "auth.ExportLoginTokenRequest",
    "auth.ImportLoginTokenRequest",
    "auth.AcceptLoginTokenRequest",
    "auth.ResetAuthorizationsRequest",
    "auth.LogOutRequest",
    "auth.SendCodeRequest",
    "auth.SignInRequest",
    "auth.SignUpRequest",
    "auth.CheckPasswordRequest",
    "auth.RequestPasswordRecoveryRequest",
    "auth.RecoverPasswordRequest",
}

TG_DESTRUCTIVE = {
    "messages.DeleteHistoryRequest",
    "messages.DeleteChatRequest",
    "messages.DeleteChatUserRequest",
    "messages.DeletePhoneCallHistoryRequest",
    "channels.DeleteChannelRequest",
    "channels.DeleteHistoryRequest",
    "channels.DeleteParticipantHistoryRequest",
    "channels.EditCreatorRequest",
    "channels.LeaveChannelRequest",
    "contacts.DeleteContactsRequest",
    "contacts.ResetSavedRequest",
    "photos.DeletePhotosRequest",
}

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
_FS_EVENTS = {
    "os.remove",
    "os.rmdir",
    "os.rename",
    "os.truncate",
    "os.chmod",
    "os.chown",
    "os.link",
    "os.symlink",
    "shutil.rmtree",
    "shutil.move",
}
_SUBPROCESS_EVENTS = {
    "subprocess.Popen",
    "os.system",
    "os.exec",
    "os.posix_spawn",
    "os.spawn",
    "os.fork",
    "os.forkpty",
    "pty.spawn",
}
_SIGNAL_EVENTS = {"os.kill", "os.killpg", "signal.pthread_kill"}
_WATCHED_EVENTS = (
    {"open", "socket.connect", "ctypes.dlopen", "sys.addaudithook"}
    | _FS_EVENTS
    | _SUBPROCESS_EVENTS
    | _SIGNAL_EVENTS
)

# Owner of the code that runs now, inherited by the tasks it creates
current_owner: contextvars.ContextVar = contextvars.ContextVar(
    "guard_owner",
    default=None,
)


class GuardPermissionError(PermissionError):
    """Raised in ``enforce`` mode when a module lacks a permission"""


class _Core:
    def __repr__(self):
        return "<core>"


CORE = _Core()

_PKG_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep
_SELF_FILE = os.path.abspath(__file__)
if _SELF_FILE.endswith((".pyc", ".pyo")):
    _SELF_FILE = _SELF_FILE[:-1]

# code filename -> owner name, or CORE
_code_owners: typing.Dict[str, typing.Any] = {logging.__file__: CORE}
# module class -> owner name, for instances whose module has no __file__
_class_owners: "weakref.WeakKeyDictionary[type, str]" = weakref.WeakKeyDictionary()
# owner name -> database sections it may use as its own
_own_db_keys: typing.Dict[str, typing.Set[str]] = {}
_transparent = {_SELF_FILE}
_local = threading.local()


def is_core_filename(filename: str) -> bool:
    return filename.startswith(("<core", "<reload-core")) or filename.startswith(
        _PKG_DIR
    )


def register_code(filename: str, owner: typing.Optional[str]):
    """Mark code compiled from `filename` as belonging to `owner` (None: core)"""
    if not filename:
        return

    if owner is None or is_core_filename(filename):
        _code_owners[filename] = CORE
        return

    _code_owners[filename] = owner
    _own_db_keys.setdefault(owner, set()).add(owner)


def register_module(instance: typing.Any, filename: typing.Optional[str]):
    """Register a loaded module instance so its actions can be attributed"""
    filename = filename or getattr(
        sys.modules.get(type(instance).__module__), "__file__", None
    )
    if not filename or is_core_filename(filename):
        if filename:
            _code_owners[filename] = CORE
        return

    owner = type(instance).__name__
    register_code(filename, owner)
    _class_owners[type(instance)] = owner
    keys = _own_db_keys.setdefault(owner, set())
    keys.update({owner, type(instance).__module__})
    name = getattr(instance, "strings", {})
    if isinstance(name, dict) and isinstance(name.get("name"), str):
        keys.add(name["name"])


def owner_of(obj: typing.Any) -> typing.Optional[str]:
    """Owner of a module instance or of a function or method (None: core)"""
    instance = getattr(obj, "__self__", obj)
    with contextlib.suppress(TypeError):
        if (owner := _class_owners.get(type(instance))) is not None:
            return owner

    code = getattr(getattr(obj, "__func__", obj), "__code__", None)
    if code is not None:
        filename = code.co_filename
    else:
        instance = getattr(obj, "__self__", obj)
        module = sys.modules.get(type(instance).__module__)
        filename = getattr(module, "__file__", None)

    owner = _code_owners.get(filename)
    return None if owner is None or owner is CORE else owner


def attribute(
    frame=None,
    transparent: typing.Optional[typing.Collection[str]] = None,
) -> typing.Optional[str]:
    """
    Find which module is responsible for the code running in `frame`.

    The innermost frame that belongs either to the core or to a registered
    module decides; library and standard library frames are skipped. With no such
    frame (a thread or callback started on a module's behalf), the owner of the
    current context is used.
    """
    f = frame if frame is not None else sys._getframe(1)
    owners = _code_owners
    while f is not None:
        filename = f.f_code.co_filename
        if filename in _transparent or transparent and filename in transparent:
            f = f.f_back
            continue

        owner = owners.get(filename)
        if owner is not None:
            return None if owner is CORE else owner

        if filename.startswith(_PKG_DIR):
            return None

        f = f.f_back

    return current_owner.get()


# region Settings


class _Settings:
    def __init__(self):
        self.mode = AUDIT
        self.cpu_enabled = True
        self.default_limit = DEFAULT_CPU_LIMIT
        self.limits: typing.Dict[str, int] = {}
        self.grants: typing.Dict[str, typing.Set[str]] = {}
        self.base_dir = os.getcwd()

    def export(self) -> dict:
        return {
            "mode": self.mode,
            "cpu_enabled": self.cpu_enabled,
            "default_limit": self.default_limit,
            "limits": dict(self.limits),
            "grants": {k: sorted(v) for k, v in self.grants.items() if v},
        }

    def load(self, data: typing.Optional[dict]):
        if not isinstance(data, dict):
            return

        if data.get("mode") in (AUDIT, ENFORCE):
            self.mode = data["mode"]

        self.cpu_enabled = bool(data.get("cpu_enabled", True))

        with contextlib.suppress(TypeError, ValueError):
            self.default_limit = max(
                0, int(data.get("default_limit", self.default_limit))
            )

        if isinstance(data.get("limits"), dict):
            self.limits = {
                str(k): max(0, int(v))
                for k, v in data["limits"].items()
                if isinstance(v, (int, float))
            }

        if isinstance(data.get("grants"), dict):
            self.grants = {
                str(k): {p for p in v if p in PERMISSIONS}
                for k, v in data["grants"].items()
                if isinstance(v, list)
            }


settings = _Settings()


def load_settings(data: typing.Optional[dict]):
    settings.load(data)


def set_base_dir(path: str):
    settings.base_dir = os.path.abspath(path)


def module_data_dir(owner: str) -> str:
    """Directory where a module may keep its files without `fs_write`"""
    return os.path.join(settings.base_dir, "module_data", owner)


# endregion

# region Audit log


class AuditRecord:
    __slots__ = ("owner", "perm", "detail", "count", "first", "last", "blocked")

    def __init__(self, owner: str, perm: str, detail: str, blocked: bool):
        self.owner = owner
        self.perm = perm
        self.detail = detail
        self.count = 0
        self.first = self.last = time.time()
        self.blocked = blocked


_records: "collections.OrderedDict[tuple, AuditRecord]" = collections.OrderedDict()
_records_lock = threading.Lock()
_reported: typing.Set[typing.Tuple[str, str]] = set()
MAX_RECORDS = 500


def is_granted(owner: str, perm: str) -> bool:
    return perm in settings.grants.get(owner, ())


def check(owner: typing.Optional[str], perm: str, detail: str = "") -> bool:
    """
    Check that `owner` may do an action needing `perm`.

    Returns True when it may. Otherwise records the attempt and, in ``enforce``
    mode, raises :class:`GuardPermissionError`; in ``audit`` mode returns False.
    """
    if owner is None or DISABLED or is_granted(owner, perm):
        return True

    blocked = settings.mode == ENFORCE
    detail = str(detail)[:200]
    key = (owner, perm, detail)
    with _records_lock:
        record = _records.get(key)
        if record is None:
            record = _records[key] = AuditRecord(owner, perm, detail, blocked)
            if len(_records) > MAX_RECORDS:
                _records.popitem(last=False)
        else:
            _records.move_to_end(key)

        record.count += 1
        record.last = time.time()
        record.blocked = blocked
        first_time = (owner, perm) not in _reported
        _reported.add((owner, perm))

    if first_time and not getattr(_local, "busy", False):
        _local.busy = True
        try:
            logger.warning(
                "Guard: module %s %s action without permission %s: %s",
                owner,
                "was blocked from" if blocked else "did",
                perm,
                detail,
            )
        finally:
            _local.busy = False

    if blocked:
        raise GuardPermissionError(
            f"Module {owner} has no permission {perm!r} ({detail})"
        )

    return False


def records(owner: typing.Optional[str] = None) -> typing.List[AuditRecord]:
    with _records_lock:
        items = list(_records.values())

    return [r for r in reversed(items) if owner is None or r.owner == owner]


def clear_records():
    with _records_lock:
        _records.clear()
        _reported.clear()


# endregion

# region Checks used by the core


def _norm(path: typing.Any) -> typing.Optional[str]:
    if isinstance(path, int):
        return None

    try:
        path = os.fsdecode(path)
    except TypeError:
        return None

    return os.path.abspath(path)


def _is_secret(path: str) -> bool:
    base = os.path.basename(path)
    if not (
        base.endswith((".session", ".session-journal"))
        or base == "api_token.txt"
        or base == ".env"
        or base.startswith("config")
        and base.endswith(".json")
    ):
        return False

    path = _norm(path)
    return bool(path) and os.path.dirname(path) == settings.base_dir


def _write_allowed(path: str, owner: str) -> bool:
    for root in (tempfile.gettempdir(), "/tmp", "/dev/shm", module_data_dir(owner)):
        root = os.path.abspath(root)
        if path == root or path.startswith(root + os.sep):
            return True

    return False


def check_db(section: str, write: bool, depth: int = 2):
    """Called by the database for every access to section `section`"""
    # Reads of ordinary sections are allowed to everyone, so the common case
    # returns before looking at the stack
    if isinstance(section, str) and section.startswith("hikka."):
        section = f"{__package__}.{section[len('hikka.'):]}"

    if not _own_db_keys or not write and section not in SECRET_DB_SECTIONS:
        return

    owner = attribute(sys._getframe(depth), _DB_TRANSPARENT)
    if owner is None or section in _own_db_keys.get(owner, ()):
        return

    if section in SECRET_DB_SECTIONS:
        check(owner, "secrets", f"db {section}")
    elif write:
        check(owner, "db_foreign", f"write {section}")


SECRET_DB_SECTIONS = {f"{__package__}.inline"}
_DB_TRANSPARENT = {
    os.path.join(_PKG_DIR, "database.py"),
    os.path.join(_PKG_DIR, "pointers.py"),
}
_TG_TRANSPARENT = {os.path.join(_PKG_DIR, "tl_cache.py")}


def classify_request(request: typing.Any) -> typing.Optional[str]:
    cls = type(request)
    name = f"{cls.__module__.rsplit('.', 1)[-1]}.{cls.__name__}"
    if name in TG_ACCOUNT:
        return "tg_account"

    if name in TG_DESTRUCTIVE:
        return "tg_destructive"

    if cls.__module__.endswith(".payments"):
        return "tg_payments"

    return None


def check_tg_request(request: typing.Any, depth: int = 2):
    """Called by the Telegram client before a request is sent"""
    perm = classify_request(request)
    if perm is None:
        return

    owner = attribute(sys._getframe(depth), _TG_TRANSPARENT)
    check(owner, perm, type(request).__name__)


def _audit_hook(event: str, args: tuple):
    if event not in _WATCHED_EVENTS or getattr(_local, "busy", False):
        return

    try:
        _audit(event, args)
    except GuardPermissionError:
        raise
    except Exception:  # The hook must never break the action it watches
        pass


def _audit(event: str, args: tuple):
    if event == "open":
        path, mode, flags = args
        if isinstance(path, int):
            return

        write = (
            any(c in mode for c in "wax+")
            if isinstance(mode, str)
            else bool(flags and flags & _WRITE_FLAGS)
        )
        secret = _is_secret(os.fsdecode(path))
        if not write and not secret:
            return

        owner = attribute(sys._getframe(2))
        if owner is None:
            return

        if secret:
            check(owner, "secrets", _norm(path))
        elif not _write_allowed(_norm(path), owner):
            check(owner, "fs_write", _norm(path))
        return

    owner = attribute(sys._getframe(2))
    if owner is None:
        return

    if event in _SUBPROCESS_EVENTS:
        detail = args[1] if event == "subprocess.Popen" else args[0] if args else ""
        if isinstance(detail, (list, tuple)):
            detail = " ".join(map(str, detail))
        check(owner, "subprocess", f"{event} {detail}")
    elif event in _FS_EVENTS:
        for path in (
            args[:2]
            if event in {"os.rename", "os.link", "os.symlink", "shutil.move"}
            else args[:1]
        ):
            path = _norm(path)
            if path and (_is_secret(path) or not _write_allowed(path, owner)):
                check(owner, "fs_write", f"{event} {path}")
                break
    elif event == "socket.connect":
        address = args[1]
        if isinstance(address, tuple):
            address = ":".join(map(str, address[:2]))
        check(owner, "network", str(address))
    elif event in _SIGNAL_EVENTS:
        pid = args[0]
        if event == "os.kill" and limiter.owns_process(owner, pid):
            return
        check(owner, "process_control", f"{event} {args}")
    elif event == "ctypes.dlopen":
        check(owner, "native", str(args[0]))
    elif event == "sys.addaudithook":
        check(owner, "tamper", event)


# endregion

# region CPU limiter


class _Bucket:
    __slots__ = (
        "tokens",
        "updated",
        "total",
        "throttled",
        "in_debt",
        "last_notified",
        "recent",
        "_sample_total",
        "_sample_time",
        "delayed",
    )

    def __init__(self, burst: float):
        self.tokens = burst
        self.updated = time.monotonic()
        self.total = 0.0
        self.throttled = 0
        self.in_debt = False
        self.last_notified = 0.0
        self.recent = 0.0
        self._sample_total = 0.0
        self._sample_time = self.updated
        self.delayed = 0.0


class CpuLimiter:
    """Token bucket per module: refills at the module's share of one core"""

    def __init__(self):
        self._lock = threading.Lock()
        self._buckets: typing.Dict[str, _Bucket] = {}
        # ident -> [owner, cpu mark, niced, dedicated]
        self._threads: typing.Dict[int, list] = {}
        self._procs: typing.Dict[int, list] = (
            {}
        )  # pid -> [owner, process, cpu, stopped, pausable]
        self.notifications: typing.Deque[typing.Tuple[str, float]] = collections.deque(
            maxlen=100
        )
        self._sampler: typing.Optional[threading.Thread] = None
        self._loop_thread: typing.Optional[int] = None

    def rate(self, owner: str) -> typing.Optional[float]:
        """Cores the module may use, or None when it is not limited"""
        if DISABLED or not settings.cpu_enabled:
            return None

        percent = settings.limits.get(owner, settings.default_limit)
        return percent / 100 if percent > 0 else None

    def _bucket(self, owner: str, rate: float) -> _Bucket:
        bucket = self._buckets.get(owner)
        if bucket is None:
            bucket = self._buckets[owner] = _Bucket(rate * BURST_SECONDS)
        return bucket

    def _refill(self, bucket: _Bucket, rate: float, now: float):
        bucket.tokens = min(
            rate * BURST_SECONDS,
            bucket.tokens + (now - bucket.updated) * rate,
        )
        bucket.updated = now

    def charge(self, owner: str, seconds: float):
        if seconds <= 0:
            return

        rate = self.rate(owner)
        with self._lock:
            bucket = self._buckets.get(owner)
            if bucket is None:
                bucket = self._buckets[owner] = _Bucket((rate or 0) * BURST_SECONDS)

            bucket.total += seconds
            if rate is None:
                return

            self._refill(bucket, rate, time.monotonic())
            bucket.tokens = max(bucket.tokens - seconds, -rate * MAX_DEBT_SECONDS)
            if bucket.tokens < 0 and not bucket.in_debt:
                bucket.in_debt = True
                bucket.throttled += 1
                now = time.time()
                if now - bucket.last_notified > NOTIFY_COOLDOWN:
                    bucket.last_notified = now
                    self.notifications.append((owner, now))
            elif bucket.tokens >= 0:
                bucket.in_debt = False

    def in_debt(self, owner: str) -> bool:
        """Cheap check, without the lock, whether `delay` may be above zero"""
        bucket = self._buckets.get(owner)
        return bucket is not None and bucket.tokens < 0

    def delay(self, owner: str) -> float:
        """Seconds the module has to wait before it may use the CPU again"""
        rate = self.rate(owner)
        if rate is None:
            return 0.0

        with self._lock:
            bucket = self._bucket(owner, rate)
            self._refill(bucket, rate, time.monotonic())
            if bucket.tokens >= 0:
                bucket.in_debt = False
                return 0.0

            delay = min(MAX_STEP_DELAY, -bucket.tokens / rate)
            bucket.delayed += delay
            return delay

    def stats(self) -> typing.Dict[str, dict]:
        with self._lock:
            threads = collections.Counter(
                state[0] for state in self._threads.values() if state[0]
            )
            procs = collections.Counter(state[0] for state in self._procs.values())
            return {
                owner: {
                    "total": bucket.total,
                    "recent": bucket.recent * 100,
                    "limit": settings.limits.get(owner, settings.default_limit),
                    "throttled": bucket.throttled,
                    "in_debt": bucket.in_debt,
                    "delayed": bucket.delayed,
                    "threads": threads.get(owner, 0),
                    "procs": procs.get(owner, 0),
                }
                for owner, bucket in self._buckets.items()
            }

    def reset(self, owner: typing.Optional[str] = None):
        with self._lock:
            for name in [owner] if owner else list(self._buckets):
                self._buckets.pop(name, None)

    # Threads

    def thread_enter(
        self,
        owner: str,
        dedicated: bool = False,
    ) -> typing.Optional[list]:
        """
        Charge the CPU time of the current thread to `owner` until `thread_exit`.

        Only a `dedicated` thread, one the module started for itself, may lose
        priority: an executor's worker goes on to run other jobs, the core's too,
        and its priority can't be raised back without privileges.
        """
        ident = threading.get_ident()
        with self._lock:
            previous = self._threads.get(ident)
            self._threads[ident] = [owner, time.thread_time(), False, dedicated]
        return previous

    def thread_exit(self, previous: typing.Optional[list]):
        ident = threading.get_ident()
        with self._lock:
            state = self._threads.pop(ident, None)
            if previous is not None:
                previous[1] = time.thread_time()
                self._threads[ident] = previous

        if state:
            self.charge(state[0], time.thread_time() - state[1])

    # Subprocesses

    def add_process(self, owner: str, pid: int, pausable: bool = True):
        """
        Charge the CPU time of process `pid` and its children to `owner`.

        A process that the event loop's thread waits for, which is what happens
        to one started synchronously in a coroutine (`subprocess.run` and the
        like), must never be paused: that would stop the whole userbot until the
        module's budget recovered, and the module would then be charged for the
        pause too, so every next call would freeze it for longer.
        """
        try:
            import psutil

            process = psutil.Process(pid)
            cpu = process.cpu_times()
            cpu = cpu.user + cpu.system
        except Exception:
            return

        with self._lock:
            self._procs[pid] = [owner, process, cpu, False, pausable]

    def owns_process(self, owner: str, pid: int) -> bool:
        state = self._procs.get(pid)
        return bool(state) and state[0] == owner

    def resume_all(self):
        with self._lock:
            procs = list(self._procs.values())

        for state in procs:
            if state[3]:
                self._signal_tree(state[1], signal.SIGCONT)
                state[3] = False

    @staticmethod
    def _tree(process) -> list:
        try:
            return [process, *process.children(recursive=True)]
        except Exception:
            return [process]

    def _signal_tree(self, process, sig: int):
        for proc in self._tree(process):
            try:
                proc.send_signal(sig)
            except Exception:
                pass

    # Sampler

    def start(self):
        if self._sampler and self._sampler.is_alive():
            return

        self._sampler = threading.Thread(
            target=self._sample_forever,
            name="guard-cpu-sampler",
            daemon=True,
        )
        self._sampler.start()

    def _sample_forever(self):
        last_recent = time.monotonic()
        while True:
            time.sleep(SAMPLE_INTERVAL)
            try:
                self._sample_threads()
                self._sample_procs()
                now = time.monotonic()
                if now - last_recent >= 1:
                    self._update_recent(now)
                    last_recent = now
            except Exception:
                logger.debug("Guard sampler failed", exc_info=True)

    def _sample_threads(self):
        charges = []
        with self._lock:
            for ident, state in list(self._threads.items()):
                try:
                    clock = time.pthread_getcpuclockid(ident)
                    cpu = time.clock_gettime(clock)
                except (OSError, AttributeError, OverflowError):
                    continue

                charges.append((state, ident, cpu - state[1]))
                state[1] = cpu

        for state, ident, seconds in charges:
            self.charge(state[0], seconds)
            if state[3] and not state[2] and self.delay(state[0]) > 0:
                # A running thread can't be paused safely, so it gets the lowest
                # priority instead and yields to everything else
                state[2] = True
                native = next(
                    (t.native_id for t in threading.enumerate() if t.ident == ident),
                    None,
                )
                if native and hasattr(os, "setpriority"):
                    try:
                        os.setpriority(os.PRIO_PROCESS, native, 19)
                    except OSError:
                        pass

    def _sample_procs(self):
        with self._lock:
            procs = list(self._procs.items())

        for pid, state in procs:
            owner, process = state[0], state[1]
            cpu = 0.0
            alive = False
            for proc in self._tree(process):
                try:
                    times = proc.cpu_times()
                    cpu += times.user + times.system
                    alive = alive or proc.pid == pid and proc.is_running()
                except Exception:
                    continue

            if not alive:
                with self._lock:
                    self._procs.pop(pid, None)
                continue

            self.charge(owner, max(0.0, cpu - state[2]))
            state[2] = cpu

            rate = self.rate(owner) if state[4] else None
            if rate is None:
                if state[3]:
                    self._signal_tree(process, signal.SIGCONT)
                    state[3] = False
                continue

            with self._lock:
                bucket = self._bucket(owner, rate)
                self._refill(bucket, rate, time.monotonic())
                tokens = bucket.tokens

            if not state[3] and tokens < 0:
                self._signal_tree(process, signal.SIGSTOP)
                state[3] = True
            elif state[3] and tokens >= rate * SAMPLE_INTERVAL:
                self._signal_tree(process, signal.SIGCONT)
                state[3] = False

    def _update_recent(self, now: float):
        with self._lock:
            for bucket in self._buckets.values():
                elapsed = now - bucket._sample_time
                if elapsed <= 0:
                    continue

                usage = (bucket.total - bucket._sample_total) / elapsed
                bucket.recent = (
                    usage if not bucket.recent else (bucket.recent * 0.5 + usage * 0.5)
                )
                bucket._sample_total = bucket.total
                bucket._sample_time = now


limiter = CpuLimiter()


class _Metered(collections.abc.Coroutine):
    """Runs a coroutine on behalf of a module, charging and throttling its steps"""

    __slots__ = ("_coro", "_owner", "_waiter", "_timer", "_value")

    def __init__(self, coro: typing.Coroutine, owner: str):
        self._coro = coro
        self._owner = owner
        self._waiter = None
        self._timer = None
        self._value = None

    def __getattr__(self, name: str) -> typing.Any:
        return getattr(self._coro, name)

    def __repr__(self) -> str:
        return f"<metered {self._owner} {self._coro!r}>"

    def __await__(self):
        return self

    def __iter__(self):
        return self

    def __next__(self):
        return self.send(None)

    def _step(self, method: typing.Callable, *args) -> typing.Any:
        # A step holds the event loop for its whole wall time, whether it computes
        # or blocks, so that is what is charged. It is also much cheaper to read
        # than the thread's CPU clock
        token = current_owner.set(self._owner)
        start = time.perf_counter()
        try:
            return method(*args)
        finally:
            limiter.charge(self._owner, time.perf_counter() - start)
            current_owner.reset(token)

    def send(self, value: typing.Any) -> typing.Any:
        if self._waiter is not None:
            # The throttling pause is over, resume with the value it held back
            value, self._value, self._waiter = self._value, None, None
            self._timer = None
        elif limiter.in_debt(self._owner) and (delay := limiter.delay(self._owner)) > 0:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None

            if loop is not None:
                waiter = loop.create_future()
                self._timer = loop.call_later(delay, _resolve, waiter)
                waiter._asyncio_future_blocking = True
                self._waiter, self._value = waiter, value
                return waiter

        return self._step(self._coro.send, value)

    def throw(self, typ, val=None, tb=None) -> typing.Any:
        self._cancel_pause()
        if val is None and tb is None:
            return self._step(self._coro.throw, typ)
        return self._step(self._coro.throw, typ, val, tb)

    def close(self):
        self._cancel_pause()
        self._coro.close()

    def _cancel_pause(self):
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._waiter = self._value = None


def _resolve(future: asyncio.Future):
    if not future.done():
        future.set_result(None)


def metered(
    coro: typing.Awaitable,
    owner: typing.Optional[str],
) -> typing.Awaitable:
    """Wrap a module's coroutine so its CPU use is charged to `owner`"""
    if (
        owner is None
        or DISABLED
        or not asyncio.iscoroutine(coro)
        or isinstance(coro, _Metered)
        or current_owner.get() == owner
    ):
        return coro

    return _Metered(coro, owner)


def _coroutine_owner(coro: typing.Any) -> typing.Optional[str]:
    code = getattr(coro, "cr_code", None)
    if code is None:
        return None

    owner = _code_owners.get(code.co_filename)
    return None if owner is None or owner is CORE else owner


def _make_task_factory(previous: typing.Optional[typing.Callable]):
    def task_factory(loop, coro, **kwargs):
        if not isinstance(coro, _Metered) and (owner := _coroutine_owner(coro)):
            coro = _Metered(coro, owner)

        if previous is not None:
            return previous(loop, coro, **kwargs)

        return asyncio.Task(coro, loop=loop, **kwargs)

    task_factory._guard = True
    return task_factory


def install_loop(loop: typing.Optional[asyncio.AbstractEventLoop] = None):
    """Make tasks created on `loop` from modules' coroutines metered"""
    if DISABLED:
        return

    loop = loop or asyncio.get_event_loop()
    previous = loop.get_task_factory()
    if getattr(previous, "_guard", False):
        return

    loop.set_task_factory(_make_task_factory(previous))


# endregion

# region Patches


def _owner_here() -> typing.Optional[str]:
    return attribute(sys._getframe(2))


def _patch_executor():
    original = concurrent.futures.ThreadPoolExecutor.submit
    if getattr(original, "_guard", False):
        return

    @functools.wraps(original)
    def submit(self, fn, /, *args, **kwargs):
        owner = _owner_here()
        if owner is None:
            return original(self, fn, *args, **kwargs)

        def run(*a, **kw):
            if (delay := limiter.delay(owner)) > 0:
                time.sleep(delay)

            previous = limiter.thread_enter(owner)
            token = current_owner.set(owner)
            try:
                return fn(*a, **kw)
            finally:
                current_owner.reset(token)
                limiter.thread_exit(previous)

        return original(self, run, *args, **kwargs)

    submit._guard = True
    concurrent.futures.ThreadPoolExecutor.submit = submit


def _is_executor_worker(thread: threading.Thread) -> bool:
    target = getattr(thread, "_target", None)
    return getattr(target, "__module__", None) == "concurrent.futures.thread"


def _patch_threads():
    original = threading.Thread.start
    if getattr(original, "_guard", False):
        return

    @functools.wraps(original)
    def start(self):
        # An executor starts its workers from `submit`, so they would look like
        # threads of whichever module submitted first and stay so for good. Their
        # jobs are charged one by one by the `submit` patch instead
        owner = None if _is_executor_worker(self) else _owner_here()
        if owner is not None:
            run = self.run

            def guarded_run():
                previous = limiter.thread_enter(owner, dedicated=True)
                token = current_owner.set(owner)
                try:
                    run()
                finally:
                    current_owner.reset(token)
                    limiter.thread_exit(previous)

            self.run = guarded_run

        return original(self)

    start._guard = True
    threading.Thread.start = start


def _patch_subprocess():
    original_init = subprocess.Popen.__init__
    if getattr(original_init, "_guard", False):
        return

    @functools.wraps(original_init)
    def popen_init(self, *args, **kwargs):
        owner = _owner_here()
        original_init(self, *args, **kwargs)
        if owner is not None and getattr(self, "pid", None):
            # On the event loop's thread the caller most likely waits for the
            # process right away, blocking the loop: it must not be paused.
            # asyncio's own subprocesses are made pausable below
            limiter.add_process(
                owner,
                self.pid,
                pausable=asyncio._get_running_loop() is None,
            )

    popen_init._guard = True
    subprocess.Popen.__init__ = popen_init

    # uvloop spawns processes itself, without subprocess.Popen, so asyncio's
    # helpers are wrapped too
    for name in ("create_subprocess_exec", "create_subprocess_shell"):
        original = getattr(asyncio.subprocess, name)
        if getattr(original, "_guard", False):
            continue

        def make(original, name):
            @functools.wraps(original)
            async def create(*args, **kwargs):
                owner = attribute(sys._getframe(1))
                if owner is not None:
                    detail = " ".join(map(str, args))[:200]
                    check(owner, "subprocess", f"{name} {detail}")

                process = await original(*args, **kwargs)
                if owner is not None:
                    # Awaited, so pausing it holds up only the module
                    limiter.add_process(owner, process.pid, pausable=True)
                return process

            create._guard = True
            return create

        patched = make(original, name)
        setattr(asyncio.subprocess, name, patched)
        setattr(asyncio, name, patched)


def _patch_aiohttp():
    try:
        import aiohttp
    except ImportError:
        return

    original = aiohttp.ClientSession._request
    if getattr(original, "_guard", False):
        return

    @functools.wraps(original)
    async def _request(self, method, str_or_url, *args, **kwargs):
        owner = attribute(sys._getframe(1))
        if owner is not None:
            try:
                host = aiohttp.client.URL(str_or_url).host
            except Exception:
                host = str(str_or_url)
            check(owner, "network", f"{method} {host}")
        return await original(self, method, str_or_url, *args, **kwargs)

    _request._guard = True
    aiohttp.ClientSession._request = _request


_installed = False


def install():
    """Install the guard's hooks. Safe to call more than once"""
    global _installed
    if _installed:
        return

    if DISABLED:
        logger.warning(
            "Module guard is off (ROTKERN_GUARD=%s)", os.environ["ROTKERN_GUARD"]
        )
        _installed = True
        return

    _installed = True
    _patch_executor()
    _patch_threads()
    _patch_subprocess()
    _patch_aiohttp()
    sys.addaudithook(_audit_hook)
    limiter.start()

    import atexit

    atexit.register(limiter.resume_all)


# endregion
