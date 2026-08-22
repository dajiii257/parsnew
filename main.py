"""
Telegram Parser & Inviter Bot v2
Точка входа: запуск бота, роутинг команд, кнопок и шагов ввода.
"""
import logging
import os

from telethon import TelegramClient, events
from telethon.events import StopPropagation

import config
import menus
from progress import Progress
from proxy_manager import ProxyManager
from session_manager import SessionManager, OK, CODE_SENT, NEED_2FA, RETRY
from tg_inviter import TgInviter
from tg_parser import TgParser
from validators import (clean_code, extract_chat_links, is_valid_code,
                        looks_like_chat_link, normalize_phone,
                        read_usernames_file)

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO,
    handlers=[
        logging.FileHandler(os.path.join(config.LOGS_DIR, 'bot.log'),
                            encoding='utf-8'),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)

# Инициализация бота (сессионный файл bot_v2.session)
bot = TelegramClient('bot_v2', config.API_ID, config.API_HASH).start(
    bot_token=config.BOT_TOKEN)

sessions = SessionManager(ProxyManager())
proxies = sessions.sm_proxy
parser = TgParser(sessions)
inviter = TgInviter(sessions)

# Шаги ввода пользователей: user_id -> {'kind': ..., ...}
user_states = {}

# Какая сессия выбрана для парсинга (None = любая активная)
parser_phone = None


class Flow:
    """Состояния диалога (какой ввод ждём от пользователя)."""
    PARSE_MEMBERS = 'parse_members'        # ждём ссылку(и) на чат(ы)
    PARSE_MESSAGES = 'parse_messages'      # ждём ссылку на чат
    PARSE_ALL_CHATS = 'parse_all_chats'    # парсинг всех чатов аккаунта
    SESSION_PHONE = 'session_phone'        # ждём номер телефона
    SESSION_CODE = 'session_code'          # ждём код из Telegram
    SESSION_PASSWORD = 'session_password'  # ждём пароль 2FA
    INVITE_FILE = 'invite_file'            # ждём файл с юзернеймами
    INVITE_LINK = 'invite_link'            # ждём ссылку на чат
    PROXY_ADD = 'proxy_add'                # ждём список прокси


# Шаги, где ожидается именно текстовое сообщение
TEXT_FLOWS = {Flow.PARSE_MEMBERS, Flow.PARSE_MESSAGES, Flow.SESSION_PHONE,
              Flow.SESSION_CODE, Flow.SESSION_PASSWORD, Flow.INVITE_LINK,
              Flow.PROXY_ADD}


# ============================================================
# Вспомогательные функции
# ============================================================

def _clear_state(user_id):
    """Убрать пользователя из шага ввода. Возвращает его состояние."""
    return user_states.pop(user_id, None)


async def _cancel_session_add(state):
    """Если отменили добавление сессии - отключить висящий клиент."""
    if state and state.get('phone'):
        await sessions.cancel_pending(state['phone'])


async def _show_menu(event, target, edit=True):
    """Показать нужное меню (правка текущего сообщения или новое)."""
    if target == menus.PARSER:
        text, buttons = menus.parser_menu(parser_phone)
    elif target == menus.INVITER:
        text, buttons = menus.inviter_menu(inviter.get_last_queue())
    elif target == menus.SESSIONS:
        text, buttons = menus.sessions_menu(sessions.get_all_sessions())
    elif target == menus.PROXIES:
        text, buttons = menus.proxies_menu(proxies.summary())
    elif target == menus.HELP:
        text, buttons = menus.help_menu()
    else:
        text, buttons = menus.main_menu()

    if edit:
        await event.edit(text, buttons=buttons)
    else:
        await event.respond(text, buttons=buttons)


# ============================================================
# /start
# ============================================================

@bot.on(events.NewMessage(pattern=r'^/start(@\w+)?$'))
async def on_start(event):
    _clear_state(event.sender_id)
    text, buttons = menus.main_menu()
    await event.respond(text, buttons=buttons)
    # Не даём другим обработчикам NewMessage трогать это же сообщение
    raise StopPropagation


# ============================================================
# Обработка инлайн-кнопок
# ============================================================

@bot.on(events.CallbackQuery)
async def on_callback(event):
    try:
        await _route_callback(event)
    except Exception:
        logger.exception('Ошибка при обработке кнопки')
        try:
            await event.answer('Произошла ошибка. Попробуйте ещё раз.', alert=True)
        except Exception:
            pass


