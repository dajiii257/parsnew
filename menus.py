"""
Все тексты меню и инлайн-кнопки бота в одном месте.
Формат callback-данных: 'раздел:действие' (лимит Telegram - 64 байта).
"""
from telethon import Button

import config

# ================= Константы callback-данных =================
MAIN = 'main'
HELP = 'help'
PARSER = 'parser'
INVITER = 'inviter'
SESSIONS = 'sessions'
PROXIES = 'proxies'

PARSE_MEMBERS = 'parse:members'
PARSE_MESSAGES = 'parse:messages'
PARSE_ALL_CHATS = 'parse:allchats'
PARSE_ALL_CHATS_MSG = 'parse:allchatsmsg'
MEMBER_COUNT_PREFIX = 'parse:members:'        # + число или 'all'
MESSAGE_COUNT_PREFIX = 'parse:messages:'      # + число или 'all'
ALL_CHATS_COUNT_PREFIX = 'parse:allchats:'    # + число или 'all'
ALL_CHATS_MSG_COUNT_PREFIX = 'parse:allchatsmsg:'  # + число или 'all'
PARSE_SESSION = 'parse:session'               # выбор сессии для парсинга
PARSE_SESSION_SET_PREFIX = 'parse:setsess:'   # + телефон или 'any'

INVITE_START = 'invite:start'
INVITE_FAST_START = 'invite:fast'   # параллельный («эффективный») инвайт
INVITE_STATS = 'invite:stats'
INVITE_RESUME = 'invite:resume'          # показать подтверждение продолжения
INVITE_RESUME_START = 'invite:resume_start'  # запустить продолжение
INVITE_SHOW_LOG = 'invite:show_log'      # выгрузить текущий лог инвайтинга

SESSION_ADD = 'session:add'
SESSION_DELETE = 'session:delete'
SESSION_CANCEL_ADD = 'session:cancel_add'
SESSIONS_CHECK = 'sessions:check'             # проверить статус всех сессий
DELETE_CONFIRM_PREFIX = 'session:delete:'  # + телефон

PROXY_ADD = 'proxy:add'
PROXY_CHECK = 'proxy:check'
PROXY_CLEAN = 'proxy:clean'
PROXY_LIST = 'proxy:list'
PROXY_CLEAR = 'proxy:clear'
PROXY_DEL_PREFIX = 'proxy:del:'     # + номер прокси
PROXY_PAGE_PREFIX = 'proxy:page:'   # + номер страницы списка

BACK_PREFIX = 'back:'  # + целевой раздел
STOP = 'stop'          # остановить текущий инвайтинг/парсинг


# ================= Кнопки =================

def _b(text, data):
    return Button.inline(text, data.encode())


def back(target, label='◀️ Назад'):
    """Инлайн-кнопка 'назад' (строка для списка кнопок)."""
    return [Button.inline(label, (BACK_PREFIX + target).encode())]


def cancel_add():
    """Кнопка отмены добавления сессии."""
    return [Button.inline('◀️ Отмена', SESSION_CANCEL_ADD.encode())]


def stop_button():
    """Ряд с кнопкой остановки текущего инвайтинга/парсинга."""
    return [_b('⏹ Остановить', STOP)]


# ================= Меню =================

def main_menu():
    text = '🤖 **Telegram Parser & Inviter v2**\n\nВыберите действие:'
    buttons = [
        [_b('📥 Парсер', PARSER)],
        [_b('📤 Инвайтер', INVITER)],
        [_b('⚙️ Сессии', SESSIONS)],
        [_b('🌐 Прокси', PROXIES)],
        [_b('ℹ️ Помощь', HELP)],
    ]
    return text, buttons


