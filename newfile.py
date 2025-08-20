# -*- coding: utf-8 -*-
"""
Telegram bot (TeleBot) — исправленный файл.
Изменения по запросу пользователя:
 - Убрана лишняя проверка, блокировавшая создание второго заказа при наличии одного — теперь допускается до 5 активных/ожидающих заявок (MAX_ACTIVE_PENDING_PER_USER).
 - При запросе кода 1/кода 2 бот сохраняет отправленное пользователю сообщение и при получении ответа редактирует это сообщение:
     * После ввода кода 1: текст сообщения меняется на "Код 1 успешно введен, ожидайте последний код."
     * После ввода кода 2: текст сообщения меняется на "Код 2 успешно введен. Ожидайте перевод в работу."
 - Остальной функционал не тронут (как вы и просили).

Файл — полный рабочий код. Запустите как обычно.
"""
import sqlite3
import threading
import time
import uuid
import tempfile
import os
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List

import telebot
from telebot import types

# ========================= CONFIG ========================= #
BOT_TOKEN = '8391000498:AAEgK9XrTZ0blJLneLFjTfiOwjMRc1YvaRc'  # замените на свой токен
CHANNEL_ID_FOR_CHECK = -1002636190231
CHANNEL_INVITE_LINK = "https://t.me/madarawarend"
ADMIN_GROUP_ID = -1003091257162
MAIN_PHOTO_URL = 'https://postimg.cc/LJ9L29W4'
BRAND_TAG = "Madara Wa Rent | MTS"
OWNER_LINK = "t.me/UTICHA0"
DB_PATH = "bot_data.db"

# Максимум активных/ожидающих заявок на 1 пользователя
MAX_ACTIVE_PENDING_PER_USER = 5

TARIFFS = {
    "Безхолд - 5$": {"code": "bezhold", "amount": 5.0, "duration_sec": 30 * 60},
    "2 часа - 12$": {"code": "2h", "amount": 12.0, "duration_sec": 2 * 60 * 60},
}

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML")

# хранение таймеров по order_id
active_timers: Dict[str, threading.Timer] = {}
bot._reports = getattr(bot, '_reports', {})

# мапа для сохранения system-сообщений с кодами у пользователя (key: "{order_id}::code1"/"code2" -> (chat_id, message_id))
bot._user_code_msgs = getattr(bot, '_user_code_msgs', {})

# ========================= DATABASE ========================= #

def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        '''
        CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            balance REAL DEFAULT 0,
            subscribed INTEGER DEFAULT 0
        )
        '''
    )
    cur.execute(
        '''
        CREATE TABLE IF NOT EXISTS orders(
            order_id TEXT PRIMARY KEY,
            user_id INTEGER,
            phone TEXT,
            tariff TEXT,
            amount REAL,
            status TEXT,
            created_at TEXT,
            moved_to_work_at TEXT,
            finished_at TEXT,
            code1 TEXT,
            code2 TEXT
        )
        '''
    )
    cur.execute(
        '''
        CREATE TABLE IF NOT EXISTS transactions(
            tx_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            order_id TEXT,
            amount REAL,
            created_at TEXT
        )
        '''
    )
    # Таблица блокировок номеров
    cur.execute(
        '''
        CREATE TABLE IF NOT EXISTS blocks(
            phone TEXT PRIMARY KEY,
            created_at TEXT,
            unblock_at TEXT,
            reason TEXT
        )
        '''
    )
    conn.commit()
    conn.close()

init_db()

# ========================= DB HELPERS ========================= #

def db_conn():
    return sqlite3.connect(DB_PATH)

def user_ensure(user_id: int, username: Optional[str]):
    conn = db_conn(); cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO users(user_id, username) VALUES(?,?)", (user_id, username))
    cur.execute("UPDATE users SET username=? WHERE user_id=?", (username, user_id))
    conn.commit(); conn.close()

def user_update_balance(user_id: int, delta: float):
    conn = db_conn(); cur = conn.cursor()
    cur.execute("UPDATE users SET balance = COALESCE(balance,0)+? WHERE user_id?=?".replace('=?','=?'), (delta, user_id))
    # The above line keeps compatibility; next we commit
    conn.commit(); conn.close()

def user_get(user_id: int) -> Dict[str, Any]:
    conn = db_conn(); cur = conn.cursor()
    cur.execute("SELECT user_id, username, balance, subscribed FROM users WHERE user_id=?", (user_id,))
    row = cur.fetchone(); conn.close()
    if not row:
        return {"user_id": user_id, "username": None, "balance": 0.0, "subscribed": 0}
    return {"user_id": row[0], "username": row[1], "balance": row[2] or 0.0, "subscribed": bool(row[3])}

def order_create(user_id: int, phone: str, tariff: str) -> str:
    order_id = str(uuid.uuid4())[:8]
    amount = TARIFFS[tariff]["amount"]
    now = datetime.utcnow().isoformat()
    conn = db_conn(); cur = conn.cursor()
    cur.execute(
        "INSERT INTO orders(order_id, user_id, phone, tariff, amount, status, created_at) VALUES(?,?,?,?,?,?,?)",
        (order_id, user_id, phone, tariff, amount, 'pending', now),
    )
    conn.commit(); conn.close()
    return order_id

def order_set_moved(order_id: str):
    now = datetime.utcnow().isoformat()
    conn = db_conn(); cur = conn.cursor()
    cur.execute("UPDATE orders SET status=?, moved_to_work_at=? WHERE order_id=?)".replace('?)','?'), ('in_work', now, order_id))
    conn.commit(); conn.close()

def order_set_finished(order_id: str):
    now = datetime.utcnow().isoformat()
    conn = db_conn(); cur = conn.cursor()
    cur.execute("SELECT user_id, amount FROM orders WHERE order_id=?)".replace('?)','?'), (order_id,))
    row = cur.fetchone()
    if row:
        user_id, amount = row
        cur.execute("UPDATE orders SET status=?, finished_at=? WHERE order_id=?", ('success', now, order_id))
        cur.execute("INSERT INTO transactions(user_id, order_id, amount, created_at) VALUES(?,?,?,?)", (user_id, order_id, amount, now))
        cur.execute("UPDATE users SET balance = COALESCE(balance,0)+? WHERE user_id=?", (amount, user_id))
    conn.commit(); conn.close()

def order_set_canceled(order_id: str):
    now = datetime.utcnow().isoformat()
    conn = db_conn(); cur = conn.cursor()
    cur.execute("UPDATE orders SET status=?, finished_at=? WHERE order_id=?", ('canceled', now, order_id))
    conn.commit(); conn.close()

