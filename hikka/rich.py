"""Telegram Rich Messages: HTML builders, table detection and MTProto delivery.

Rich messages (Bot API 10.1+, MTProto layer 227+) render real headings, tables,
lists, collapsible blocks and code blocks. A user account sends them through
``messages.sendMessage`` / ``messages.editMessage`` with ``rich_message``.

Everything here degrades gracefully: when Telegram refuses a rich message the
caller gets the regular HTML answer instead.
"""

# ©️ Dan Gazizullin, 2021-2023
# This file is a part of Hikka Userbot
# 🌐 https://github.com/Splaueef/hikka
# You can redistribute it and/or modify it under the terms of the GNU AGPLv3
# 🔑 https://www.gnu.org/licenses/agpl-3.0.html

import csv
import dataclasses
import html as _html
import io
import json
import logging
import re
import time
import typing

from telethon.errors import FloodWaitError, MessageNotModifiedError, RPCError
from telethon.tl import functions, types

logger = logging.getLogger(__name__)

# Limits documented for rich messages
MAX_TEXT = 32768
MAX_BLOCKS = 500
MAX_COLUMNS = 20
MAX_NESTING = 16

# Markup is longer than the visible text it produces, so an HTML document that
# fits into this budget always fits into the text limit.
HTML_BUDGET = 30000
MAX_CELL = 512

# How long rich delivery stays disabled for a client after Telegram refused it
DISABLE_FOR = 10 * 60

_NUMBER_RE = re.compile(
    r"^[-+]?(?:\d[\d\s.,'_]*)(?:[.,]\d+)?\s?(?:%|[KMGTPEkmgtpe]i?[Bb]?|[Bb]|ms|s|m|h|d)?$"
)
_SEPARATOR_RE = re.compile(r"^[\s|│┃+:=\-─━┼╋├┤┬┴┌┐└┘╭╮╰╯═╪╫╬╞╡╤╧╔╗╚╝║]+$")
_PIPE_SPLIT_RE = re.compile(r"\s*[|│┃║]\s*")
_RULE_RE = re.compile(r"^[\s\-=─━+]*[-=─━][\s\-=─━+]*$")
_HEADER_WORD_RE = re.compile(r"^[\w%/.#()-]{1,24}$")
_TOTAL_RE = re.compile(r"^(?:total|итого|всього|разом)\s+\d+", re.I)


# ---------------------------------------------------------------------------
# HTML builders
# ---------------------------------------------------------------------------


def escape(text: typing.Any) -> str:
    """Escape text for rich HTML (only entities Telegram accepts are produced)."""
    return (
        _html.escape(str(text), quote=True)
        .replace("&#x27;", "&#39;")
        .replace("\x00", "")
    )


def emoji(document_id: typing.Union[int, str], fallback: str) -> str:
    """Custom emoji with a plain fallback."""
    return f'<tg-emoji emoji-id="{int(document_id)}">{escape(fallback)}</tg-emoji>'


def heading(text: str, level: int = 3, *, raw: bool = False) -> str:
    level = min(max(int(level), 1), 6)
    return f"<h{level}>{text if raw else escape(text)}</h{level}>"


def paragraph(text: str, *, raw: bool = False) -> str:
    return f"<p>{text if raw else escape(text)}</p>"


def pre(text: str, language: typing.Optional[str] = None) -> str:
    body = escape(text) or " "
    if language and re.fullmatch(r"[\w+#.-]{1,32}", language):
        return f'<pre><code class="language-{language}">{body}</code></pre>'

    return f"<pre>{body}</pre>"


def footer(text: str, *, raw: bool = False) -> str:
    return f"<footer>{text if raw else escape(text)}</footer>"


def details(summary: str, body: str, *, is_open: bool = False, raw: bool = False) -> str:
    """Collapsible block. ``body`` is rich HTML (blocks)."""
    summary = summary if raw else escape(summary)
    return f"<details{' open' if is_open else ''}><summary>{summary}</summary>{body}</details>"


