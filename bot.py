"""Telegram launcher for the MOVENTA Mini App."""

import asyncio
import hashlib
import sqlite3
import json
import logging
import os
from datetime import timezone

from aiohttp import web
from aiogram import Bot, Dispatcher, types
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
)

import config
import courier_bonus
import database
import legal_documents
import notifications
import screenshot_orders
import chat_ocr_preview
import pickup_districts
import subscriptions
import yookassa

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=config.BOT_TOKEN)
dp = Dispatcher()
_pending_order_albums: dict[tuple[int, str], list[types.Message]] = {}
_pending_order_album_tasks: dict[tuple[int, str], asyncio.Task] = {}
ORDER_ALBUM_DEBOUNCE_SECONDS = 1.5
_chat_ocr_sessions = chat_ocr_preview.Sessions()
_chat_ocr_workers = asyncio.Semaphore(2)


def get_main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(
                text="📱 Открыть MOVENTA",
                web_app=WebAppInfo(url=config.WEBAPP_URL),
            )
        ]],
        resize_keyboard=True,
    )


async def send_app_launcher(message: types.Message, text: str) -> None:
    await message.answer(text, reply_markup=types.ReplyKeyboardRemove())
    await message.answer(
        "Открой Mini App кнопкой ниже:",
        reply_markup=get_main_keyboard(),
    )


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    if message.chat.type != "private":
        await message.answer("Открой MOVENTA в личном чате с ботом, чтобы записать заказ.")
        return
    user = message.from_user
    if user:
        database.add_user(
            user.id,
            "",
            "",
            "",
        )

    await message.answer(
        "Сколько останется с заказа?\n\n"
        "Введи выплату и расходы. Добавь время с ожиданием и весь путь, "
        "чтобы сравнить заказы по рублям в час и за километр.\n\n"
        "Расчёт и дневник смен бесплатны. Фото и привязка карты не нужны.\n"
        f"Политика конфиденциальности: {config.WEBAPP_URL}/legal/privacy",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Рассчитать заказ", web_app=WebAppInfo(url=f"{config.WEBAPP_URL}/?open=estimate"))],
            [InlineKeyboardButton(text="Открыть MOVENTA", web_app=WebAppInfo(url=config.WEBAPP_URL))],
        ]),
    )


@dp.message(Command("app"))
async def cmd_app(message: types.Message):
    await send_app_launcher(message, "Запуск MOVENTA.")


@dp.message(Command("help"))
async def cmd_help(message: types.Message):
    await send_app_launcher(
        message,
        "Все функции MOVENTA находятся в Mini App. "
        "Открой его кнопкой под этим сообщением.\n\n"
        "Free — бесплатно. Расчёт заказа и дневник смен доступны сразу. "
        f"Premium — {subscriptions.plan_price('premium')} ₽ за 30 дней. Карта, прогноз до 120 минут, аналитика и уведомления. "
        + (
            "Автопродление через ЮKassa включено. "
            if config.YOOKASSA_RECURRING_ENABLED
            else "Продление — вручную, автоматических списаний нет. "
        )
        + "Условия: /terms. Вопросы по оплате: /paysupport.",
    )


@dp.message(Command("terms"))
async def cmd_terms(message: types.Message):
    await message.answer(
        f"Пользовательское соглашение: {config.WEBAPP_URL}/legal/terms\n\n"
        + subscriptions.TERMS_TEXT_RU
    )


@dp.message(Command("privacy"))
async def cmd_privacy(message: types.Message):
    await send_app_launcher(
        message, f"Политика конфиденциальности: {config.WEBAPP_URL}/legal/privacy\n"
        "Документы, согласия и экспорт доступны в профиле."
    )


@dp.message(Command("support"))
async def cmd_support(message: types.Message):
    contact = config.GENERAL_SUPPORT_URL
    await send_app_launcher(
        message, "Открой «Профиль → Помощь», чтобы получить номер обращения и увидеть его статус. "
        "Вопросы по оплате — /paysupport."
        + (f"\nПрямой контакт общей поддержки: {contact}" if contact else ""),
    )


@dp.message(Command("delete"))
async def cmd_delete(message: types.Message):
    await send_app_launcher(
        message, "Открой «Профиль → Правовая информация → Удалить данные». "
        "Для отдельного запроса по данным используй /support."
    )


OCR_REUPLOAD = (
    "Отправь оба скриншота одним альбомом в этот чат. "
    "Перед отправкой закрой имена, телефоны, точные адреса и номер заказа."
)


def _ocr_webapp_button(path: str, text: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, web_app=WebAppInfo(url=f"{config.WEBAPP_URL}/?open={path}"))


def _ocr_button_stamp(*values: str) -> str:
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode("utf-8")).hexdigest()[:32]


def _ocr_document_stamp(document: dict) -> str:
    return _ocr_button_stamp(*(document[field] for field in ("version", "effective_date", "title", "text")))