def order_update_codes(order_id: str, code1: Optional[str] = None, code2: Optional[str] = None):
    conn = db_conn(); cur = conn.cursor()
    if code1 is not None:
        cur.execute("UPDATE orders SET code1=? WHERE order_id=?", (code1, order_id))
    if code2 is not None:
        cur.execute("UPDATE orders SET code2=? WHERE order_id=?", (code2, order_id))
    conn.commit(); conn.close()

def order_by_id(order_id: str) -> Optional[Dict[str, Any]]:
    conn = db_conn(); cur = conn.cursor()
    cur.execute("SELECT order_id, user_id, phone, tariff, amount, status, created_at, moved_to_work_at, finished_at, code1, code2 FROM orders WHERE order_id=?", (order_id,))
    row = cur.fetchone(); conn.close()
    if not row:
        return None
    keys = ['order_id','user_id','phone','tariff','amount','status','created_at','moved_to_work_at','finished_at','code1','code2']
    return dict(zip(keys, row))

def find_active_order_by_user(user_id: int) -> Optional[Dict[str, Any]]:
    conn = db_conn(); cur = conn.cursor()
    cur.execute("SELECT order_id FROM orders WHERE user_id=? AND status IN ('in_work','pending') ORDER BY created_at DESC LIMIT 1", (user_id,))
    row = cur.fetchone(); conn.close()
    if not row:
        return None
    return order_by_id(row[0])

def count_active_or_pending(user_id: int) -> int:
    conn = db_conn(); cur = conn.cursor()
    cur.execute("SELECT COUNT(1) FROM orders WHERE user_id=? AND status IN ('in_work','pending')", (user_id,))
    r = cur.fetchone()[0]; conn.close(); return r

# ========================= NEW HELPERS: PHONE SEARCH, NORMALIZE & VALIDATE ========================= #

def normalize_phone_digits(phone: str) -> str:
    """Возвращает только цифры из номера."""
    if not phone:
        return ''
    return ''.join(ch for ch in phone if ch.isdigit())

def validate_and_format_phone(phone_input: str) -> Optional[str]:
    """
    Валидация и нормализация номера в формат +7XXXXXXXXXX.
    """
    digits = normalize_phone_digits(phone_input)
    if not digits:
        return None
    if len(digits) == 11 and digits[0] == '8':
        digits = '7' + digits[1:]
    if len(digits) == 11 and digits[0] == '7':
        return f'+{digits}'
    if len(digits) == 10:
        return f'+7{digits}'
    return None

def canonical_phone_plus7(phone: str) -> Optional[str]:
    return validate_and_format_phone(phone)

def find_orders_by_phone(phone: str) -> List[Dict[str, Any]]:
    tgt = canonical_phone_plus7(phone)
    if not tgt:
        tgt_digits = normalize_phone_digits(phone)
        if not tgt_digits:
            return []
    else:
        tgt_digits = normalize_phone_digits(tgt)
    conn = db_conn(); cur = conn.cursor()
    cur.execute("SELECT order_id, user_id, phone, tariff, amount, status, created_at, moved_to_work_at, finished_at, code1, code2 FROM orders WHERE phone IS NOT NULL")
    rows = cur.fetchall(); conn.close()
    res = []
    keys = ['order_id','user_id','phone','tariff','amount','status','created_at','moved_to_work_at','finished_at','code1','code2']
    for r in rows:
        d = dict(zip(keys, r))
        p_digits = normalize_phone_digits(d.get('phone',''))
        if not p_digits:
            continue
        if len(p_digits) == 10:
            p_digits = '7' + p_digits
        if len(p_digits) == 11 and p_digits[0] == '8':
            p_digits = '7' + p_digits[1:]
        if p_digits == tgt_digits:
            res.append(d)
    res.sort(key=lambda o: o.get('created_at') or '', reverse=True)
    return res

def find_latest_order_by_phone(phone: str) -> Optional[Dict[str, Any]]:
    lst = find_orders_by_phone(phone)
    return lst[0] if lst else None

# ========================= BLOCKS HELPERS ========================= #

def add_block_for_phone(phone: str, hours: int = 24, reason: str = '') -> bool:
    cp = canonical_phone_plus7(phone)
    if not cp:
        return False
    now = datetime.utcnow()
    unblock_at = (now + timedelta(hours=hours)).isoformat()
    conn = db_conn(); cur = conn.cursor()
    cur.execute("INSERT OR REPLACE INTO blocks(phone, created_at, unblock_at, reason) VALUES(?,?,?,?)", (cp, now.isoformat(), unblock_at, reason))
    conn.commit(); conn.close()
    return True

def is_phone_blocked(phone: str) -> Optional[Dict[str, Any]]:
    cp = canonical_phone_plus7(phone)
    if not cp:
        return None
    now = datetime.utcnow()
    conn = db_conn(); cur = conn.cursor()
    cur.execute("SELECT phone, created_at, unblock_at, reason FROM blocks WHERE phone=?", (cp,))
    row = cur.fetchone(); conn.close()
    if not row:
        return None
    phone_db, created_at, unblock_at, reason = row
    try:
        ua = datetime.fromisoformat(unblock_at)
    except Exception:
        return None
    if ua > now:
        return {'phone': phone_db, 'created_at': created_at, 'unblock_at': unblock_at, 'reason': reason}
    conn = db_conn(); cur = conn.cursor()
    cur.execute("DELETE FROM blocks WHERE phone=?", (cp,))
    conn.commit(); conn.close()
    return None

# ========================= UTIL: cancel_order_by_id ========================= #

def cancel_order_by_id(order_id: str, reason: str = 'Отменено администратором', notify_user: bool = True):
    order = order_by_id(order_id)
    if not order:
        return False
    if order_id in active_timers:
        try:
            active_timers[order_id].cancel()
        except Exception:
            pass
        active_timers.pop(order_id, None)
    order_set_canceled(order_id)
    if notify_user:
        try:
            bot.send_message(order['user_id'], f'❗ <b>Ваш номер был отменён оператором</b>\n\nПричина: {reason}\n\nЕсли это ошибка — свяжитесь с администратором.')
        except Exception:
            pass
    try:
        admin_msg_id = getattr(bot, '_admin_map', {}).get(order_id)
        if admin_msg_id:
            try:
                bot.edit_message_text(admin_card_text(order_by_id(order_id)) + f'\n<b>Отменено</b>\nПричина: {reason}', chat_id=ADMIN_GROUP_ID, message_id=admin_msg_id)
            except Exception:
                pass
    except Exception:
        pass
    return True

# ========================= UI HELPERS ========================= #

def kb_subscribe_check() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=1)
    kb.add(types.InlineKeyboardButton('🔗 Канал', url=CHANNEL_INVITE_LINK))
    kb.add(types.InlineKeyboardButton('🔍 Проверить', callback_data='check_sub'))
    return kb