def _cell(tag: str, text: str, align: typing.Optional[str], colspan: int = 1) -> str:
    attrs = ""
    if align in {"left", "center", "right"}:
        attrs += f' align="{align}"'
    if colspan > 1:
        attrs += f' colspan="{colspan}"'
    return f"<{tag}{attrs}>{text}</{tag}>"


def clip(text: typing.Any, limit: int = MAX_CELL) -> str:
    text = str(text).replace("\n", " ").strip()
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def looks_numeric(text: str) -> bool:
    return bool(text) and bool(_NUMBER_RE.match(text.strip()))


def guess_alignment(rows: typing.Sequence[typing.Sequence[str]], header: bool) -> typing.List[str]:
    """Right-align columns that are mostly numbers."""
    body = rows[1:] if header else rows
    columns = max((len(row) for row in rows), default=0)
    result = []
    for index in range(columns):
        values = [row[index] for row in body if index < len(row) and row[index]]
        numeric = sum(looks_numeric(value) for value in values)
        result.append("right" if values and numeric / len(values) >= 0.8 else "left")
    return result


def table(
    rows: typing.Sequence[typing.Sequence[typing.Any]],
    *,
    header: bool = True,
    align: typing.Optional[typing.Sequence[typing.Optional[str]]] = None,
    caption: typing.Optional[str] = None,
    bordered: bool = True,
    striped: bool = True,
    compact: bool = True,
    max_rows: typing.Optional[int] = None,
    raw_cells: bool = False,
) -> str:
    """
    Build a rich ``<table>``.

    :param rows: Rows of cells; the first one is the header when ``header`` is set
    :param align: Per-column alignment (left, center, right). Guessed when omitted
    :param caption: Plain-text caption shown under the table
    :param max_rows: Keep at most this many body rows
    :param raw_cells: Cells already contain inline rich HTML
    """
    rows = [[cell if raw_cells else escape(clip(cell)) for cell in row] for row in rows]
    rows = [row[:MAX_COLUMNS] for row in rows if row]
    if not rows:
        return ""

    columns = max(len(row) for row in rows)
    rows = [row + [""] * (columns - len(row)) for row in rows]
    if align is None:
        align = guess_alignment(rows, header)

    head, body = (rows[:1], rows[1:]) if header else ([], rows)
    if max_rows is not None and len(body) > max_rows:
        body = body[:max_rows]

    attrs = "".join(
        f" {name}"
        for name, enabled in (
            ("bordered", bordered),
            ("striped", striped),
            ("compact", compact),
        )
        if enabled
    )
    parts = [f"<table{attrs}>"]
    if caption:
        parts.append(f"<caption>{escape(caption)}</caption>")

    for row in head:
        parts.append(
            "<tr>"
            + "".join(_cell("th", cell, align[i] if i < len(align) else None) for i, cell in enumerate(row))
            + "</tr>"
        )

    for row in body:
        parts.append(
            "<tr>"
            + "".join(_cell("td", cell, align[i] if i < len(align) else None) for i, cell in enumerate(row))
            + "</tr>"
        )

    parts.append("</table>")
    return "".join(parts)


