"""Hikka was renamed to Rotkern: old names must keep working."""

import json
import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

with mock.patch("sys.argv", ["rotkern-tests"]):
    import rotkern.main  # noqa: F401 - mirror the application's bootstrap order

import hikka
import hikka.loader
from hikka import utils as legacy_utils
from rotkern import database, guard, loader, utils

ROOT = pathlib.Path(__file__).resolve().parent.parent


class _Client:
    tg_id = 1
    hikka_me = types.SimpleNamespace(id=1, username="me", usernames=None)


class PackageAliasTest(unittest.TestCase):
    def test_legacy_package_is_the_same_modules(self):
        self.assertIs(hikka.loader, loader)
        self.assertIs(legacy_utils, utils)
        self.assertIs(sys.modules["hikka.main"], rotkern.main)

    def test_modules_keep_their_real_names(self):
        self.assertEqual(loader.__name__, "rotkern.loader")
        self.assertEqual(loader.__spec__.name, "rotkern.loader")
        self.assertEqual(loader.__package__, "rotkern")

    def test_legacy_main_class_names(self):
        self.assertIs(rotkern.main.Hikka, rotkern.main.Rotkern)
        self.assertIs(rotkern.main.hikka, rotkern.main.rotkern)

    def test_python_m_hikka_starts_rotkern(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import runpy, sys; sys.argv=['x', '--root', '--help'];"
                " runpy.run_module('hikka', run_name='__main__', alter_sys=True)",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertNotIn("you cannot run this as a script", result.stdout)
        self.assertIn("usage", (result.stdout + result.stderr).lower())


class DatabaseSectionsTest(unittest.TestCase):
    def _db(self) -> database.Database:
        db = database.Database(_Client())
        db._db_file = pathlib.Path(tempfile.mkdtemp()) / "config-1.json"
        return db

    def test_canonical_section(self):
        self.assertEqual(database.canonical_section("hikka.main"), "rotkern.main")
        self.assertEqual(
            database.canonical_section("hikka.modules.Foo"), "rotkern.modules.Foo"
        )
        self.assertEqual(database.canonical_section("FooMod"), "FooMod")

    def test_legacy_sections_are_migrated_on_read(self):
        db = self._db()
        db._db_file.write_text(
            json.dumps({
                "hikka.main": {"command_prefix": "!", "lang": "uk"},
                "rotkern.main": {"lang": "en"},
                "hikka.inline": {"bot_token": "t"},
                "FooMod": {"x": 1},
            })
        )
        db.read()
        database.flush_all()

        self.assertEqual(
            dict(db),
            {
                "rotkern.main": {"command_prefix": "!", "lang": "en"},
                "rotkern.inline": {"bot_token": "t"},
                "FooMod": {"x": 1},
            },
        )
        self.assertEqual(json.loads(db._db_file.read_text()), dict(db))

    def test_legacy_section_names_read_and_write_the_same_data(self):
        db = self._db()
        db.set("hikka.main", "command_prefix", "!")
        self.assertEqual(db.get("rotkern.main", "command_prefix"), "!")
        self.assertEqual(db.get("hikka.main", "command_prefix"), "!")
        self.assertNotIn("hikka.main", db)
        self.assertEqual(db.pointer("hikka.main", "items", []), [])

    def test_guard_treats_legacy_secret_section_as_secret(self):
        self.assertIn("rotkern.inline", guard.SECRET_DB_SECTIONS)
        self.assertEqual(guard.DB_KEY, "rotkern.guard")


if __name__ == "__main__":
    unittest.main()
