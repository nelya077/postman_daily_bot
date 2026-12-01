import asyncio
import html
import logging
import os
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import db
from digest import Delivery, search_news, selected_sources, send_digest, send_pages, user_topics
from fetcher import fetch_source, source_status
from sources import CATALOG
from topics import PRESETS, TOPIC_LIMIT, normalize
from work_limits import reserve

log = logging.getLogger(__name__)
router = Router()
router.message.filter(F.chat.type == ChatType.PRIVATE)
router.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)
SEARCH_PER_DAY = 20
MANUAL_COOLDOWN = 120
BUSY = "Сейчас уже идёт сбор новостей или бот занят. Попробуйте чуть позже."

HELP = (
    "📬 <b>Почтальон</b> собирает новости по вашим фильтрам.\n\n"
    "/menu — главное меню настроек\n"
    "/topics слово1, слово2 — тематика (ключевые слова; «-» чтобы сбросить)\n"
    "/sources — выбрать источники\n"
    "/limit 5 — сколько новостей в дайджесте (1–20)\n"
    "/every 24 — как часто присылать, в часах (1–168)\n"
    "/settings — текущие настройки\n"
    "/digest — получить подборку сейчас\n"
    "/search тема — найти свежие новости (до 3 тем за раз)\n"
    "/at 09:00 Europe/Moscow — назначить ежедневное время\n"
    "/privacy — узнать, какие данные хранятся, или удалить их"
)

WELCOME = (
    "👋 Приветствую, {name}!\n\n"
    "Я Почтальон: собираю новости по вашим темам и источникам "
    "и присылаю короткий дайджест, когда вам удобно.\n\n"
    "Выберите темы и источники, посмотрите пример и подтвердите подписку 👇"
)

MENU_TEXT = "📬 <b>Главное меню</b>\n\nЧто настроим?"

EVERY_OPTIONS = [
    (1, "Каждый час"),
    (3, "Каждые 3 часа"),
    (6, "Каждые 6 часов"),
    (12, "Каждые 12 часов"),
    (24, "Раз в день"),
    (168, "Раз в неделю"),
]
LIMIT_OPTIONS = [3, 5, 10, 15, 20]


class TopicInput(StatesGroup):
    waiting = State()


class ScheduleInput(StatesGroup):
    waiting = State()


class PrivacyInput(StatesGroup):
    confirming = State()


# ---------- вспомогательное ----------

def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def grid(buttons: list, per_row: int) -> list[list]:
    return [buttons[i:i + per_row] for i in range(0, len(buttons), per_row)]


def back_row() -> list:
    return [btn("◀️ В меню", "menu")]


async def edit(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup | None, *, answer: bool = True):
    if not isinstance(cb.message, Message):
        if not answer:
            return
        await cb.answer("Это меню устарело, откройте /menu заново", show_alert=True)
        return
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            log.warning("Не удалось обновить меню: %s", type(exc).__name__)
            await cb.message.answer(text, reply_markup=kb)
    if answer:
        await cb.answer()


def every_text(hours: int) -> str:
    names = {h: label.lower() for h, label in EVERY_OPTIONS}
    return names.get(hours, f"раз в {hours} ч")


# ---------- экраны ----------

def menu_kb() -> InlineKeyboardMarkup:
    buttons = [
        btn("📰 Тема подборки", "m:topics"),
        btn("📡 Источники", "m:sources"),
        btn("⏰ Когда присылать", "m:when"),
        btn("📊 Объём новостей", "m:limit"),
    ]
    return InlineKeyboardMarkup(inline_keyboard=[
        [btn("📬 Получить сейчас", "dg:now"), btn("👀 Предпросмотр", "dg:preview")],
        *grid(buttons, 2),
        [btn("✅ Проверить настройки подписки", "m:confirm")],
    ])


def sources_kb(selected: list[str]) -> InlineKeyboardMarkup:
    buttons = [
        btn(f"{'✅' if key in selected else '▫️'} {name}", f"src:{key}")
        for key, (name, _) in CATALOG.items()
    ]
    return InlineKeyboardMarkup(inline_keyboard=grid(buttons, 2) + [
        [btn("🔄 Проверить источники", "src:check")], back_row(),
    ])