async def _send_ocr_entry(message: types.Message, *, blocked_upload: bool = False) -> None:
    if message.chat.type != "private" or not message.from_user:
        await message.answer("Для работы со скриншотами открой личный чат с MOVENTA.")
        return
    user_id = message.from_user.id
    document, last = await asyncio.gather(
        asyncio.to_thread(legal_documents.load_document, "ocr"),
        asyncio.to_thread(database.last_consent, user_id, "ocr"),
    )
    buttons = [[_ocr_webapp_button("order&local_ocr=1", "Распознать на телефоне")],
               [_ocr_webapp_button("order", "Записать заказ вручную")]]
    prefix = "Фото не скачаны. Не отправляй их повторно в чат.\n\n" if blocked_upload else ""
    if document is None:
        text = ("OCR в чате доступен в тестовом режиме. Отправь 1–2 скриншота, затем нажми «Распознать в чате». "
                "Адрес получателя, чужие контакты, фото и полный текст MOVENTA не сохраняет.")
    else:
        version = document["version"]
        buttons.insert(0, [_ocr_webapp_button("ocr", "Правовая информация → OCR")])
        if last == (version, "accepted"):
            text = f"Согласие на OCR действует · версия {version}.\n\n{OCR_REUPLOAD}"
        else:
            stamp = _ocr_document_stamp(document)
            text = (
                f"Согласие на распознавание скриншотов · версия {version}, "
                f"с {document['effective_date']}. Прочитай полный текст перед принятием."
            )
            buttons.insert(0, [
                InlineKeyboardButton(text="Прочитать согласие", url=f"{config.WEBAPP_URL}/legal/ocr"),
            ])
            buttons.insert(1, [
                InlineKeyboardButton(text="Принять согласие OCR", callback_data=f"ocr_consent:accept:{stamp}"),
                InlineKeyboardButton(text="Не сейчас", callback_data=f"ocr_consent:skip:{stamp}"),
            ])
    if last and last[1] == "accepted":
        stamp = _ocr_button_stamp(last[0])
        buttons.append([InlineKeyboardButton(text="Отозвать согласие OCR",
                                             callback_data=f"ocr_consent:revoke:{stamp}")])
    await message.answer(prefix + text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@dp.message(Command("ocr"))
async def cmd_ocr(message: types.Message):
    await _send_ocr_entry(message)


@dp.callback_query(lambda callback: bool(callback.data and callback.data.startswith("ocr_consent:")))
async def handle_ocr_consent(callback: types.CallbackQuery):
    message = callback.message
    if not isinstance(message, types.Message) or message.chat.type != "private" or message.chat.id != callback.from_user.id:
        await callback.answer("Открой личный чат с MOVENTA", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer()
        return
    _, action, stamp = parts
    user_id = callback.from_user.id
    if action == "skip":
        await callback.answer("Согласие не изменено")
        await message.edit_text(
            "Можешь записать заказ вручную. Чтобы вернуться к настройке OCR, отправь /ocr.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[_ocr_webapp_button("order", "Ввести вручную")]]),
        )
        return
    if action == "accept":
        document = await asyncio.to_thread(legal_documents.load_document, "ocr")
        if not document or stamp != _ocr_document_stamp(document):
            await callback.answer("Версия изменилась или недоступна. Открой /ocr", show_alert=True)
            return
        version, status = document["version"], "accepted"
    elif action == "revoke":
        last = await asyncio.to_thread(database.last_consent, user_id, "ocr")
        if not last or last[1] != "accepted" or stamp != _ocr_button_stamp(last[0]):
            await callback.answer("Состояние изменилось. Открой /ocr", show_alert=True)
            return
        version, status = last[0], "revoked"
    else:
        await callback.answer()
        return
    saved = await asyncio.to_thread(database.save_consent, user_id, "ocr", version, status,
                                   source="telegram_bot")
    if not saved:
        await callback.answer("Сначала открой MOVENTA и заполни профиль", show_alert=True)
        return
    await callback.answer("Согласие сохранено" if status == "accepted" else "Согласие отозвано")
    if status == "accepted":
        buttons = [[InlineKeyboardButton(text="Отозвать согласие OCR",
                                         callback_data=f"ocr_consent:revoke:{_ocr_button_stamp(version)}")]]
        text = f"Согласие на OCR принято · версия {version}.\n\n{OCR_REUPLOAD}"
    else:
        buttons = [[_ocr_webapp_button("order", "Записать заказ вручную")]]
        text = "Согласие отозвано. Новые фото не обрабатываются. Для ручного ввода согласие не требуется."
    await message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


async def _has_ocr_consent(user_id: int) -> bool:
    doc = await asyncio.to_thread(legal_documents.load_document, "ocr")
    return bool(doc and await asyncio.to_thread(database.get_consent, user_id, "ocr", doc["version"]))


@dp.message(Command("paysupport"))
async def cmd_payment_support(message: types.Message):
    user = message.from_user
    if user is None:
        return
    await asyncio.to_thread(database.set_payment_support_pending, user.id)
    await message.answer(
        "Опишите проблему с оплатой следующим сообщением — я передам её поддержке. "
        "Чтобы отменить обращение, отправьте /cancel."
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: types.Message):
    user = message.from_user
    if user and await asyncio.to_thread(
        database.cancel_payment_support_pending, user.id
    ):
        await message.answer("Обращение отменено.")
        return
    await message.answer("Активных обращений для отмены нет.")


@dp.message(Command("reply"))
async def cmd_support_reply(message: types.Message):
    admin = message.from_user
    if admin is None or admin.id not in config.ADMIN_IDS:
        await message.answer("Эта команда доступна только поддержке.")
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) != 3 or not parts[1].isdigit():
        await message.answer("Формат команды: /reply <user_id> <сообщение>")
        return
    try:
        await bot.send_message(int(parts[1]), parts[2])
    except TelegramAPIError:
        logger.exception("Could not send support reply to user %s", parts[1])
        await message.answer("Не удалось отправить ответ пользователю.")
        return
    await message.answer("Ответ отправлен.")


def _ruble_text(kopeks: int | None) -> str | None:
    if kopeks is None:
        return None
    return f"{kopeks / 100:.2f}".rstrip("0").rstrip(".").replace(".", ",") + " ₽"


def _order_confirmation_text(parsed: dict) -> str:
    gross = _ruble_text(parsed.get("gross_payment_amount_kopeks"))
    lines = ["Заказ успешно добавлен!\n"]
    if gross:
        lines.append(f"Оплата за заказ: {gross}")
    if parsed.get("distance_km") is not None:
        lines.append(f"Расстояние: {parsed['distance_km']:g} км")
    if parsed.get("weight_kg") is not None:
        lines.append(f"Вес: {parsed['weight_kg']:g} кг")
    field_confidence = parsed.get("field_confidence", {})
    if isinstance(field_confidence, str):
        field_confidence = json.loads(field_confidence)
    estimated = field_confidence.get("base_level_bonus_amount_kopeks") == 0.5
    if parsed.get("base_level_bonus_amount_kopeks") is not None:
        base_text = _ruble_text(parsed["base_level_bonus_amount_kopeks"])
        percent = parsed.get("base_level_bonus_percent")
        level = parsed.get("user_level_at_order")
        lines.append(
            f"Базовая доплата"
            + (" (оценка)" if estimated else "")
            + (f" · {level}" if level else "")
            + f": {base_text}"
            + (f" ({percent:g}%)" if percent is not None else "")
        )
    if parsed.get("high_demand_bonus_amount_kopeks") is not None:
        demand_text = _ruble_text(parsed["high_demand_bonus_amount_kopeks"])
        percent = parsed.get("high_demand_bonus_percent")
        lines.append(
            f"Повышенный спрос{' (оценка)' if estimated else ''}: {demand_text}"
            + (f" ({percent:g}%)" if percent is not None else "")
        )
    elif parsed.get("unidentified_bonus_amount_kopeks") is not None:
        percent = parsed.get("unidentified_bonus_percent")
        lines.append(
            "Доплата неопределённого типа: "
            + _ruble_text(parsed["unidentified_bonus_amount_kopeks"])
            + (f" ({percent:g}%)" if percent is not None else "")
        )
    demand = parsed.get("courier_demand")
    if demand and demand["status"] == "valid":
        points = f"{demand['demand_pp']:g}".replace(".", ",")
        lines.append(f"Надбавка за спрос для личной сводки — {points} п. п.")
    if parsed.get("paid_delivery_kopeks") is not None:
        lines.append(
            "Платная доставка отдельно: "
            + _ruble_text(parsed["paid_delivery_kopeks"])
        )
    distance = parsed.get("distance_km")
    gross_kopeks = parsed.get("gross_payment_amount_kopeks")
    confidence = float(parsed.get("confidence") or parsed.get("recognition_confidence") or 0)
    if distance and gross_kopeks:
        rubles_per_km = gross_kopeks / 100 / distance
        lines.append(f"Ориентир: {rubles_per_km:.0f} ₽/км до учёта расходов")
    if confidence < 0.85:
        lines.append(f"Надёжность распознавания: {confidence:.0%} · проверь сумму и километры")
    else:
        lines.append(f"Надёжность распознавания: {confidence:.0%}")
    lines.append("Решение: данные распознаны — проверь расходы и подтверди заказ.")
    lines.append("\nЗаказ добавлен в твою статистику MOVENTA.")
    return "\n".join(lines)


def _order_review_button(candidate_id: int) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text="Проверить или исправить в MOVENTA",
        web_app=types.WebAppInfo(url=f"{config.WEBAPP_URL}/?order_candidate={candidate_id}"),
    )


