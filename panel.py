import asyncio
import json
import os
from pathlib import Path
from telethon import Button, TelegramClient, errors, events


FEATURE_TOGGLES = [
    ("welcome", "خوش‌آمدگویی", ("features", "welcome")),
    ("daily", "جایزه روزانه", ("features", "daily_claim")),
    ("lagoon", "تالاب گنج", ("features", "lagoon_claim")),
    ("explore", "صندوق نقشه", ("features", "explore_chests")),
    ("encounter", "رویداد ساحلی", ("features", "collect_encounter")),
    ("trade_w", "معامله چوب ساحل", ("features", "encounter_trade_wood")),
    ("collect_all", "برداشت همه", ("features", "collect_all")),
    ("regions", "برداشت جزیره‌ها", ("features", "collect_regions")),
    ("dive_col", "برداشت غواصی", ("features", "collect_diving")),
    ("exchange", "تبدیل سنگ معدن", ("features", "exchange_ores")),
    ("tasks", "دریافت تسک‌ها", ("features", "claim_tasks")),
    ("campaigns", "بطری اسپانسری", ("features", "run_campaigns")),
    ("sponsor", "جایزه اسپانسر", ("features", "claim_sponsor_bonus")),
    ("wheel_free", "گردونه رایگان", ("features", "wheel", "free")),
    ("wheel_paid", "گردونه سکه‌ای", ("features", "wheel", "paid")),
    ("apology", "بوست جبرانی", ("features", "apology_boost")),
]

TOGGLE_MAP = {k: (lbl, path) for k, lbl, path in FEATURE_TOGGLES}

JOB_CYCLE = ["dive", "farm", "wood", "build", "sail"]
SHIP_NAMES = ["قایق ساحلی", "بادبان سرخ", "کشتی بازرگان", "ناو کاپیتان"]


def _get_nested(cfg, path, default=None):
    cur = cfg
    for key in path:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(key)
    return default if cur is None else cur


def _set_nested(cfg, path, value):
    cur = cfg
    for key in path[:-1]:
        if key not in cur or not isinstance(cur[key], dict):
            cur[key] = {}
        cur = cur[key]
    cur[path[-1]] = value


def _mark(val):
    return "✅" if val else "⬜️"