def parser_menu(current_phone=None):
    sess_label = f'`{current_phone}`' if current_phone \
        else 'любая активная'
    text = ('📥 **ПАРСЕР**\n\n'
            '• **Участники** - из списка участников чата (можно несколько чатов за раз)\n'
            '• **По сообщениям** - работает даже там, где список участников скрыт '
            '(тоже можно несколько чатов за раз)\n'
            '• **Все чаты** - по всем группам и каналам аккаунта: по участникам или по сообщениям\n\n'
            f'👤 Сессия для парсинга: {sess_label}\n\n'
            'Выберите режим:')
    buttons = [
        [_b('👥 Парсинг участников', PARSE_MEMBERS)],
        [_b('💬 Парсинг по сообщениям', PARSE_MESSAGES)],
        [_b('🌐 Все чаты по участникам', PARSE_ALL_CHATS)],
        [_b('🌐 Все чаты по сообщениям', PARSE_ALL_CHATS_MSG)],
        [_b('👤 Выбрать сессию для парсинга', PARSE_SESSION)],
        back(MAIN),
    ]
    return text, buttons


def parser_session_menu(sessions, current_phone):
    text = ('👤 **Сессия для парсинга**\n\n'
            'Какой сессией выполнять парсинг? '\
            'Выбор действует на все режимы парсера и сохраняется, '
            'пока вы его не поменяете.\n\n'
            'Сейчас выбрано: ' +
            (f'`{current_phone}`' if current_phone else 'любая активная'))
    buttons = [[_b('🔄 Любая активная (по умолчанию)',
                   PARSE_SESSION_SET_PREFIX + 'any')]]
    for s in sessions:
        mark = '✅ ' if s['phone'] == current_phone else ''
        buttons.append([_b(f"{mark}{s['phone']}",
                           PARSE_SESSION_SET_PREFIX + s['phone'])])
    buttons.append(back(PARSER))
    return text, buttons


def _count_buttons(options, prefix, all_label):
    """Сетка кнопок с количеством (числа + кнопка «все»)."""
    buttons, row = [], []
    for n in options:
        if n == 'all':
            if row:
                buttons.append(row)
                row = []
            buttons.append([_b(all_label, prefix + 'all')])
        else:
            row.append(_b(str(n), prefix + str(n)))
            if len(row) == 4:
                buttons.append(row)
                row = []
    if row:
        buttons.append(row)
    return buttons


def parse_members_menu():
    text = ('👥 **Парсинг участников**\n\n'
            'Сколько пользователей спарсить с каждого чата?\n\n'
            '💡 После выбора можно прислать **несколько ссылок одним сообщением** '
            '(каждую с новой строки) - бот объединит результат в один файл без повторов.')
    buttons = _count_buttons(config.PARSE_MEMBER_OPTIONS,
                             MEMBER_COUNT_PREFIX, '📋 Все участники')
    buttons.append(back(PARSER))
    return text, buttons


def parse_messages_menu():
    text = ('💬 **Парсинг по сообщениям**\n\n'
            'Бот пройдёт по истории сообщений и соберёт всех, кто писал '
            '(повторы пропускаются). Сколько сообщений проверить?\n\n'
            '💡 После выбора можно прислать **несколько ссылок одним сообщением** '
            '(каждую с новой строки) - бот пройдёт по чатам поочерёдно '
            'и объединит результат в один файл без повторов.')
    buttons = _count_buttons(config.PARSE_MESSAGE_OPTIONS,
                             MESSAGE_COUNT_PREFIX, '📚 Все сообщения')
    buttons.append(back(PARSER))
    return text, buttons


def parse_all_chats_menu():
    text = ('🌐 **Все чаты аккаунта ПО УЧАСТНИКАМ**\n\n'
            'Бот пройдёт по всем группам и каналам из диалогов аккаунта-сессии '
            'и соберёт участников в один общий файл (повторы между чатами убираются).\n\n'
            'Если список чата скрыт - бот соберёт авторов из последних сообщений.\n\n'
            'Сколько участников брать с одного чата?')
    buttons = _count_buttons(config.PARSE_ALL_CHATS_OPTIONS,
                             ALL_CHATS_COUNT_PREFIX, '📋 Все (с каждого чата)')
    buttons.append(back(PARSER))
    return text, buttons


def parse_all_chats_messages_menu():
    text = ('🌐 **Все чаты аккаунта ПО СООБЩЕНИЯМ**\n\n'
            'Бот будет поочерёдно проходить по истории сообщений всех групп '
            'и каналов аккаунта-сессии - начиная с первого чата и заканчивая '
            'последним - и соберёт всех авторов в один общий файл без повторов.\n\n'
            'Работает даже там, где список участников скрыт.\n\n'
            'Сколько сообщений проверять в каждом чате?')
    buttons = _count_buttons(config.PARSE_ALL_CHATS_MSG_OPTIONS,
                             ALL_CHATS_MSG_COUNT_PREFIX, '📚 Вся история (каждого чата)')
    buttons.append(back(PARSER))
    return text, buttons