async def _route_callback(event):
    global parser_phone
    data = event.data.decode('utf-8', errors='replace')
    uid = event.sender_id

    # --- Отмена добавления сессии (нужно состояние ДО очистки) ---
    if data == menus.SESSION_CANCEL_ADD:
        state = _clear_state(uid)
        await _cancel_session_add(state)
        await event.answer('Добавление отменено')
        await _show_menu(event, menus.SESSIONS)
        return

    # --- Любая другая кнопка отменяет незавершенный шаг ввода ---
    _clear_state(uid)

    # --- Кнопка 'Назад' ---
    if data.startswith(menus.BACK_PREFIX):
        await event.answer()
        await _show_menu(event, data[len(menus.BACK_PREFIX):])
        return

    # --- Кнопка «⏹ Остановить» (инвайтинг или парсинг) ---
    if data == menus.STOP:
        if inviter.is_running():
            inviter.request_stop()
            await event.answer('⏹ Останавливаю инвайтинг...')
        elif parser.is_running():
            parser.request_stop()
            await event.answer('⏹ Останавливаю парсинг...')
        else:
            await event.answer('Сейчас нечего останавливать')
        return

    # --- Главные разделы ---
    if data in (menus.MAIN, menus.HELP, menus.PARSER, menus.INVITER,
                menus.SESSIONS, menus.PROXIES):
        await event.answer()
        await _show_menu(event, data)
        return

    # --- Парсер: выбор режима ---
    if data == menus.PARSE_MEMBERS:
        await event.answer()
        text, buttons = menus.parse_members_menu()
        await event.edit(text, buttons=buttons)
        return
    if data == menus.PARSE_MESSAGES:
        await event.answer()
        text, buttons = menus.parse_messages_menu()
        await event.edit(text, buttons=buttons)
        return
    if data == menus.PARSE_ALL_CHATS:
        await event.answer()
        text, buttons = menus.parse_all_chats_menu()
        await event.edit(text, buttons=buttons)
        return
    if data == menus.PARSE_ALL_CHATS_MSG:
        await event.answer()
        text, buttons = menus.parse_all_chats_messages_menu()
        await event.edit(text, buttons=buttons)
        return

    # --- Парсер: выбор сессии, какой парсить ---
    if data == menus.PARSE_SESSION:
        await event.answer()
        text, buttons = menus.parser_session_menu(
            sessions.get_all_sessions(), parser_phone)
        await event.edit(text, buttons=buttons)
        return

    if data.startswith(menus.PARSE_SESSION_SET_PREFIX):
        value = data[len(menus.PARSE_SESSION_SET_PREFIX):]
        parser_phone = None if value == 'any' else value
        label = 'любая активная' if parser_phone is None \
            else f'`{parser_phone}`'
        await event.answer(f'Сессия для парсинга: {label}')
        await _show_menu(event, menus.PARSER)
        return

    # --- Парсер участников: выбор количества (число или 'all') ---
    if data.startswith(menus.MEMBER_COUNT_PREFIX):
        value = data[len(menus.MEMBER_COUNT_PREFIX):]
        count = 'all' if value == 'all' else int(value)
        user_states[uid] = {'kind': Flow.PARSE_MEMBERS, 'count': count}
        label = ('парсинг всех участников'
                 if count == 'all' else f'парсинг {count} участников')
        await event.answer()
        await event.edit(menus.ask_chat_links_multi(label),
                         buttons=menus.back(menus.PARSER))
        return

    # --- Парсер по сообщениям: выбор количества (число или 'all') ---
    if data.startswith(menus.MESSAGE_COUNT_PREFIX):
        value = data[len(menus.MESSAGE_COUNT_PREFIX):]
        count = 'all' if value == 'all' else int(value)
        user_states[uid] = {'kind': Flow.PARSE_MESSAGES, 'count': count}
        label = ('парсинг всех сообщений' if count == 'all'
                 else f'парсинг {count} сообщений')
        await event.answer()
        await event.edit(menus.ask_chat_links_multi(label),
                         buttons=menus.back(menus.PARSER))
        return

    # --- Парсер всех чатов аккаунта: выбор количества, сразу запуск ---
    if data.startswith(menus.ALL_CHATS_COUNT_PREFIX):
        if not sessions.get_all_sessions():
            await event.answer()
            await event.edit(
                '❌ **Нет активных сессий!**\n\n'
                'Сначала добавьте хотя бы одну сессию в разделе «Сессии».',
                buttons=menus.back(menus.SESSIONS))
            return
        value = data[len(menus.ALL_CHATS_COUNT_PREFIX):]
        count = 'all' if value == 'all' else int(value)
        await event.answer()
        await flow_parse_all_chats(event, count)
        return

    # --- Все чаты аккаунта ПО СООБЩЕНИЯМ: выбор количества, сразу запуск ---
    if data.startswith(menus.ALL_CHATS_MSG_COUNT_PREFIX):
        if not sessions.get_all_sessions():
            await event.answer()
            await event.edit(
                '❌ **Нет активных сессий!**\n\n'
                'Сначала добавьте хотя бы одну сессию в разделе «Сессии».',
                buttons=menus.back(menus.SESSIONS))
            return
        value = data[len(menus.ALL_CHATS_MSG_COUNT_PREFIX):]
        limit = 'all' if value == 'all' else int(value)
        await event.answer()
        await flow_parse_all_chats_messages(event, limit)
        return

    # --- Инвайтер ---
    if data in (menus.INVITE_START, menus.INVITE_FAST_START):
        if not sessions.get_all_sessions():
            await event.answer()
            await event.edit(
                '❌ **Нет активных сессий!**\n\n'
                'Сначала добавьте хотя бы одну сессию в разделе «Сессии».',
                buttons=menus.back(menus.SESSIONS))
            return
        if data == menus.INVITE_FAST_START and len(sessions.get_all_sessions()) < 2:
            await event.answer()
            await event.edit(
                '⚡ Для «Эффективного инвайта» нужно **минимум 2 сессии** '
                '(лучше 3+). Добавьте их в разделе «Сессии» или используйте '
                'обычный режим «Инвайтить максимум».',
                buttons=menus.back(menus.INVITER))
            return
        user_states[uid] = {'kind': Flow.INVITE_FILE,
                            'fast': data == menus.INVITE_FAST_START}
        await event.answer()
        await event.edit(menus.ask_invite_file(),
                         buttons=menus.back(menus.INVITER))
        return

    if data == menus.INVITE_STATS:
        await event.answer()
        text, buttons = menus.invite_stats_menu(inviter.get_statistics())
        await event.edit(text, buttons=buttons)
        return

    # --- Продолжение прошлого инвайтинга ---
    if data == menus.INVITE_RESUME:
        queue = inviter.get_last_queue()
        if not queue:
            await event.answer()
            await event.edit('Нет сохранённой очереди для продолжения.',
                             buttons=menus.back(menus.INVITER))
            return
        await event.answer()
        text, buttons = menus.invite_resume_menu(queue)
        await event.edit(text, buttons=buttons)
        return

    if data == menus.INVITE_RESUME_START:
        queue = inviter.get_last_queue()
        if not queue:
            await event.answer()
            await event.edit('Нет сохранённой очереди для продолжения.',
                             buttons=menus.back(menus.INVITER))
            return
        if not sessions.get_all_sessions():
            await event.answer()
            await event.edit(
                '❌ **Нет активных сессий!**\n\n'
                'Сначала добавьте хотя бы одну сессию в разделе «Сессии».',
                buttons=menus.back(menus.SESSIONS))
            return
        await event.answer()
        await flow_invite_resume(event, queue)
        return

    # --- Выгрузка текущего лога инвайтинга ---
    if data == menus.INVITE_SHOW_LOG:
        await flow_invite_show_log(event)
        return

    # --- Сессии ---
    if data == menus.SESSION_ADD:
        user_states[uid] = {'kind': Flow.SESSION_PHONE}
        await event.answer()
        await event.edit(menus.ask_phone(), buttons=menus.cancel_add())
        return

    if data == menus.SESSIONS_CHECK:
        if not sessions.get_all_sessions():
            await event.answer('Сессий нет')
            return
        await event.answer('Проверяю...')
        async def _sess_progress(text):
            try:
                await event.edit(text)
            except Exception:
                pass
        await sessions.check_sessions(_sess_progress)
        check_text, check_buttons = menus.sessions_menu(
            sessions.get_all_sessions())
        await event.edit(check_text, buttons=check_buttons)
        return

    if data == menus.SESSION_DELETE:
        all_sessions = sessions.get_all_sessions()
        if not all_sessions:
            await event.answer()
            await event.edit('Сессий пока нет.',
                             buttons=menus.back(menus.SESSIONS))
            return
        await event.answer()
        text, buttons = menus.session_delete_menu(all_sessions)
        await event.edit(text, buttons=buttons)
        return

    if data.startswith(menus.DELETE_CONFIRM_PREFIX):
        phone = data[len(menus.DELETE_CONFIRM_PREFIX):]
        ok = await sessions.delete_session(phone)
        await event.answer()
        if ok:
            await event.edit(f'✅ Сессия `{phone}` удалена.',
                             buttons=menus.back(menus.SESSIONS))
        else:
            await event.edit(f'❌ Не удалось удалить сессию `{phone}`.',
                             buttons=menus.back(menus.SESSIONS))
        return

    # --- Прокси ---
    if data == menus.PROXY_ADD:
        user_states[uid] = {'kind': Flow.PROXY_ADD}
        await event.answer()
        await event.edit(menus.ask_proxies(),
                         buttons=menus.back(menus.PROXIES, '◀️ Отмена'))
        return

    if data == menus.PROXY_CHECK:
        if not proxies.get_all():
            await event.answer()
            await event.edit('Список прокси пуст - сначала добавьте прокси.',
                             buttons=menus.back(menus.PROXIES))
            return
        await event.answer()
        await flow_proxy_check(event)
        return

    if data == menus.PROXY_CLEAN:
        removed = proxies.clean_dead()
        await event.answer()
        if removed:
            await event.edit(f'🧹 Удалено нерабочих прокси: **{removed}**\n\n'
                             + proxies.summary(),
                             buttons=menus.back(menus.PROXIES))
        else:
            await event.edit('Нерабочих прокси нет (проверьте список, если ещё '
                             'не проверяли).\n\n' + proxies.summary(),
                             buttons=menus.back(menus.PROXIES))
        return

    if data == menus.PROXY_LIST:
        await event.answer()
        text, buttons = menus.proxy_list_menu(proxies.get_all(), 0)
        await event.edit(text, buttons=buttons)
        return

    if data == menus.PROXY_CLEAR:
        n = proxies.clear_all()
        await event.answer()
        await event.edit(f'🗑️ Удалено прокси: **{n}**',
                         buttons=menus.back(menus.PROXIES))
        return

    if data.startswith(menus.PROXY_DEL_PREFIX):
        idx = int(data[len(menus.PROXY_DEL_PREFIX):])
        ok = proxies.remove(idx)
        await event.answer()
        text, buttons = menus.proxy_list_menu(proxies.get_all(), 0)
        prefix = '✅ Прокси удалён.\n\n' if ok else '❌ Прокси не найден.\n\n'
        await event.edit(prefix + text, buttons=buttons)
        return

    if data.startswith(menus.PROXY_PAGE_PREFIX):
        page = int(data[len(menus.PROXY_PAGE_PREFIX):])
        await event.answer()
        text, buttons = menus.proxy_list_menu(proxies.get_all(), page)
        await event.edit(text, buttons=buttons)
        return

    await event.answer('Неизвестная кнопка', alert=True)


