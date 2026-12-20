# ©️ Dan Gazizullin, 2021-2023
# This file is a part of Hikka Userbot
# 🌐 https://github.com/Splaueef/hikka
# You can redistribute it and/or modify it under the terms of the GNU AGPLv3
# 🔑 https://www.gnu.org/licenses/agpl-3.0.html

import asyncio
import atexit
import collections
import contextlib
import json
import logging
import os
import time
import weakref

try:
    import redis
except ImportError as e:
    if "RAILWAY" in os.environ:
        raise e


import typing

from telethon.errors.rpcerrorlist import ChannelsTooMuchError
from telethon.tl.types import Message, User

from . import guard, main, utils
from .pointers import (
    BaseSerializingMiddlewareDict,
    BaseSerializingMiddlewareList,
    NamedTupleMiddlewareDict,
    NamedTupleMiddlewareList,
    PointerDict,
    PointerList,
)
from .tl_cache import CustomTelegramClient
from .types import JSONSerializable

__all__ = [
    "Database",
    "PointerList",
    "PointerDict",
    "NamedTupleMiddlewareDict",
    "NamedTupleMiddlewareList",
    "BaseSerializingMiddlewareDict",
    "BaseSerializingMiddlewareList",
]

logger = logging.getLogger(__name__)

# Seconds to wait before writing changes to the disk. Every ``set`` used to
# serialize and rewrite the whole database while blocking the event loop, so a
# module updating a counter on each message rewrote the file on each message.
# Now a burst of changes is written once.
SAVE_DELAY = 1

_databases = weakref.WeakValueDictionary()

# The project used to be called Hikka, and its database sections were named after
# its package ("hikka.main", "hikka.inline", "hikka.modules.<name>"...). They are
# now named after this package; old names, whether stored in a database or used
# by a module, mean the same sections.
SECTION_PREFIX = f"{__package__}."
LEGACY_SECTION_PREFIX = "hikka."


def canonical_section(section: typing.Any) -> typing.Any:
    """Name of a database section, with the legacy package prefix replaced"""
    if isinstance(section, str) and section.startswith(LEGACY_SECTION_PREFIX):
        return SECTION_PREFIX + section[len(LEGACY_SECTION_PREFIX) :]
    return section


def migrate_legacy_sections(data: dict) -> bool:
    """Rename legacy sections of `data` in place. Returns whether any were found"""
    legacy = [key for key in data if canonical_section(key) != key]
    for key in legacy:
        values = data.pop(key)
        target = data.setdefault(canonical_section(key), {})
        if isinstance(values, dict) and isinstance(target, dict):
            for name, value in values.items():
                target.setdefault(name, value)

    return bool(legacy)


def flush_all():
    """Write pending changes of every database, e.g. before restart or exit"""
    for db in list(_databases.values()):
        try:
            db.flush()
        except Exception:
            logger.exception("Database flush failed!")


atexit.register(flush_all)


class NoAssetsChannel(Exception):
    """Raised when trying to read/store asset with no asset channel present"""