def inviter_menu(last_queue=None):
    text = ('📤 **ИНВАЙТЕР**\n\n'
            'Два режима добавления пользователей из вашего файла:\n'
            '• **Максимум** - сессии чередуются по очереди (надёжно)\n'
            '• **⚡ Эффективный** - все сессии инвайтят ОДНОВРЕМЕННО '
            '(в разы быстрее, нужно 2+ сессий)\n\n'
            'Если сессии получат спам-блок - недобавленные пользователи '
            'сохранятся, и инвайтинг можно будет продолжить с места остановки.')
    buttons = [
        [_b('🚀 Инвайтить максимум', INVITE_START)],
        [_b('⚡ Эффективный инвайт', INVITE_FAST_START)],
    ]
    if last_queue:
        buttons.append([_b(f"🔄 Продолжить ({len(last_queue['usernames'])} чел.)",
                           INVITE_RESUME)])
    buttons.append([_b('📊 Статистика', INVITE_STATS)])
    buttons.append(back(MAIN))
    return text, buttons


def invite_resume_menu(queue):
    text = ('🔄 **Продолжение инвайтинга**\n\n'
            f"📁 Чат: `{queue['chat_link']}`\n"
            f"👥 Осталось пользователей: **{len(queue['usernames'])}**\n"
            f"💾 Сохранено: {queue.get('saved', '?')}\n\n"
            'Бот продолжит ровно с того места, где остановился '
            '(уже добавленные и безвозвратно пропущенные повторно не обрабатываются).')
    buttons = [
        [_b('▶️ Продолжить сейчас', INVITE_RESUME_START)],
        back(INVITER),
    ]
    return text, buttons


def invite_log_button():
    """Ряд с кнопкой выгрузки текущего лога инвайтинга."""
    return [_b('📜 Выгрузить логи', INVITE_SHOW_LOG)]


def invite_finish_buttons():
    """Кнопки на финальном сообщении инвайтинга."""
    return [invite_log_button(), back(MAIN, '◀️ В главное меню')]


def invite_stats_menu(stats):
    text = ('📊 **Статистика инвайтинга (за всё время)**\n\n'
            f"✅ Добавлено: **{stats['success']}**\n"
            f"❌ Ошибок: **{stats['errors']}**\n"
            f"⏭️ Пропущено: **{stats['skipped']}**\n"
            f"📈 Всего: **{stats['total']}**")
    if stats['total']:
        rate = stats['success'] / stats['total'] * 100
        text += f'\n🎯 Успех: **{rate:.1f}%**'
    return text, [back(INVITER)]


def sessions_menu(sessions):
    from datetime import datetime
    icons = {'active': '✅', 'spamblock': '🔥', 'dead': '❌'}
    labels = {'active': 'активна', 'spamblock': 'спам-блок', 'dead': 'удалена'}
    active = sum(1 for s in sessions if s.get('status') == 'active')
    text = (f'⚙️ **СЕССИИ**\n\n'
            f'Всего: **{len(sessions)}** · Активных: **{active}**\n\n')
    if sessions:
        for i, s in enumerate(sessions, 1):
            status = s.get('status', 'active')
            icon = icons.get(status, '❓')
            text += f"{i}. {icon} `{s['phone']}` - {labels.get(status, status)}\n"
            if status == 'spamblock' and s.get('spamblock_until'):
                until = datetime.fromtimestamp(s['spamblock_until'])
                text += f"   ⏳ блок до {until.strftime('%H:%M')}\n"
            if status == 'dead' and s.get('status_reason'):
                text += f"   📝 {s['status_reason']}\n"
            if s.get('proxy'):
                text += f"   🌐 прокси: `{s['proxy']}`\n"
        text += ('\n✅ активна · 🔥 спам-блок (отдыхает) · '
                 '❌ удалена/заблокирована\n'
                 'Нажмите «🩺 Проверить сессии» для живой проверки '
                 'каждой сессии.')
    else:
        text += 'Сессий пока нет - добавьте первую 👇'
    buttons = [
        [_b('➕ Добавить сессию', SESSION_ADD)],
        [_b('🩺 Проверить сессии', SESSIONS_CHECK)],
        [_b('🗑️ Удалить сессию', SESSION_DELETE)],
        back(MAIN),
    ]
    return text, buttons