# ============================================================
# Обработка сообщений (шаги ввода)
# ============================================================

@bot.on(events.NewMessage)
async def on_message(event):
    uid = event.sender_id
    if not uid or uid not in user_states:
        return
    # Команды во время шагов ввода игнорируем - их обрабатывает /start
    if event.text and event.text.strip().startswith('/'):
        return

    state = user_states[uid]
    kind = state['kind']

    try:
        # Проверяем, что тип сообщения соответствует шагу
        if kind in TEXT_FLOWS and (not event.text or not event.text.strip()):
            await event.respond(
                '❌ Я жду текстовое сообщение (не фото/файл/стикер). '
                'Отправьте текст ещё раз.')
            return
        if kind == Flow.INVITE_FILE and not event.document:
            await event.respond(
                '❌ Я жду файл со списком пользователей. '
                'Отправьте .txt файл документом.')
            return

        if kind == Flow.PARSE_MEMBERS:
            await flow_parse_members(event, state)
        elif kind == Flow.PARSE_MESSAGES:
            await flow_parse_messages(event, state)
        elif kind == Flow.SESSION_PHONE:
            await flow_session_phone(event, state)
        elif kind == Flow.SESSION_CODE:
            await flow_session_code(event, state)
        elif kind == Flow.SESSION_PASSWORD:
            await flow_session_password(event, state)
        elif kind == Flow.INVITE_FILE:
            await flow_invite_file(event, state)
        elif kind == Flow.INVITE_LINK:
            await flow_invite_link(event, state)
        elif kind == Flow.PROXY_ADD:
            await flow_proxy_add(event, state)
    except Exception:
        logger.exception(f'Ошибка в шаге {kind}')
        _clear_state(uid)
        try:
            await event.respond(
                '❌ Произошла непредвиденная ошибка. Начните заново с /start.',
                buttons=menus.back(menus.MAIN))
        except Exception:
            pass