async def _offer_chat_ocr_preview(messages: list[types.Message]) -> None:
    message = messages[0]
    user = message.from_user
    if not user or message.chat.type != "private" or message.chat.id != user.id:
        return
    if not 1 <= len(messages) <= 2 or any(
        not item.photo or not item.from_user or item.from_user.id != user.id
        or item.chat.id != message.chat.id
        or (item.photo[-1].file_size or 0) > chat_ocr_preview.MAX_BYTES
        for item in messages
    ):
        await message.answer("Для OCR отправь один или два снимка до 8 МБ каждый.")
        return
    token = _chat_ocr_sessions.offer(user.id, [item.photo[-1].file_id for item in messages])
    if not token:
        await message.answer("OCR сейчас занят. Попробуй немного позже.")
        return
    await message.answer(
         "Могу распознать эти снимки прямо в чате. Фото временно обрабатываются на сервере MOVENTA; "
        "адрес получателя, контакты, номер заказа и полный OCR-текст не сохраняются. "
        f"Проверь сумму, время, километры и надбавку перед записью. [{chat_ocr_preview.CHAT_OCR_VERSION}]",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Распознать в чате", callback_data=f"chat_ocr:read:{token}")],
            [_ocr_webapp_button("order&local_ocr=1", "Распознать на телефоне")],
        ]),
    )