def kb_main_menu() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton('📱 Сдать', callback_data='act_submit'))
    kb.add(types.InlineKeyboardButton('📈 Профиль', callback_data='act_profile'))
    return kb

def kb_tariffs() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=1)
    for t in TARIFFS.keys():
        kb.add(types.InlineKeyboardButton(t, callback_data=f"tariff::{t}"))
    kb.add(types.InlineKeyboardButton('<< Назад', callback_data='back_main'))
    return kb

def kb_confirm(phone: str, tariff: str) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton(f'📞 {phone}', callback_data='noop'))
    kb.add(types.InlineKeyboardButton(f'💸 {tariff}', callback_data='noop'))
    kb.add(types.InlineKeyboardButton('✅ Подтвердить', callback_data='confirm_order'))
    return kb

def kb_profile() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton('🚀 Вывести', callback_data='withdraw'))
    kb.add(types.InlineKeyboardButton('📝 Отчёт', callback_data='report'))
    kb.add(types.InlineKeyboardButton('<< Назад', callback_data='back_main'))
    return kb

def kb_admin_order(order_id: str) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton('Запросить код 1', callback_data=f'adm_code1::{order_id}'))
    kb.add(types.InlineKeyboardButton('Запросить код 2', callback_data=f'adm_code2::{order_id}'))
    kb.add(types.InlineKeyboardButton('Перевести в работу', callback_data=f'adm_work::{order_id}'))
    kb.add(types.InlineKeyboardButton('Пропустить', callback_data=f'adm_skip::{order_id}'))
    return kb

def kb_report_periods() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.add(types.InlineKeyboardButton('За сегодня', callback_data='report_today'))
    kb.add(types.InlineKeyboardButton('За неделю', callback_data='report_week'))
    kb.add(types.InlineKeyboardButton('За всё время', callback_data='report_all'))
    kb.add(types.InlineKeyboardButton('<< Назад', callback_data='back_profile'))
    return kb

def kb_report_pages(token: str, idx: int, total: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=3)
    if idx > 0:
        kb.add(types.InlineKeyboardButton('◀️', callback_data=f'report_page::{token}::{idx-1}'))
    else:
        kb.add(types.InlineKeyboardButton(' ', callback_data='noop'))
    kb.add(types.InlineKeyboardButton(f'{idx+1}/{total}', callback_data='noop'))
    if idx < total-1:
        kb.add(types.InlineKeyboardButton('▶️', callback_data=f'report_page::{token}::{idx+1}'))
    else:
        kb.add(types.InlineKeyboardButton(' ', callback_data='noop'))
    kb.add(types.InlineKeyboardButton('<< Назад', callback_data='back_profile'))
    return kb

def kb_history_pages(token: str, idx: int, total: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    row = []
    if idx > 0:
        row.append(types.InlineKeyboardButton('◀️', callback_data=f'history_page::{token}::{idx-1}'))
    else:
        row.append(types.InlineKeyboardButton(' ', callback_data='noop'))
    row.append(types.InlineKeyboardButton(f'{idx+1}/{total}', callback_data='noop'))
    if idx < total-1:
        row.append(types.InlineKeyboardButton('▶️', callback_data=f'history_page::{token}::{idx+1}'))
    else:
        row.append(types.InlineKeyboardButton(' ', callback_data='noop'))
    kb.row(*row)
    kb.add(types.InlineKeyboardButton('📥 Скачать файл', callback_data=f'history_file::{token}'))
    return kb

# ========================= TEXTS ========================= #

def text_subscribe_prompt() -> str:
    return '❗️<b>Перед использованием бота подпишитесь на канал</b>'

def text_subscribe_success() -> str:
    return '✅ <b>Вы успешно подписались на канал</b>\n\n<blockquote>➕ Пропишите команду /start заново</blockquote>'

def caption_main_menu() -> str:
    return (
        '👋 <b>Добро пожаловать в</b> <code>' + BRAND_TAG + '</code>\n\n'
        '[•] 🔗 Наш канал — <a href="' + CHANNEL_INVITE_LINK + '">ссылка</a>\n'
        '[•] 👤 Владелец — <a href="https://' + OWNER_LINK + '">ссылка</a>'
    )

def caption_tariff_select() -> str:
    return '⚙️ <b>Выберите тариф для сдачи — MTS</b>'

def caption_ask_phone() -> str:
    return '📞 <b>Введите свой номер телефона (формат: +7XXXXXXXXXX или 8XXXXXXXXXX или 10-значный)</b>\n\n<b>Пример:</b> +79919074171'

def caption_confirm() -> str:
    return '❗ <b>Проверьте данные, если всё верно — подтвердите</b>'

def caption_profile_text(user: Dict[str, Any]) -> str:
    return (
        '📈 <b>Ваша статистика</b>\n\n'
        '<b>Номер в холде</b>\n'
        '└ <code>' + str(count_active_or_pending(user['user_id'])) + '</code>\n\n'
        '<b>Баланс -</b> <code>{:.2f}</code>'.format(user.get('balance',0.0))
    )

def admin_card_text(order: Dict[str, Any]) -> str:
    usr = user_get(order['user_id'])
    uname = usr.get('username') or '—'
    base = (
        '👤 <b>Пользователь</b> <code>{} | @{}</code>\n\n'.format(order['user_id'], uname)
        + '📞 <b>Номер -</b> <code>{}</code>\n'.format(order['phone'])
        + '💸 <b>Тариф -</b> <code>{}</code> | MTS\n'.format(order['tariff'])
    )
    if order.get('code1'):
        base += '\n🔔 Код 1 - <code>{}</code>\n'.format(order['code1'])
    if order.get('code2'):
        base += '\n🔔 Код 2 - <code>{}</code>\n'.format(order['code2'])
    base += '\n<b>Статус</b>: <code>{}</code>'.format(order['status'])
    return base

# ========================= SUBSCRIPTION CHECK ========================= #

def is_subscribed(user_id: int) -> bool:
    try:
        cm = bot.get_chat_member(CHANNEL_ID_FOR_CHECK, user_id)
        return cm.status in ('creator', 'administrator', 'member')
    except Exception:
        return False

# ========================= HANDLERS ========================= #

@bot.message_handler(commands=['start'])
def cmd_start(message: types.Message):
    user_ensure(message.from_user.id, getattr(message.from_user, 'username', None))
    subscribed = is_subscribed(message.from_user.id)
    conn = db_conn(); cur = conn.cursor()
    cur.execute("UPDATE users SET subscribed=? WHERE user_id=?", (1 if subscribed else 0, message.from_user.id))
    conn.commit(); conn.close()

    bot._last_menu = getattr(bot, '_last_menu', {})
    bot._user_state = getattr(bot, '_user_state', {})

    if not subscribed:
        sent = bot.send_message(message.chat.id, text_subscribe_prompt(), reply_markup=kb_subscribe_check())
        bot._last_menu[message.from_user.id] = (sent.chat.id, sent.message_id)
        return

    caption = caption_main_menu()
    sent = bot.send_photo(message.chat.id, MAIN_PHOTO_URL, caption=caption, reply_markup=kb_main_menu())
    bot._last_menu[message.from_user.id] = (sent.chat.id, sent.message_id)
    bot._user_state[message.from_user.id] = {'state':'idle'}

@bot.callback_query_handler(func=lambda c: c.data == 'check_sub')
def cb_check_sub(call: types.CallbackQuery):
    subscribed = is_subscribed(call.from_user.id)
    conn = db_conn(); cur = conn.cursor()
    cur.execute("UPDATE users SET subscribed=? WHERE user_id=?", (1 if subscribed else 0, call.from_user.id))
    conn.commit(); conn.close()
    last = getattr(bot, '_last_menu', {}).get(call.from_user.id, (call.message.chat.id, call.message.message_id))
    try:
        if not subscribed:
            bot.edit_message_text(text_subscribe_prompt(), chat_id=last[0], message_id=last[1], reply_markup=kb_subscribe_check())
        else:
            bot.edit_message_text(text_subscribe_success(), chat_id=last[0], message_id=last[1])
    except Exception:
        pass

@bot.callback_query_handler(func=lambda c: c.data == 'act_submit')
def cb_act_submit(call: types.CallbackQuery):
    bot._last_menu = getattr(bot, '_last_menu', {})
    last = bot._last_menu.get(call.from_user.id, (call.message.chat.id, call.message.message_id))
    try:
        bot.edit_message_caption(chat_id=last[0], message_id=last[1], caption=caption_tariff_select(), reply_markup=kb_tariffs())
        bot._user_state[call.from_user.id] = {'state':'await_tariff'}
    except Exception:
        pass

@bot.callback_query_handler(func=lambda c: c.data.startswith('tariff::'))
def cb_tariff_select(call: types.CallbackQuery):
    _, tariff = call.data.split('::',1)
    bot._user_state[call.from_user.id] = {'state': 'await_phone', 'tariff': tariff}
    last = getattr(bot, '_last_menu', {}).get(call.from_user.id, (call.message.chat.id, call.message.message_id))
    try:
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton(f'📱 Тариф - {tariff}', callback_data='noop'))
        kb.add(types.InlineKeyboardButton('<< Назад', callback_data='back_main'))
        bot.edit_message_caption(chat_id=last[0], message_id=last[1], caption=caption_ask_phone(), reply_markup=kb)
    except Exception:
        pass