# ============================================================
# Парсер
# ============================================================

async def flow_parse_members(event, state):
    # Пользователь может прислать одну или несколько ссылок одним сообщением
    links = extract_chat_links(event.text)
    if not links:
        await event.respond(
            '❌ В сообщении не нашлось ни одной ссылки. Отправьте ссылки вида '
            '`https://t.me/chat_name` (можно несколько, каждую с новой строки).')
        return

    count = state['count']
    label = 'всех участников' if count == 'all' else f'по {count} участников'
    if len(links) == 1:
        msg = await event.respond(f'⏳ Запускаю парсинг {label} из 1 чата...')
        progress = Progress(msg, buttons=[menus.stop_button()])
        result = await parser.parse_members(links[0], count, progress,
                                            phone=parser_phone)
        _clear_state(event.sender_id)

        if result['success']:
            head = ('⏹ **Парсинг остановлен**' if result.get('stopped')
                    else '✅ **Парсинг завершён!**')
            await progress.finish(
                head + '\n\n'
                f"👥 Спарсено: **{result['parsed']}**\n"
                f"✅ Можно добавить: **{result['can_add']}**\n"
                f"❌ Нельзя добавить: **{result['cant_add']}**\n\n"
                '📁 Файл отправил следующим сообщением 👇',
                buttons=menus.back(menus.MAIN, '◀️ В главное меню'))
            await event.respond(file=result['file'])
        else:
            await progress.finish(f"{'⏹' if result.get('stopped') else '❌'} {result['error']}",
                                  buttons=menus.back(menus.MAIN))
        return

    # --- Несколько чатов ---
    msg = await event.respond(
        f'⏳ Запускаю парсинг {label} из {len(links)} чатов...')
    progress = Progress(msg, buttons=[menus.stop_button()])
    result = await parser.parse_members_multi(links, count, progress,
                                              phone=parser_phone)
    _clear_state(event.sender_id)

    if result['success']:
        head = ('⏹ **Парсинг остановлен**' if result.get('stopped')
                else '✅ **Парсинг завершён!**')
        text = (head + '\n\n'
                f"🗂️ Чатов обработано: **{result['chats_ok']}** из {result['chats_total']}\n"
                f"👥 Уникальных пользователей: **{result['parsed']}**\n"
                f"✅ Можно добавить: **{result['can_add']}**\n"
                f"❌ Нельзя добавить: **{result['cant_add']}**")
        if result['errors']:
            text += '\n\n⚠️ **Не получились:**\n' + '\n'.join(
                f'• `{link}` - {err}' for link, err in result['errors'])
        text += '\n\n📁 Файл отправил следующим сообщением 👇'
        await progress.finish(text,
                              buttons=menus.back(menus.MAIN, '◀️ В главное меню'))
        await event.respond(file=result['file'])
    else:
        await progress.finish(f"{'⏹' if result.get('stopped') else '❌'} {result['error']}",
                              buttons=menus.back(menus.MAIN))