def key_value_table(
    pairs: typing.Iterable[typing.Tuple[str, str]],
    *,
    caption: typing.Optional[str] = None,
    raw_values: bool = False,
) -> str:
    """Two-column table with the keys as row headers."""
    parts = ["<table bordered compact>"]
    if caption:
        parts.append(f"<caption>{escape(caption)}</caption>")

    for key, value in pairs:
        value = value if raw_values else escape(clip(value, 1024))
        parts.append(f"<tr><th align=\"left\">{escape(key)}</th><td>{value}</td></tr>")

    parts.append("</table>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Table detection
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class ParsedTable:
    rows: typing.List[typing.List[str]]
    header: bool = True
    align: typing.Optional[typing.List[str]] = None
    source: str = "columns"

    @property
    def columns(self) -> int:
        return max((len(row) for row in self.rows), default=0)

    @property
    def body_rows(self) -> int:
        return len(self.rows) - (1 if self.header else 0)

    def to_html(self, **kwargs) -> str:
        kwargs.setdefault("align", self.align)
        return table(self.rows, header=self.header, **kwargs)

    def to_text(self, max_rows: typing.Optional[int] = None) -> str:
        """Monospace rendering for clients without rich messages."""
        rows = self.rows
        if max_rows is not None:
            rows = rows[: max_rows + (1 if self.header else 0)]

        rows = [[clip(cell, 64) for cell in row] for row in rows]
        columns = max((len(row) for row in rows), default=0)
        rows = [row + [""] * (columns - len(row)) for row in rows]
        widths = [max(len(row[i]) for row in rows) for i in range(columns)]
        align = self.align or guess_alignment(rows, self.header)

        def line(row):
            return " │ ".join(
                cell.rjust(widths[i]) if align[i] == "right" else cell.ljust(widths[i])
                for i, cell in enumerate(row)
            ).rstrip()

        out = []
        for index, row in enumerate(rows):
            out.append(line(row))
            if index == 0 and self.header:
                out.append("─┼─".join("─" * width for width in widths))
        return "\n".join(out)


def _normalize(text: str) -> typing.List[str]:
    lines = [line.rstrip() for line in str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def _fit_columns(rows: typing.List[typing.List[str]]) -> typing.List[typing.List[str]]:
    """Merge columns beyond the limit into the last allowed one."""
    return [
        row if len(row) <= MAX_COLUMNS else row[: MAX_COLUMNS - 1] + [" ".join(row[MAX_COLUMNS - 1 :])]
        for row in rows
    ]


def _looks_like_header(rows: typing.List[typing.List[str]]) -> bool:
    if len(rows) < 2:
        return False

    head = rows[0]
    cells = [cell for cell in head[1:] if cell] + ([head[0]] if head[0] else [])
    if not cells or any(looks_numeric(cell) for cell in cells):
        return False

    # Every column except a possible corner cell must be named
    if any(not cell for cell in head[1:]):
        return False

    letters = [char for cell in cells for char in cell if char.isalpha()]
    if letters and sum(char.isupper() for char in letters) / len(letters) >= 0.6:
        return True

    for index, name in enumerate(head):
        values = [row[index] for row in rows[1:] if index < len(row) and row[index]]
        if values and sum(looks_numeric(value) for value in values) / len(values) >= 0.6:
            return True

    # Short single-word names (``Package  Version``) that never repeat in the body
    body = {cell for row in rows[1:] for cell in row}
    return (
        len(rows) >= 3
        and not (set(cells) & body)
        and all(_HEADER_WORD_RE.match(cell) for cell in cells)
    )


def _parse_pipes(lines: typing.List[str]) -> typing.Optional[ParsedTable]:
    if not all("|" in line or "│" in line or _SEPARATOR_RE.match(line) for line in lines):
        return None

    rows, header, align, separator_after = [], False, None, None
    for line in lines:
        if _SEPARATOR_RE.match(line):
            if rows and separator_after is None:
                separator_after = len(rows)
                stripped = line.strip().strip("|")
                parts = [part.strip() for part in stripped.split("|")]
                if parts and all(re.fullmatch(r":?-{1,}:?", part) for part in parts):
                    align = [
                        "center" if part.startswith(":") and part.endswith(":")
                        else "right" if part.endswith(":")
                        else "left"
                        for part in parts
                    ]
            continue

        stripped = line.strip()
        cells = _PIPE_SPLIT_RE.split(stripped)
        if cells and cells[0] == "" and stripped[:1] in "|│┃║":
            cells = cells[1:]
        if cells and cells[-1] == "" and stripped[-1:] in "|│┃║":
            cells = cells[:-1]
        rows.append([cell.strip() for cell in cells])

    if len(rows) < 2:
        return None

    widths = {len(row) for row in rows}
    if len(widths) != 1 or widths.pop() < 2:
        return None

    header = separator_after == 1
    return ParsedTable(_fit_columns(rows), header=header, align=align, source="pipes")


def _parse_delimited(lines: typing.List[str], delimiter: str) -> typing.Optional[ParsedTable]:
    try:
        rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delimiter))
    except csv.Error:
        return None

    rows = [[cell.strip() for cell in row] for row in rows if row]
    if len(rows) < 2:
        return None

    widths = {len(row) for row in rows}
    if len(widths) != 1 or widths.pop() < 2:
        return None

    return ParsedTable(
        _fit_columns(rows),
        header=_looks_like_header(rows),
        source="tsv" if delimiter == "\t" else "csv",
    )