@bot.callback_query_handler(func=lambda c: c.data == 'act_profile')
def cb_profile(call: types.CallbackQuery):
    user_ensure(call.from_user.id, getattr(call.from_user,'username',None))
    user = user_get(call.from_user.id)
    last = getattr(bot, '_last_menu', {}).get(call.from_user.id, (call.message.chat.id, call.message.message_id))
    try:
        bot.edit_message_caption(chat_id=last[0], message_id=last[1], caption=caption_profile_text(user), reply_markup=kb_profile())
    except Exception:
        pass

@bot.callback_query_handler(func=lambda c: c.data in ('back_main','back_profile'))
def cb_back_main(call: types.CallbackQuery):
    user = user_get(call.from_user.id)
    last = getattr(bot, '_last_menu', {}).get(call.from_user.id, (call.message.chat.id, call.message.message_id))
    try:
        bot.edit_message_caption(chat_id=last[0], message_id=last[1], caption=caption_main_menu(), reply_markup=kb_main_menu())
        bot._user_state[call.from_user.id] = {'state':'idle'}
    except Exception:
        pass

@bot.callback_query_handler(func=lambda c: c.data == 'confirm_order')
def cb_confirm_order(call: types.CallbackQuery):
    st = getattr(bot, '_user_state', {}).get(call.from_user.id, {})
    phone = st.get('phone')
    tariff = st.get('tariff')
    if not phone or not tariff:
        try:
            bot.answer_callback_query(call.id, 'Нет данных — сначала выберите тариф и введите номер')
        except Exception:
            pass
        return

    # Проверка блоков по номеру:
    blocked = is_phone_blocked(phone)
    if blocked:
        try:
            bot.answer_callback_query(call.id, 'Номер временно заблокирован (администратором).')
            bot.send_message(call.from_user.id, f'❗ Ваш номер {phone} заблокирован до {blocked["unblock_at"]}.\nПричина: {blocked.get("reason","не указана")}')
        except Exception:
            pass
        bot._user_state[call.from_user.id] = {'state':'idle'}
        return

    # проверим ограничение по количеству активных/ожидающих (MAX_ACTIVE_PENDING_PER_USER)
    cur_count = count_active_or_pending(call.from_user.id)
    if cur_count >= MAX_ACTIVE_PENDING_PER_USER:
        try:
            bot.answer_callback_query(call.id, 'Достигнут лимит')
        except Exception:
            pass
        try:
            bot.send_message(call.from_user.id, f'❗ У вас уже {MAX_ACTIVE_PENDING_PER_USER} активных/ожидающих номеров — сначала дождитесь завершения одного.')
        except Exception:
            pass
        bot._user_state[call.from_user.id] = {'state':'idle'}
        return

    # Убрана проверка наличия единственного "последнего" заказа — теперь разрешено иметь несколько заказов до лимита.

    order_id = order_create(call.from_user.id, phone, tariff)
    order = order_by_id(order_id)
    sent = bot.send_message(ADMIN_GROUP_ID, admin_card_text(order), reply_markup=kb_admin_order(order_id))
    bot._admin_map = getattr(bot, '_admin_map', {})
    bot._admin_map[order_id] = sent.message_id
    last = getattr(bot, '_last_menu', {}).get(call.from_user.id, (call.message.chat.id, call.message.message_id))
    try:
        bot.edit_message_caption(chat_id=last[0], message_id=last[1], caption='✅ <b>Номер добавлен в очередь</b>', reply_markup=types.InlineKeyboardMarkup().add(types.InlineKeyboardButton('<< Назад', callback_data='back_main')))
    except Exception:
        pass
    bot._user_state[call.from_user.id] = {'state':'idle'}
    try:
        bot.answer_callback_query(call.id, 'Заявка создана')
    except Exception:
        pass