async def flow_parse_all_chats(event, count):
    """Парсинг всех чатов аккаунта (запускается прямо с кнопки - ввод не нужен)."""
    label = 'все участники с каждого чата' if count == 'all' \
        else f'до {count} участников с каждого чата'
    msg = await event.respond(f'⏳ Запускаю парсинг всех чатов аккаунта ({label})...')
    progress = Progress(msg, buttons=[menus.stop_button()])
    try:
        result = await parser.parse_all_chats(count, progress,
                                              phone=parser_phone)
    except Exception:
        logger.exception('Ошибка при парсинге всех чатов')
        await progress.finish('❌ Произошла непредвиденная ошибка. Начните заново с /start.',
                              buttons=menus.back(menus.MAIN))
        return

    if result['success']:
        head = ('⏹ **Парсинг остановлен**' if result.get('stopped')
                else '✅ **Парсинг всех чатов завершён!**')
        await progress.finish(
            head + '\n\n'
            f"🗂️ Чатов найдено: **{result['chats_found']}**\n"
            f"✅ Обработано: **{result['chats_ok']}**\n"
            f"⏭️ Пропущено: **{result['chats_skipped']}**\n"
            f"👥 Уникальных пользователей: **{result['parsed']}**\n"
            f"✅ Можно добавить: **{result['can_add']}**\n"
            f"❌ Нельзя добавить: **{result['cant_add']}**\n\n"
            '📁 Файл отправил следующим сообщением 👇',
            buttons=menus.back(menus.MAIN, '◀️ В главное меню'))
        await event.respond(file=result['file'])
    else:
        await progress.finish(f"{'⏹' if result.get('stopped') else '❌'} {result['error']}",
                              buttons=menus.back(menus.MAIN))


async def flow_parse_all_chats_messages(event, limit):
    """Все чаты аккаунта по сообщениям (запускается прямо с кнопки)."""
    label = 'вся история каждого чата' if limit == 'all' \
        else f'до {limit} сообщений с каждого чата'
    msg = await event.respond(
        f'⏳ Запускаю парсинг всех чатов аккаунта по сообщениям ({label}). '
        'Иду по чатам поочерёдно...')
    progress = Progress(msg, buttons=[menus.stop_button()])
    try:
        result = await parser.parse_all_chats_messages(limit, progress,
                                                       phone=parser_phone)
    except Exception:
        logger.exception('Ошибка при парсинге всех чатов по сообщениям')
        await progress.finish('❌ Произошла непредвиденная ошибка. Начните заново с /start.',
                              buttons=menus.back(menus.MAIN))
        return

    if result['success']:
        head = ('⏹ **Парсинг остановлен**' if result.get('stopped')
                else '✅ **Парсинг всех чатов по сообщениям завершён!**')
        await progress.finish(
            head + '\n\n'
            f"🗂️ Чатов найдено: **{result['chats_found']}**\n"
            f"✅ Обработано: **{result['chats_ok']}**\n"
            f"⏭️ Пропущено: **{result['chats_skipped']}**\n"
            f"💬 Проверено сообщений: **{result['messages_checked']}**\n"
            f"👥 Уникальных пользователей: **{result['parsed']}**\n"
            f"✅ Можно добавить: **{result['can_add']}**\n"
            f"❌ Нельзя добавить: **{result['cant_add']}**\n\n"
            '📁 Файл отправил следующим сообщением 👇',
            buttons=menus.back(menus.MAIN, '◀️ В главное меню'))
        await event.respond(file=result['file'])
    else:
        await progress.finish(f"{'⏹' if result.get('stopped') else '❌'} {result['error']}",
                              buttons=menus.back(menus.MAIN))


