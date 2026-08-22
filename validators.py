"""
Валидация и нормализация ЛЮБОГО пользовательского ввода.
Все проверки выполняются ДО отправки чего-либо в Telegram,
чтобы ни один некорректный ввод не мог уронить бота.
"""
import re

# Username Telegram: 5-32 символа, латиница/цифры/подчеркивание
USERNAME_RE = re.compile(r'^[A-Za-z0-9_]{5,32}$')
# Ссылка на чат: t.me/..., telegram.me/... или просто username чата
CHAT_LINK_RE = re.compile(
    r'^(?:https?://)?(?:www\.)?(?:t(?:elegram)?\.me/)?[A-Za-z][A-Za-z0-9_]{4,}$')
# Пригласительная ссылка приватного чата: t.me/+hash или t.me/joinchat/hash
# (?![0-9]+$) - хэш не может быть только из цифр, чтобы не путать
# приватную ссылку с номером телефона ('+79123456789')
INVITE_LINK_RE = re.compile(
    r'^(?:https?://)?(?:www\.)?(?:t(?:elegram)?\.me/)?'
    r'(?:\+|(?:joinchat/))(?![0-9]+$)[A-Za-z0-9_-]{5,}$')
# Код подтверждения Telegram: 4-8 цифр (обычно 5)
CODE_RE = re.compile(r'^\d{4,8}$')
# Длина номера телефона в цифрах
PHONE_MIN_DIGITS = 7
PHONE_MAX_DIGITS = 15


def normalize_phone(raw):
    """
    Привести номер к виду +79123456789.
    Понимает '+7 (912) 345-67-89', '89123456789' и т.п.
    Возвращает None, если это не похоже на номер.
    """
    if not raw or not isinstance(raw, str):
        return None
    digits = re.sub(r'\D', '', raw)
    if not (PHONE_MIN_DIGITS <= len(digits) <= PHONE_MAX_DIGITS):
        return None
    return '+' + digits


def clean_code(raw):
    """Оставить в коде только цифры ('123 45' / '12-345' -> '12345')."""
    if not raw or not isinstance(raw, str):
        return ''
    return re.sub(r'\D', '', raw)


def is_valid_code(code):
    """Проверить, что код похож на код Telegram."""
    return bool(code and CODE_RE.match(code))


def normalize_username(raw):
    """
    Привести строку к чистому username.
    Понимает 'username', '@username', 'https://t.me/username'.
    Возвращает None, если строка не похожа на username.
    """
    if not raw or not isinstance(raw, str):
        return None
    username = raw.strip()
    if 't.me/' in username:
        username = username.split('t.me/')[-1].split('/')[0].split('?')[0]
    username = username.lstrip('@').strip()
    return username if USERNAME_RE.match(username) else None


def looks_like_chat_link(raw):
    """
    Похоже ли на ссылку на чат / username канала / пригласительную ссылку.
    Понимает: 'https://t.me/name', 't.me/name', '@name', 'name',
    'https://t.me/+AbCdEf', 't.me/joinchat/AbCdEf'.
    Простые слова ('hello') не проходят проверку.
    """
    if not raw or not isinstance(raw, str):
        return False
    text = raw.strip().lstrip('@')
    if not text or ' ' in text:
        return False
    return bool(CHAT_LINK_RE.match(text) or INVITE_LINK_RE.match(text))


def extract_chat_links(raw):
    """
    Достать все ссылки на чаты из одного сообщения.
    Пользователь может прислать несколько ссылок через пробел/перенос строки,
    с запятыми. Повторы убираются (с учётом регистра Telegram).
    Возвращает список проверенных ссылок.
    """
    if not raw or not isinstance(raw, str):
        return []
    tokens = re.split(r'[\s,;]+', raw.strip())
    links, seen = [], set()
    for token in tokens:
        token = token.strip('.,!?()[]')
        if looks_like_chat_link(token):
            # Хэши приватных ссылок регистрозависимые - их не нижним регистром
            key = token if '+' in token else token.lower()
            if key not in seen:
                seen.add(key)
                links.append(token)
    return links


def read_usernames_file(path):
    """
    Прочитать файл со списком пользователей.
    Строки-комментарии (начинаются с #) пропускаются - можно скармливать
    боту файлы, которые он сам же напарсил ранее.
    Пробуем несколько кодировок: UTF-8, Windows-1251, Latin-1.

    Возвращает (список строк, None) при успехе или (None, текст ошибки).
    """
    for encoding in ('utf-8-sig', 'cp1251', 'latin-1'):
        try:
            with open(path, 'r', encoding=encoding) as f:
                lines = [ln.strip() for ln in f
                         if ln.strip() and not ln.strip().startswith('#')]
            return lines, None
        except UnicodeDecodeError:
            continue
        except OSError as e:
            return None, f'Не удалось прочитать файл: {e}'
    return None, 'Не удалось определить кодировку файла. Сохраните его в UTF-8 и отправьте снова.'