def _parse_columns(lines: typing.List[str], *, strict: bool) -> typing.Optional[ParsedTable]:
    """Split space-aligned output (ps, df, docker ps, ls -l, ...) into columns."""
    lines = [line.expandtabs(8) for line in lines]
    # ``---- -----`` under the header (pip list, mysql, ...)
    ruled = len(lines) > 2 and bool(_RULE_RE.match(lines[1]))
    lines = [line for index, line in enumerate(lines) if index == 0 or not _RULE_RE.match(line)]
    if len(lines) < 2:
        return None

    width = max(len(line) for line in lines)
    if width > 400:
        return None

    padded = [line.ljust(width) for line in lines]
    gutter = [all(line[i] == " " for line in padded) for i in range(width)]

    spans, start = [], None
    for i, is_gap in enumerate(gutter + [True]):
        if not is_gap and start is None:
            start = i
        elif is_gap and start is not None:
            spans.append([start, i])
            start = None

    if len(spans) < 2:
        return None

    def cells(span_list):
        return [[line[a:b].strip() for a, b in span_list] for line in padded]

    def merge(index):
        spans[index - 1][1] = spans[index][1]
        del spans[index]

    def fill(rows, index, skip_header):
        values = rows[1:] if skip_header else rows
        return sum(bool(row[index]) for row in values) / max(len(values), 1)

    rows = cells(spans)
    has_header = ruled or _looks_like_header(rows)

    # A column without a header name or mostly empty belongs to its left neighbour
    changed = True
    while changed and len(spans) > 1:
        changed = False
        rows = cells(spans)
        for index in range(len(spans) - 1, 0, -1):
            if (has_header and not rows[0][index]) or fill(rows, index, has_header) < 0.5:
                merge(index)
                changed = True
                break

    if len(spans) < 2:
        return None

    rows = _fit_columns(cells(spans))
    has_header = ruled or _looks_like_header(rows)
    body = rows[1:] if has_header else rows
    if not body:
        return None

    full_grid = all(all(row) for row in rows)
    if strict:
        if has_header:
            if len(body) < 2 and len(spans) < 3:
                return None
            needed = len(spans) if len(spans) == 2 else len(spans) / 2
            if any(sum(bool(cell) for cell in row) < needed for row in body):
                return None
        elif not (full_grid and len(spans) >= 3 and len(rows) >= 3):
            return None

    return ParsedTable(rows, header=has_header, source="columns")


def _parse_whitespace(lines: typing.List[str]) -> typing.Optional[ParsedTable]:
    """Last resort: split every line on whitespace, the header decides the width."""
    count = len(lines[0].split())
    if count < 2:
        return None

    count = min(count, MAX_COLUMNS)
    rows = []
    for line in lines:
        parts = line.split(None, count - 1)
        rows.append(parts + [""] * (count - len(parts)))

    return ParsedTable(rows, header=_looks_like_header(rows), source="whitespace")


def _parse_json(text: str) -> typing.Optional[ParsedTable]:
    text = text.strip()
    if not text or text[0] not in "[{":
        return None

    try:
        data = json.loads(text)
    except ValueError:
        return None

    def show(value):
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        return "" if value is None else str(value)

    if isinstance(data, dict):
        if not data:
            return None
        return ParsedTable(
            [["Key", "Value"]] + [[str(key), show(value)] for key, value in data.items()],
            header=True,
            source="json",
        )

    if isinstance(data, list) and data and all(isinstance(item, dict) for item in data):
        keys = []
        for item in data:
            for key in item:
                if key not in keys:
                    keys.append(key)
        keys = keys[:MAX_COLUMNS]
        return ParsedTable(
            [[str(key) for key in keys]] + [[show(item.get(key)) for key in keys] for item in data],
            header=True,
            source="json",
        )

    if isinstance(data, list) and data and all(isinstance(item, list) for item in data):
        rows = _fit_columns([[show(value) for value in item] for item in data])
        return ParsedTable(rows, header=_looks_like_header(rows), source="json")

    return None