# ========================= /cancel (PHONE first, then user_id) ========================= #
@bot.message_handler(func=lambda m: isinstance(m.text, str) and m.text.split()[0].startswith('/cancel'))
def cmd_cancel_admin(message: types.Message):
    if message.chat.id != ADMIN_GROUP_ID:
        try:
            cm = bot.get_chat_member(ADMIN_GROUP_ID, message.from_user.id)
            if cm.status not in ('creator', 'administrator'):
                try:
                    bot.reply_to(message, 'Доступ запрещён: только администраторы могут использовать эту команду')
                except Exception:
                    pass
                return
        except Exception:
            try:
                bot.reply_to(message, 'Не удалось проверить права администратора в группе')
            except Exception:
                pass
            return

    parts = message.text.strip().split()
    if len(parts) < 2:
        try:
            bot.reply_to(message, 'Использование: /cancel <order_id | user_id | phone>')
        except Exception:
            pass
        return

    key = parts[1].strip()

    order = order_by_id(key)
    if order:
        cancel_order_by_id(order['order_id'], reason='Отмена по /cancel (order_id)')
        try:
            bot.reply_to(message, f'Заказ {order["order_id"]} отменён (по order_id)')
        except Exception:
            pass
        return

    digits = normalize_phone_digits(key)
    if digits and len(digits) in (10,11):
        o = find_latest_order_by_phone(key)
        if not o:
            try:
                bot.reply_to(message, 'Заказы по этому номеру не найдены')
            except Exception:
                pass
            return
        cancel_order_by_id(o['order_id'], reason='Отмена по /cancel (номер)')
        try:
            bot.reply_to(message, f'Заказ с номером {o.get("phone")} отменён (ID {o.get("order_id")})')
        except Exception:
            pass
        return

    try:
        uid = int(key)
    except Exception:
        uid = None

    if uid is not None:
        a = find_active_order_by_user(uid)
        if a:
            cancel_order_by_id(a['order_id'], reason='Отмена по /cancel (user_id)')
            try:
                bot.reply_to(message, f'Холд пользователя {uid} отменён (заказ {a["order_id"]})')
            except Exception:
                pass
            return
        else:
            try:
                bot.reply_to(message, 'Активный холд не найден для данного user_id')
            except Exception:
                pass
            return

    try:
        bot.reply_to(message, 'Не найден ни order_id, ни user_id, ни валидный номер телефона')
    except Exception:
        pass

# ========================= TEXT HANDLER ========================= #
@bot.message_handler(func=lambda m: isinstance(m.text, str) and (not m.text.split()[0].startswith('/cancel')) and m.chat.id != ADMIN_GROUP_ID, content_types=['text'])
def on_text(message: types.Message):
    bot._user_state = getattr(bot, '_user_state', {})
    st = bot._user_state.get(message.from_user.id, {'state':'idle'})

    if st.get('state') == 'await_phone':
        phone_input = message.text.strip()
        formatted = validate_and_format_phone(phone_input)
        if not formatted:
            try:
                bot.delete_message(message.chat.id, message.message_id)
            except Exception:
                pass
            try:
                bot.send_message(message.chat.id, '❌ Неверный формат номера. Допустимые форматы:\n'
                                                '• +7XXXXXXXXXX\n'
                                                '• 8XXXXXXXXXX (заменяется на +7xxxxxxxxxx)\n'
                                                '• XXXXXXXXXX (10 цифр, добавим +7)\n\n'
                                                'Пример корректного номера: +79919074171\n\nПожалуйста, введите номер ещё раз.')
            except Exception:
                pass
            return

        blocked = is_phone_blocked(formatted)
        if blocked:
            try:
                bot.delete_message(message.chat.id, message.message_id)
            except Exception:
                pass
            try:
                bot.send_message(message.chat.id, f'❗ Номер {formatted} временно заблокирован до {blocked["unblock_at"]}.\nПричина: {blocked.get("reason","не указана")}')
            except Exception:
                pass
            bot._user_state[message.from_user.id] = {'state':'idle'}
            return

        cur_count = count_active_or_pending(message.from_user.id)
        if cur_count >= MAX_ACTIVE_PENDING_PER_USER:
            try:
                bot.delete_message(message.chat.id, message.message_id)
            except Exception:
                pass
            try:
                bot.send_message(message.chat.id, f'❗ У вас уже {MAX_ACTIVE_PENDING_PER_USER} активных/ожидающих номеров — сначала дождитесь завершения одного.')
            except Exception:
                pass
            bot._user_state[message.from_user.id] = {'state':'idle'}
            return

        bot._user_state[message.from_user.id]['phone'] = formatted
        try:
            bot.delete_message(message.chat.id, message.message_id)
        except Exception:
            pass
        last = getattr(bot, '_last_menu', {}).get(message.from_user.id, (message.chat.id, message.message_id))
        try:
            bot.edit_message_caption(chat_id=last[0], message_id=last[1], caption=caption_confirm(), reply_markup=kb_confirm(formatted, st['tariff']))
        except Exception:
            try:
                bot.send_message(message.chat.id, caption_confirm(), reply_markup=kb_confirm(formatted, st['tariff']))
            except Exception:
                pass
        return

    if st.get('state') in ('await_code1','await_code2'):
        order_id = st.get('order_id')
        if not order_id:
            bot._user_state[message.from_user.id] = {'state':'idle'}
            return
        code = message.text.strip()
        if st.get('state') == 'await_code1':
            order_update_codes(order_id, code1=code)
            # редактируем системное сообщение, которое изначально было отправлено пользователю при запросе кода
            key = f"{order_id}::code1"
            loc = bot._user_code_msgs.get(key)
            if loc:
                try:
                    bot.edit_message_text('✅ <b>Код 1 успешно введен, ожидайте последний код.</b>', chat_id=loc[0], message_id=loc[1])
                except Exception:
                    pass
                bot._user_code_msgs.pop(key, None)
        else:
            order_update_codes(order_id, code2=code)
            key = f"{order_id}::code2"
            loc = bot._user_code_msgs.get(key)
            if loc:
                try:
                    bot.edit_message_text('✅ <b>Код 2 успешно введен. Ожидайте перевод в работу.</b>', chat_id=loc[0], message_id=loc[1])
                except Exception:
                    pass
                bot._user_code_msgs.pop(key, None)

        try:
            bot.edit_message_text(admin_card_text(order_by_id(order_id)), chat_id=ADMIN_GROUP_ID, message_id=bot._admin_map.get(order_id), reply_markup=kb_admin_order(order_id))
        except Exception:
            pass
        try:
            bot.delete_message(message.chat.id, message.message_id)
        except Exception:
            pass
        bot._user_state[message.from_user.id] = {'state':'idle'}
        return

    if st.get('state') == 'await_withdraw':
        details = message.text.strip()
        user = user_get(message.from_user.id)
        amount = st.get('withdraw_amount', 0)
        if amount <= 0 or user.get('balance',0) < amount:
            bot.send_message(message.chat.id, '❗ Недостаточно средств')
            bot._user_state[message.from_user.id] = {'state':'idle'}
            return
        user_update_balance(message.from_user.id, -amount)
        now = datetime.utcnow().isoformat()
        conn = db_conn(); cur = conn.cursor()
        cur.execute("INSERT INTO transactions(user_id, order_id, amount, created_at) VALUES(?,?,?,?)", (message.from_user.id, None, -amount, now))
        conn.commit(); conn.close()
        bot.send_message(ADMIN_GROUP_ID, '<b>Заявка на вывод</b>\n\n<b>Счёт</b>\n└ <code>{}</code>\n\n<b>Сумма</b>\n└ <code>{}</code>'.format(details, amount))
        bot.send_message(message.chat.id, '✅ Заявка на вывод отправлена')
        bot._user_state[message.from_user.id] = {'state':'idle'}
        return