async def _continue_chat_ocr(message, owner, result, work_type, profile):
    if result["missing"]:
        field = result["missing"][0]
        title = "сумму выплаты в рублях" if field == "gross" else "расстояние в километрах"
        prompt = await message.answer(
            f"Уточни {title}. Ответь на это сообщение одним числом. "
            f"Остальные данные уже в черновике. [{chat_ocr_preview.CHAT_OCR_VERSION}]",
            reply_markup=types.ForceReply(),
        )
        if not _chat_ocr_sessions.offer_correction(owner, prompt.message_id, result, work_type, profile):
            await message.answer("OCR занят. Попробуй отправить снимки позже.")
        return
    now = config.get_moscow_time()
    start, complete = result["started_at"], result["completed_at"]
    if any(value and (not "2000-01-01" <= value[:10] <= now.date().isoformat()
                      or value > now.strftime("%Y-%m-%d %H:%M:%S")) for value in (start, complete)):
        start = complete = None
    day = (complete or start or now.date().isoformat())[:10]
    details = {"entered_work_date": day, "started_at": start, "completed_at": complete}
    observation = (chat_ocr_preview.demand_observation(result, profile, details)
                   if work_type == "courier" else None)
    valid = observation and observation.get("status") == "valid"
    result_token = _chat_ocr_sessions.offer_preview(
        owner, work_type, result["gross"], result["distance"], day,
        started_at=start, completed_at=complete, observation=observation if valid else None,
        pickup_district=result["district"],
    )
    if not result_token:
        await message.answer("OCR занят. Запиши данные вручную.")
        return
    distance_text = f"{result['distance']:g} км" if result["distance"] is not None else "не определено"
    time_text = f"Дата: {day}" + (f" · время {complete[11:16]} (завершение)" if complete else f" · время {start[11:16]} (начало)" if start else " · время не распознано")
    text = f"Проверь распознанный заказ:\nОплата: {_ruble_text(result['gross'])}\nРасстояние: {distance_text}\n{time_text}. Расходы неизвестны."
    if result["district"]:
        text += f"\nРайон забора: {result['district']} (проверь)."
    elif work_type == "courier":
        reason = {
            "no_label": "метка «Откуда» не распознана",
            "no_house": "улица и дом не распознаны полностью",
            "not_indexed": "адрес отсутствует в локальном справочнике",
            "conflict": "данные о районе неоднозначны",
            "index_unavailable": "локальный справочник недоступен",
        }.get(result["pickup_status"], "недостаточно данных")
        text += (f"\nРайон забора не определён автоматически: {reason}. "
                 f"Выбери район ниже или дополни его позже в истории. [{chat_ocr_preview.CHAT_OCR_VERSION}]")
    if valid:
        base = observation["base_percent"]
        real = observation["demand_pp"]
        if base is not None:
            total = real + base
            level = observation["order_level"] or ""
            names = {"bronze":"бронза", "silver":"серебро", "gold":"золото", "platinum":"платина"}
            if result.get("rating_component") or result.get("order_component"):
                text += (f"\n\nПо разбивке на снимке (Яндекс Про, Москва): общая надбавка {total:g}% − "
                         f"{base:g}% за рейтинг ({names.get(level, level)}) = {real:g} п.п. реального спроса.")
                if profile.get("base_bonus_level") != level:
                    text += "\nУровень взят из этого заказа; профиль не изменён."
            else:
                text += (f"\n\nЕсли это Яндекс Про, Москва, обычная программа: общая надбавка {total:g}% − "
                         f"{base:g}% уровень {names.get(level, level)} = {real:g} п.п. реального спроса.")
        else:
            text += f"\n\nЕсли это Яндекс Про: повышенный спрос распознан отдельно, {real:g} п.п. Уровень повторно не вычитается."
        text += "\nПроверь программу, уровень на дату заказа и район; только подтверждённое значение попадёт в наблюдения."
        if not (result["district"] and (start or complete)):
            text += " Без района или времени оно останется в заказе, но не попадёт в сводку спроса."
    elif result["bonus"] and work_type == "courier":
        if not profile.get("base_bonus_level") and not (result.get("rating_component") or result.get("order_component")):
            text += "\nИз снимка не видна разбивка надбавки. Выбери уровень Яндекс Про в профиле курьера и повтори распознавание."
        else:
            text += "\nНадбавка или её разбивка не совпадает с известными данными. Уточни её в истории заказа; пока в спрос не записываем."
    if not (start or complete):
        text += "\nПодтверждай, только если заказ выполнен сегодня; для другой даты уточни вручную."
    await message.answer(text, reply_markup=_preview_markup(result_token, valid, work_type == "courier" and not result["district"]))