def parse_table(
    text: str,
    *,
    force: bool = False,
    max_lines: int = 2000,
) -> typing.Optional[ParsedTable]:
    """
    Find a table in plain text: Markdown/box pipe tables, TSV, space-aligned
    columns (ps, df, docker ps, ls -l, kubectl get, ...), and with ``force``
    also JSON, CSV and plain whitespace-separated text.

    Without ``force`` only confident matches are returned, so ordinary output
    is never forced into a table.
    """
    if force:
        parsed = _parse_json(text)
        if parsed:
            return parsed

    lines = _normalize(text)
    if lines and _TOTAL_RE.match(lines[0]):
        lines = lines[1:]

    if any(not line.strip() for line in lines):
        if not force:
            return None
        lines = [line for line in lines if line.strip()]

    if len(lines) < 2 or len(lines) > max_lines:
        return None

    parsed = _parse_pipes(lines)
    if parsed:
        return parsed

    if all("\t" in line for line in lines):
        parsed = _parse_delimited(lines, "\t")
        if parsed:
            return parsed

    parsed = _parse_columns(lines, strict=not force)
    if parsed or not force:
        return parsed

    for separator in ("=", ": "):
        if all(separator in line and line.split(separator, 1)[0].strip() for line in lines):
            return ParsedTable(
                [["Key", "Value"]]
                + [[part.strip() for part in line.split(separator, 1)] for line in lines],
                header=True,
                source="pairs",
            )

    for delimiter in (",", ";"):
        if all(delimiter in line for line in lines):
            parsed = _parse_delimited(lines, delimiter)
            if parsed:
                return parsed

    return _parse_whitespace(lines)


# ---------------------------------------------------------------------------
# Document builder with limits
# ---------------------------------------------------------------------------