def session_delete_menu(sessions):
    text = '🗑️ **Удаление сессии**\n\nВыберите, какую сессию удалить:'
    buttons = [[_b(f"❌ {s['phone']}", DELETE_CONFIRM_PREFIX + s['phone'])]
               for s in sessions]
    buttons.append(back(SESSIONS))
    return text, buttons


def help_menu():
    text = f"""ℹ️ **ПОМОЩЬ**

**📥 Парсер**
• *Участники* - собирает список участников чата: конкретное число или все. Можно прислать несколько ссылок одним сообщением - результат объединится без повторов. Приватные чаты тоже поддерживаются: присылайте пригласительную ссылку `t.me/+...`, бот зайдёт в чат сам.
• *По сообщениям* - проходит по истории сообщений и собирает авторов. Работает даже там, где список участников скрыт. Тоже поддерживает несколько ссылок одним сообщением - чаты обрабатываются поочерёдно.
• *Все чаты аккаунта* - два варианта: по списку участников или по сообщениям. Бот проходит по всем группам и каналам аккаунта-сессии по очереди.
• В готовом .txt файле сверху написаны ссылки на чаты-источники, юзернеймы, кого можно добавлять, идут с символом `@`, а отдельно помечено, кого нельзя добавлять (и почему).

**📤 Инвайтер**
1. Нажимаете «Инвайтить максимум» или «⚡ Эффективный инвайт»
2. Отправляете .txt файл с юзернеймами
3. Отправляете ссылку на чат
• *Максимум*: сессии чередуются по {config.MAX_INVITES_PER_SESSION} инвайтов - самый надёжный режим.
• *⚡ Эффективный*: все сессии инвайтят ОДНОВРЕМЕННО - в разы быстрее (нужно 2+ сессий, оптимально 3+).
• *Спам-блок*: сессия сразу переключается и «отдыхает» {config.SPAMBLOCK_COOLDOWN // 60} минут, чтобы не усугубить блок.
• *Если все сессии в блоке*: бот подождёт, а после {config.MAX_FLOOD_CYCLES} кругов блока остановится и СОХРАНИТ остаток - потом нажмите «Продолжить», и инвайтинг пойдёт с места остановки (сохранение переживает перезапуск бота).

**⚙️ Сессии**
• Добавление аккаунта прямо в боте: отправляете номер - код придёт в Telegram.
• Чем больше сессий, тем больше людей можно добавить за один запуск.

**🌐 Прокси**
• Добавляете прокси списком (socks5/socks4/http/MTProto), бот проверяет их реальным подключением к Telegram и показывает пинг.
• Рабочие прокси автоматически выдаются сессиям при подключении (по кругу), нерабочие можно почистить одной кнопкой.
• Прокси = разные IP для сессий = меньше спам-блоков = больше добавленных людей.

**Файл для инвайтинга** - по одному username на строку (с `@` или без):
`@user_one`
`@user_two`
Файлы, которые парсер выдаёт сам, можно сразу отдавать инвайтеру."""
    return text, [back(MAIN)]


# ================= Подсказки для шагов ввода =================

def ask_chat_link(what):
    return (f'✅ Выбрано: **{what}**\n\n'
            'Отправьте ссылку на чат/канал.\nНапример: `https://t.me/chat_name`\n\n'
            'Для приватных чатов пришлите пригласительную ссылку '
            '(`https://t.me/+...`) - если сессия ещё не в чате, бот войдёт сам.')


def ask_chat_links_multi(what):
    return (f'✅ Выбрано: **{what}**\n\n'
            'Отправьте **одну или несколько ссылок одним сообщением** '
            '(каждую с новой строки или через пробел).\n'
            'Например:\n'
            '`https://t.me/chat_one`\n'
            '`https://t.me/chat_two`\n'
            '`https://t.me/+AbCdEfGh` (приватный чат)\n\n'
            'Результат по всем чатам объединится в один файл без повторов. '
            'В приватные чаты, куда сессия ещё не входит, бот зайдёт сам '
            'по пригласительной ссылке.')


