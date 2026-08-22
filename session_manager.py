"""
Менеджер сессий Telegram-аккаунтов.

Отвечает за:
- добавление аккаунта прямо в боте (номер -> код -> пароль 2FA, если есть);
- хранение списка сессий в sessions/sessions.json;
- выдачу подключённых клиентов для парсинга и инвайтинга;
- удаление сессий вместе с файлами.
"""
import json
import logging
import os
from datetime import datetime

from telethon import TelegramClient
from telethon.network import ConnectionTcpMTProxyRandomizedIntermediate
from telethon.errors import (
    AuthKeyUnregisteredError,
    FloodWaitError,
    UserDeactivatedBanError,
    PasswordHashInvalidError,
    PhoneCodeEmptyError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    PhoneNumberUnoccupiedError,
    SessionPasswordNeededError,
)

import config
from proxy_manager import label as proxy_label, to_telethon
from validators import normalize_phone

logger = logging.getLogger(__name__)

# Статусы, которые менеджер возвращает обработчикам
OK = 'success'
CODE_SENT = 'code_sent'
NEED_2FA = 'password_required'
RETRY = 'retry'      # можно повторить ввод (код/пароль) без перезапуска
ERROR = 'error'      # процесс добавления завершен неудачно

# Статусы сессий (хранятся в sessions.json, видны в меню)
S_ACTIVE = 'active'      # сессия работает
S_SPAMBLOCK = 'spamblock'  # спам-блок Telegram (PeerFlood), отдыхает
S_DEAD = 'dead'          # сессия удалена / не авторизована / аккаунт заблокирован