class Document:
    """Collects blocks while keeping the message within rich message limits."""

    def __init__(self, budget: int = HTML_BUDGET, max_blocks: int = MAX_BLOCKS):
        self.parts: typing.List[str] = []
        self.budget = budget
        self.max_blocks = max_blocks
        self.size = 0
        self.blocks = 0

    @property
    def remaining(self) -> int:
        return self.budget - self.size

    @property
    def remaining_blocks(self) -> int:
        return self.max_blocks - self.blocks

    def fits(self, html: str, blocks: int = 1) -> bool:
        return self.size + len(html) <= self.budget and self.blocks + blocks <= self.max_blocks

    def add(self, html: str, blocks: int = 1) -> bool:
        if not html:
            return True
        if not self.fits(html, blocks):
            return False
        self.parts.append(html)
        self.size += len(html)
        self.blocks += blocks
        return True

    def add_table(
        self,
        parsed: ParsedTable,
        *,
        reserve: int = 0,
        caption_cut: typing.Optional[str] = None,
        **kwargs,
    ) -> typing.Tuple[bool, int]:
        """Add as many rows as fit. Returns (added, shown body rows)."""
        total = parsed.body_rows
        shown = min(total, max(self.remaining_blocks - 2 - (1 if parsed.header else 0), 0))
        while shown > 0:
            caption = caption_cut.format(shown, total) if caption_cut and shown < total else kwargs.get("caption")
            html = parsed.to_html(max_rows=shown, **{**kwargs, "caption": caption})
            blocks = shown + (1 if parsed.header else 0) + 1
            if self.size + len(html) + reserve <= self.budget and self.blocks + blocks <= self.max_blocks:
                self.add(html, blocks)
                return True, shown

            # Shrink proportionally to the overflow
            overflow = self.size + len(html) + reserve - self.budget
            per_row = max(len(html) // max(shown, 1), 1)
            shown = min(shown - 1, shown - overflow // per_row - 1) if overflow > 0 else shown - 1

        return False, 0

    def add_pre_tail(self, text: str, *, reserve: int = 0, language: typing.Optional[str] = None) -> bool:
        """Add the end of ``text`` as a code block. Returns True if it was cut."""
        room = self.remaining - reserve - 64
        if room <= 0:
            return bool(text)

        cut = False
        tail = text
        while len(pre(tail, language)) > room and tail:
            cut = True
            excess = len(pre(tail, language)) - room
            tail = tail[max(excess, len(tail) // 20, 1) :]
            newline = tail.find("\n")
            if 0 <= newline < 200:
                tail = tail[newline + 1 :]

        self.add(pre(tail, language))
        return cut

    def html(self) -> str:
        return "".join(self.parts)


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------


class RichMessageError(Exception):
    """Telegram refused the rich message."""


def _disabled(client) -> bool:
    return getattr(client, "_hikka_rich_disabled_until", 0) > time.time()


def _disable(client, error: Exception):
    try:
        client._hikka_rich_disabled_until = time.time() + DISABLE_FOR
    except AttributeError:
        pass

    logger.warning(
        "Telegram refused a rich message (%s); using regular formatting for %d minutes",
        error,
        DISABLE_FOR // 60,
    )


def is_available(client) -> bool:
    return not _disabled(client)


def _input_rich(html: str) -> types.InputRichMessageHTML:
    if len(html) > MAX_TEXT * 2:
        raise RichMessageError("Rich message is too long")
    return types.InputRichMessageHTML(html=html, noautolink=True)


async def _resolve_sent(client, request, result, peer):
    message = client._get_response_message(request, result, peer)
    if message is None and getattr(result, "id", None):
        message = await client.get_messages(peer, ids=result.id)
    return message


async def send(
    client,
    entity,
    html: str,
    *,
    reply_to: typing.Optional[int] = None,
    silent: typing.Optional[bool] = None,
):
    """Send a rich message as the user account."""
    peer = await client.get_input_entity(entity)
    request = functions.messages.SendMessageRequest(
        peer=peer,
        message="",
        no_webpage=True,
        silent=silent,
        reply_to=types.InputReplyToMessage(reply_to_msg_id=reply_to) if reply_to else None,
        rich_message=_input_rich(html),
    )
    result = await client(request)
    return await _resolve_sent(client, request, result, peer)


async def edit(client, entity, message_id: int, html: str):
    """Replace the content of an outgoing message with a rich message."""
    peer = await client.get_input_entity(entity)
    request = functions.messages.EditMessageRequest(
        peer=peer,
        id=message_id,
        no_webpage=True,
        rich_message=_input_rich(html),
    )
    result = await client(request)
    return client._get_response_message(request, result, peer) or await client.get_messages(peer, ids=message_id)


async def answer(
    message,
    html: str,
    *,
    fallback: typing.Optional[str] = None,
    **kwargs,
):
    """
    Answer a command with a rich message, like :func:`hikka.utils.answer`.

    Own messages are edited, others get a reply. If Telegram refuses the rich
    message and ``fallback`` (regular Hikka HTML) is given, the fallback is
    sent with ``utils.answer`` instead; otherwise :class:`RichMessageError`
    is raised. Returns the resulting message.
    """
    from . import utils

    if isinstance(message, list) and message:
        message = message[0]

    client = getattr(message, "client", None)
    try:
        if client is None or not hasattr(message, "out"):
            raise RichMessageError("Rich messages need a Telegram message")

        if _disabled(client):
            raise RichMessageError("Rich messages are temporarily disabled")

        if message.out and not message.via_bot_id and not message.fwd_from:
            try:
                return await edit(client, message.peer_id, message.id, html)
            except MessageNotModifiedError:
                return message

        return await send(
            client,
            message.peer_id,
            html,
            reply_to=getattr(message, "reply_to_msg_id", None) or message.id,
        )
    except FloodWaitError:
        raise
    except (RPCError, RichMessageError, TypeError, ValueError) as error:
        if isinstance(error, RPCError):
            _disable(client, error)
        else:
            logger.debug("Rich message unavailable: %s", error)

        if fallback is None:
            raise RichMessageError(str(error)) from error

        return await utils.answer(message, fallback, **kwargs)