class Database(dict):
    def __init__(self, client: CustomTelegramClient):
        super().__init__()
        self._client: CustomTelegramClient = client
        self._next_revision_call: int = 0
        # Serialized snapshots, so a revision isn't changed together with the
        # nested dicts of the live database. Each one is a copy of the whole
        # database, so only a few are kept
        self._revisions: typing.Deque[str] = collections.deque(maxlen=5)
        self._assets: int = None
        self._me: User = None
        self._redis: redis.Redis = None
        self._saving_task: asyncio.Future = None
        self._redis_key: str = None
        self._redis_legacy_key: str = None
        self._save_handle: asyncio.TimerHandle = None
        _databases[id(self)] = self

    def __repr__(self):
        return object.__repr__(self)

    def _redis_save_sync(self):
        with self._redis.pipeline() as pipe:
            pipe.set(
                self._redis_key,
                json.dumps(self, ensure_ascii=True),
            )
            pipe.execute()

    async def remote_force_save(self) -> bool:
        """Force save database to remote endpoint without waiting"""
        if not self._redis:
            return False

        await utils.run_sync(self._redis_save_sync)
        logger.debug("Published db to Redis")
        return True

    async def _redis_save(self) -> bool:
        """Save database to redis"""
        if not self._redis:
            return False

        await asyncio.sleep(5)
        await utils.run_sync(self._redis_save_sync)
        logger.debug("Published db to Redis")
        self._saving_task = None
        return True

    async def redis_init(self) -> bool:
        """Init redis database"""
        if REDIS_URI := (
            os.environ.get("REDIS_URL") or main.get_config_key("redis_uri")
        ):
            self._redis = redis.Redis.from_url(REDIS_URI)
            self._redis_key = main.get_database_key(self._client.tg_id)
            self._redis_legacy_key = str(self._client.tg_id)
        else:
            return False

    async def init(self):
        """Asynchronous initialization unit"""
        if os.environ.get("REDIS_URL") or main.get_config_key("redis_uri"):
            await self.redis_init()

        self._db_file = main.BASE_PATH / f"config-{self._client.tg_id}.json"
        self.read()

        try:
            self._assets, _ = await utils.asset_channel(
                self._client,
                "hikka-assets",
                "🌆 Your Rotkern assets will be stored here",
                archive=True,
                avatar="https://raw.githubusercontent.com/Splaueef/assets/main/hikka-assets.png",
            )
        except ChannelsTooMuchError:
            self._assets = None
            logger.error(
                "Can't find and/or create assets folder\n"
                "This may cause several consequences, such as:\n"
                "- Non working assets feature (e.g. notes)\n"
                "- This error will occur every restart\n\n"
                "You can solve this by leaving some channels/groups"
            )

    def _migrate(self):
        if migrate_legacy_sections(self):
            logger.info("Renamed legacy database sections to %s*", SECTION_PREFIX)
            self.save()

    def read(self):
        """Read database and stores it in self"""
        if self._redis:
            try:
                payload = self._redis.get(self._redis_key) or self._redis.get(
                    self._redis_legacy_key
                )
                if not payload:
                    logger.debug("Redis database not found, creating new one...")
                    return

                self.update(**json.loads(payload.decode()))
            except Exception:
                logger.exception("Error reading redis database")
            self._migrate()
            return

        try:
            self.update(**json.loads(self._db_file.read_text()))
            self._migrate()
        except json.decoder.JSONDecodeError:
            logger.warning("Database read failed! Creating new one...")
        except FileNotFoundError:
            logger.debug("Database file not found, creating new one...")

    def process_db_autofix(self, db: dict, check_serializable: bool = True) -> bool:
        if check_serializable and not utils.is_serializable(db):
            return False

        for key, value in db.copy().items():
            if not isinstance(key, (str, int)):
                logger.warning(
                    "DbAutoFix: Dropped key %s, because it is not string or int",
                    key,
                )
                continue

            if not isinstance(value, dict):
                # If value is not a dict (module values), drop it,
                # otherwise it may cause problems
                del db[key]
                logger.warning(
                    "DbAutoFix: Dropped key %s, because it is non-dict, but %s",
                    key,
                    type(value),
                )
                continue

            for subkey in value:
                if not isinstance(subkey, (str, int)):
                    del db[key][subkey]
                    logger.warning(
                        (
                            "DbAutoFix: Dropped subkey %s of db key %s, because it is"
                            " not string or int"
                        ),
                        subkey,
                        key,
                    )
                    continue

        return True

    def save(self) -> bool:
        """Save database. Inside the event loop the write is deferred by SAVE_DELAY"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return self._save_now()

        if self._save_handle is None:
            self._save_handle = loop.call_later(SAVE_DELAY, self.flush)

        return True

    def flush(self) -> bool:
        """Write pending changes immediately"""
        if self._save_handle is None:
            return True

        self._save_handle.cancel()
        self._save_handle = None
        try:
            return self._save_now()
        except RuntimeError:
            logger.exception("Database save failed!")
            return False

    def _save_now(self) -> bool:
        self.process_db_autofix(self, check_serializable=False)

        # Serializing doubles as the check that the database is serializable,
        # and the result is reused for the file and the revision
        payload = None
        with contextlib.suppress(Exception):
            payload = json.dumps(self, check_circular=False)

        if payload is None:
            try:
                rev = json.loads(self._revisions.pop())
            except IndexError:
                raise RuntimeError(
                    "Can't find revision to restore broken database from "
                    "database is most likely broken and will lead to problems, "
                    "so its save is forbidden."
                )

            self.clear()
            self.update(**rev)

            raise RuntimeError(
                "Rewriting database to the last revision because new one destructed it"
            )

        if self._next_revision_call < time.time():
            self._revisions.append(payload)
            self._next_revision_call = time.time() + 3

        if self._redis:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                # No loop to publish from (e.g. at exit), so publish right away
                try:
                    self._redis_save_sync()
                except Exception:
                    logger.exception("Database save failed!")
                    return False
                return True

            if not self._saving_task:
                self._saving_task = asyncio.ensure_future(self._redis_save())
            return True

        try:
            self._write_file(payload)
        except Exception:
            logger.exception("Database save failed!")
            return False

        return True

    def _write_file(self, payload: str):
        # Write a temporary file first, so a crash or a full disk during the
        # write can't leave a truncated database behind
        tmp = self._db_file.with_name(f"{self._db_file.name}.tmp")
        try:
            tmp.write_text(payload)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise

        try:
            os.replace(tmp, self._db_file)
        except OSError:
            # The database file itself may be a bind mount, which can't be
            # replaced, so fall back to writing it in place
            tmp.unlink(missing_ok=True)
            self._db_file.write_text(payload)

    async def store_asset(self, message: Message) -> int:
        """
        Save assets
        returns asset_id as integer
        """
        if not self._assets:
            raise NoAssetsChannel("Tried to save asset to non-existing asset channel")

        return (
            (await self._client.send_message(self._assets, message)).id
            if isinstance(message, Message)
            else (
                await self._client.send_message(
                    self._assets,
                    file=message,
                    force_document=True,
                )
            ).id
        )

    async def fetch_asset(self, asset_id: int) -> typing.Optional[Message]:
        """Fetch previously saved asset by its asset_id"""
        if not self._assets:
            raise NoAssetsChannel(
                "Tried to fetch asset from non-existing asset channel"
            )

        asset = await self._client.get_messages(self._assets, ids=[asset_id])

        return asset[0] if asset else None

    def get(
        self,
        owner: str,
        key: str,
        default: typing.Optional[JSONSerializable] = None,
    ) -> JSONSerializable:
        """Get database key"""
        owner = canonical_section(owner)
        guard.check_db(owner, False)
        try:
            return self[owner][key]
        except KeyError:
            return default

    def set(self, owner: str, key: str, value: JSONSerializable) -> bool:
        """Set database key"""
        owner = canonical_section(owner)
        guard.check_db(owner, True)
        if not utils.is_serializable(owner):
            raise RuntimeError(
                "Attempted to write object to "
                f"{owner=} ({type(owner)=}) of database. It is not "
                "JSON-serializable key which will cause errors"
            )

        if not utils.is_serializable(key):
            raise RuntimeError(
                "Attempted to write object to "
                f"{key=} ({type(key)=}) of database. It is not "
                "JSON-serializable key which will cause errors"
            )

        if not utils.is_serializable(value):
            raise RuntimeError(
                "Attempted to write object of "
                f"{key=} ({type(value)=}) to database. It is not "
                "JSON-serializable value which will cause errors"
            )

        super().setdefault(owner, {})[key] = value
        return self.save()

    def pointer(
        self,
        owner: str,
        key: str,
        default: typing.Optional[JSONSerializable] = None,
        item_type: typing.Optional[typing.Any] = None,
    ) -> typing.Union[JSONSerializable, PointerList, PointerDict]:
        """Get a pointer to database key"""
        owner = canonical_section(owner)
        value = self.get(owner, key, default)
        mapping = {
            list: PointerList,
            dict: PointerDict,
            collections.abc.Hashable: lambda v: v,
        }

        pointer_constructor = next(
            (pointer for type_, pointer in mapping.items() if isinstance(value, type_)),
            None,
        )

        if pointer_constructor is None:
            raise ValueError(
                f"Pointer for type {type(value).__name__} is not implemented"
            )

        if item_type is not None:
            if isinstance(value, list):
                for item in self.get(owner, key, default):
                    if not isinstance(item, dict):
                        raise ValueError(
                            "Item type can only be specified for dedicated keys and"
                            " can't be mixed with other ones"
                        )

                return NamedTupleMiddlewareList(
                    pointer_constructor(self, owner, key, default),
                    item_type,
                )
            if isinstance(value, dict):
                for item in self.get(owner, key, default).values():
                    if not isinstance(item, dict):
                        raise ValueError(
                            "Item type can only be specified for dedicated keys and"
                            " can't be mixed with other ones"
                        )

                return NamedTupleMiddlewareDict(
                    pointer_constructor(self, owner, key, default),
                    item_type,
                )

        return pointer_constructor(self, owner, key, default)
