# This file is a part of Hikka Userbot
# You can redistribute it and/or modify it under the terms of the GNU AGPLv3
# 🔑 https://www.gnu.org/licenses/agpl-3.0.html

"""Per-module CPU limits and permissions"""

import logging
from html import escape

from telethon.tl.types import Message

from .. import guard, loader, utils

logger = logging.getLogger(__name__)


@loader.tds
class ModuleGuardMod(loader.Module):
    """Limits modules' CPU use and checks their actions against permissions"""

    strings = {
        "name": "ModuleGuard",
        "overview": (
            "🛡 <b>Module guard</b>\n\n<b>Permissions mode:</b> <code>{mode}</code>\n"
            "<b>CPU limits:</b> {cpu}\n<b>Default limit:</b> <code>{default}%</code>"
            " of one core\n<b>Actions without permission:</b> <code>{records}</code>"
            "\n\n{top}"
        ),
        "on": "on",
        "off": "off",
        "top": "<b>Top CPU use:</b>\n{}",
        "no_usage": "<i>No module has used the CPU yet</i>",
        "cpu_line": (
            "{icon} <code>{owner}</code> — now <b>{recent:.0f}%</b>, total"
            " <b>{total:.1f}s</b>, limit <b>{limit}</b>, slowed down"
            " <b>{throttled}</b>×{extra}"
        ),
        "cpu_extra": " (threads: {threads}, processes: {procs})",
        "unlimited": "none",
        "cpustat": "📊 <b>CPU use by modules</b>\n\n{}",
        "limit_usage": (
            "🚫 <b>Usage:</b> <code>{prefix}cpulimit &lt;module|default&gt;"
            " &lt;percent|off|reset&gt;</code>\n<code>{prefix}cpulimit on|off</code>"
            " turns the limits on or off"
        ),
        "limit_set": "✅ <b>CPU limit for</b> <code>{}</code><b>:</b> <code>{}</code>",
        "limits_state": "✅ <b>CPU limits are now</b> <code>{}</code>",
        "mod404": "🚫 <b>Module</b> <code>{}</code> <b>not found</b>",
        "core_module": "🚫 <b>Core modules are not limited</b>",
        "perm_usage": (
            "🚫 <b>Usage:</b> <code>{prefix}{cmd} &lt;module&gt; &lt;permission"
            " ...|all&gt;</code>\n\n<b>Permissions:</b>\n{perms}"
        ),
        "bad_perm": "🚫 <b>Unknown permission</b> <code>{}</code>",
        "granted": "✅ <code>{}</code> <b>may now:</b> {}",
        "revoked": "✅ <code>{}</code> <b>may no longer:</b> {}",
        "perms_of": (
            "🔐 <b>Permissions of</b> <code>{owner}</code>\n\n<b>Granted:</b> {granted}"
            "\n\n<b>Actions without permission:</b>\n{records}"
        ),
        "perms_all": (
            "🔐 <b>Actions without permission</b> (mode <code>{mode}</code>)\n\n{}"
        ),
        "nothing": "<i>none</i>",
        "record": "{icon} <code>{perm}</code> × {count} — <code>{detail}</code>",
        "record_owner": "{icon} <code>{owner}</code> → <code>{perm}</code> × {count} — <code>{detail}</code>",
        "mode_usage": (
            "🚫 <b>Usage:</b> <code>{prefix}guardmode audit|enforce</code>\n\n"
            "<code>audit</code> — actions without permission are only logged\n"
            "<code>enforce</code> — actions without permission are blocked"
        ),
        "mode_set": "✅ <b>Permissions mode:</b> <code>{}</code>",
        "cleared": "✅ <b>The log of actions without permission is cleared</b>",
        "throttled": (
            "🐢 <b>Module</b> <code>{owner}</code> <b>exceeded its CPU limit</b>"
            " (<code>{limit}%</code> of one core, now <code>{recent:.0f}%</code>)"
            " <b>and is slowed down.</b>\n\nChange the limit with <code>{prefix}cpulimit"
            " {owner} &lt;percent|off&gt;</code>"
        ),
        "violation": (
            "🛡 <b>Module</b> <code>{owner}</code> <b>{verb} an action without"
            " permission</b> <code>{perm}</code>:\n<code>{detail}</code>\n\nAllow it"
            " with <code>{prefix}permgrant {owner} {perm}</code>"
        ),
        "verb_did": "did",
        "verb_blocked": "was blocked from",
        "perm_subprocess": "run processes and shell commands",
        "perm_fs_write": "write or delete files outside temp and its module_data folder",
        "perm_secrets": "read sessions, configs and tokens",
        "perm_network": "connect to the network directly",
        "perm_native": "load native libraries (ctypes)",
        "perm_process_control": "send signals to other processes",
        "perm_tamper": "install audit hooks",
        "perm_tg_account": "manage sessions, 2FA, login and the account itself",
        "perm_tg_destructive": "delete chats, history, channels and contacts",
        "perm_tg_payments": "use payments and Stars",
        "perm_db_foreign": "write other modules' and core database keys",
        "perm_invoke_core": "invoke core commands",
        "_cfg_notify": "Send notifications about slowed down modules and violations",
        "_cmd_doc_guard": "Show the guard's state",
        "_cmd_doc_cpustat": "Show CPU use by modules",
        "_cmd_doc_cpulimit": "<module|default> <percent|off|reset> - Set a CPU limit",
        "_cmd_doc_perms": "[module] - Show permissions and actions without them",
        "_cmd_doc_permgrant": "<module> <permission ...|all> - Grant permissions",
        "_cmd_doc_permrevoke": "<module> <permission ...|all> - Revoke permissions",
        "_cmd_doc_guardmode": "<audit|enforce> - Log or block actions without permission",
        "_cmd_doc_guardclear": "Clear the log of actions without permission",
    }

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue(
                "notify",
                True,
                lambda: self.strings("_cfg_notify"),
                validator=loader.validators.Boolean(),
            ),
        )
        self._seen_violations = set()

    async def client_ready(self):
        guard.load_settings(self._db.get(guard.DB_KEY, "settings", None))
        # Violations from before this module started are reported only once
        self._seen_violations = {(r.owner, r.perm) for r in guard.records()}

    def _save(self):
        self._db.set(guard.DB_KEY, "settings", guard.settings.export())

    def _resolve(self, name: str):
        if name.lower() == "default":
            return "default"

        if mod := self.lookup(name):
            return mod.__class__.__name__

        stats = guard.limiter.stats()
        return next(
            (
                owner
                for owner in {*stats, *guard.settings.grants, *guard.settings.limits}
                if owner.lower() == name.lower()
            ),
            None,
        )

    def _is_core(self, owner: str) -> bool:
        mod = self.lookup(owner)
        return bool(mod) and guard.owner_of(mod) is None

    def _limit_text(self, percent: int) -> str:
        return f"{percent}%" if percent > 0 else self.strings("unlimited")

    def _cpu_lines(self, limit: int = 0) -> str:
        stats = sorted(
            guard.limiter.stats().items(),
            key=lambda item: (item[1]["recent"], item[1]["total"]),
            reverse=True,
        )
        if limit:
            stats = stats[:limit]

        return "\n".join(
            self.strings("cpu_line").format(
                icon="🐢" if data["in_debt"] else "▫️",
                owner=escape(owner),
                recent=data["recent"],
                total=data["total"],
                limit=self._limit_text(data["limit"]),
                throttled=data["throttled"],
                extra=(
                    self.strings("cpu_extra").format(
                        threads=data["threads"], procs=data["procs"]
                    )
                    if data["threads"] or data["procs"]
                    else ""
                ),
            )
            for owner, data in stats
        )

    def _records_text(self, owner: str = None, limit: int = 30) -> str:
        records = guard.records(owner)[:limit]
        if not records:
            return self.strings("nothing")

        key = "record" if owner else "record_owner"
        return "\n".join(
            self.strings(key).format(
                icon="⛔️" if r.blocked else "⚠️",
                owner=escape(r.owner),
                perm=r.perm,
                count=r.count,
                detail=escape(r.detail[:120]),
            )
            for r in records
        )

    def _perms_list(self) -> str:
        return "\n".join(
            f"▫️ <code>{perm}</code> — {self.strings('perm_' + perm)}"
            for perm in guard.PERMISSIONS
        )

    @loader.command()
    async def guard(self, message: Message):
        lines = self._cpu_lines(5)
        await utils.answer(
            message,
            self.strings("overview").format(
                mode=guard.settings.mode,
                cpu=self.strings("on" if guard.settings.cpu_enabled else "off"),
                default=guard.settings.default_limit,
                records=len(guard.records()),
                top=(
                    self.strings("top").format(lines)
                    if lines
                    else self.strings("no_usage")
                ),
            ),
        )

    @loader.command()
    async def cpustat(self, message: Message):
        await utils.answer(
            message,
            self.strings("cpustat").format(
                self._cpu_lines() or self.strings("no_usage")
            ),
        )

    @loader.command()
    async def cpulimit(self, message: Message):
        args = utils.get_args(message)
        usage = self.strings("limit_usage").format(prefix=self.get_prefix())

        if len(args) == 1 and args[0].lower() in {"on", "off"}:
            guard.settings.cpu_enabled = args[0].lower() == "on"
            self._save()
            await utils.answer(
                message,
                self.strings("limits_state").format(
                    self.strings("on" if guard.settings.cpu_enabled else "off")
                ),
            )
            return

        if len(args) != 2:
            await utils.answer(message, usage)
            return

        if not (owner := self._resolve(args[0])):
            await utils.answer(message, self.strings("mod404").format(escape(args[0])))
            return

        if owner != "default" and self._is_core(owner):
            await utils.answer(message, self.strings("core_module"))
            return

        value = args[1].lower().rstrip("%")
        if value == "reset" and owner != "default":
            guard.settings.limits.pop(owner, None)
            percent = guard.settings.default_limit
        elif value in {"off", "0"}:
            percent = 0
        elif value.isdigit() and 0 < int(value) <= 10000:
            percent = int(value)
        else:
            await utils.answer(message, usage)
            return

        if owner == "default":
            guard.settings.default_limit = percent
        elif value != "reset":
            guard.settings.limits[owner] = percent

        guard.limiter.reset(None if owner == "default" else owner)
        self._save()
        await utils.answer(
            message,
            self.strings("limit_set").format(escape(owner), self._limit_text(percent)),
        )

    @loader.command()
    async def perms(self, message: Message):
        if not (args := utils.get_args_raw(message)):
            await utils.answer(
                message,
                self.strings("perms_all").format(
                    self._records_text(), mode=guard.settings.mode
                ),
            )
            return

        if not (owner := self._resolve(args)) or owner == "default":
            await utils.answer(message, self.strings("mod404").format(escape(args)))
            return

        granted = sorted(guard.settings.grants.get(owner, ()))
        await utils.answer(
            message,
            self.strings("perms_of").format(
                owner=escape(owner),
                granted=(
                    ", ".join(f"<code>{p}</code>" for p in granted)
                    or self.strings("nothing")
                ),
                records=self._records_text(owner),
            ),
        )

    async def _change_perms(self, message: Message, grant: bool):
        args = utils.get_args(message)
        cmd = "permgrant" if grant else "permrevoke"
        if len(args) < 2:
            await utils.answer(
                message,
                self.strings("perm_usage").format(
                    prefix=self.get_prefix(), cmd=cmd, perms=self._perms_list()
                ),
            )
            return

        if not (owner := self._resolve(args[0])) or owner == "default":
            await utils.answer(message, self.strings("mod404").format(escape(args[0])))
            return

        perms = (
            set(guard.PERMISSIONS)
            if [a.lower() for a in args[1:]] == ["all"]
            else {a.lower() for a in args[1:]}
        )
        if unknown := perms - set(guard.PERMISSIONS):
            await utils.answer(
                message, self.strings("bad_perm").format(escape(", ".join(unknown)))
            )
            return

        current = guard.settings.grants.setdefault(owner, set())
        if grant:
            current |= perms
        else:
            current -= perms

        self._save()
        await utils.answer(
            message,
            self.strings("granted" if grant else "revoked").format(
                escape(owner), ", ".join(f"<code>{p}</code>" for p in sorted(perms))
            ),
        )

    @loader.command()
    async def permgrant(self, message: Message):
        await self._change_perms(message, True)

    @loader.command()
    async def permrevoke(self, message: Message):
        await self._change_perms(message, False)

    @loader.command()
    async def guardmode(self, message: Message):
        mode = utils.get_args_raw(message).lower()
        if mode not in {guard.AUDIT, guard.ENFORCE}:
            await utils.answer(
                message, self.strings("mode_usage").format(prefix=self.get_prefix())
            )
            return

        guard.settings.mode = mode
        self._save()
        await utils.answer(message, self.strings("mode_set").format(mode))

    @loader.command()
    async def guardclear(self, message: Message):
        guard.clear_records()
        self._seen_violations.clear()
        await utils.answer(message, self.strings("cleared"))

    async def _notify(self, text: str):
        try:
            await self.inline.bot.send_message(
                self._client.tg_id,
                text,
                disable_web_page_preview=True,
            )
        except Exception:
            logger.debug("Can't send guard notification", exc_info=True)

    @loader.loop(interval=15, autostart=True)
    async def notifier(self):
        throttled = []
        while guard.limiter.notifications:
            throttled.append(guard.limiter.notifications.popleft())

        new = [
            r for r in guard.records() if (r.owner, r.perm) not in self._seen_violations
        ]
        self._seen_violations.update((r.owner, r.perm) for r in new)

        if not self.config["notify"]:
            return

        stats = guard.limiter.stats()
        prefix = self.get_prefix()
        for owner, _ in throttled:
            data = stats.get(owner, {})
            await self._notify(
                self.strings("throttled").format(
                    owner=escape(owner),
                    limit=data.get("limit", guard.settings.default_limit),
                    recent=data.get("recent", 0),
                    prefix=prefix,
                )
            )

        for record in reversed(new[:5]):
            await self._notify(
                self.strings("violation").format(
                    owner=escape(record.owner),
                    verb=self.strings("verb_blocked" if record.blocked else "verb_did"),
                    perm=record.perm,
                    detail=escape(record.detail[:300]),
                    prefix=prefix,
                )
            )