def sources_screen(u: dict):
    statuses = "\n".join(f"{name} — {source_status(key)}" for key, (name, _) in CATALOG.items())
    text = f"📡 <b>Источники</b>\n\nОтметьте, откуда брать новости.\n\n{statuses}"
    if os.getenv("WEB_SEARCH_IN_DIGEST", "1") == "1":
        text += "\n\nЕсли по вашим темам в лентах мало новостей, бот дополнит подборку из Google Новостей."
    return text, sources_kb(selected_sources(u))


def topics_screen(u: dict):
    current = user_topics(u)
    lower = {t.lower() for t in current}
    shown = html.escape(", ".join(current)) or "все темы"
    text = f"📰 <b>Тема подборки</b>\n\nСейчас: {shown}\n\nВыберите темы кнопками или добавьте свою:"
    buttons = [btn(f"{'✅ ' if name.lower() in lower else ''}{name}", f"tp:{name}") for name in PRESETS]
    rows = grid(buttons, 2) + [
        [btn("✏️ Своя тема", "tp:custom")],
        [btn("♻️ Сбросить (все темы)", "tp:reset")],
        back_row(),
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def when_screen(u: dict):
    cur = u["every_hours"]
    text = (
        f"⏰ <b>Когда присылать новости</b>\n\nСейчас: {schedule_text(u)}\n\n"
        "Как часто присылать подборку?"
    )
    buttons = [
        btn(f"{'✅ ' if h == cur and not u['local_time'] else ''}{label}", f"wh:{h}")
        for h, label in EVERY_OPTIONS
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=grid(buttons, 2) + [
        [btn("🕘 Указать время и часовой пояс", "schedule:time")],
        [btn("⏸ Пауза" if u["enabled"] else "▶️ Включить", "schedule:off" if u["enabled"] else "m:confirm")],
        back_row(),
    ])


def schedule_text(u: dict) -> str:
    if u["local_time"]:
        frequency = f"ежедневно в {u['local_time']} ({html.escape(u['timezone'])})"
    else:
        frequency = every_text(u["every_hours"])
    suffix = "" if u["enabled"] else " · рассылка выключена"
    return frequency + suffix


def settings_text(u: dict) -> str:
    topics = html.escape(", ".join(user_topics(u))) or "все темы"
    names = ", ".join(CATALOG[k][0] for k in selected_sources(u))
    return (
        f"<b>Настройки дайджеста</b>\nТематика: {topics}\nИсточники: {names}\n"
        f"Новостей в дайджесте: {u['limit_n']}\nЧастота: {schedule_text(u)}"
    )


def confirm_screen(u: dict):
    label = "⏸ Приостановить рассылку" if u["enabled"] else "✅ Подтвердить и включить рассылку"
    action = "schedule:off" if u["enabled"] else "schedule:on"
    return settings_text(u), InlineKeyboardMarkup(inline_keyboard=[
        [btn(label, action)], [btn("👀 Предпросмотр", "dg:preview")], back_row(),
    ])


def limit_screen(u: dict):
    cur = u["limit_n"]
    text = f"📊 <b>Объём новостей</b>\n\nСейчас: {cur} в подборке\n\nСколько новостей присылать за раз?"
    buttons = [btn(f"{'✅ ' if n == cur else ''}{n}", f"lm:{n}") for n in LIMIT_OPTIONS]
    return text, InlineKeyboardMarkup(inline_keyboard=grid(buttons, 5) + [back_row()])


SCREENS = {
    "topics": topics_screen,
    "sources": sources_screen,
    "when": when_screen,
    "limit": limit_screen,
    "confirm": confirm_screen,
}


# ---------- старт, меню, справка ----------

@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    is_new = not await db.user_exists(m.chat.id)
    await db.get_user(m.chat.id)
    if is_new:
        name = html.escape((m.from_user.first_name if m.from_user else "") or "друг")
        await m.answer(WELCOME.format(name=name), reply_markup=menu_kb())
    else:
        await m.answer(MENU_TEXT, reply_markup=menu_kb())


@router.message(Command("menu"))
async def menu(m: Message, state: FSMContext):
    await state.clear()
    await db.get_user(m.chat.id)
    await m.answer(MENU_TEXT, reply_markup=menu_kb())


@router.message(Command("help"))
async def help_(m: Message):
    await m.answer(HELP)


@router.callback_query(F.data == "menu")
async def menu_cb(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await edit(cb, MENU_TEXT, menu_kb())


@router.callback_query(F.data.startswith("m:"))
async def open_screen(cb: CallbackQuery, state: FSMContext):
    screen = SCREENS.get(cb.data[2:])
    if not screen:
        await cb.answer()
        return
    await state.clear()
    u = await db.get_user(cb.message.chat.id)
    text, kb = screen(u)
    await edit(cb, text, kb)


# ---------- тема ----------

@router.callback_query(F.data == "tp:custom")
async def topic_custom(cb: CallbackQuery, state: FSMContext):
    await state.set_state(TopicInput.waiting)
    await edit(
        cb,
        "✏️ <b>Своя тема</b>\n\nНапишите одно или несколько слов через запятую, "
        "например: <i>python, нейросети</i>. Всего можно сохранить 10 тем.",
        InlineKeyboardMarkup(inline_keyboard=[back_row()]),
    )


@router.message(TopicInput.waiting, F.text, ~F.text.startswith("/"))
async def topic_custom_input(m: Message, state: FSMContext):
    u = await db.get_user(m.chat.id)
    current = normalize([*user_topics(u), *m.text.split(",")], limit=TOPIC_LIMIT + 1)
    if len(current) > TOPIC_LIMIT:
        await m.answer("Можно сохранить до 10 тем. Уберите лишние в меню или замените список командой /topics.")
        return
    await db.update_user(m.chat.id, topics=", ".join(current))
    await state.clear()
    u["topics"] = ", ".join(current)
    text, kb = topics_screen(u)
    await m.answer(text, reply_markup=kb)


@router.callback_query(F.data == "tp:reset")
async def topic_reset(cb: CallbackQuery):
    await db.update_user(cb.message.chat.id, topics="")
    u = await db.get_user(cb.message.chat.id)
    text, kb = topics_screen(u)
    await edit(cb, text, kb)


@router.callback_query(F.data.startswith("tp:"))
async def topic_toggle(cb: CallbackQuery):
    label = cb.data[3:]
    if label not in PRESETS:
        await cb.answer()
        return
    u = await db.get_user(cb.message.chat.id)
    current = user_topics(u)
    if label.lower() in {t.lower() for t in current}:
        current = [t for t in current if t.lower() != label.lower()]
    else:
        if len(current) >= TOPIC_LIMIT:
            await cb.answer("Можно сохранить до 10 тем", show_alert=True)
            return
        current.append(label)
    await db.update_user(cb.message.chat.id, topics=", ".join(current))
    u["topics"] = ", ".join(current)
    text, kb = topics_screen(u)
    await edit(cb, text, kb)


# ---------- источники ----------

@router.callback_query(F.data == "src:check")
async def check_sources(cb: CallbackQuery):
    chat_id = cb.message.chat.id
    with reserve(chat_id) as acquired:
        if not acquired:
            await cb.answer(BUSY, show_alert=True)
            return
        await cb.answer("Проверяю источники…")
        await asyncio.gather(*(fetch_source(key) for key in CATALOG))
        await edit(cb, *sources_screen(await db.get_user(chat_id)), answer=False)


@router.callback_query(F.data.startswith("src:"))
async def toggle_source(cb: CallbackQuery):
    key = cb.data.split(":", 1)[1]
    if key not in CATALOG:
        await cb.answer()
        return
    u = await db.get_user(cb.message.chat.id)
    chosen = set(selected_sources(u))
    if key in chosen:
        if len(chosen) == 1:
            await cb.answer("Нужен хотя бы один источник", show_alert=True)
            return
        chosen.remove(key)
    else:
        chosen.add(key)
    ordered = [k for k in CATALOG if k in chosen]
    await db.update_user(cb.message.chat.id, sources=",".join(ordered))
    u["sources"] = ",".join(ordered)
    await edit(cb, *sources_screen(u))


# ---------- частота и объём ----------

@router.callback_query(F.data.regexp(r"^wh:[0-9]{1,3}$"))
async def set_when(cb: CallbackQuery):
    hours = int(cb.data[3:])
    if hours not in {h for h, _ in EVERY_OPTIONS}:
        await cb.answer()
        return
    await change_schedule(cb.message.chat.id, every_hours=hours, local_time="")
    u = await db.get_user(cb.message.chat.id)
    text, kb = when_screen(u)
    await edit(cb, text, kb)


@router.callback_query(F.data.regexp(r"^lm:[0-9]{1,2}$"))
async def set_limit(cb: CallbackQuery):
    n = int(cb.data[3:])
    if n not in LIMIT_OPTIONS:
        await cb.answer()
        return
    await db.update_user(cb.message.chat.id, limit_n=n)
    u = await db.get_user(cb.message.chat.id)
    text, kb = limit_screen(u)
    await edit(cb, text, kb)


# ---------- текстовые команды ----------

async def change_schedule(chat_id: int, **fields):
    await db.get_user(chat_id)
    await db.update_user(chat_id, schedule_after=time.time(), retry_at=0, failures=0, **fields)


@router.callback_query(F.data.in_({"schedule:on", "schedule:off"}))
async def schedule_switch(cb: CallbackQuery):
    chat_id = cb.message.chat.id
    enabled = int(cb.data == "schedule:on")
    user = await db.get_user(chat_id)
    if user["enabled"] != enabled:
        await change_schedule(chat_id, enabled=enabled)
    await edit(cb, *confirm_screen(await db.get_user(chat_id)))


@router.callback_query(F.data == "schedule:time")
async def enter_time(cb: CallbackQuery, state: FSMContext):
    await state.set_state(ScheduleInput.waiting)
    await edit(
        cb, "Напишите время и часовой пояс, например <code>09:00 Europe/Moscow</code>. "
        "Если пояс опустить, бот использует текущий.",
        InlineKeyboardMarkup(inline_keyboard=[back_row()]),
    )


async def save_time(message: Message, value: str, state: FSMContext):
    user = await db.get_user(message.chat.id)
    parts = value.split()
    if not 1 <= len(parts) <= 2 or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", parts[0]):
        await message.answer("Укажите время в формате 09:00 и, при необходимости, часовой пояс Europe/Moscow.")
        return
    zone = parts[1] if len(parts) == 2 else user["timezone"]
    try:
        if len(zone) > 80:
            raise ValueError
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError, UnicodeError):
        await message.answer("Часовой пояс не найден. Попробуйте Europe/Moscow, Asia/Yekaterinburg или UTC.")
        return
    await change_schedule(message.chat.id, local_time=parts[0], timezone=zone)
    await state.clear()
    text, keyboard = confirm_screen(await db.get_user(message.chat.id))
    await message.answer(text, reply_markup=keyboard)


@router.message(Command("at"))
async def at_cmd(m: Message, command: CommandObject, state: FSMContext):
    await save_time(m, command.args or "", state)


@router.message(ScheduleInput.waiting, F.text, ~F.text.startswith("/"))
async def time_input(m: Message, state: FSMContext):
    await save_time(m, m.text, state)


@router.message(Command("settings"))
async def settings(m: Message):
    text, keyboard = confirm_screen(await db.get_user(m.chat.id))
    await m.answer(text, reply_markup=keyboard)


@router.message(Command("topics"))
async def topics_cmd(m: Message, command: CommandObject):
    if not command.args:
        await m.answer("Укажите слова через запятую, например: /topics ai, python, экономика\nСбросить: /topics -")
        return
    raw = command.args.strip()
    topics = [] if raw == "-" else normalize(raw.split(","), limit=TOPIC_LIMIT + 1)
    if len(topics) > TOPIC_LIMIT:
        await m.answer("Можно сохранить до 10 тем.")
        return
    value = ", ".join(topics)
    await db.get_user(m.chat.id)
    await db.update_user(m.chat.id, topics=value)
    await m.answer(f"Тематика: {html.escape(value) or 'все темы'}")


@router.message(Command("sources"))
async def sources_cmd(m: Message):
    u = await db.get_user(m.chat.id)
    text, kb = sources_screen(u)
    await m.answer(text, reply_markup=kb)


async def _set_int(m: Message, command: CommandObject, field: str, lo: int, hi: int, ok: str):
    try:
        n = int((command.args or "").strip())
    except ValueError:
        n = lo - 1
    if not lo <= n <= hi:
        await m.answer(f"Нужно число от {lo} до {hi}.")
        return
    if field == "every_hours":
        await change_schedule(m.chat.id, every_hours=n, local_time="")
    else:
        await db.get_user(m.chat.id)
        await db.update_user(m.chat.id, **{field: n})
    await m.answer(ok.format(n=n))


@router.message(Command("limit"))
async def limit_cmd(m: Message, command: CommandObject):
    await _set_int(m, command, "limit_n", 1, 20, "Новостей в дайджесте: {n}")


@router.message(Command("every"))
async def every_cmd(m: Message, command: CommandObject):
    await _set_int(m, command, "every_hours", 1, 168, "Интервал рассылки: {n} ч. Управление подпиской в /settings.")


@router.message(Command("digest"))
async def digest_now(m: Message):
    await manual_digest(m)


@router.callback_query(F.data.in_({"dg:now", "dg:preview"}))
async def digest_button(cb: CallbackQuery):
    await cb.answer()
    if isinstance(cb.message, Message):
        await manual_digest(cb.message, preview=cb.data == "dg:preview")


async def manual_digest(m: Message, *, preview: bool = False):
    chat_id = m.chat.id
    with reserve(chat_id) as acquired:
        if not acquired:
            await m.answer(BUSY)
            return
        u = await db.get_user(chat_id)
        if not await db.take_digest_slot(chat_id, MANUAL_COOLDOWN):
            await m.answer("Новую подборку можно запрашивать раз в 2 минуты.")
            return
        await m.answer("Собираю подборку…")
        try:
            result = await send_digest(m.bot, chat_id, u, preview=preview)
        except TelegramForbiddenError:
            await change_schedule(chat_id, enabled=0)
            return
        except Exception as exc:
            log.warning("Не удалось завершить подборку: %s", type(exc).__name__)
            result = Delivery.UNAVAILABLE
        if result is Delivery.EMPTY:
            await m.answer("Новых новостей по вашим фильтрам пока нет.")
        elif result is Delivery.UNAVAILABLE:
            await m.answer("Не удалось завершить подборку. Попробуйте чуть позже.")


@router.message(Command("search"))
async def search_cmd(m: Message, command: CommandObject):
    topics = normalize((command.args or "").split(","), limit=4)
    if len(topics) > 3:
        await m.answer("За один поиск можно указать до 3 тем.")
        return
    await run_search(m, topics)


async def run_search(m: Message, topics: list[str], *, omit_id: str = ""):
    chat_id = m.chat.id
    with reserve(chat_id) as acquired:
        if not acquired:
            await m.answer(BUSY)
            return
        u = await db.get_user(chat_id)
        topics = topics or user_topics(u)[:3]
        if not topics:
            await m.answer("Укажите тему, например /search python, нейросети, или выберите её в /menu.")
            return
        today = datetime.now(ZoneInfo("Europe/Moscow")).date().toordinal()
        if not await db.take_quota(chat_id, "search", today, SEARCH_PER_DAY):
            await m.answer(f"Лимит поисков на сегодня исчерпан ({SEARCH_PER_DAY}). Попробуйте завтра.")
            return
        await m.answer("Ищу свежие новости…")
        try:
            items, available = await search_news(chat_id, topics, u["limit_n"], omit_id=omit_id)
            if items:
                await send_pages(m.bot, chat_id, items, title="Результаты поиска")
            elif available:
                await m.answer("Ничего не нашёл. Попробуйте другую тему.")
            else:
                await m.answer("Поиск сейчас недоступен. Попробуйте чуть позже.")
        except TelegramForbiddenError:
            await change_schedule(chat_id, enabled=0)
        except TelegramAPIError as exc:
            log.warning("Не удалось показать поиск: %s", type(exc).__name__)
            await m.answer("Не удалось показать результаты. Попробуйте чуть позже.")


@router.callback_query(F.data.regexp(r"^news:[0-9a-f]{24}$"))
async def news_options(cb: CallbackQuery):
    key = cb.data.split(":")[1]
    article = await db.react(cb.message.chat.id, key, None)
    if not article or not isinstance(cb.message, Message):
        await cb.answer("Эта новость уже недоступна.", show_alert=True)
        return
    buttons = [[btn("🔎 Ещё по теме", f"rate:s:{key}"), btn("🙈 Скрыть", f"rate:0:{key}")]]
    if article["topic"]:
        buttons.append([btn("👍 Больше такого", f"rate:1:{key}"), btn("👎 Меньше такого", f"rate:-1:{key}")])
    await cb.answer()
    await cb.message.answer(
        f"<b>{html.escape(article['title'])}</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.callback_query(F.data.regexp(r"^rate:(s|0|1|-1):[0-9a-f]{24}$"))
async def news_reaction(cb: CallbackQuery):
    _, action, key = cb.data.split(":")
    article = await db.react(cb.message.chat.id, key, None if action == "s" else int(action))
    if not article or not isinstance(cb.message, Message):
        await cb.answer("Эта новость уже недоступна.", show_alert=True)
        return
    if action == "s":
        await cb.answer()
        await run_search(cb.message, normalize([article["topic"] or article["title"]], limit=1), omit_id=key)
    else:
        messages = {
            "0": "Скрыто из следующих подборок и поиска",
            "1": "Буду показывать эту тему чаще",
            "-1": "Буду показывать эту тему реже",
        }
        await cb.answer(messages[action], show_alert=True)


@router.message(Command("privacy", "delete_data"))
async def privacy(m: Message):
    await m.answer(
        "Бот хранит ID чата, настройки, ссылки на отправленные новости, оценки и счётчики запросов. "
        "Если включён GigaChat, ему передаются темы и тексты новостей для отбора и пересказа. "
        "Поиск передаёт запрос Google Новостям.\n\n"
        "Удаление данных выключит рассылку. Сообщения, уже отправленные в Telegram, останутся в чате.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [btn("Удалить мои данные", "privacy:confirm")], back_row(),
        ]),
    )