def ask_phone():
    return ('📱 **Добавление сессии**\n\n'
            'Отправьте номер телефона в международном формате.\n'
            'Например: `+79123456789`')


def ask_code():
    return ('✅ Код отправлен в Telegram на этот номер!\n\n'
            'Введите код из сообщения (например: `12345`).\n'
            'Код действителен несколько минут.')


def ask_password():
    return ('🔐 На аккаунте включена двухфакторная защита.\n\n'
            'Введите пароль (Cloud Password):')


def ask_invite_file():
    return ('📁 **Инвайтинг - шаг 1/2**\n\n'
            'Отправьте **.txt файл** со списком пользователей '
            '(по одному username на строку).')


def ask_invite_link(count):
    return (f'✅ Загружено пользователей: **{count}**\n\n'
            '**Инвайтинг - шаг 2/2**\n'
            'Отправьте ссылку на чат, куда добавлять.\n'
            'Например: `https://t.me/your_chat`')


# ================= Прокси =================

PROXY_PAGE_SIZE = 8


def proxies_menu(summary):
    text = ('🌐 **ПРОКСИ**\n\n'
            'Прокси дают сессиям разные IP - это снижает риск спам-блока '
            'и позволяет добавить больше людей. Рабочие прокси автоматически '
            'назначаются сессиям при подключении.\n\n'
            '💡 Прокси почти не влияют на скорость - за неё отвечает '
            '«⚡ Эффективный инвайт». Зато они напрямую влияют на '
            'безопасность аккаунтов.\n\n'
            f'{summary}')
    buttons = [
        [_b('➕ Добавить прокси', PROXY_ADD)],
        [_b('✅ Проверить все', PROXY_CHECK)],
        [_b('🧹 Почистить нерабочие', PROXY_CLEAN)],
        [_b('📋 Список прокси', PROXY_LIST)],
        [_b('🗑️ Удалить все', PROXY_CLEAR)],
        back(MAIN),
    ]
    return text, buttons


def ask_proxies():
    return ('🌐 **Добавление прокси**\n\n'
            'Отправьте один или несколько прокси, **каждый с новой строки**.\n\n'
            'Поддерживаются форматы:\n'
            '`socks5://host:port`\n'
            '`socks5://login:pass@host:port`\n'
            '`http://host:port`\n'
            '`host:port:login:pass`\n'
            '`socks5 host:port`\n'
            '`https://t.me/proxy?server=...&port=...&secret=...` (MTProto)')


def proxy_list_menu(proxies, page=0):
    if not proxies:
        return ('📋 **Список прокси**\n\nСписок пуст - добавьте прокси.',
                [back(PROXIES)])
    pages = (len(proxies) + PROXY_PAGE_SIZE - 1) // PROXY_PAGE_SIZE
    page = max(0, min(page, pages - 1))
    icons = {'ok': '✅', 'dead': '❌', 'unknown': '❓'}
    text = (f'📋 **Список прокси** (стр. {page + 1}/{pages})\n\n'
            'Нажмите на прокси, чтобы удалить его.\n\n')
    start = page * PROXY_PAGE_SIZE
    buttons = []
    for i, p in enumerate(proxies[start:start + PROXY_PAGE_SIZE], start=start):
        icon = icons.get(p['status'], '❓')
        ping = f" · {p['ping']}ms" if p.get('ping') else ''
        buttons.append([_b(f"{icon} {p['type']}://{p['host']}:{p['port']}{ping}",
                           PROXY_DEL_PREFIX + str(i + 1))])
    if pages > 1:
        row = []
        if page > 0:
            row.append(_b('⬅️ Пред.', PROXY_PAGE_PREFIX + str(page - 1)))
        if page < pages - 1:
            row.append(_b('След. ➡️', PROXY_PAGE_PREFIX + str(page + 1)))
        buttons.append(row)
    buttons.append(back(PROXIES))
    return text, buttons