def _preview_markup(result_token, valid, selectable, selected=None):
    buttons = ([[InlineKeyboardButton(text="Подтвердить заказ и спрос", callback_data=f"chat_ocr:save:{result_token}")],
                [InlineKeyboardButton(text="Сохранить без спроса", callback_data=f"chat_ocr:save_no_demand:{result_token}")]]
               if valid else [[InlineKeyboardButton(text="Подтвердить выполненный заказ", callback_data=f"chat_ocr:save_no_demand:{result_token}")]])
    buttons += [[InlineKeyboardButton(text="Отменить", callback_data=f"chat_ocr:cancel:{result_token}")],
                [_ocr_webapp_button("order", "Уточнить вручную")]]
    if selectable:
        label = f"✓ Район забора · {selected}" if selected else "Выбрать район забора"
        buttons.insert(0, [InlineKeyboardButton(text=label, callback_data=f"chat_ocr:areas:{result_token}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def _choose_pickup(callback, action, token):
    owner = callback.from_user.id
    draft = _chat_ocr_sessions.pickup_preview(token, owner)
    if not draft:
        await callback.answer("Черновик недоступен", show_alert=True)
        return

    def button(text, command):
        return InlineKeyboardButton(text=text, callback_data=f"chat_ocr:{command}:{token}")

    groups = list(config.MOSCOW_DISTRICTS_BY_OKRUG.values())
    if action == "areas":
        rows = [[button(name, f"group{i}")] for i, name in enumerate(config.MOSCOW_DISTRICTS_BY_OKRUG)]
        rows.append([button("Вернуться к заказу", "back")])
    elif action.startswith("group"):
        group = action[5:]
        if group not in {str(i) for i in range(len(groups))}:
            return await callback.answer("Неизвестный округ")
        rows = [[button(name, f"pick{config.MOSCOW_DISTRICTS.index(name)}")] for name in groups[int(group)]]
        rows.append([button("Другой округ", "areas")])
    else:
        if action.startswith("pick"):
            index = action[4:]
            if index not in {str(i) for i in range(len(config.MOSCOW_DISTRICTS))}:
                return await callback.answer("Неизвестный район")
            selected = _chat_ocr_sessions.select_pickup(token, owner, config.MOSCOW_DISTRICTS[int(index)])
            if not selected:
                return await callback.answer("Черновик недоступен")
            token, draft = selected
        rows = _preview_markup(token, bool(draft.observation), True, draft.pickup_district).inline_keyboard
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@dp.message(lambda message: bool(
    message.text and message.from_user and message.chat.type == "private"
    and message.chat.id == message.from_user.id and message.reply_to_message
    and _chat_ocr_sessions.correction(message.from_user.id, message.reply_to_message.message_id)
))
async def handle_chat_ocr_correction(message: types.Message):
    owner = message.from_user.id
    pending = _chat_ocr_sessions.correction(owner, message.reply_to_message.message_id)
    if not pending:
        return
    result, work_type, level = pending
    field, *remaining = result["missing"]
    value = chat_ocr_preview.parse_correction(field, message.text)
    if value is None:
        await message.answer("Не удалось прочитать число. Ответь на исходный запрос, например: 12,50.")
        return
    _chat_ocr_sessions.corrections.pop(owner, None)
    await _continue_chat_ocr(message, owner, {**result, field: value, "missing": remaining},
                             work_type, {"base_bonus_level": level})


@dp.callback_query(lambda callback: bool(callback.data and callback.data.startswith("chat_ocr:")))
async def handle_chat_ocr_preview(callback: types.CallbackQuery):
    user = callback.from_user
    message = callback.message
    if not user or not isinstance(message, types.Message) or message.chat.type != "private" or message.chat.id != user.id:
        await callback.answer("Открой личный чат с MOVENTA", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer()
        return
    _, action, token = parts
    if action == "read":
        upload = _chat_ocr_sessions.take_upload(token, user.id)
        if not upload:
            await callback.answer("Снимки уже обработаны или истекли. Отправь их заново.", show_alert=True)
            return
        work_type = await asyncio.to_thread(database.get_active_work_profile, user.id)
        if work_type not in {"taxi", "courier"}:
            await callback.answer("Сначала заполни профиль", show_alert=True)
            return
        profile = await asyncio.to_thread(database.get_driver_profile, user.id, work_type)
        if not profile.get("onboarding_complete"):
            await callback.answer("Сначала заполни профиль MOVENTA", show_alert=True)
            return
        if _chat_ocr_workers.locked():
            await callback.answer("OCR занят, отправь снимки чуть позже", show_alert=True)
            return
        await callback.answer("Распознаю снимки")
        await message.answer("Распознаю снимки…")
        pages = []
        try:
            async with _chat_ocr_workers:
                for file_id in upload.files:
                    telegram_file = await bot.get_file(file_id)
                    if (getattr(telegram_file, "file_size", None) or 0) > chat_ocr_preview.MAX_BYTES:
                        raise ValueError("large image")
                    downloaded = await bot.download_file(telegram_file.file_path)
                    try:
                        data = downloaded.getvalue() if hasattr(downloaded, "getvalue") else bytes(downloaded)
                        pages.append(await asyncio.to_thread(chat_ocr_preview.recognize_evidence, data, config.MOSCOW_DISTRICTS))
                    finally:
                        if hasattr(downloaded, "close"):
                            downloaded.close()
                        data = None
                result = chat_ocr_preview.merge_evidence(pages)
        except Exception:
            await message.answer(f"OCR не смог прочитать снимки. Попробуй более чёткое изображение. [{chat_ocr_preview.CHAT_OCR_VERSION}]")
            return
        finally:
            pages.clear()
        if result["status"] == "cancelled":
            await message.answer("Заказ отмечен отменённым. Он не записан.")
            return
        await _continue_chat_ocr(message, user.id, result, work_type, profile)
    elif action in {"areas", "back"} or action.startswith(("group", "pick")):
        await _choose_pickup(callback, action, token)
    elif action in {"save", "save_no_demand", "cancel"}:
        draft = _chat_ocr_sessions.take_preview(token, user.id)
        if not draft:
            await callback.answer("Черновик истёк или уже обработан", show_alert=True)
            return
        if action == "cancel":
            await callback.answer("Отменено")
            await message.edit_text("Заказ не сохранён.")
            return
        # Only the allowlisted values and explicitly confirmed demand are persisted.
        # Never fabricate a legal consent or store raw text, order number or image hash.
        details = {"gross_payment_amount_kopeks": draft.gross, "cash_cost_kopeks": None,
                   "distance_km": draft.distance, "entered_work_date": draft.work_date,
                   "started_at": draft.started_at, "completed_at": draft.completed_at}
        try:
            result = await asyncio.to_thread(database.save_manual_work_order, user.id, draft.work_type,
                                             "chat-ocr-preview-" + token, details, chat_ocr=True,
                                             observation=draft.observation if action == "save" else None,
                                             pickup_district=draft.pickup_district, manual_pickup=draft.manual_pickup)
        except Exception:
            await callback.answer("Не удалось сохранить", show_alert=True)
            return
        if result.get("saved"):
            await callback.answer("Заказ сохранён")
            saved_demand = (result.get("order") or {}).get("courier_demand")
            info = f" Реальный спрос: {saved_demand['demand_pp']:g} п.п." if saved_demand and saved_demand.get("status") == "valid" else ""
            if saved_demand and saved_demand.get("status") == "valid" and not saved_demand.get("district"):
                info += " Чтобы учесть спрос на карте, выбери район забора в истории этого заказа."
            markup = None
            if draft.work_type == "courier" and not (result.get("order") or {}).get("pickup_district"):
                markup = InlineKeyboardMarkup(inline_keyboard=[
                    [_ocr_webapp_button("orderlist_missing_pickup", "Найти заказ без района")],
                ])
            await message.edit_text("Заказ сохранён в MOVENTA." + info + " Расходы пока неизвестны; уточни их в финансах.",
                                    reply_markup=markup)
        elif result.get("reason") == "possible_duplicate":
            await callback.answer("Возможный дубль", show_alert=True)
            await message.edit_text(
                "Похожий заказ уже есть. Открой историю MOVENTA и уточни район в этой записи.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [_ocr_webapp_button("orderlist", "Открыть историю заказов")],
                    [_ocr_webapp_button("orderlist_missing_pickup", "Курьерские заказы без района")],
                ]),
            )
        else:
            await callback.answer("Не удалось сохранить заказ", show_alert=True)
    else:
        await callback.answer()


@dp.callback_query()
async def handle_work_order_confirmation(callback: types.CallbackQuery):
    if not callback.from_user or not callback.data:
        await callback.answer()
        return
    user_id = callback.from_user.id
    if callback.data.startswith("order_confirm:"):
        if not await _has_ocr_consent(user_id):
            await callback.answer("Отправь /ocr или открой «Правовая информация → OCR»", show_alert=True)
            return
        document = await asyncio.to_thread(legal_documents.load_document, "ocr")
        if document is None:
            await callback.answer("Документ OCR недоступен", show_alert=True)
            return
        candidate_id = int(callback.data.split(":", 1)[1])
        result = await asyncio.to_thread(
            database.confirm_work_order_candidate,
            candidate_id,
            user_id,
            confirmed_completed=True, consent_version=document["version"],
        )
        if result["saved"]:
            await callback.answer("Заказ подтверждён")
            await callback.message.edit_text(
                _order_confirmation_text(result["order"]) + (
                    "\n\nСумма пока исключена из общей выручки. Открой «Заказы» и укажи, входит ли она в записанную смену."
                    if result["order"]["accounting_status"] == "needs_reconciliation" else ""
                ),
            )
        elif result["reason"] in {"possible_duplicate", "stale_revision"}:
            await callback.answer("Открой MOVENTA, чтобы проверить данные")
            await callback.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[_order_review_button(candidate_id)]],
            ))
        elif result["reason"] == "original_cancelled":
            await callback.answer("Этот заказ уже отменён", show_alert=True)
        elif result["reason"] == "duplicate":
            await callback.answer("Заказ уже добавлен")
            await callback.message.edit_text(
                "Похоже, этот заказ уже добавлен в MOVENTA."
            )
        else:
            await callback.answer("Не удалось сохранить заказ")
            await callback.message.edit_text(
                "Не удалось уверенно распознать информацию о заказе. "
                "Попробуй отправить более чёткий скриншот."
            )
        return
    if callback.data.startswith("order_cancel:"):
        candidate_id = int(callback.data.split(":", 1)[1])
        await asyncio.to_thread(
            database.cancel_work_order_candidate,
            candidate_id,
            user_id,
        )
        await callback.answer("Отменено")
        await callback.message.edit_text("Заказ не сохранён.")


