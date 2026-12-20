"""Regression tests for rich messages and the terminal's table output."""

import types
import unittest
from unittest import mock

with mock.patch("sys.argv", ["hikka-tests"]):
    import rotkern.main  # noqa: F401 - mirror the application's bootstrap order

from telethon.errors import RPCError
from telethon.tl import functions
from telethon.tl.types import InputRichMessageHTML, PeerUser

from rotkern import rich
from rotkern.modules.terminal import MessageEditor, TerminalMod

DF = """Filesystem      Size  Used Avail Use% Mounted on
/dev/vda        252G  8.9G   60G  13% /
tmpfs            16G     0   16G   0% /dev/shm
/dev/vdc        311M  281M   24M  93% /opt/claude-code
"""

PS = """USER         PID %CPU %MEM    VSZ   RSS TTY      STAT START   TIME COMMAND
root           1  0.1  0.0  53132  6796 ?        SLl  21:46   0:00 /init --addr 0.0.0.0
root           2  0.0  0.0      0     0 ?        S    21:46   0:00 [kthreadd]
root          17  0.0  0.0      0     0 ?        S    21:46   0:00 [ksoftirqd/0]
"""

TRACEBACK = """Traceback (most recent call last):
  File "x.py", line 1, in <module>
    foo()
NameError: name foo is not defined
"""


def _printf(widths, *cells):
    """Pad like bash printf, which counts bytes, not characters."""
    out = []
    for width, cell in zip(widths, cells):
        out.append(cell + " " * max(width - len(cell.encode()), 0))
    return " ".join(out) + "\n"


_W = (3, 14, 11, 15, 9, 8, 9, 7)
STATUS_SCRIPT = (
    "🤖 BOT STATUS\n\n"
    + _printf(_W, "", "BOT", "STATUS", "AUTOSTART", "PID", "RAM", "UPTIME", "RESTART")
    + _printf(_W, "---", "-" * 14, "-" * 11, "-" * 15, "-" * 9, "-" * 8, "-" * 9, "-" * 7)
    + "⚙ systemd\n"
    + _printf(_W, "✅", "userbot", "active", "enabled", "1234", "3.3G", "31d 1h", "24")
    + _printf(_W, "❌", "guard", "failed", "disabled", "-", "-", "-", "3")
    + "\n🐳 docker\n"
    + _printf(_W, "✅", "stickers", "running", "unless-stopped", "3456", "80.5MiB", "5h 2m", "0")
    + _printf(_W, "❓", "words", "not-found", "-", "-", "-", "-", "-")
    + "\n⚠ Running 2/4\n\nDetails: botstatus <name>\n"
)

LINE = "━" * 40
DETAIL_SCRIPT = "\n".join(
    [
        LINE,
        "🤖 userbot (systemd)",
        LINE,
        "✅ Статус:      active (running)",
        "⚙ Автозапуск:  enabled",
        "",
        "🔢 PID:         1234",
        "💾 RAM:         3.3G",
        "📂 Директорія: /srv/userbot",
        "",
        "📜 Last 2 log lines:",
        LINE,
        "2026-12-07T10:00:01+0200 host python3[1234]: INFO started",
        "2026-12-07T10:00:05+0200 host python3[1234]: INFO ok",
        LINE,
    ]
)


class TableDetectionTest(unittest.TestCase):
    def test_space_aligned_output_with_header(self):
        parsed = rich.parse_table(DF)
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed.header)
        self.assertEqual(parsed.rows[0][-1], "Mounted on")
        self.assertEqual(parsed.rows[3], ["/dev/vdc", "311M", "281M", "24M", "93%", "/opt/claude-code"])

    def test_last_column_keeps_spaces(self):
        parsed = rich.parse_table(PS)
        self.assertEqual(parsed.columns, 11)
        self.assertEqual(parsed.rows[1][-1], "/init --addr 0.0.0.0")

    def test_markdown_table_and_alignment(self):
        parsed = rich.parse_table("| a | b |\n|:--|--:|\n| 1 | 2 |\n| x | 30 |")
        self.assertEqual(parsed.source, "pipes")
        self.assertEqual(parsed.align, ["left", "right"])
        self.assertEqual(parsed.rows, [["a", "b"], ["1", "2"], ["x", "30"]])

    def test_box_table(self):
        parsed = rich.parse_table(
            "+----+------+\n| id | name |\n+----+------+\n| 1  | bob  |\n| 2  | al   |\n+----+------+"
        )
        self.assertTrue(parsed.header)
        self.assertEqual(parsed.rows[2], ["2", "al"])

    def test_rule_under_header(self):
        parsed = rich.parse_table("Package  Version\n-------- -------\naiogram  3.31.0\nTelethon 1.44.0\n")
        self.assertEqual(parsed.rows, [["Package", "Version"], ["aiogram", "3.31.0"], ["Telethon", "1.44.0"]])

    def test_prose_and_tracebacks_are_not_tables(self):
        for text in (
            TRACEBACK,
            "Hello world this is\nsome output text from a\nprogram that prints things\n",
            "On branch main\nnothing to commit, working tree clean\n",
            "single line",
        ):
            with self.subTest(text=text):
                self.assertIsNone(rich.parse_table(text))

    def test_forced_formats(self):
        self.assertEqual(rich.parse_table('[{"a": 1, "b": "x"}]', force=True).rows, [["a", "b"], ["1", "x"]])
        self.assertEqual(rich.parse_table("name,age\nbob,3", force=True).source, "csv")
        self.assertEqual(
            rich.parse_table("HOME=/root\nSHELL=/bin/bash", force=True).rows,
            [["Key", "Value"], ["HOME", "/root"], ["SHELL", "/bin/bash"]],
        )

    def test_column_limit(self):
        line = " ".join(f"c{i}" for i in range(30))
        parsed = rich.parse_table(f"{line}\n{line}", force=True)
        self.assertEqual(parsed.columns, rich.MAX_COLUMNS)