async def flow_parse_messages(event, state):
    # Пользователь может прислать одну или несколько ссылок одним сообщением
    links = extract_chat_links(event.text)
    if not links:
        await event.respond(
            '❌ В сообщении не нашлось ни одной ссылки. Отправьте ссылки вида '
            '`https://t.me/chat_name` (можно несколько, каждую с новой строки).')
        return

    count = state['count']
    label = 'все сообщения' if count == 'all' else f'{count} сообщений'
    if len(links) == 1:
        msg = await event.respond(f'⏳ Запускаю парсинг по сообщениям ({label})...')
        progress = Progress(msg, buttons=[menus.stop_button()])
        result = await parser.parse_messages(links[0], count, progress,
                                             phone=parser_phone)
        _clear_state(event.sender_id)

        if result['success']:
            head = ('⏹ **Парсинг остановлен**' if result.get('stopped')
                    else '✅ **Парсинг завершён!**')
            await progress.finish(
                head + '\n\n'
                f"💬 Проверено сообщений: **{result['messages_checked']}**\n"
                f"👥 Уникальных пользователей: **{result['unique_users']}**\n"
                f"✅ Можно добавить: **{result['can_add']}**\n"
                f"❌ Нельзя добавить: **{result['cant_add']}**\n\n"
                '📁 Файл отправил следующим сообщением 👇',
                buttons=menus.back(menus.MAIN, '◀️ В главное меню'))
            await event.respond(file=result['file'])
        else:
            await progress.finish(f"{'⏹' if result.get('stopped') else '❌'} {result['error']}",
                                  buttons=menus.back(menus.MAIN))
        return

    # --- Несколько чатов: поочерёдно ---
    msg = await event.respond(
        f'⏳ Запускаю парсинг по сообщениям ({label}) из {len(links)} чатов. '
        'Иду по чатам поочерёдно...')
    progress = Progress(msg, buttons=[menus.stop_button()])
    result = await parser.parse_messages_multi(links, count, progress,
                                               phone=parser_phone)
    _clear_state(event.sender_id)

    if result['success']:
        head = ('⏹ **Парсинг остановлен**' if result.get('stopped')
                else '✅ **Парсинг завершён!**')
        text = (head + '\n\n'
                f"🗂️ Чатов обработано: **{result['chats_ok']}** из {result['chats_total']}\n"
                f"💬 Проверено сообщений: **{result['messages_checked']}**\n"
                f"👥 Уникальных пользователей: **{result['parsed']}**\n"
                f"✅ Можно добавить: **{result['can_add']}**\n"
                f"❌ Нельзя добавить: **{result['cant_add']}**")
        if result['errors']:
            text += '\n\n⚠️ **Не получились:**\n' + '\n'.join(
                f'• `{link}` - {err}' for link, err in result['errors'])
        text += '\n\n📁 Файл отправил следующим сообщением 👇'
        await progress.finish(text,
                              buttons=menus.back(menus.MAIN, '◀️ В главное меню'))
        await event.respond(file=result['file'])
    else:
        await progress.finish(f"{'⏹' if result.get('stopped') else '❌'} {result['error']}",
                              buttons=menus.back(menus.MAIN))


# ============================================================
# Добавление сессии
# ============================================================

async def flow_session_phone(event, state):
    phone = normalize_phone(event.text)
    if not phone:
        await event.respond(
            '❌ Не похоже на номер телефона. Пример: `+79123456789`\n'
            'Отправьте номер ещё раз:')
        return

    msg = await event.respond('⏳ Подключаюсь к Telegram и отправляю код...')
    result = await sessions.start_session(phone)

    if result['status'] == CODE_SENT:
        state.update(kind=Flow.SESSION_CODE, phone=result['phone'])
        await msg.edit(menus.ask_code(), buttons=menus.cancel_add())
    else:
        _clear_state(event.sender_id)
        await msg.edit(f"❌ {result['error']}",
                       buttons=menus.back(menus.SESSIONS))