@dp.message(lambda message: bool(message.photo))
async def handle_order_screenshot(message: types.Message):
    if message.chat.type != "private":
        return
    if message.media_group_id:
        key = (message.chat.id, message.media_group_id)
        batch = _pending_order_albums.setdefault(key, [])
        if any(item.message_id == message.message_id for item in batch):
            return
        batch.append(message)
        previous_task = _pending_order_album_tasks.get(key)
        if previous_task and not previous_task.done():
            previous_task.cancel()
        _pending_order_album_tasks[key] = asyncio.create_task(
            _process_order_album_after_pause(key)
        )
        return
    await _process_order_screenshots([message])


async def _process_order_album_after_pause(key: tuple[int, str]) -> None:
    messages = []
    try:
        await asyncio.sleep(ORDER_ALBUM_DEBOUNCE_SECONDS)
        messages = _pending_order_albums.pop(key, [])
        _pending_order_album_tasks.pop(key, None)
        if messages:
            await _process_order_screenshots(sorted(messages, key=lambda item: item.message_id))
    except asyncio.CancelledError:
        return
    except Exception:
        logger.warning("Could not process Telegram screenshot album")
        _pending_order_album_tasks.pop(key, None)
        if messages:
            await messages[0].answer(
                "Не удалось обработать альбом скриншотов. Попробуй отправить "
                "изображения ещё раз одним альбомом."
            )