class SegmentTest(unittest.TestCase):
    def test_printf_table_padded_by_bytes_with_groups(self):
        segments = rich.split_output(STATUS_SCRIPT)
        self.assertEqual([segment.kind for segment in segments], ["text", "table", "text"])
        parsed = segments[1].table
        self.assertTrue(parsed.header)
        self.assertEqual(parsed.rows[0], ["", "BOT", "STATUS", "AUTOSTART", "PID", "RAM", "UPTIME", "RESTART"])
        self.assertEqual(parsed.rows[1], [rich.Section("⚙ systemd")])
        self.assertIsInstance(parsed.rows[1][0], rich.Section)
        self.assertEqual(parsed.rows[2], ["✅", "userbot", "active", "enabled", "1234", "3.3G", "31d 1h", "24"])
        self.assertEqual(parsed.rows[4], [rich.Section("🐳 docker")])
        self.assertEqual(parsed.rows[6][:3], ["❓", "words", "not-found"])

        html = parsed.to_html()
        self.assertIn('<td align="left" colspan="8"><b>🐳 docker</b></td>', html)
        self.assertIn('<td align="center">✅</td>', html)
        self.assertIn('<td align="right">1234</td>', html)

    def test_key_value_blocks_dividers_and_logs(self):
        segments = rich.split_output(DETAIL_SCRIPT)
        kinds = [segment.kind for segment in segments]
        self.assertEqual(kinds, ["divider", "text", "divider", "table", "text", "divider", "text", "divider"])
        pairs = segments[3].table
        self.assertEqual(pairs.key_column, 1)
        self.assertEqual(pairs.rows[0], ["✅", "Статус", "active (running)"])
        self.assertEqual(pairs.rows[-1], ["📂", "Директорія", "/srv/userbot"])
        self.assertIn('<th align="left">Директорія</th>', pairs.to_html())
        self.assertIn("INFO started", segments[6].text)

    def test_document_renders_headings_and_drops_extra_dividers(self):
        doc = rich.Document()
        self.assertFalse(doc.add_segments(rich.split_output(DETAIL_SCRIPT)))
        html = doc.html()
        self.assertTrue(html.startswith("<h4>🤖 userbot (systemd)</h4><table"))
        self.assertIn("<h4>📜 Last 2 log lines:</h4><pre>2026-12-07T10:00:01", html)
        self.assertNotIn("<hr>", html)

        doc = rich.Document()
        doc.add_segments(rich.split_output(STATUS_SCRIPT))
        self.assertTrue(doc.html().startswith("<h4>🤖 BOT STATUS</h4><table"))
        self.assertIn("<p>⚠ Running 2/4</p><p>Details: botstatus &lt;name&gt;</p>", doc.html())

    def test_plain_lists_stay_text(self):
        text = "🔄 Restarting all bots...\n\n✅ userbot\n❌ guard\n\n⚠ Failed: guard"
        self.assertEqual([segment.kind for segment in rich.split_output(text)], ["text"])

    def test_repeated_keys_are_not_a_table(self):
        text = "\n".join(f"Requirement already satisfied: pkg{i} in /usr/lib" for i in range(5))
        self.assertEqual([segment.kind for segment in rich.split_output(text)], ["text"])

    def test_monospace_fallback_keeps_sections(self):
        parsed = rich.split_output(STATUS_SCRIPT)[1].table
        text = parsed.to_text()
        self.assertIn("\n⚙ systemd\n", text)
        self.assertIn("✅ │ userbot", text)