# ========================= WITHDRAW CALLBACK ========================= #

@bot.callback_query_handler(func=lambda c: c.data == 'withdraw')
def cb_withdraw(call: types.CallbackQuery):
    user = user_get(call.from_user.id)
    balance = user.get('balance', 0.0)
    if balance < 10:
        try:
            bot.answer_callback_query(call.id, 'Минимальная сумма для вывода 10')
        except Exception:
            pass
        return
    bot.send_message(call.from_user.id, f'💰 <b>Баланс:</b> <code>{balance:.2f}$</code>\n\n📝 <b>Введите реквизиты для вывода:</b>')
    bot._user_state[call.from_user.id] = {'state': 'await_withdraw', 'withdraw_amount': balance}

# ========================= ADMIN CALLBACKS ========================= #

@bot.callback_query_handler(func=lambda c: c.message and c.message.chat.id == ADMIN_GROUP_ID and c.data.startswith('adm_'))
def cb_admin_actions(call: types.CallbackQuery):
    action, order_id = call.data.split('::',1)
    order = order_by_id(order_id)
    if not order:
        try:
            bot.answer_callback_query(call.id, 'Заказ не найден')
        except Exception:
            pass
        return

    if action == 'adm_code1':
        order_update_codes(order_id, code1='запрошен')
        try:
            bot.edit_message_text(admin_card_text(order_by_id(order_id)), chat_id=ADMIN_GROUP_ID, message_id=bot._admin_map.get(order_id), reply_markup=kb_admin_order(order_id))
        except Exception:
            pass
        # отправляем пользователю уведомление и сохраняем это сообщение, чтобы потом его редактировать после ввода кода
        try:
            sent_user_msg = bot.send_message(order['user_id'], '🚀 На ваш номер телефона отправлен код 1\n\nНапишите данный код из смс\n\n📞 Проверьте что у вас включены звонки и SMS')
            bot._user_code_msgs[f"{order_id}::code1"] = (sent_user_msg.chat.id, sent_user_msg.message_id)
        except Exception:
            # если не получилось отправить — продолжаем, просто не будем редактировать
            pass
        bot._user_state[order['user_id']] = {'state':'await_code1', 'order_id': order_id}
        try:
            bot.answer_callback_query(call.id, 'Запрошен код 1')
        except Exception:
            pass
        return

    if action == 'adm_code2':
        current = order_by_id(order_id)
        if not current.get('code1') or current.get('code1') == 'запрошен':
            try:
                bot.answer_callback_query(call.id, 'Сначала получите и введите код 1')
            except Exception:
                pass
            return
        order_update_codes(order_id, code2='запрошен')
        try:
            bot.edit_message_text(admin_card_text(order_by_id(order_id)), chat_id=ADMIN_GROUP_ID, message_id=bot._admin_map.get(order_id), reply_markup=kb_admin_order(order_id))
        except Exception:
            pass
        try:
            sent_user_msg = bot.send_message(order['user_id'], '🚀 На ваш номер телефона отправлен код 2\n\nНапишите данный код из смс\n\n📞 Проверьте что у вас включены звонки и SMS')
            bot._user_code_msgs[f"{order_id}::code2"] = (sent_user_msg.chat.id, sent_user_msg.message_id)
        except Exception:
            pass
        bot._user_state[order['user_id']] = {'state':'await_code2', 'order_id': order_id}
        try:
            bot.answer_callback_query(call.id, 'Запрошен код 2')
        except Exception:
            pass
        return

    if action == 'adm_skip':
        reason = 'Номер был пропущен администратором — возможно не подключены услуги звонки/МТС'
        cancel_order_by_id(order_id, reason=reason)
        try:
            bot.answer_callback_query(call.id, 'Номер пропущен и отменён')
        except Exception:
            pass
        return

    if action == 'adm_work':
        current = order_by_id(order_id)
        c1 = current.get('code1')
        c2 = current.get('code2')
        if not c1 or not c2 or c1 == 'запрошен' or c2 == 'запрошен':
            try:
                bot.answer_callback_query(call.id, 'Нужны оба кода (введите код 1 и код 2) перед переводом в работу')
            except Exception:
                pass
            return
        order_set_moved(order_id)
        try:
            bot.edit_message_text(admin_card_text(order_by_id(order_id)), chat_id=ADMIN_GROUP_ID, message_id=bot._admin_map.get(order_id))
        except Exception:
            pass
        bot.send_message(order['user_id'], '🚀 <b>Переведен в работу</b>\n\n📞 <b>Номер</b>\n└ <code>{}</code>\n\n📱 <b>Тариф</b>\n└ <code>{}</code>'.format(order['phone'], order['tariff']))
        duration = TARIFFS[order['tariff']]['duration_sec']
        def on_hold_success(oid=order_id):
            o = order_by_id(oid)
            if not o or o.get('status') != 'in_work':
                return
            order_set_finished(oid)
            o2 = order_by_id(oid)
            try:
                bot.send_message(o2['user_id'], '✅ <b>Успешный холд | MTS</b>\n\n<b>Ваш номер</b>\n└  <code>{}</code>\n\n<b>Зачислено</b> <code>{}</code>'.format(o2['phone'], o2['amount']))
            except Exception:
                pass
            active_timers.pop(oid, None)
        t = threading.Timer(duration, on_hold_success)
        active_timers[order_id] = t
        t.start()
        try:
            bot.answer_callback_query(call.id, 'Переведено в работу')
        except Exception:
            pass
        return

# ========================= REPORTS & HISTORY (pagination) ========================= #