async def _process_order_screenshots(messages: list[types.Message]) -> None:
    message = messages[0]
    user = message.from_user
    if user is None or message.chat.type != "private":
        return
    document = await asyncio.to_thread(legal_documents.load_document, "ocr")
    if not document:
        # Without a valid legal basis for original images, offer the separate
        # private chat test flow. No download before explicit confirmation.
        await _offer_chat_ocr_preview(messages)
        return
    if not await asyncio.to_thread(database.get_consent, user.id, "ocr", document["version"]):
        await _send_ocr_entry(message, blocked_upload=True)
        return
    version = document["version"]

    async def consent_current() -> bool:
        current = await asyncio.to_thread(legal_documents.load_document, "ocr")
        return bool(current and _ocr_document_stamp(current) == _ocr_document_stamp(document)
                    and await asyncio.to_thread(database.get_consent, user.id, "ocr", version))
    if any(
        photo.file_size and photo.file_size > 20 * 1024 * 1024
        for item in messages
        for photo in [item.photo[-1]]
    ):
        await message.answer(
            "Один из скриншотов слишком большой. Отправь изображения размером "
            "до 20 МБ каждое."
        )
        return

    await message.answer(
        f"Распознаю заказ по {len(messages)} "
        f"{'скриншотам' if len(messages) != 1 else 'скриншоту'}…"
    )
    image_bytes_list = []
    try:
        for item in messages:
            if not await consent_current():
                return
            photo = item.photo[-1]
            telegram_file = await bot.get_file(photo.file_id)
            downloaded = await bot.download_file(telegram_file.file_path)
            image_bytes_list.append(
                downloaded.getvalue()
                if hasattr(downloaded, "getvalue")
                else bytes(downloaded)
            )
    except Exception:
        logger.warning("Could not download Telegram order screenshot")
        await message.answer(
            "Не удалось обработать изображения. Попробуй отправить скриншоты "
            "ещё раз одним альбомом."
        )
        return

    ocr_results = []
    for image_bytes in image_bytes_list:
        if not await consent_current():
            return
        ocr_results.append(
            await asyncio.to_thread(screenshot_orders.run_ocr, image_bytes)
        )
    available_ocr = [
        result for result in ocr_results
        if result.get("available") and result.get("text", "").strip()
    ]
    if not available_ocr:
        await message.answer(
            "Не удалось распознать изображение. Попробуй отправить более чёткий "
            "скриншот. Если проблема повторяется, сообщи в поддержку."
        )
        return
    parsed_screenshots = [
        await asyncio.to_thread(screenshot_orders.parse_order_text, result["text"])
        for result in available_ocr
    ]
    parsed = screenshot_orders.merge_order_parses(parsed_screenshots)
    parsed["confidence"] = round(
        min(
            1.0,
            (
                parsed["confidence"]
                + sum(result["confidence"] for result in available_ocr)
                / len(available_ocr)
            ) / 2,
        ),
        3,
    )
    if len(available_ocr) != len(messages):
        parsed["confidence"] = min(parsed["confidence"], 0.7)
    if parsed.get("status") == "cancelled":
        await message.answer(
            "На скриншоте указан отменённый заказ. Он не добавляется в выполненные."
        )
        return

    work_type = await asyncio.to_thread(database.get_active_work_profile, user.id)
    if work_type not in {"taxi", "courier"}:
        work_type = "taxi"
    if work_type == "courier":
        profile = await asyncio.to_thread(database.get_driver_profile, user.id, work_type)
        observed = courier_bonus.snapshot(
            [result["text"] for result in available_ocr], parsed
        )
        level = profile.get("base_bonus_level")
        if level in courier_bonus.BASE_LEVELS:
            observed = courier_bonus.recalculate(observed, {**parsed, "demand_context": {"order_level": level}})
        parsed["courier_demand"] = observed
        if len(available_ocr) == len(messages):
            parsed["pickup_suggestion"] = courier_bonus.suggest_pickup_district(available_ocr)
    else:
        profile = await asyncio.to_thread(database.get_driver_profile, user.id, work_type)
        parsed = await asyncio.to_thread(
            screenshot_orders.classify_bonus_for_profile, parsed, profile.get("base_bonus_level"),
        )
    image_hash = screenshot_orders.sha256_images(image_bytes_list)
    duplicate = await asyncio.to_thread(
        database.find_work_order_duplicate,
        user.id,
        parsed,
        image_hash,
    )
    if duplicate:
        await message.answer("Похоже, этот заказ уже добавлен в MOVENTA.")
        return

    uploaded_at = message.date
    if uploaded_at.tzinfo is None:
        uploaded_at = uploaded_at.replace(tzinfo=timezone.utc)
    uploaded_at = uploaded_at.astimezone(config.MOSCOW_TZ).replace(tzinfo=None)
    if not await consent_current():
        return
    album_key = _ocr_button_stamp(str(message.chat.id), message.media_group_id) if message.media_group_id else None
    candidate = await asyncio.to_thread(
        database.create_work_order_candidate,
        user.id,
        work_type,
        image_hash,
        parsed,
        message.message_id,
        uploaded_at.strftime("%Y-%m-%d %H:%M:%S"), consent_version=version,
        telegram_album_key=album_key,
    )
    if candidate is None or candidate.get("album_already_received"):
        return
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[_order_review_button(candidate["candidate_id"])], [
            InlineKeyboardButton(
                text="Подтвердить выполнение",
                callback_data=f"order_confirm:{candidate['candidate_id']}",
            ),
            InlineKeyboardButton(
                text="Отменить",
                callback_data=f"order_cancel:{candidate['candidate_id']}",
            ),
        ]]
    )
    preview = _order_confirmation_text(parsed)
    if parsed.get("courier_demand") is not None:
        preview += ("\n\nВ редакторе можно уточнить формат процента, программу, уровень и район заказа. "
                    "Для личной сводки спроса нужны район и время заказа.")
    preview = preview.replace(
        "Заказ успешно добавлен!",
        "Проверь распознанные данные:",
    ).replace(
        "\nЗаказ добавлен в твою статистику MOVENTA.",
        "\nЕсли даты на скриншоте нет, для группировки используется день загрузки. Проверь, входит ли заказ в выручку смены.",
    )
    await message.answer(
        preview + "\n\nЕсли сумма отсутствует или неверна, исправь её в MOVENTA.",
        reply_markup=keyboard,
    )


@dp.message()
async def open_app_hint(message: types.Message):
    user = message.from_user
    if user and await asyncio.to_thread(
        database.consume_payment_support_pending, user.id
    ):
        delivered = False
        for admin_id in config.ADMIN_IDS:
            try:
                await bot.copy_message(
                    chat_id=admin_id,
                    from_chat_id=message.chat.id,
                    message_id=message.message_id,
                )
                await bot.send_message(
                    admin_id,
                    f"Вопрос по оплате от пользователя {user.id} "
                    f"(@{user.username or 'без username'}).",
                )
                delivered = True
            except TelegramAPIError:
                logger.exception(
                    "Could not forward payment support message from user %s",
                    user.id,
                )
        if delivered:
            await message.answer("Сообщение передано поддержке. Ответим в этом чате.")
        else:
            await asyncio.to_thread(database.set_payment_support_pending, user.id)
            await message.answer(
                "Не удалось передать сообщение поддержке. Попробуйте ещё раз позже."
            )
        return
    await send_app_launcher(message, "Открой MOVENTA кнопкой ниже.")


async def document_reminder_loop():
    while True:
        try:
            today = database.get_moscow_time().date()
            reminders = await asyncio.to_thread(
                database.get_due_document_reminders, today
            )
            for reminder in reminders:
                days_left = reminder["days_left"]
                when = "срок действия заканчивается сегодня" if days_left == 0 else (
                    f"срок действия закончится через {days_left} дн."
                )
                expiry = (
                    f"{reminder['expiry_date'][8:10]}."
                    f"{reminder['expiry_date'][5:7]}."
                    f"{reminder['expiry_date'][:4]}"
                )
                text = (
                    f"Напоминание: {reminder['document_label']} — {when} "
                    f"({expiry}).\n\nПроверь документ и обнови дату в профиле."
                )
                try:
                    await bot.send_message(
                        reminder["user_id"],
                        text,
                        reply_markup=get_main_keyboard(),
                    )
                except TelegramAPIError:
                    logger.exception(
                        "Could not send document reminder to user %s",
                        reminder["user_id"],
                    )
                    continue
                await asyncio.to_thread(database.log_document_reminder, reminder)
                logger.info(
                    "Sent %s document reminder to user %s",
                    reminder["document_key"],
                    reminder["user_id"],
                )
        except Exception:
            logger.exception("Document reminder cycle failed")
        await asyncio.sleep(60 * 60)