class HtmlTest(unittest.TestCase):
    def test_table_escapes_and_aligns_numbers(self):
        html = rich.table([["Name", "Size"], ["<b>x</b>", "12"]])
        self.assertIn("<th align=\"left\">Name</th>", html)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", html)
        self.assertIn('<td align="right">12</td>', html)
        self.assertTrue(html.startswith("<table bordered striped compact>"))

    def test_document_respects_block_limit(self):
        parsed = rich.ParsedTable([["n"]] + [[str(i)] for i in range(2000)], header=True)
        doc = rich.Document()
        added, shown = doc.add_table(parsed, caption_cut="{} of {}")
        self.assertTrue(added)
        self.assertLess(shown, 2000)
        self.assertLessEqual(doc.blocks, rich.MAX_BLOCKS)
        self.assertIn(f"<caption>{shown} of 2000</caption>", doc.html())

    def test_pre_tail_keeps_the_end(self):
        doc = rich.Document(budget=500)
        cut = doc.add_pre_tail("\n".join(f"line {i}" for i in range(1000)))
        self.assertTrue(cut)
        self.assertIn("line 999", doc.html())
        self.assertLessEqual(len(doc.html()), 500)


def _strings(key):
    return TerminalMod.strings[key]


def _editor(stdout="", stderr="", rc=0, table_mode="auto"):
    editor = object.__new__(MessageEditor)
    editor.command = "echo token=supersecret"
    editor.stdout = stdout
    editor.stderr = stderr
    editor.cwd = "/srv"
    editor.rc = rc
    editor.config = {"REDACT_SECRETS": True, "RICH_OUTPUT": True}
    editor.strings = _strings
    editor.started = 0.0
    editor.finished = 1.25
    editor.table_mode = table_mode
    return editor


class TerminalRichTest(unittest.TestCase):
    def test_summary_and_table(self):
        html, cut = _editor(DF)._rich_document()
        self.assertFalse(cut)
        self.assertIn("<h3>", html)
        self.assertIn("<th align=\"left\">Command</th>", html)
        self.assertIn("1.2 s", html)
        self.assertIn("<th align=\"left\">Mounted on</th>", html)
        self.assertIn("<details><summary>Raw output</summary>", html)
        self.assertNotIn("supersecret", html)

    def test_plain_output_and_stderr(self):
        html, _ = _editor("<hello>", "oops", rc=2)._rich_document()
        self.assertIn("<pre>&lt;hello&gt;</pre>", html)
        self.assertIn("<pre>oops</pre>", html)
        self.assertIn("🚫 <code>2</code>", html)
        self.assertNotIn("<table bordered striped", html)

    def test_table_mode_off(self):
        html, _ = _editor(DF, table_mode="off")._rich_document()
        self.assertNotIn("Mounted on</th>", html)

    def test_huge_output_is_cut_within_limits(self):
        html, cut = _editor("x" * 100000)._rich_document()
        self.assertTrue(cut)
        self.assertLessEqual(len(html), rich.HTML_BUDGET)


class _Message:
    def __init__(self, out=True):
        self.out = out
        self.via_bot_id = None
        self.fwd_from = None
        self.id = 10
        self.peer_id = PeerUser(1)
        self.reply_to_msg_id = None
        self.client = mock.AsyncMock()
        self.client._hikka_rich_disabled_until = 0
        self.client.get_input_entity = mock.AsyncMock(return_value="peer")
        self.client._get_response_message = mock.Mock(return_value="sent")


class DeliveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_own_message_is_edited(self):
        message = _Message()
        result = await rich.answer(message, "<p>x</p>")
        request = message.client.call_args.args[0]
        self.assertIsInstance(request, functions.messages.EditMessageRequest)
        self.assertIsInstance(request.rich_message, InputRichMessageHTML)
        self.assertEqual(request.rich_message.html, "<p>x</p>")
        self.assertEqual(result, "sent")

    async def test_foreign_message_gets_a_reply(self):
        message = _Message(out=False)
        await rich.answer(message, "<p>x</p>")
        request = message.client.call_args.args[0]
        self.assertIsInstance(request, functions.messages.SendMessageRequest)
        self.assertEqual(request.reply_to.reply_to_msg_id, 10)

    async def test_refusal_falls_back_and_pauses_rich(self):
        message = _Message()
        message.client.side_effect = RPCError(None, "RICH_MESSAGE_FORBIDDEN", 400)
        with mock.patch("rotkern.utils.answer", new_callable=mock.AsyncMock) as answer:
            answer.return_value = "fallback"
            result = await rich.answer(message, "<p>x</p>", fallback="<b>x</b>")

        self.assertEqual(result, "fallback")
        self.assertFalse(rich.is_available(message.client))
        with self.assertRaises(rich.RichMessageError):
            await rich.answer(message, "<p>x</p>")


if __name__ == "__main__":
    unittest.main()