def format_duration(sec: int) -> str:
    if sec < 60:
        return '{}s'.format(sec)
    m, s = divmod(sec, 60)
    if m < 60:
        return '{}m {}s'.format(m, s)
    h, m = divmod(m, 60)
    return '{}h {}m'.format(h, m)

def build_report_pages(uid: int, period: str, per_page: int = 5) -> (str, list):
    conn = db_conn(); cur = conn.cursor()
    now = datetime.utcnow()
    if period == 'today':
        start = datetime(now.year, now.month, now.day).isoformat()
        cur.execute("SELECT order_id, phone, tariff, amount, status, created_at, moved_to_work_at, finished_at FROM orders WHERE user_id=? AND created_at>=? ORDER BY created_at DESC", (uid, start))
    elif period == 'week':
        start = (now - timedelta(days=7)).isoformat()
        cur.execute("SELECT order_id, phone, tariff, amount, status, created_at, moved_to_work_at, finished_at FROM orders WHERE user_id=? AND created_at>=? ORDER BY created_at DESC", (uid, start))
    else:
        cur.execute("SELECT order_id, phone, tariff, amount, status, created_at, moved_to_work_at, finished_at FROM orders WHERE user_id=? ORDER BY created_at DESC", (uid,))
    rows = cur.fetchall(); conn.close()
    if not rows:
        return 'Данных нет', []
    pieces = []
    for r in rows:
        order_id, phone, tariff, amount, status, created_at, moved, finished = r
        dur = '-'
        if moved:
            try:
                moved_dt = datetime.fromisoformat(moved)
                if finished:
                    finished_dt = datetime.fromisoformat(finished)
                    dur_seconds = int((finished_dt - moved_dt).total_seconds())
                    dur = format_duration(dur_seconds)
                else:
                    dur_seconds = int((datetime.utcnow() - moved_dt).total_seconds())
                    dur = format_duration(dur_seconds) + ' (в работе)'
            except Exception:
                dur = '-'
        earned = '{:.2f}'.format(amount) if status == 'success' else '0'
        pieces.append('ID: {}\nДата: {}\nНомер: {}\nТариф: {}\nСтатус: {}\nДлительность: {}\nЗачислено: {}\n——'.format(order_id, created_at, phone, tariff, status, dur, earned))
    pages = [ '\n'.join(pieces[i:i+per_page]) for i in range(0, len(pieces), per_page) ]
    return None, pages

@bot.callback_query_handler(func=lambda c: c.data == 'report')
def cb_report_start(call: types.CallbackQuery):
    last = getattr(bot, '_last_menu', {}).get(call.from_user.id, (call.message.chat.id, call.message.message_id))
    try:
        bot.edit_message_caption(chat_id=last[0], message_id=last[1], caption='<b>Выберите день для просмотра</b>', reply_markup=kb_report_periods())
    except Exception:
        pass

@bot.callback_query_handler(func=lambda c: c.data.startswith('report_'))
def cb_report_period(call: types.CallbackQuery):
    period = call.data.split('_',1)[1]
    uid = call.from_user.id
    empty_text, pages = build_report_pages(uid, period)
    last = getattr(bot, '_last_menu', {}).get(uid, (call.message.chat.id, call.message.message_id))
    if pages == []:
        try:
            bot.edit_message_caption(chat_id=last[0], message_id=last[1], caption='Номера не найдены', reply_markup=kb_report_periods())
        except Exception:
            try:
                bot.send_message(uid, 'Номера не найдены', reply_markup=kb_report_periods())
            except Exception:
                pass
        try:
            bot.answer_callback_query(call.id, 'Данных нет')
        except Exception:
            pass
        return
    token = str(uuid.uuid4())[:8]
    bot._reports[token] = {'user_id': uid, 'pages': pages}
    try:
        bot.edit_message_caption(chat_id=last[0], message_id=last[1], caption=pages[0], reply_markup=kb_report_pages(token, 0, len(pages)))
    except Exception:
        bot.send_message(uid, pages[0], reply_markup=kb_report_pages(token, 0, len(pages)))
    try:
        bot.answer_callback_query(call.id, 'Отчёт сформирован')
    except Exception:
        pass

@bot.callback_query_handler(func=lambda c: c.data.startswith('report_page::'))
def cb_report_page(call: types.CallbackQuery):
    try:
        _prefix, token, idx_s = call.data.split('::')
        idx = int(idx_s)
    except Exception:
        try:
            bot.answer_callback_query(call.id, 'Ошибка')
        except Exception:
            pass
        return
    rep = bot._reports.get(token)
    if not rep or rep.get('user_id') != call.from_user.id:
        try:
            bot.answer_callback_query(call.id, 'Отчёт не найден или вы не владелец')
        except Exception:
            pass
        return
    pages = rep['pages']
    total = len(pages)
    if idx < 0 or idx >= total:
        try:
            bot.answer_callback_query(call.id, 'Страница не найдена')
        except Exception:
            pass
        return
    last = getattr(bot, '_last_menu', {}).get(call.from_user.id, (call.message.chat.id, call.message.message_id))
    try:
        bot.edit_message_caption(chat_id=last[0], message_id=last[1], caption=pages[idx], reply_markup=kb_report_pages(token, idx, total))
    except Exception:
        try:
            bot.edit_message_text(pages[idx], chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=kb_report_pages(token, idx, total))
        except Exception:
            pass
    try:
        bot.answer_callback_query(call.id, '')
    except Exception:
        pass

# ========================= HISTORY (admins) ========================= #

def build_history_pages_for_orders(orders: List[Dict[str, Any]], per_page: int = 5) -> List[str]:
    if not orders:
        return []
    pieces = []
    for o in orders:
        dur = '-'
        moved = o.get('moved_to_work_at')
        finished = o.get('finished_at')
        if moved:
            try:
                moved_dt = datetime.fromisoformat(moved)
                if finished:
                    finished_dt = datetime.fromisoformat(finished)
                    dur_seconds = int((finished_dt - moved_dt).total_seconds())
                    dur = format_duration(dur_seconds)
                else:
                    dur_seconds = int((datetime.utcnow() - moved_dt).total_seconds())
                    dur = format_duration(dur_seconds) + ' (в работе)'
            except Exception:
                dur = '-'
        earned = '{:.2f}'.format(o.get('amount', 0.0)) if o.get('status') == 'success' else '0'
        pieces.append('ID: {}\nДата: {}\nНомер: {}\nТариф: {}\nСтатус: {}\nДлительность: {}\nКод1: {}\nКод2: {}\nЗачислено: {}\n——'.format(
            o.get('order_id'), o.get('created_at'), o.get('phone'), o.get('tariff'), o.get('status'),
            dur, o.get('code1') or '-', o.get('code2') or '-', earned
        ))
    pages = [ '\n'.join(pieces[i:i+per_page]) for i in range(0, len(pieces), per_page) ]
    return pages