async def notification_loop():
    """Рассылка уведомлений о спросе и погоде (ТЗ, п. 16)."""
    while True:
        try:
            sent = await notifications.send_due_notifications(bot)
            if sent:
                logger.info("Отправлено уведомлений: %s", sent)
        except Exception:
            logger.exception("Notification cycle failed")
        await asyncio.sleep(60 * 15)


async def notify_yookassa_renewal_failure(user_id: int) -> None:
    try:
        await bot.send_message(
            user_id,
            "Не удалось автоматически продлить подписку MOVENTA. "
            "Автопродление отключено; оформи подписку заново в профиле Mini App.",
            reply_markup=get_main_keyboard(),
        )
    except TelegramAPIError:
        logger.error("Could not notify user about renewal failure")


async def yookassa_renewal_loop():
    """Run due recurring charges; ambiguous requests reuse the same idempotency key."""
    while True:
        if config.YOOKASSA_RECURRING_ENABLED and yookassa.is_configured():
            try:
                due_subscriptions = await asyncio.to_thread(
                    database.get_due_yookassa_subscriptions
                )
                for subscription in due_subscriptions:
                    user_id = subscription["user_id"]
                    try:
                        payment = await asyncio.to_thread(
                            database.start_yookassa_payment,
                            user_id,
                            "renewal",
                        )
                        if payment["provider_payment_id"]:
                            provider_payment = await asyncio.to_thread(
                                yookassa.get_payment,
                                payment["provider_payment_id"],
                            )
                        else:
                            provider_payment = await asyncio.to_thread(
                                yookassa.create_recurring_payment,
                                payment["payment_ref"],
                                user_id,
                                payment["payment_method_id"],
                                payment["idempotence_key"],
                                payment["plan_id"],
                            )
                            updated = await asyncio.to_thread(
                                database.update_yookassa_payment,
                                payment["payment_ref"],
                                provider_payment.get("id", ""),
                                provider_payment.get("status", "pending"),
                            )
                            if not updated:
                                logger.error("Could not save YooKassa renewal")
                                continue
                        if provider_payment.get("status") == "succeeded":
                            recorded = await asyncio.to_thread(
                                database.record_yookassa_payment,
                                payment["payment_ref"],
                                provider_payment,
                            )
                            if not recorded:
                                logger.error("Could not apply YooKassa renewal")
                        elif provider_payment.get("status") == "canceled":
                            canceled_user = await asyncio.to_thread(
                                database.cancel_yookassa_payment,
                                payment["payment_ref"],
                            )
                            if canceled_user is not None:
                                await notify_yookassa_renewal_failure(canceled_user)
                    except yookassa.YooKassaError as exc:
                        logger.warning(
                            "YooKassa renewal failed (HTTP %s)",
                            exc.status_code,
                        )
                        if exc.status_code == 400:
                            canceled_user = await asyncio.to_thread(
                                database.cancel_yookassa_payment,
                                payment["payment_ref"],
                            )
                            if canceled_user is not None:
                                await notify_yookassa_renewal_failure(canceled_user)
                    except ValueError:
                        logger.exception("Invalid YooKassa renewal state")
            except Exception:
                logger.exception("YooKassa renewal cycle failed")
        await asyncio.sleep(60 * 15)


async def ocr_draft_cleanup_loop():
    while True:
        try:
            await asyncio.to_thread(database.purge_expired_ocr_drafts)
        except sqlite3.Error:
            logger.warning("OCR draft cleanup deferred")
        await asyncio.sleep(15 * 60)


async def main():
    try:
        address_count = pickup_districts.address_index_count()
        logger.info("Pickup index %s: %d addresses", chat_ocr_preview.CHAT_OCR_VERSION, address_count)
    except (OSError, ValueError, KeyError, EOFError):
        logger.warning("Pickup index %s: unavailable", chat_ocr_preview.CHAT_OCR_VERSION)

    database.init_db()
    await asyncio.to_thread(database.process_order_xp)
    logger.info("База данных инициализирована")

    from mini_app import create_app

    app_runner = web.AppRunner(create_app(discard_order_drafts=_chat_ocr_sessions.discard_owner))
    await app_runner.setup()
    site = web.TCPSite(app_runner, "0.0.0.0", int(os.getenv("PORT", "8080")))
    await site.start()
    logger.info("Mini App server started")

    await bot.set_my_commands([
        BotCommand(command="start", description="Запустить MOVENTA"),
        BotCommand(command="app", description="Открыть Mini App"),
        BotCommand(command="help", description="Помощь"),
        BotCommand(command="terms", description="Условия подписки"),
        BotCommand(command="privacy", description="Мои данные и согласия"),
        BotCommand(command="support", description="Общая поддержка"),
        BotCommand(command="delete", description="Запрос на удаление данных"),
        BotCommand(command="ocr", description="Как подготовить скриншот заказа"),
        BotCommand(command="paysupport", description="Помощь с оплатой"),
    ])
    await bot.delete_webhook(drop_pending_updates=False)
    logger.info("Бот запущен!")
    reminder_task = asyncio.create_task(
        document_reminder_loop(), name="document-reminders"
    )
    notification_task = asyncio.create_task(
        notification_loop(), name="notifications"
    )
    renewal_task = asyncio.create_task(
        yookassa_renewal_loop(), name="yookassa-renewals"
    )
    cleanup_task = asyncio.create_task(ocr_draft_cleanup_loop(), name="ocr-draft-cleanup")
    try:
        await dp.start_polling(bot)
    finally:
        reminder_task.cancel()
        notification_task.cancel()
        renewal_task.cancel()
        cleanup_task.cancel()
        for task in (reminder_task, notification_task, renewal_task, cleanup_task):
            try:
                await task
            except asyncio.CancelledError:
                pass
        await app_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