async def flow_session_code(event, state):
    code = clean_code(event.text)
    if not is_valid_code(code):
        await event.respond('❌ Код - это 4-8 цифр. Введите код ещё раз:')
        return

    msg = await event.respond('⏳ Проверяю код...')
    result = await sessions.verify_code(state['phone'], code)
    status = result['status']

    if status == OK:
        _clear_state(event.sender_id)
        await msg.edit(f"✅ Сессия `{state['phone']}` успешно добавлена!",
                       buttons=menus.back(menus.SESSIONS))
    elif status == NEED_2FA:
        state['kind'] = Flow.SESSION_PASSWORD
        await msg.edit(menus.ask_password(), buttons=menus.cancel_add())
    elif status == RETRY:
        # Остаёмся на шаге: пользователь вводит код заново
        await msg.edit(f"⚠️ {result['error']}", buttons=menus.cancel_add())
    else:
        _clear_state(event.sender_id)
        await msg.edit(f"❌ {result['error']}",
                       buttons=menus.back(menus.SESSIONS))


async def flow_session_password(event, state):
    password = event.text.strip()
    try:
        await event.delete()  # убираем сообщение с паролем из чата
    except Exception:
        pass

    msg = await event.respond('⏳ Проверяю пароль...')
    result = await sessions.verify_password(state['phone'], password)
    status = result['status']

    if status == OK:
        _clear_state(event.sender_id)
        await msg.edit(f"✅ Сессия `{state['phone']}` успешно добавлена!",
                       buttons=menus.back(menus.SESSIONS))
    elif status == RETRY:
        await msg.edit(f"⚠️ {result['error']}", buttons=menus.cancel_add())
    else:
        _clear_state(event.sender_id)
        await msg.edit(f"❌ {result['error']}",
                       buttons=menus.back(menus.SESSIONS))


# ============================================================
# Инвайтер
# ============================================================

async def flow_invite_file(event, state):
    # Имя файла лежит в атрибутах документа
    file_name = ''
    for attr in getattr(event.document, 'attributes', []) or []:
        if hasattr(attr, 'file_name'):
            file_name = attr.file_name or ''
            break
    if not file_name.lower().endswith('.txt'):
        await event.respond('❌ Нужен файл в формате **.txt**. Отправьте его ещё раз:')
        return

    path = await event.download_media(
        file=os.path.join(config.PARSED_DIR, f'invite_{event.sender_id}.txt'))
    lines, error = read_usernames_file(path)
    if error:
        await event.respond(f'❌ {error}')
        return
    if not lines:
        await event.respond('❌ Файл пустой или в нём только комментарии. '
                            'Отправьте другой файл:')
        return

    state.update(kind=Flow.INVITE_LINK, usernames=lines,
                 fast=state.get('fast', False))
    await event.respond(menus.ask_invite_link(len(lines)),
                        buttons=menus.back(menus.INVITER, '◀️ Отмена'))


async def flow_invite_link(event, state):
    link = event.text.strip()
    if not looks_like_chat_link(link):
        await event.respond(
            '❌ Это не похоже на ссылку. Отправьте ссылку вида `https://t.me/your_chat`.')
        return

    mode = '⚡ параллельный' if state.get('fast') else 'обычный'
    msg = await event.respond(
        f"⏳ Начинаю инвайтинг ({len(state['usernames'])} пользователей, "
        f'режим: {mode})...')
    progress = Progress(msg, buttons=[menus.invite_log_button(),
                                      menus.stop_button()])
    if state.get('fast'):
        result = await inviter.invite_fast(link, state['usernames'], progress)
    else:
        result = await inviter.invite(link, state['usernames'], progress)
    _clear_state(event.sender_id)
    await _finish_invite(event, progress, result)


async def flow_invite_resume(event, queue):
    """Продолжение инвайтинга с места остановки (из сохранённой очереди)."""
    msg = await event.respond(
        f"⏳ Продолжаю инвайтинг ({len(queue['usernames'])} пользователей)...")
    progress = Progress(msg, buttons=[menus.invite_log_button(),
                                      menus.stop_button()])
    try:
        result = await inviter.invite(queue['chat_link'], queue['usernames'], progress)
    except Exception:
        logger.exception('Ошибка при продолжении инвайтинга')
        await progress.finish('❌ Произошла непредвиденная ошибка. Попробуйте ещё раз.',
                              buttons=menus.back(menus.INVITER))
        return
    await _finish_invite(event, progress, result)