@router.callback_query(F.data == "privacy:confirm")
async def confirm_delete(cb: CallbackQuery, state: FSMContext):
    if not isinstance(cb.message, Message):
        await cb.answer()
        return
    await state.set_state(PrivacyInput.confirming)
    prompt = await cb.message.answer("Удалить настройки, оценки и историю отправок?",
                                     reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [btn("Да, удалить", "privacy:delete")], back_row(),
    ]))
    await state.update_data(delete_message_id=prompt.message_id)
    await cb.answer()


@router.callback_query(PrivacyInput.confirming, F.data == "privacy:delete")
async def delete_data(cb: CallbackQuery, state: FSMContext):
    if cb.message.message_id != (await state.get_data()).get("delete_message_id"):
        await cb.answer("Откройте /privacy и подтвердите удаление заново.", show_alert=True)
        return
    chat_id = cb.message.chat.id
    with reserve(chat_id, network=False) as acquired:
        if not acquired:
            await cb.answer("Дождитесь окончания сборки новостей и повторите.", show_alert=True)
            return
        await db.delete_user(chat_id)
        await state.clear()
        await edit(cb, "Данные удалены. Рассылка выключена. Чтобы настроить её заново, нажмите /start.", None)


@router.callback_query()
async def stale_button(cb: CallbackQuery):
    await cb.answer("Кнопка устарела. Откройте /menu заново.")