@bot.message_handler(commands=['history'])
def cmd_history_admin(message: types.Message):
    if message.chat.id != ADMIN_GROUP_ID:
        try:
            cm = bot.get_chat_member(ADMIN_GROUP_ID, message.from_user.id)
            if cm.status not in ('creator', 'administrator'):
                try:
                    bot.reply_to(message, 'Доступ запрещён: только администраторы могут использовать /history')
                except Exception:
                    pass
                return
        except Exception:
            try:
                bot.reply_to(message, 'Не удалось проверить права администратора в группе')
            except Exception:
                pass
            return

    parts = message.text.strip().split(maxsplit=1)
    if len(parts) < 2:
        try:
            bot.reply_to(message, 'Использование: /history <номер> (например /history +79919074171)')
        except Exception:
            pass
        return
    phone = parts[1].strip()
    orders = find_orders_by_phone(phone)
    if not orders:
        try:
            bot.reply_to(message, 'Заказы по этому номеру не найдены')
        except Exception:
            pass
        return

    pages = build_history_pages_for_orders(orders)
    token = str(uuid.uuid4())[:8]
    bot._history_reports = getattr(bot, '_history_reports', {})
    bot._history_reports[token] = {'orders': orders, 'pages': pages, 'requester': message.from_user.id}

    try:
        bot.reply_to(message, pages[0], reply_markup=kb_history_pages(token, 0, len(pages)))
    except Exception:
        try:
            bot.send_message(message.chat.id, pages[0], reply_markup=kb_history_pages(token, 0, len(pages)))
        except Exception:
            pass

@bot.callback_query_handler(func=lambda c: c.data.startswith('history_page::') or c.data.startswith('history_file::'))
def cb_history_page_or_file(call: types.CallbackQuery):
    data = call.data
    if data.startswith('history_page::'):
        try:
            _p, token, idx_s = data.split('::')
            idx = int(idx_s)
        except Exception:
            try:
                bot.answer_callback_query(call.id, 'Ошибка')
            except Exception:
                pass
            return
        rep = getattr(bot, '_history_reports', {}).get(token)
        if not rep or rep.get('requester') != call.from_user.id:
            try:
                bot.answer_callback_query(call.id, 'Отчёт не найден или вы не владелец')
            except Exception:
                pass
            return
        pages = rep['pages']
        total = len(pages)
        if idx < 0 or idx >= total:
            try:
                bot.answer_callback_query(call.id, 'Страница не найдена')
            except Exception:
                pass
            return
        try:
            bot.edit_message_text(pages[idx], chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=kb_history_pages(token, idx, total))
        except Exception:
            try:
                bot.answer_callback_query(call.id, '')
            except Exception:
                pass
        try:
            bot.answer_callback_query(call.id, '')
        except Exception:
            pass
        return

    if data.startswith('history_file::'):
        try:
            _p, token = data.split('::',1)
        except Exception:
            try:
                bot.answer_callback_query(call.id, 'Ошибка')
            except Exception:
                pass
            return
        rep = getattr(bot, '_history_reports', {}).get(token)
        if not rep or rep.get('requester') != call.from_user.id:
            try:
                bot.answer_callback_query(call.id, 'Отчёт не найден или вы не владелец')
            except Exception:
                pass
            return
        orders = rep['orders']
        try:
            fd, path = tempfile.mkstemp(prefix='history_', suffix='.txt')
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                for o in orders:
                    f.write('ID: {}\nДата: {}\nНомер: {}\nТариф: {}\nСтатус: {}\nКод1: {}\nКод2: {}\nСумма: {}\n\n'.format(
                            o.get('order_id'), o.get('created_at'), o.get('phone'), o.get('tariff'),
                            o.get('status'), o.get('code1') or '-', o.get('code2') or '-', o.get('amount')
                        ))
            bot.send_document(call.from_user.id, open(path, 'rb'))
            try:
                bot.answer_callback_query(call.id, 'Файл отправлен в личные сообщения')
            except Exception:
                pass
        except Exception:
            try:
                bot.answer_callback_query(call.id, 'Ошибка при создании файла')
            except Exception:
                pass
        finally:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except Exception:
                pass
        return

@bot.callback_query_handler(func=lambda c: c.data == 'noop')
def cb_noop(call: types.CallbackQuery):
    try:
        bot.answer_callback_query(call.id, '')
    except Exception:
        pass

# ========================= ADMIN /block command ========================= #
@bot.message_handler(commands=['block'])
def cmd_block_admin(message: types.Message):
    if message.chat.id != ADMIN_GROUP_ID:
        try:
            cm = bot.get_chat_member(ADMIN_GROUP_ID, message.from_user.id)
            if cm.status not in ('creator', 'administrator'):
                try:
                    bot.reply_to(message, 'Доступ запрещён: только администраторы могут использовать /block')
                except Exception:
                    pass
                return
        except Exception:
            try:
                bot.reply_to(message, 'Не удалось проверить права администратора в группе')
            except Exception:
                pass
            return

    parts = message.text.strip().split(maxsplit=2)
    if len(parts) < 2:
        try:
            bot.reply_to(message, 'Использование: /block <номер> [причина]\n\nПример: /block +79919074171 Нарушение правил')
        except Exception:
            pass
        return

    phone = parts[1].strip()
    reason = parts[2].strip() if len(parts) > 2 else 'нарушение правил'

    cp = canonical_phone_plus7(phone)
    if not cp:
        try:
            bot.reply_to(message, 'Невалидный номер. Укажите в формате +7XXXXXXXXXX или 8XXXXXXXXXX или 10 цифр.')
        except Exception:
            pass
        return

    ok = add_block_for_phone(cp, hours=24, reason=reason)
    if not ok:
        try:
            bot.reply_to(message, 'Не удалось добавить блок (неверный формат номера)')
        except Exception:
            pass
        return

    orders = find_orders_by_phone(cp)
    canceled_ids = []
    for o in orders:
        if o.get('status') in ('in_work','pending'):
            cancel_order_by_id(o['order_id'], reason=f'Заблокирован на 24ч. Причина: {reason}')
            canceled_ids.append(o['order_id'])

    try:
        bot.reply_to(message, f'Номер {cp} заблокирован на 24 часа.\nОтменено заказов: {len(canceled_ids)}')
    except Exception:
        pass

# ========================= POLLING ========================= #

def safe_polling():
    while True:
        try:
            bot.infinity_polling(timeout=60, long_polling_timeout=60)
        except Exception:
            time.sleep(3)

if __name__ == '__main__':
    safe_polling()