async def _finish_invite(event, progress, result):
    """Одинаковый финал для обычного инвайтинга и продолжения."""
    if result['success']:
        head = ('⏹ **Инвайтинг остановлен**' if result.get('stopped')
                else '✅ **Инвайтинг завершён!**')
        text = (head + '\n\n'
                f"✅ Добавлено: **{result['added']}**\n"
                f"❌ Ошибок: **{result['errors']}**\n"
                f"⏭️ Пропущено: **{result['skipped']}**\n"
                f"📊 Всего: **{result['total']}**")
        if result.get('silent'):
            text += (f"\n👻 Тихих отказов Telegram: **{result['silent']}** "
                     '(запрос принят, но юзер не оказался в чате)')
        if result['total']:
            rate = result['added'] / result['total'] * 100
            text += f'\n🎯 Успех: **{rate:.1f}%**'
        if result.get('warning'):
            text += f"\n\n{result['warning']}"
        if result.get('remaining'):
            text += (f"\n\n💾 **Остаток: {result['remaining']}** пользователей сохранён.\n"
                     'Нажмите «🔄 Продолжить» в разделе «Инвайтер», '
                     'когда сессии отдохнут - бот пойдёт с места остановки.')
        await progress.finish(text, buttons=menus.invite_finish_buttons())
        if result.get('result_file'):
            try:
                await event.respond('📄 Отчёт с причинами по каждому пользователю:',
                                    file=result['result_file'])
            except Exception as e:
                logger.warning(f'Не удалось отправить отчёт: {e}')
    else:
        text = f"❌ {result['error']}"
        if result.get('remaining'):
            text += (f"\n\n💾 **Остаток: {result['remaining']}** пользователей сохранён - "
                     'можно продолжить позже кнопкой «🔄 Продолжить».')
        await progress.finish(text, buttons=menus.invite_finish_buttons())


async def flow_invite_show_log(event):
    """Кнопка «Выгрузить логи»: снимок того, кого уже добавили и почему нет."""
    status = '🔄 Инвайтинг ещё идёт' if inviter.is_running() \
        else '✅ Инвайтинг завершён'
    path = inviter.get_live_report()
    if not path:
        await event.answer()
        await event.respond('Лога пока нет - сначала запустите инвайтинг.',
                            buttons=menus.back(menus.INVITER))
        return
    await event.answer('Формирую лог...')
    try:
        await event.respond(f'📄 {status} - лог на текущий момент '
                            '(кто добавлен, кого и почему не получилось):',
                            file=path)
    except Exception as e:
        logger.warning(f'Не удалось отправить лог: {e}')
        await event.respond('Не получилось отправить файл с логом. '
                            'Попробуйте ещё раз.')


# ============================================================
# Прокси
# ============================================================

async def flow_proxy_add(event, state):
    """Пользователь прислал список прокси одним сообщением."""
    added, bad, dup = proxies.add_from_text(event.text)
    _clear_state(event.sender_id)
    if added == 0 and bad == 0:
        await event.respond('❌ Не распознано ни одного прокси. Проверьте формат '
                            'и попробуйте ещё раз.',
                            buttons=menus.back(menus.PROXIES))
        return
    lines = [f'✅ Добавлено прокси: **{added}**']
    if dup:
        lines.append(f'⏭️ Пропущено дубликатов: {dup}')
    if bad:
        lines.append(f'❌ Нераспознанных строк: {bad}')
    lines += ['', proxies.summary(),
              '',
              'Дальше нажмите «✅ Проверить все» - бот проверит каждый прокси '
              'реальным подключением к Telegram и покажет пинг.']
    await event.respond('\n'.join(lines), buttons=menus.back(menus.PROXIES))


async def flow_proxy_check(event):
    """Проверка всех прокси реальным подключением к Telegram."""
    total = proxies.count()
    msg = await event.respond(f'🔍 Проверяю прокси (0/{total})...')
    progress = Progress(msg, buttons=[menus.stop_button()])

    async def on_progress(done, total_, last, ok):
        icon = '✅' if ok else '❌'
        await progress.update(f'🔍 Проверяю прокси ({done}/{total_})...\n\n'
                              f'Последний: {icon} `{last}`')

    ok_count, dead_count = await proxies.check_all(on_progress)
    unknown = proxies.count('unknown')
    text = ('✅ **Проверка прокси завершена!**\n\n'
            f'✅ Рабочих: **{ok_count}**\n'
            f'❌ Нерабочих: **{dead_count}**\n')
    if unknown:
        text += f'❓ Не проверено: {unknown}\n'
    text += ('\nРабочие прокси будут автоматически назначаться сессиям '
             'при подключении.\n'
             'Нерабочие можно убрать кнопкой «🧹 Почистить нерабочие».')
    await progress.finish(text, buttons=menus.back(menus.PROXIES))


# ============================================================
# Запуск
# ============================================================

if __name__ == '__main__':
    logger.info('Бот v2 запущен')
    print('🤖 Бот v2 запущен и готов к работе!')
    try:
        bot.run_until_disconnected()
    except KeyboardInterrupt:
        pass