class SessionManager:

    def __init__(self, proxy_manager=None):
        self.sm_proxy = proxy_manager
        self.sessions_file = os.path.join(config.SESSIONS_DIR, 'sessions.json')
        self.active_clients = {}    # телефон -> подключённый TelegramClient
        self.pending_sessions = {}  # телефон -> {'client', 'phone_code_hash'}
        self.client_proxy = {}      # телефон -> какой прокси сейчас у клиента
        self._client_phone = {}     # id(client) -> телефон (для поиска по клиенту)
        self.sessions_data = self._load()
        # Если бот перезапускали - спам-блоки могли уже истечь
        self._expire_spamblocks()

    # ================= Хранилище =================

    def _load(self):
        if os.path.exists(self.sessions_file):
            try:
                with open(self.sessions_file, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception as e:
                logger.error(f'Ошибка чтения sessions.json: {e}')
        return {}

    def _save(self):
        try:
            with open(self.sessions_file, 'w', encoding='utf-8') as f:
                json.dump(self.sessions_data, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.error(f'Ошибка сохранения sessions.json: {e}')

    # ================= Статусы сессий =================

    def set_status(self, phone, status, spamblock_seconds=None, reason=None):
        """
        Обновить статус сессии и сохранить его в sessions.json.
        spamblock_seconds - сколько ещё отдыхать после спам-блока.
        """
        data = self.sessions_data.get(phone)
        if not data:
            return
        data['status'] = status
        if reason:
            data['status_reason'] = reason
        else:
            data.pop('status_reason', None)
        if status == S_SPAMBLOCK and spamblock_seconds:
            until = datetime.now().timestamp() + spamblock_seconds
            data['spamblock_until'] = until
        else:
            data.pop('spamblock_until', None)
        self._save()
        logger.info(f'Статус сессии {phone}: {status}'
                    + (f' ({reason})' if reason else ''))

    def _expire_spamblocks(self):
        """Сессии, у которых спам-блок уже истёк, снова считать активными."""
        now = datetime.now().timestamp()
        changed = False
        for data in self.sessions_data.values():
            if (data.get('status') == S_SPAMBLOCK
                    and data.get('spamblock_until', 0) <= now):
                data['status'] = S_ACTIVE
                data.pop('spamblock_until', None)
                changed = True
        if changed:
            self._save()

    def phone_of(self, client):
        """Телефон по подключённому клиенту (или None)."""
        return self._client_phone.get(id(client))

    def _register(self, phone, client):
        self._client_phone[id(client)] = phone

    @staticmethod
    def _session_path(phone):
        digits = ''.join(ch for ch in phone if ch.isdigit())
        return os.path.join(config.SESSIONS_DIR, f'session_{digits}')

    def _make_client(self, phone, proxy_spec=None):
        """Создать клиент сессии, при необходимости - через прокси."""
        kwargs = {}
        if proxy_spec:
            kwargs['proxy'] = to_telethon(proxy_spec)
            if proxy_spec['type'] == 'mtproto':
                kwargs['connection'] = ConnectionTcpMTProxyRandomizedIntermediate
        return TelegramClient(self._session_path(phone),
                              config.API_ID, config.API_HASH, **kwargs)

    async def _with_proxy(self, phone, client):
        """
        Попробовать перевести подключённый клиент на рабочий прокси.
        Если прокси нет или он не работает - остаёмся на прямом соединении.
        """
        if not self.sm_proxy:
            return client
        spec = self.sm_proxy.next_working()
        if not spec:
            self.client_proxy.pop(phone, None)
            return client
        try:
            if client.is_connected():
                await client.disconnect()
        except Exception:
            pass
        proxied = self._make_client(phone, spec)
        try:
            await proxied.connect()
            if await proxied.is_user_authorized():
                self.client_proxy[phone] = proxy_label(spec)
                logger.info(f'Сессия {phone} работает через прокси '
                            f'{proxy_label(spec)}')
                return proxied
        except Exception as e:
            logger.warning(f'Прокси {proxy_label(spec)} не подошёл '
                           f'сессии {phone}: {e}')
        # Откат: прямое соединение
        try:
            await proxied.disconnect()
        except Exception:
            pass
        direct = self._make_client(phone)
        try:
            await direct.connect()
            if await direct.is_user_authorized():
                self.client_proxy.pop(phone, None)
                return direct
            await direct.disconnect()
        except Exception as e:
            logger.error(f'Не удалось переподключить сессию {phone} '
                         f'напрямую: {e}')
        return client

    # ================= Добавление сессии =================

    async def start_session(self, phone):
        """Отправить код подтверждения на номер. Валидация - ДО Telegram."""
        phone = normalize_phone(phone)
        if not phone:
            return {'status': ERROR, 'error': 'Неверный номер. Пример: +79123456789'}
        if phone in self.sessions_data:
            return {'status': ERROR, 'error': 'Эта сессия уже добавлена'}

        # Сбрасываем предыдущую незавершенную попытку по этому номеру
        await self.cancel_pending(phone)

        client = None
        try:
            client = TelegramClient(self._session_path(phone),
                                    config.API_ID, config.API_HASH)
            await client.connect()
            result = await client.send_code_request(phone)

            if not result or not result.phone_code_hash:
                await client.disconnect()
                return {'status': ERROR,
                        'error': 'Telegram не вернул код. Попробуйте через пару минут.'}

            self.pending_sessions[phone] = {
                'client': client,
                'phone_code_hash': result.phone_code_hash,
            }
            logger.info(f'Код отправлен на {phone}')
            return {'status': CODE_SENT, 'phone': phone}

        except PhoneNumberInvalidError:
            return await self._fail(client, 'Неверный номер телефона')
        except PhoneNumberUnoccupiedError:
            return await self._fail(client, 'Этот номер не зарегистрирован в Telegram')
        except FloodWaitError as e:
            return await self._fail(client, f'Слишком много попыток. Подождите {e.seconds} сек.')
        except (ConnectionError, TimeoutError, OSError):
            return await self._fail(client, 'Не удалось подключиться к Telegram. Проверьте интернет.')
        except Exception as e:
            logger.error(f'start_session: {e}')
            return await self._fail(client, str(e))

    async def verify_code(self, phone, code):
        """Проверить код из Telegram."""
        pending = self.pending_sessions.get(phone)
        if not pending:
            return {'status': ERROR, 'error': 'Сессия не найдена. Начните добавление заново.'}

        client = pending['client']
        try:
            await client.sign_in(phone, code, phone_code_hash=pending['phone_code_hash'])
        except SessionPasswordNeededError:
            return {'status': NEED_2FA, 'phone': phone}
        except (PhoneCodeInvalidError, PhoneCodeEmptyError):
            # Не убиваем процесс - даём ввести код заново
            return {'status': RETRY, 'error': 'Неверный код. Попробуйте ещё раз:'}
        except PhoneCodeExpiredError:
            await self.cancel_pending(phone)
            return {'status': ERROR, 'error': 'Код истёк. Начните добавление заново.'}
        except FloodWaitError as e:
            return {'status': RETRY,
                    'error': f'Слишком много попыток. Подождите {e.seconds} сек и повторите:'}
        except Exception as e:
            logger.error(f'verify_code: {e}')
            await self.cancel_pending(phone)
            return {'status': ERROR, 'error': str(e)}

        return await self._finish(phone, client)

    async def verify_password(self, phone, password):
        """Проверить пароль двухфакторной защиты."""
        pending = self.pending_sessions.get(phone)
        if not pending:
            return {'status': ERROR, 'error': 'Сессия не найдена. Начните добавление заново.'}
        if not password:
            return {'status': RETRY, 'error': 'Пароль не может быть пустым. Введите пароль:'}

        client = pending['client']
        try:
            await client.sign_in(password=password)
        except PasswordHashInvalidError:
            return {'status': RETRY, 'error': 'Неверный пароль. Попробуйте ещё раз:'}
        except FloodWaitError as e:
            return {'status': RETRY, 'error': f'Подождите {e.seconds} сек и повторите:'}
        except Exception as e:
            logger.error(f'verify_password: {e}')
            await self.cancel_pending(phone)
            return {'status': ERROR, 'error': str(e)}

        return await self._finish(phone, client)

    async def _finish(self, phone, client):
        """Успешное завершение добавления сессии."""
        # Сразу пробуем посадить новую сессию на рабочий прокси
        client = await self._with_proxy(phone, client)
        self.sessions_data[phone] = {
            'phone': phone,
            'added_date': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            'status': 'active',
        }
        self._save()
        self.active_clients[phone] = client
        self._register(phone, client)
        self.pending_sessions.pop(phone, None)
        logger.info(f'Сессия добавлена: {phone}')
        return {'status': OK, 'phone': phone}

    async def cancel_pending(self, phone):
        """Отменить незавершенное добавление (отключить висящий клиент)."""
        pending = self.pending_sessions.pop(phone, None)
        if pending:
            try:
                client = pending.get('client')
                if client and client.is_connected():
                    await client.disconnect()
            except Exception as e:
                logger.warning(f'cancel_pending: {e}')

    @staticmethod
    async def _fail(client, error):
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass
        return {'status': ERROR, 'error': error}

    # ================= Получение клиентов =================

    def get_all_sessions(self):
        """Список сессий для меню (со статусом и временем спам-блока)."""
        now = datetime.now().timestamp()
        result = []
        for p, data in self.sessions_data.items():
            status = data.get('status', S_ACTIVE)
            spamblock_until = data.get('spamblock_until')
            if status == S_SPAMBLOCK and (not spamblock_until
                                          or spamblock_until <= now):
                status = S_ACTIVE  # блок уже истёк
            result.append({
                'phone': p,
                'added_date': data.get('added_date', '?'),
                'status': status,
                'status_reason': data.get('status_reason'),
                'spamblock_until': spamblock_until if status == S_SPAMBLOCK
                else None,
                'proxy': self.client_proxy.get(p),
            })
        return result

    async def check_sessions(self, progress=None):
        """
        Проверить все сессии живым подключением:
        - подключается к Telegram;
        - если сессия не авторизована (удалена/слита) или аккаунт
          забанен - помечает её 'dead';
        - истёкшие спам-блоки сбрасывает в 'active'.
        Возвращает список статусов после проверки.
        """
        checked = []
        for i, phone in enumerate(list(self.sessions_data), 1):
            data = self.sessions_data[phone]
            client = self.active_clients.get(phone)
            try:
                if progress:
                    await progress(f'🩺 Проверяю сессии: {i}/'
                                   f'{len(self.sessions_data)} (`{phone}`)...')
                if not (client and client.is_connected()):
                    client = await self._connect_saved(phone)
                if client is None:
                    status = data.get('status', S_DEAD)
                else:
                    me = await client.get_me()
                    if me is None:
                        self.set_status(phone, S_DEAD,
                                        reason='не авторизована')
                        status = S_DEAD
                    else:
                        # рабочая сессия: снимаем истёкший спам-блок
                        if data.get('status') == S_SPAMBLOCK:
                            until = data.get('spamblock_until', 0)
                            if until <= datetime.now().timestamp():
                                self.set_status(phone, S_ACTIVE)
                        status = self.sessions_data[phone].get('status',
                                                               S_ACTIVE)
            except (AuthKeyUnregisteredError, UserDeactivatedBanError) as e:
                self.set_status(phone, S_DEAD,
                                reason='сессия удалена или аккаунт заблокирован')
                status = S_DEAD
                logger.warning(f'Проверка сессии {phone}: {type(e).__name__}')
            except Exception as e:
                logger.warning(f'Проверка сессии {phone} не удалась: {e}')
                status = data.get('status', '?')  # сеть/прокси - не меняем
            checked.append((phone, status))
        return checked

    async def _connect_saved(self, phone):
        """Подключить сохранённую сессию. Возвращает клиент или None."""
        dead_reason = None
        try:
            client = self._make_client(phone)
            await client.connect()
            if await client.is_user_authorized():
                client = await self._with_proxy(phone, client)
                self.active_clients[phone] = client
                self._register(phone, client)
                # сессия жива - истёкший спам-блок снимаем
                data = self.sessions_data.get(phone, {})
                if data.get('status') in (S_DEAD, None):
                    data['status'] = S_ACTIVE
                    data.pop('status_reason', None)
                    self._save()
                elif (data.get('status') == S_SPAMBLOCK
                        and data.get('spamblock_until', 0)
                        <= datetime.now().timestamp()):
                    self.set_status(phone, S_ACTIVE)
                return client
            dead_reason = 'не авторизована (сессия удалена или аккаунт заблокирован)'
            logger.warning(f'Сессия не авторизована: {phone}')
            await client.disconnect()
        except (AuthKeyUnregisteredError, UserDeactivatedBanError) as e:
            dead_reason = 'сессия удалена или аккаунт заблокирован Telegram'
            logger.warning(f'Сессия {phone} недействительна: {e}')
        except Exception as e:
            logger.error(f'Ошибка подключения сессии {phone}: {e}')
        if dead_reason:
            self.active_clients.pop(phone, None)
            self.set_status(phone, S_DEAD, reason=dead_reason)
        return None

    async def get_client(self):
        """Один любой активный клиент (для парсинга)."""
        for client in self.active_clients.values():
            if client.is_connected():
                return client
        for phone, data in self.sessions_data.items():
            if data.get('status') == S_DEAD:
                continue  # мёртвые сессии не подключаем
            client = await self._connect_saved(phone)
            if client:
                return client
        return None

    async def get_client_by_phone(self, phone):
        """Клиент конкретной сессии (для парсинга выбранным аккаунтом)."""
        if phone not in self.sessions_data:
            return None
        client = self.active_clients.get(phone)
        if client and client.is_connected():
            return client
        return await self._connect_saved(phone)

    async def get_clients(self):
        """Все активные клиенты (для инвайтинга с ротацией)."""
        clients = []
        for phone, data in list(self.sessions_data.items()):
            if data.get('status') == S_DEAD:
                continue  # удалённая/забаненная сессия не участвует
            client = self.active_clients.get(phone)
            if client and client.is_connected():
                clients.append(client)
                continue
            client = await self._connect_saved(phone)
            if client:
                clients.append(client)
        return clients

    # ================= Удаление =================

    async def delete_session(self, phone):
        """Удалить сессию: клиент, запись и файлы."""
        try:
            client = self.active_clients.pop(phone, None)
            if client:
                self._client_phone.pop(id(client), None)
                try:
                    if client.is_connected():
                        await client.disconnect()
                except Exception:
                    pass
            await self.cancel_pending(phone)

            if self.sessions_data.pop(phone, None) is not None:
                self._save()

            for suffix in ('.session', '.session-journal'):
                path = self._session_path(phone) + suffix
                if os.path.exists(path):
                    try:
                        os.remove(path)
                    except Exception as e:
                        logger.warning(f'Не удалось удалить {path}: {e}')

            logger.info(f'Сессия удалена: {phone}')
            return True
        except Exception as e:
            logger.error(f'delete_session: {e}')
            return False

    async def disconnect_all(self):
        """Отключить все клиенты (вызывается при остановке бота)."""
        for phone in list(self.active_clients):
            try:
                client = self.active_clients[phone]
                if client.is_connected():
                    await client.disconnect()
            except Exception:
                pass
        self.active_clients.clear()
        for phone in list(self.pending_sessions):
            await self.cancel_pending(phone)