class PanelController:
    def __init__(self, config_path, config, save_fn, resolve_fn, run_once_fn):
        self.config_path = config_path
        self.config = config
        self.save_fn = save_fn
        self.resolve_fn = resolve_fn
        self.run_once_fn = run_once_fn
        self.run_task = None
        self.loop_task = None
        self.last_summary = None
        self.pending = {}
        self.lock = asyncio.Lock()

    def _is_admin(self, sender_id):
        if sender_id is None:
            return False
        admins = {int(x) for x in ((self.config.get("panel") or {}).get("admin_ids") or [])}
        return int(sender_id) in admins

    async def _safe_edit(self, event, text, buttons):
        try:
            await event.edit(text, buttons=buttons)
        except errors.MessageNotModifiedError:
            pass

    def _save(self):
        self.save_fn(self.config_path, self.config)

    async def trigger_run(self):
        async with self.lock:
            if self.run_task and not self.run_task.done():
                return False
            self.run_task = asyncio.create_task(self._execute_run())
            return True

    async def _execute_run(self):
        self.last_summary = await self.run_once_fn(self.config, return_summary=True)

    def ensure_loop(self):
        loop_on = bool((self.config.get("runner") or {}).get("loop_enabled"))
        if loop_on and (self.loop_task is None or self.loop_task.done()):
            self.loop_task = asyncio.create_task(self._loop_worker())
        elif not loop_on and self.loop_task and not self.loop_task.done():
            self.loop_task.cancel()
            self.loop_task = None

    async def _loop_worker(self):
        try:
            while (self.config.get("runner") or {}).get("loop_enabled"):
                await self.trigger_run()
                if self.run_task:
                    try:
                        await self.run_task
                    except Exception:
                        pass
                interval = max(30, int((self.config.get("runner") or {}).get("loop_interval_sec") or 1800))
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            pass

    def _main_view(self):
        runner = self.config.get("runner") or {}
        tg_cfg = self.config.get("telegram") or {}
        accounts = self.resolve_fn(self.config)
        running = bool(self.run_task and not self.run_task.done())
        loop_on = bool(runner.get("loop_enabled"))
        interval_min = max(1, int(runner.get("loop_interval_sec") or 1800) // 60)

        lines = [
            "🏝 **پنل مدیریت ربات کابوسو**",
            f"• اکانت‌ها/سشن‌ها: `{len(accounts)}`",
            f"• کد رفرال (`start_param`): `{tg_cfg.get('start_param') or 'تنظیم‌نشده'}`",
            f"• وضعیت اجرا: `{'⏳ در حال اجرا' if running else '🟢 آماده'}`",
            f"• لوپ خودکار: `{'✅ روشن' if loop_on else '⬜️ خاموش'}` (هر {interval_min} دقیقه)",
        ]
        if self.last_summary:
            s = self.last_summary
            lines.append(
                f"• آخرین اجرا: موفق `{s.get('succeeded', 0)}/{s.get('total', 0)}` | "
                f"خطا `{s.get('failed', 0)}` | زمان `{s.get('duration_sec', 0)}s`"
            )
        buttons = [
            [
                Button.inline("⏳ در حال اجرا..." if running else "▶️ اجرای الان", b"kb:run"),
                Button.inline(f"🔁 لوپ: {'✅' if loop_on else '⬜️'}", b"kb:toggle_loop"),
            ],
            [
                Button.inline("⚙️ قابلیت‌ها", b"kb:page:feat"),
                Button.inline("👷 کارگر و معدن", b"kb:page:workers"),
            ],
            [
                Button.inline("🏗 ساخت‌وساز و سفر", b"kb:page:build"),
                Button.inline("💎 برداشت تتر", b"kb:page:wd"),
            ],
            [
                Button.inline("👥 اکانت‌ها و سشن‌ها", b"kb:page:accs:0"),
                Button.inline("🔧 تنظیمات ربات", b"kb:page:cfg"),
            ],
            [
                Button.inline("📊 آخرین گزارش", b"kb:page:report:0"),
                Button.inline("🔄 بروزرسانی", b"kb:page:main"),
            ],
        ]
        return "\n".join(lines), buttons

    def _feat_view(self):
        buttons = []
        row = []
        for key, label, path in FEATURE_TOGGLES:
            val = bool(_get_nested(self.config, path, False))
            row.append(Button.inline(f"{_mark(val)} {label}", f"kb:t:{key}".encode()))
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        buttons.append([Button.inline("🔙 بازگشت", b"kb:page:main")])
        return "⚙️ **مدیریت قابلیت‌های جمع‌آوری و رویدادها**\nبرای روشن یا خاموش کردن هر گزینه روی آن بزنید:", buttons

    def _workers_view(self):
        w = _get_nested(self.config, ("features", "workers"), {})
        enabled = bool(w.get("enabled", True))
        prefer_mines = bool(w.get("prefer_mines_over_dive", True))
        djob = w.get("default_job", "dive")
        lines = [
            "👷 **مدیریت کارگرها و معادن**",
            f"• چینش خودکار: `{_mark(enabled)}`",
            f"• اولویت معدن نسبت به غواص: `{_mark(prefer_mines)}`",
            f"• شغل پیش‌فرض آزاد: `{djob}`",
        ]
        buttons = [
            [
                Button.inline(f"{_mark(enabled)} چینش خودکار", b"kb:wt:enabled"),
                Button.inline(f"{_mark(prefer_mines)} اولویت معدن", b"kb:wt:prefer"),
            ],
            [Button.inline(f"🎯 شغل پیش‌فرض: {djob}", b"kb:wt:djob")],
            [
                Button.inline(f"کشاورز: {w.get('keep_farmers', 0)}", b"kb:noop"),
                Button.inline("➖", b"kb:wq:keep_farmers:-1"),
                Button.inline("➕", b"kb:wq:keep_farmers:1"),
            ],
            [
                Button.inline(f"چوب‌بر: {w.get('keep_woodcutters', 0)}", b"kb:noop"),
                Button.inline("➖", b"kb:wq:keep_woodcutters:-1"),
                Button.inline("➕", b"kb:wq:keep_woodcutters:1"),
            ],
            [
                Button.inline(f"سازنده: {w.get('keep_builders', 0)}", b"kb:noop"),
                Button.inline("➖", b"kb:wq:keep_builders:-1"),
                Button.inline("➕", b"kb:wq:keep_builders:1"),
            ],
            [
                Button.inline(f"ملوان: {w.get('keep_sailors', 0)}", b"kb:noop"),
                Button.inline("➖", b"kb:wq:keep_sailors:-1"),
                Button.inline("➕", b"kb:wq:keep_sailors:1"),
            ],
            [Button.inline("🔙 بازگشت", b"kb:page:main")],
        ]
        return "\n".join(lines), buttons

    def _build_view(self):
        b = _get_nested(self.config, ("features", "buildings"), {})
        bo = _get_nested(self.config, ("features", "boost"), {})
        v = _get_nested(self.config, ("features", "voyages"), {})
        ships = v.get("preferred_ships") or [0]
        ship_idx = int(ships[0]) % len(SHIP_NAMES)
        lines = [
            "🏗 **ساخت‌وساز، بوست و سفر دریایی**",
            f"• کشتی انتخابی: `{SHIP_NAMES[ship_idx]}`",
        ]
        buttons = [
            [
                Button.inline(f"{_mark(b.get('enabled', True))} ارتقای ساختمان", b"kb:bt:bld"),
                Button.inline(f"{_mark(b.get('build_mines', True))} ساخت معدن", b"kb:bt:mines"),
            ],
            [
                Button.inline(f"{_mark(bo.get('enabled', True))} بوست ۲x", b"kb:bt:boost"),
                Button.inline(f"{_mark(bo.get('only_if_volcano_or_mine_active', True))} بوست شرطی معدن/آتش", b"kb:bt:boost_cond"),
            ],
            [
                Button.inline(f"{_mark(v.get('enabled', False))} شروع سفر دریایی", b"kb:bt:voy"),
                Button.inline(f"{_mark(v.get('auto_return_finished', True))} تحویل خودکار بار", b"kb:bt:ret"),
            ],
            [
                Button.inline(f"{_mark(v.get('only_if_better_than_dive', True))} مقایسه با غواص", b"kb:bt:cmp"),
                Button.inline(f"{_mark(v.get('respect_daily_cap', True))} رعایت سقف روزانه", b"kb:bt:cap"),
            ],
            [Button.inline(f"⛵ کشتی: {SHIP_NAMES[ship_idx]}", b"kb:bt:ship")],
            [Button.inline("🔙 بازگشت", b"kb:page:main")],
        ]
        return "\n".join(lines), buttons

    def _wd_view(self):
        wd = _get_nested(self.config, ("features", "withdraw"), {})
        method = wd.get("method", "ourbit")
        lines = [
            "💎 **تنظیمات برداشت ۵ تتر (۵۰۰ الماس)**",
            f"• وضعیت برداشت خودکار: `{_mark(wd.get('enabled', False))}`",
            f"• روش واریز: `{method}`",
            f"• مقصد فعلی: `{wd.get('target') or 'تنظیم‌نشده'}`",
            f"• حداقل الماس: `{wd.get('min_diamonds', 500)}`",
        ]
        buttons = [
            [
                Button.inline(f"{_mark(wd.get('enabled', False))} برداشت خودکار", b"kb:wdt:enabled"),
                Button.inline(f"روش: {method}", b"kb:wdt:method"),
            ],
            [
                Button.inline("✏️ تغییر مقصد (UID / TON)", b"kb:ask:wd_target"),
                Button.inline("💎 تغییر حداقل الماس", b"kb:ask:wd_min"),
            ],
            [Button.inline("🔙 بازگشت", b"kb:page:main")],
        ]
        return "\n".join(lines), buttons

    def _accs_view(self, page=0):
        accounts = self.resolve_fn(self.config)
        per_page = 6
        total_pages = max(1, (len(accounts) + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))
        chunk = accounts[page * per_page : (page + 1) * per_page]

        lines = [f"👥 **مدیریت اکانت‌ها و سشن‌ها** ({len(accounts)} مورد)"]
        buttons = []
        for idx, acc in enumerate(chunk, start=page * per_page):
            name = acc.get("name") or Path(acc["session"]).stem
            px = "🌐 پروکسی" if acc.get("proxy") else "مستقیم"
            lines.append(f"`{idx + 1}.` `{name}` ({px})")
            buttons.append([Button.inline(f"🗑 حذف {name}", f"kb:delacc:{idx}:{page}".encode())])

        nav = []
        if page > 0:
            nav.append(Button.inline("◀️ قبلی", f"kb:page:accs:{page - 1}".encode()))
        if page + 1 < total_pages:
            nav.append(Button.inline("بعدی ▶️", f"kb:page:accs:{page + 1}".encode()))
        if nav:
            buttons.append(nav)

        buttons.append([
            Button.inline("📤 آپلود فایل .session", b"kb:ask:upload_session"),
            Button.inline("➕ سشن + پروکسی", b"kb:ask:add_acc"),
        ])
        buttons.append([Button.inline("🔙 بازگشت", b"kb:page:main")])
        return "\n".join(lines), buttons

    def _cfg_view(self):
        tg_cfg = self.config.get("telegram") or {}
        game_cfg = self.config.get("game") or {}
        runner = self.config.get("runner") or {}
        buttons = [
            [
                Button.inline(f"🔗 رفرال: {tg_cfg.get('start_param') or '-'}", b"kb:ask:start_param"),
                Button.inline(f"🔑 API: {tg_cfg.get('api_id') or 0}", b"kb:ask:api"),
            ],
            [
                Button.inline("👤 مدیریت ادمین‌ها", b"kb:page:admins"),
            ],
            [
                Button.inline(f"{_mark(game_cfg.get('auto_join_locks', True))} جوین خودکار قفل", b"kb:cfgt:locks"),
                Button.inline(f"{_mark(game_cfg.get('mute_joined_channels', True))} میوت کانال‌ها", b"kb:cfgt:mute"),
            ],
            [
                Button.inline(f"هم‌زمانی: {runner.get('concurrency', 3)}", b"kb:noop"),
                Button.inline("➖", b"kb:cfgq:conc:-1"),
                Button.inline("➕", b"kb:cfgq:conc:1"),
            ],
            [
                Button.inline(f"بازه لوپ: {int(runner.get('loop_interval_sec', 1800)) // 60}m", b"kb:ask:interval"),
                Button.inline(f"{_mark(runner.get('save_report', True))} ذخیره گزارش", b"kb:cfgt:report"),
            ],
            [Button.inline("🔙 بازگشت", b"kb:page:main")],
        ]
        return "🔧 **تنظیمات عمومی ربات**", buttons

    def _report_view(self, page=0):
        s = self.last_summary
        if not s:
            return "📊 هنوز گزارشی در این نشست ثبت نشده است.", [[Button.inline("🔙 بازگشت", b"kb:page:main")]]
        results = s.get("results") or []
        per_page = 6
        total_pages = max(1, (len(results) + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))
        chunk = results[page * per_page : (page + 1) * per_page]

        lines = [
            f"📊 **گزارش اجرا** (موفق: `{s.get('succeeded', 0)}` | خطا: `{s.get('failed', 0)}` | زمان: `{s.get('duration_sec', 0)}s`)"
        ]
        for r in chunk:
            acc = r.get("account")
            if r.get("ok"):
                lines.append(
                    f"✅ `{acc}` | 🏡{r.get('level')} | 🪙{r.get('gold')} | 🪵{r.get('wood')} | 💎{r.get('pearls')} | اکشن:{r.get('actions_count')}"
                )
            else:
                lines.append(f"❌ `{acc}` | `{str(r.get('error'))[:90]}`")

        buttons = []
        nav = []
        if page > 0:
            nav.append(Button.inline("◀️ قبلی", f"kb:page:report:{page - 1}".encode()))
        if page + 1 < total_pages:
            nav.append(Button.inline("بعدی ▶️", f"kb:page:report:{page + 1}".encode()))
        if nav:
            buttons.append(nav)
        buttons.append([Button.inline("🔄 بروزرسانی", f"kb:page:report:{page}".encode()), Button.inline("🔙 بازگشت", b"kb:page:main")])
        return "\n".join(lines), buttons

    def _admins_view(self):
        admins = [int(x) for x in ((self.config.get("panel") or {}).get("admin_ids") or [])]
        lines = ["👤 **مدیریت ادمین‌های پنل**", "فقط آیدی‌های زیر به پنل دسترسی دارند:"]
        buttons = []
        for idx, aid in enumerate(admins):
            lines.append(f"`{idx + 1}.` `{aid}`")
            if len(admins) > 1:
                buttons.append([Button.inline(f"🗑 حذف {aid}", f"kb:deladm:{aid}".encode())])
        buttons.append([Button.inline("➕ افزودن ادمین", b"kb:ask:add_admin")])
        buttons.append([Button.inline("🔙 بازگشت", b"kb:page:cfg")])
        return "\n".join(lines), buttons

    def render(self, page, arg=0):
        if page == "main":
            return self._main_view()
        if page == "feat":
            return self._feat_view()
        if page == "workers":
            return self._workers_view()
        if page == "build":
            return self._build_view()
        if page == "wd":
            return self._wd_view()
        if page == "accs":
            return self._accs_view(arg)
        if page == "cfg":
            return self._cfg_view()
        if page == "admins":
            return self._admins_view()
        if page == "report":
            return self._report_view(arg)
        return self._main_view()

    async def handle_callback(self, event):
        if not getattr(event, "is_private", True):
            return
        if not self._is_admin(event.sender_id):
            await event.answer("دسترسی ندارید.", alert=True)
            return

        data = event.data.decode("utf-8", errors="ignore")
        if not data.startswith("kb:"):
            return
        parts = data.split(":")
        cmd = parts[1]

        if cmd == "noop":
            await event.answer()
            return

        if cmd == "cancel":
            self.pending.pop(event.sender_id, None)
            text, btns = self.render("main")
            await self._safe_edit(event, text, btns)
            await event.answer("لغو شد")
            return

        if cmd == "page":
            page = parts[2]
            arg = int(parts[3]) if len(parts) > 3 else 0
            text, btns = self.render(page, arg)
            await self._safe_edit(event, text, btns)
            await event.answer()
            return

        if cmd == "run":
            started = await self.trigger_run()
            await event.answer("اجرا شروع شد" if started else "در حال اجراست", alert=False)
            text, btns = self.render("main")
            await self._safe_edit(event, text, btns)
            return

        if cmd == "toggle_loop":
            cur = bool(_get_nested(self.config, ("runner", "loop_enabled"), False))
            _set_nested(self.config, ("runner", "loop_enabled"), not cur)
            self._save()
            self.ensure_loop()
            text, btns = self.render("main")
            await self._safe_edit(event, text, btns)
            await event.answer()
            return

        if cmd == "t":
            key = parts[2]
            if key in TOGGLE_MAP:
                _, path = TOGGLE_MAP[key]
                cur = bool(_get_nested(self.config, path, False))
                _set_nested(self.config, path, not cur)
                self._save()
            text, btns = self.render("feat")
            await self._safe_edit(event, text, btns)
            await event.answer()
            return

        if cmd == "wt":
            sub = parts[2]
            if sub == "enabled":
                cur = bool(_get_nested(self.config, ("features", "workers", "enabled"), True))
                _set_nested(self.config, ("features", "workers", "enabled"), not cur)
            elif sub == "prefer":
                cur = bool(_get_nested(self.config, ("features", "workers", "prefer_mines_over_dive"), True))
                _set_nested(self.config, ("features", "workers", "prefer_mines_over_dive"), not cur)
            elif sub == "djob":
                cur = _get_nested(self.config, ("features", "workers", "default_job"), "dive")
                idx = (JOB_CYCLE.index(cur) + 1) % len(JOB_CYCLE) if cur in JOB_CYCLE else 0
                _set_nested(self.config, ("features", "workers", "default_job"), JOB_CYCLE[idx])
            self._save()
            text, btns = self.render("workers")
            await self._safe_edit(event, text, btns)
            await event.answer()
            return

        if cmd == "wq":
            field, delta = parts[2], int(parts[3])
            cur = int(_get_nested(self.config, ("features", "workers", field), 0))
            _set_nested(self.config, ("features", "workers", field), max(0, cur + delta))
            self._save()
            text, btns = self.render("workers")
            await self._safe_edit(event, text, btns)
            await event.answer()
            return

        if cmd == "bt":
            sub = parts[2]
            mapping = {
                "bld": ("features", "buildings", "enabled"),
                "mines": ("features", "buildings", "build_mines"),
                "boost": ("features", "boost", "enabled"),
                "boost_cond": ("features", "boost", "only_if_volcano_or_mine_active"),
                "voy": ("features", "voyages", "enabled"),
                "ret": ("features", "voyages", "auto_return_finished"),
                "cmp": ("features", "voyages", "only_if_better_than_dive"),
                "cap": ("features", "voyages", "respect_daily_cap"),
            }
            if sub in mapping:
                path = mapping[sub]
                cur = bool(_get_nested(self.config, path, False))
                _set_nested(self.config, path, not cur)
            elif sub == "ship":
                ships = _get_nested(self.config, ("features", "voyages", "preferred_ships"), [0])
                nxt = (int(ships[0]) + 1) % len(SHIP_NAMES)
                _set_nested(self.config, ("features", "voyages", "preferred_ships"), [nxt])
            self._save()
            text, btns = self.render("build")
            await self._safe_edit(event, text, btns)
            await event.answer()
            return

        if cmd == "wdt":
            sub = parts[2]
            if sub == "enabled":
                cur = bool(_get_nested(self.config, ("features", "withdraw", "enabled"), False))
                _set_nested(self.config, ("features", "withdraw", "enabled"), not cur)
            elif sub == "method":
                cur = _get_nested(self.config, ("features", "withdraw", "method"), "ourbit")
                _set_nested(self.config, ("features", "withdraw", "method"), "ton" if cur == "ourbit" else "ourbit")
            self._save()
            text, btns = self.render("wd")
            await self._safe_edit(event, text, btns)
            await event.answer()
            return

        if cmd == "cfgt":
            sub = parts[2]
            mapping = {
                "locks": ("game", "auto_join_locks"),
                "mute": ("game", "mute_joined_channels"),
                "report": ("runner", "save_report"),
            }
            if sub in mapping:
                path = mapping[sub]
                cur = bool(_get_nested(self.config, path, True))
                _set_nested(self.config, path, not cur)
                self._save()
            text, btns = self.render("cfg")
            await self._safe_edit(event, text, btns)
            await event.answer()
            return

        if cmd == "cfgq":
            delta = int(parts[3])
            cur = int(_get_nested(self.config, ("runner", "concurrency"), 3))
            _set_nested(self.config, ("runner", "concurrency"), max(1, min(30, cur + delta)))
            self._save()
            text, btns = self.render("cfg")
            await self._safe_edit(event, text, btns)
            await event.answer()
            return

        if cmd == "delacc":
            idx, page = int(parts[2]), int(parts[3])
            accounts = self.resolve_fn(self.config)
            if 0 <= idx < len(accounts):
                target_sess = os.path.abspath(accounts[idx]["session"])
                explicit = _get_nested(self.config, ("runner", "accounts"), [])
                new_explicit = [
                    x
                    for x in explicit
                    if os.path.abspath(x["session"] if isinstance(x, dict) else x) != target_sess
                ]
                _set_nested(self.config, ("runner", "accounts"), new_explicit)
                sdir = _get_nested(self.config, ("runner", "sessions_dir"), "")
                if sdir and os.path.dirname(target_sess) == os.path.abspath(sdir) and os.path.exists(target_sess):
                    try:
                        os.remove(target_sess)
                    except Exception:
                        pass
                self._save()
            text, btns = self.render("accs", page)
            await self._safe_edit(event, text, btns)
            await event.answer("حذف شد")
            return

        if cmd == "deladm":
            target_id = int(parts[2])
            admins = [int(x) for x in (_get_nested(self.config, ("panel", "admin_ids"), []) or [])]
            if len(admins) > 1 and target_id in admins and target_id != int(event.sender_id):
                admins = [x for x in admins if x != target_id]
                _set_nested(self.config, ("panel", "admin_ids"), admins)
                self._save()
            text, btns = self.render("admins")
            await self._safe_edit(event, text, btns)
            await event.answer("حذف شد")
            return

        if cmd == "ask":
            kind = parts[2]
            prompts = {
                "start_param": "🔗 کد رفرال جدید (`start_param`) را بفرستید (برای خالی کردن `-` بفرستید):",
                "api": "🔑 `api_id api_hash` را با فاصله بفرستید:\nمثال: `123456 0123456789abcdef0123456789abcdef`",
                "interval": "⏱ بازه لوپ خودکار را به **دقیقه** بفرستید (حداقل 1 دقیقه):",
                "wd_target": "💎 آدرس ولت TON یا UID صرافی اوربیت را بفرستید:",
                "wd_min": "💎 حداقل الماس برای برداشت را بفرستید (مثلاً `500`):",
                "upload_session": "📤 فایل `.session` تلگرام را همینجا بفرستید:",
                "add_acc": "➕ مسیر سشن (و در صورت نیاز پروکسی با `|`) را بفرستید:\nمثال: `./sessions/acc1.session | socks5://user:pass@ip:port`",
                "add_admin": "👤 آیدی عددی تلگرام ادمین جدید را بفرستید:",
            }
            self.pending[event.sender_id] = kind
            await self._safe_edit(event, prompts.get(kind, "مقدار جدید را بفرستید:"), [[Button.inline("❌ لغو", b"kb:cancel")]])
            await event.answer()

    async def handle_message(self, event):
        if not getattr(event, "is_private", True):
            return
        if not self._is_admin(event.sender_id):
            return

        text = (event.raw_text or "").strip()
        triggers = set((self.config.get("panel") or {}).get("command_triggers") or ["/panel", "/start", "پنل"])

        if text in triggers:
            self.pending.pop(event.sender_id, None)
            msg, btns = self.render("main")
            await event.respond(msg, buttons=btns)
            return

        kind = self.pending.get(event.sender_id)
        if not kind:
            return

        if kind == "upload_session":
            if not event.document:
                await event.respond("⚠️ لطفاً یک فایل `.session` ارسال کنید.", buttons=[[Button.inline("❌ لغو", b"kb:cancel")]])
                return
            fname = event.file.name or f"acc_{event.id}.session"
            if not fname.endswith(".session"):
                fname += ".session"
            sdir = _get_nested(self.config, ("runner", "sessions_dir"), "./sessions") or "./sessions"
            os.makedirs(sdir, exist_ok=True)
            dst = os.path.join(sdir, os.path.basename(fname))
            await event.download_media(file=dst)
            self.pending.pop(event.sender_id, None)
            msg, btns = self.render("accs", 0)
            await event.respond(f"✅ فایل `{os.path.basename(dst)}` ذخیره شد.\n\n{msg}", buttons=btns)
            return

        if not text:
            return

        back_page = "cfg"
        if kind == "start_param":
            _set_nested(self.config, ("telegram", "start_param"), "" if text == "-" else text)
        elif kind == "api":
            parts = text.split()
            if len(parts) != 2 or not parts[0].isdigit():
                await event.respond("⚠️ فرمت درست: `api_id api_hash`", buttons=[[Button.inline("❌ لغو", b"kb:cancel")]])
                return
            _set_nested(self.config, ("telegram", "api_id"), int(parts[0]))
            _set_nested(self.config, ("telegram", "api_hash"), parts[1])
        elif kind == "interval":
            if not text.isdigit() or int(text) < 1:
                await event.respond("⚠️ عدد دقیقه معتبر نیست.", buttons=[[Button.inline("❌ لغو", b"kb:cancel")]])
                return
            _set_nested(self.config, ("runner", "loop_interval_sec"), int(text) * 60)
        elif kind == "wd_target":
            _set_nested(self.config, ("features", "withdraw", "target"), "" if text == "-" else text)
            back_page = "wd"
        elif kind == "wd_min":
            if not text.isdigit() or int(text) < 1:
                await event.respond("⚠️ عدد معتبر بفرستید.", buttons=[[Button.inline("❌ لغو", b"kb:cancel")]])
                return
            _set_nested(self.config, ("features", "withdraw", "min_diamonds"), int(text))
            back_page = "wd"
        elif kind == "add_acc":
            segs = [x.strip() for x in text.split("|", 1)]
            entry = {"session": segs[0]}
            if len(segs) > 1 and segs[1]:
                entry["proxy"] = segs[1]
            accs = _get_nested(self.config, ("runner", "accounts"), [])
            accs.append(entry)
            _set_nested(self.config, ("runner", "accounts"), accs)
            back_page = "accs"
        elif kind == "add_admin":
            if not text.isdigit():
                await event.respond("⚠️ آیدی عددی معتبر بفرستید.", buttons=[[Button.inline("❌ لغو", b"kb:cancel")]])
                return
            aid = int(text)
            admins = [int(x) for x in (_get_nested(self.config, ("panel", "admin_ids"), []) or [])]
            if aid not in admins:
                admins.append(aid)
                _set_nested(self.config, ("panel", "admin_ids"), admins)
            back_page = "admins"

        self._save()
        self.pending.pop(event.sender_id, None)
        msg, btns = self.render(back_page)
        await event.respond(msg, buttons=btns)


async def run_panel_bot(config_path, config, save_fn, resolve_fn, run_once_fn):
    tg_cfg = config.get("telegram") or {}
    panel_cfg = config.get("panel") or {}
    bot_token = (panel_cfg.get("bot_token") or "").strip()
    api_id = int(tg_cfg.get("api_id") or 0)
    api_hash = (tg_cfg.get("api_hash") or "").strip()
    if not bot_token or not api_id or not api_hash:
        raise RuntimeError("panel requires telegram.api_id, telegram.api_hash, and panel.bot_token in config.json")

    ctrl = PanelController(config_path, config, save_fn, resolve_fn, run_once_fn)
    sess_name = panel_cfg.get("session_name") or "panel_bot"
    bot = TelegramClient(sess_name, api_id, api_hash)
    await bot.start(bot_token=bot_token)

    bot.add_event_handler(ctrl.handle_message, events.NewMessage(incoming=True))
    bot.add_event_handler(ctrl.handle_callback, events.CallbackQuery())
    ctrl.ensure_loop()

    try:
        await bot.run_until_disconnected()
    finally:
        if ctrl.loop_task and not ctrl.loop_task.done():
            ctrl.loop_task.cancel()
        await bot.disconnect()
