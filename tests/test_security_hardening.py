"""Regression tests for web login and token hardening."""

import types
import unittest
from unittest import mock

with mock.patch("sys.argv", ["hikka-tests"]):
    import hikka.main  # noqa: F401 - mirror the application's bootstrap order

from hikka import utils
from hikka.inline.events import Events
from hikka.web.root import Web


class RandTest(unittest.TestCase):
    def test_rand_uses_the_os_random_source(self):
        with mock.patch("hikka.utils.secrets.choice", return_value="a") as choice:
            self.assertEqual(utils.rand(4), "aaaa")
        self.assertEqual(choice.call_count, 4)


def _events():
    events = object.__new__(Events)
    events._client = types.SimpleNamespace(tg_id=1)
    events._web_auth_tokens = []
    return events


def _call(user_id, data):
    return types.SimpleNamespace(data=data, from_user=types.SimpleNamespace(id=user_id))


class WebAuthorizeButtonTest(unittest.IsolatedAsyncioTestCase):
    async def test_owner_confirms_a_web_login(self):
        events = _events()
        await events._callback_query_handler(_call(1, "authorize_web_" + "a1" * 8))
        self.assertEqual(events._web_auth_tokens, ["a1" * 8])

    async def test_other_users_and_malformed_tokens_are_ignored(self):
        events = _events()
        with self.assertLogs("hikka.inline.events", "WARNING"):
            await events._callback_query_handler(_call(2, "authorize_web_" + "a1" * 8))
            await events._callback_query_handler(_call(1, "authorize_web_short"))
        self.assertEqual(events._web_auth_tokens, [])


class _Request:
    def __init__(self, forwarded=""):
        self.headers = {"X-Forwarded-For": forwarded} if forwarded else {}
        self.remote = "203.0.113.7"
        self.cookies = {}


class WebAuthRateLimitTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_forged_header_does_not_skip_the_rate_limit(self):
        web = object.__new__(Web)
        web._sessions = []
        web._ratelimit = {}
        web.client_data = {}
        with mock.patch.object(hikka.main, "hikka", types.SimpleNamespace(clients=[1])), mock.patch(
            "hikka.web.root.utils.run_sync", side_effect=Exception
        ):
            statuses = [
                (await web.web_auth(_Request(forwarded="not-an-ip"))).status
                for _ in range(4)
            ]

        self.assertEqual(statuses[:3], [200, 200, 200])
        self.assertEqual(statuses[3], 429)


if __name__ == "__main__":
    unittest.main()
