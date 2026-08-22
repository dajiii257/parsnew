"""
Парсер пользователей Telegram.

Режимы:
1. parse_members         - из списка участников одного чата (число или 'all');
2. parse_members_multi   - из нескольких чатов за один запуск (ссылки в одном
   сообщении), результат объединяется в один файл без повторов;
3. parse_all_chats       - все чаты аккаунта-сессии по списку участников;
4. parse_messages        - по истории сообщений одного чата: работает даже там,
   где список участников скрыт. Повторяющиеся авторы пропускаются;
5. parse_messages_multi  - по сообщениям нескольких чатов за один запуск;
6. parse_all_chats_messages - по сообщениям всех чатов аккаунта поочерёдно.

Результат сохраняется в .txt файл: ссылки-источники пишутся сверху
в виде комментариев, юзернеймы, кого можно добавлять, - с символом @,
отдельный блок - кого нельзя добавлять (с причиной).
"""
import asyncio
import functools
import logging
import os
from datetime import datetime

from telethon.errors import (
    ChatAdminRequiredError,
    ChannelPrivateError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    InviteRequestSentError,
    UsernameInvalidError,
)
from telethon.tl.functions.channels import GetParticipantsRequest
from telethon.tl.functions.messages import (CheckChatInviteRequest,
                                            ImportChatInviteRequest)
from telethon.tl.types import ChannelParticipantsSearch
from telethon.utils import parse_username

import config

logger = logging.getLogger(__name__)

SEP = '#' + '=' * 60
PARTICIPANTS_PAGE = 200  # максимум участников за один запрос Telegram


def _user_name(user):
    """Имя пользователя для комментария в файле."""
    first = getattr(user, 'first_name', '') or ''
    last = getattr(user, 'last_name', '') or ''
    return f'{first} {last}'.strip() or 'Unknown'


def _run_guard(fn):
    """Сброс флага остановки и учёт «парсинг запущен» для публичных методов."""
    @functools.wraps(fn)
    async def wrapper(self, *args, **kwargs):
        self._stop = False
        self._running = True
        try:
            return await fn(self, *args, **kwargs)
        finally:
            self._running = False
    return wrapper


class TgParser:

    def __init__(self, session_manager):
        self.sm = session_manager
        # Остановка по кнопке «⏹ Остановить»
        self._stop = False
        self._running = False

    def request_stop(self):
        """Кнопка «⏹ Остановить»: прервать текущий парсинг."""
        self._stop = True
        logger.info('Запрошена остановка парсинга')

    def is_running(self):
        return self._running

    # ================= Вспомогательные =================

    async def _pick_client(self, phone=None):
        """
        Клиент для парсинга: указанный (phone) или любой активный.
        Если выбранная сессия недоступна - пробуем любую другую.
        """
        if phone:
            client = await self.sm.get_client_by_phone(phone)
            if client:
                return client
            logger.warning(f'Выбранная сессия {phone} недоступна - '
                           'беру любую активную')
        return await self.sm.get_client()

    async def _resolve_chat(self, client, link):
        """Получить чат по ссылке. Возвращает (chat, None) или (None, ошибка).

        Понимает и пригласительные ссылки приватных чатов (t.me/+hash):
        если сессия уже в чате - вернёт его сразу, если нет - войдёт
        по ссылке автоматически.
        """
        link = link.strip()
        try:
            chat = await client.get_entity(link)
            return chat, None
        except ValueError:
            pass  # ниже пробуем как пригласительную ссылку
        except UsernameInvalidError:
            return None, 'Неверный username чата.'
        except ChannelPrivateError:
            return None, 'Чат приватный - аккаунт-сессия должен сначала вступить в него.'
        except Exception as e:
            return None, f'Не удалось получить чат: {e}'

        invite_hash, is_join = parse_username(link)
        if not is_join or not invite_hash:
            return None, ('Не удалось найти чат по этой ссылке. Если чат приватный - '
                          'пришлите пригласительную ссылку вида t.me/+...')
        try:
            invite = await client(CheckChatInviteRequest(invite_hash))
            chat = getattr(invite, 'chat', None)  # ChatInviteAlready
            if chat is not None:
                return chat, None
            # Сессия ещё не в чате - входим по пригласительной ссылке
            res = await client(ImportChatInviteRequest(invite_hash))
            chats = getattr(res, 'chats', None) or []
            if chats:
                logger.info(f'Сессия вошла в приватный чат по ссылке {link}')
                return chats[0], None
            return None, 'Не удалось войти в чат по пригласительной ссылке.'
        except InviteRequestSentError:
            return None, ('В этом чате включены заявки на вступление: '
                          'сначала админ должен одобрить заявку аккаунта.')
        except InviteHashExpiredError:
            return None, 'Пригласительная ссылка истекла - запросите новую.'
        except InviteHashInvalidError:
            return None, 'Пригласительная ссылка недействительна.'
        except ChannelPrivateError:
            return None, 'Чат приватный, по этой ссылке войти нельзя.'
        except FloodWaitError:
            raise
        except Exception as e:
            logger.error(f'Вход по пригласительной ссылке {link}: {e}')
            return None, f'Не удалось войти в чат по пригласительной ссылке: {e}'

    @staticmethod
    def _split_users(users):
        """
        Разделить пользователей:
        can_add  - кого можно приглашать (есть username, не бот, не удалён);
        cant_add - список (пользователь, причина).
        """
        can_add, cant_add = [], []
        for user in users:
            if getattr(user, 'deleted', False):
                cant_add.append((user, 'удалённый аккаунт'))
            elif getattr(user, 'bot', False):
                cant_add.append((user, 'это бот'))
            elif getattr(user, 'username', None):
                can_add.append(user)
            else:
                cant_add.append((user, 'нет username'))
        return can_add, cant_add

    @staticmethod
    def _save_file(prefix, sources, stat_lines, can_add, cant_add):
        """
        Сохранить результат парсинга.
        sources - список строк-источников: пишутся в самом верху файла
        в виде комментариев.
        Юзернеймы, кого можно добавлять, записываются с символом @.
        """
        ts = datetime.now().strftime('%Y%m%d_%H%M%S')
        path = os.path.join(config.PARSED_DIR, f'{prefix}_{ts}.txt')
        with open(path, 'w', encoding='utf-8') as f:
            for src in sources:
                f.write(f'# {src}\n')
            f.write(f"# Дата: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            for line in stat_lines:
                f.write(f'# {line}\n')
            f.write(SEP + '\n\n')

            if can_add:
                f.write('# === МОЖНО ДОБАВЛЯТЬ (username) ===\n')
                for user in can_add:
                    f.write(f'@{user.username}\n')
                f.write('\n')

            if cant_add:
                f.write('# === НЕЛЬЗЯ ДОБАВИТЬ (с причинами) ===\n')
                for user, reason in cant_add:
                    f.write(f'# ID:{user.id} - {_user_name(user)} ({reason})\n')
        return path

    # ================= Сбор участников (вспомогательный) =================

    async def _collect_members(self, client, chat, count, progress, label):
        """
        Собрать участников чата постранично.
        count - число или 'all' (все участники).
        Возвращает список пользователей; ошибки кидаются наверх.
        """
        users = []
        offset = 0
        while count == 'all' or len(users) < count:
            if self._stop:  # кнопка «⏹ Остановить»
                break
            part = await client(GetParticipantsRequest(
                chat, ChannelParticipantsSearch(''),
                offset, PARTICIPANTS_PAGE, hash=0))
            if not part.users:
                break
            users.extend(part.users)
            offset += len(part.users)
            await progress.update(
                f'⏳ Парсинг участников из «{label}»...\n'
                f'📊 Прогресс: {len(users)}' +
                ('' if count == 'all' else f'/{count}'))
            # Если собрано достаточно или участники кончились - не ждём
            if count != 'all' and len(users) >= count:
                break
            if len(part.users) < PARTICIPANTS_PAGE:
                break
            await asyncio.sleep(1)
        return users

    @staticmethod
    def _dedup_users(users):
        """Убрать повторы по ID, сохранив порядок."""
        seen, unique = set(), []
        for u in users:
            if u.id not in seen:
                seen.add(u.id)
                unique.append(u)
        return unique

    @staticmethod
    async def _collect_by_messages(client, chat, limit, progress=None, label=''):
        """
        Пройти по истории сообщений чата и собрать авторов (без повторов).
        limit - число сообщений или 'all'.
        Возвращает (список пользователей, сколько сообщений проверено).
        Ошибки (в т.ч. FloodWaitError) кидаются наверх.
        """
        unique = {}
        checked = 0
        tg_limit = None if limit == 'all' else limit
        async for message in client.iter_messages(chat, limit=tg_limit):
            if self._stop:  # кнопка «⏹ Остановить»
                break
            checked += 1
            # Отправитель берётся из кеша сообщения - БЕЗ сетевых запросов,
            # иначе парсинг десятков тысяч сообщений занял бы часы.
            # Ботов и удалённые аккаунты НЕ отсеиваем здесь: их отметит
            # _split_users в блоке «нельзя добавить» с указанием причины.
            sender = message.sender
            if sender and sender.id not in unique:  # повтор - пропускаем
                unique[sender.id] = sender
            if progress and checked % 100 == 0:
                await progress.update(
                    f'💬 {label}Проверено сообщений: {checked}\n'
                    f'👥 Найдено пользователей: {len(unique)}')
            if checked % 500 == 0:
                await asyncio.sleep(0.5)
        return list(unique.values()), checked

    async def _scan_messages_with_retry(self, client, chat, limit, progress,
                                        label, errors, link):
        """
        Скан сообщений с одной повторной попыткой при флуд-лимите.
        Возвращает (users, checked) или (None, 0) - причина уже в errors.
        """
        for attempt in (1, 2):
            try:
                return await self._collect_by_messages(
                    client, chat, limit, progress, label)
            except FloodWaitError as e:
                if attempt == 1 and e.seconds <= 120 and not self._stop:
                    await progress.force_update(
                        f'⏸️ Ограничение Telegram: жду {e.seconds} сек...')
                    # Ждём по 1 сек, чтобы остановка сработала быстро
                    for _ in range(e.seconds):
                        if self._stop:
                            break
                        await asyncio.sleep(1)
                    if self._stop:
                        return None, 0
                    continue
                errors.append((link, f'флуд-лимит Telegram (~{e.seconds} сек)'))
                return None, 0
            except Exception as e:
                logger.error(f'iter_messages ({link}): {e}')
                errors.append((link, f'не удалось прочитать сообщения: {str(e)[:60]}'))
                return None, 0
        return None, 0

    async def _get_account_chats(self, client):
        """Все группы и каналы из диалогов аккаунта (без личных переписок)."""
        dialogs = await client.get_dialogs(limit=None)
        chats = []
        for dialog in dialogs:
            if getattr(dialog, 'left', False) or getattr(dialog, 'archived', False):
                continue
            entity = dialog.entity
            is_group = getattr(entity, 'megagroup', False) or \
                getattr(entity, 'gigagroup', False) or entity.__class__.__name__ == 'Chat'
            is_channel = getattr(entity, 'broadcast', False)
            if is_group or is_channel:
                chats.append(entity)
        return chats

    @staticmethod
    def _chat_link(chat):
        """Ссылка на чат для отчёта (для приватных - ID)."""
        if getattr(chat, 'username', None):
            return f'https://t.me/{chat.username}'
        return f'id{chat.id}'

    # ================= Парсинг участников: один чат =================

    @_run_guard
    async def parse_members(self, chat_link, count, progress, phone=None):
        """Спарсить до count участников чата (count='all' - всех)."""
        client = await self._pick_client(phone)
        if not client:
            return {'success': False,
                    'error': 'Нет активных сессий. Добавьте хотя бы одну в разделе «Сессии».'}

        chat, error = await self._resolve_chat(client, chat_link)
        if error:
            return {'success': False, 'error': error}

        title = getattr(chat, 'title', 'Unknown')
        count_label = 'всех участников' if count == 'all' else f'{count} участников'
        await progress.force_update(
            f'⏳ Парсинг {count_label} из «{title}»...')

        try:
            users = await self._collect_members(client, chat, count, progress, title)
        except ChatAdminRequiredError:
            return {'success': False,
                    'error': 'Список участников этого чата видят только администраторы. '
                             'Используйте «Парсинг по сообщениям» - он работает в таких чатах.'}
        except FloodWaitError as e:
            return {'success': False,
                    'error': f'Telegram ограничил запросы. Подождите ~{e.seconds} сек и попробуйте снова.'}
        except Exception as e:
            logger.error(f'GetParticipants: {e}')
            users = []

        if not users:
            if self._stop:
                return {'success': False, 'stopped': True,
                        'error': 'Парсинг остановлен - ничего не собрано.'}
            return {'success': False,
                    'error': 'Не удалось получить ни одного участника из этого чата.'}

        unique = self._dedup_users(users)
        if count != 'all':
            unique = unique[:count]

        await progress.force_update(
            f'🔍 Проверяю, кого можно добавить (найдено: {len(unique)})...')
        can_add, cant_add = self._split_users(unique)

        path = self._save_file(
            'members',
            [f'Источник: {chat_link}', f'Чат: {title}'],
            ['Метод: список участников',
             f'Всего спарсено: {len(unique)}',
             f'Можно добавить: {len(can_add)}',
             f'Нельзя добавить: {len(cant_add)}'],
            can_add, cant_add)

        return {'success': True, 'parsed': len(unique),
                'can_add': len(can_add), 'cant_add': len(cant_add), 'file': path,
                'stopped': self._stop}

    # ============ Парсинг участников: несколько чатов ============

    @_run_guard
    async def parse_members_multi(self, chat_links, count, progress,
                                  phone=None):
        """
        Спарсить участников из нескольких чатов за один запуск.
        Результат объединяется в один файл, повторы между чатами убираются.
        Ошибка в одном чате не останавливает остальные.
        """
        client = await self._pick_client(phone)
        if not client:
            return {'success': False,
                    'error': 'Нет активных сессий. Добавьте хотя бы одну в разделе «Сессии».'}

        collected, seen_ids = [], set()
        sources, stat_lines, errors = [], [], []

        for i, link in enumerate(chat_links, 1):
            if self._stop:  # кнопка «⏹ Остановить»
                break
            chat, error = await self._resolve_chat(client, link)
            if error:
                errors.append((link, error))
                await progress.force_update(
                    f'❌ Чат {i}/{len(chat_links)}: не получилось. Перехожу к следующему...')
                continue

            title = getattr(chat, 'title', link)
            await progress.force_update(
                f'⏳ Чат {i}/{len(chat_links)}: «{title}»\n'
                f'👥 Всего собрано: {len(collected)}')

            try:
                users = await self._collect_members(client, chat, count,
                                                    progress, title)
            except ChatAdminRequiredError:
                errors.append((link, 'список участников видят только администраторы'))
                continue
            except FloodWaitError as e:
                errors.append((link, f'флуд-лимит Telegram (~{e.seconds} сек)'))
                continue
            except Exception as e:
                logger.error(f'GetParticipants ({link}): {e}')
                errors.append((link, f'ошибка: {e}'))
                continue

            if not users:
                errors.append((link, 'участники не получены'))
                continue

            new_in_chat = 0
            for u in users:
                if u.id not in seen_ids:
                    seen_ids.add(u.id)
                    collected.append(u)
                    new_in_chat += 1
            sources.append(f'Источник: {link} - «{title}»')
            stat_lines.append(f'{title}: получено {len(users)}, новых {new_in_chat}')
            await asyncio.sleep(1)

        if not collected:
            if self._stop:
                return {'success': False, 'stopped': True,
                        'error': 'Парсинг остановлен - ничего не собрано.'}
            detail = '\n'.join(f'• {ln}: {er}' for ln, er in errors)
            return {'success': False,
                    'error': 'Не удалось собрать участников ни в одном из чатов.'
                             + (f'\n\n{detail}' if detail else '')}

        await progress.force_update(
            f'🔍 Проверяю, кого можно добавить (найдено: {len(collected)})...')
        can_add, cant_add = self._split_users(collected)

        stat = ['Метод: список участников, несколько чатов',
                f'Чатов обработано: {len(chat_links) - len(errors)} из {len(chat_links)}',
                f'Уникальных пользователей: {len(collected)}',
                f'Можно добавить: {len(can_add)}',
                f'Нельзя добавить: {len(cant_add)}']
        for ln, er in errors:
            stat.append(f'ПРОПУЩЕН: {ln} ({er})')

        path = self._save_file('members_multi', sources, stat, can_add, cant_add)

        return {'success': True, 'parsed': len(collected),
                'can_add': len(can_add), 'cant_add': len(cant_add),
                'chats_ok': len(chat_links) - len(errors),
                'chats_total': len(chat_links),
                'errors': errors, 'file': path,
                'stopped': self._stop}

    # ============ Парсинг всех чатов аккаунта ============

    @_run_guard
    async def parse_all_chats(self, count, progress, phone=None):
        """
        Пройти по всем диалогам аккаунта-сессии и собрать участников
        из всех групп и каналов в один общий файл.
        count - сколько участников брать с каждого чата ('all' - всех).
        Если список чата скрыт - запасной режим: авторы последних сообщений.
        """
        client = await self._pick_client(phone)
        if not client:
            return {'success': False,
                    'error': 'Нет активных сессий. Добавьте хотя бы одну в разделе «Сессии».'}

        await progress.force_update('⏳ Собираю список чатов аккаунта...')
        try:
            chats = await self._get_account_chats(client)
        except Exception as e:
            logger.error(f'get_dialogs: {e}')
            return {'success': False,
                    'error': f'Не удалось получить список диалогов аккаунта: {e}'}

        if not chats:
            return {'success': False,
                    'error': 'В диалогах аккаунта не найдено ни одной группы или канала.'}

        collected, seen_ids = [], set()
        sources, stat_lines = [], []
        ok_count, skipped = 0, 0
        per_chat = None if count == 'all' else count

        for i, chat in enumerate(chats, 1):
            if self._stop:  # кнопка «⏹ Остановить»
                break
            title = getattr(chat, 'title', 'Unknown')
            await progress.force_update(
                f'⏳ Чат {i}/{len(chats)}: «{title}»\n'
                f'👥 Всего собрано: {len(collected)}')
            try:
                users = await self._collect_members(client, chat, count, progress, title)
                method = 'участники'
            except ChatAdminRequiredError:
                # Список скрыт - собираем авторов последних сообщений
                tmp_errors = []
                users, _ = await self._scan_messages_with_retry(
                    client, chat, config.ALL_CHATS_FALLBACK_MESSAGES,
                    progress, f'«{title}»: ', tmp_errors, title)
                if users is None:
                    reason = tmp_errors[0][1] if tmp_errors else 'нет доступа'
                    stat_lines.append(f'ПРОПУЩЕН: {title} ({reason})')
                    skipped += 1
                    continue
                method = f'сообщения (список скрыт, последние {config.ALL_CHATS_FALLBACK_MESSAGES})'
            except FloodWaitError as e:
                stat_lines.append(f'ПРОПУЩЕН: {title} (флуд-лимит ~{e.seconds} сек)')
                skipped += 1
                await asyncio.sleep(min(e.seconds, 60))
                continue
            except Exception as e:
                logger.warning(f'Чат «{title}» пропущен: {e}')
                stat_lines.append(f'ПРОПУЩЕН: {title} ({e})')
                skipped += 1
                continue

            if not users:
                skipped += 1
                stat_lines.append(f'ПРОПУЩЕН: {title} (участники не получены)')
                continue

            new_in_chat = 0
            for u in users:
                if u.id not in seen_ids:
                    seen_ids.add(u.id)
                    collected.append(u)
                    new_in_chat += 1
            ok_count += 1
            sources.append(f'Источник: {self._chat_link(chat)} - «{title}» ({method})')
            stat_lines.append(f'{title}: получено {len(users)}, новых {new_in_chat} ({method})')
            await asyncio.sleep(1)

        if not collected:
            if self._stop:
                return {'success': False, 'stopped': True,
                        'error': 'Парсинг остановлен - ничего не собрано.'}
            return {'success': False,
                    'error': f'Не удалось собрать пользователей ни в одном из {len(chats)} чатов.'}

        await progress.force_update(
            f'🔍 Проверяю, кого можно добавить (найдено: {len(collected)})...')
        can_add, cant_add = self._split_users(collected)

        stat = ['Метод: все чаты аккаунта',
                f'Чатов найдено: {len(chats)}, обработано: {ok_count}, пропущено: {skipped}',
                f'С одного чата: {"все участники" if count == "all" else f"до {count}"}',
                f'Уникальных пользователей: {len(collected)}',
                f'Можно добавить: {len(can_add)}',
                f'Нельзя добавить: {len(cant_add)}']
        stat.extend(stat_lines)

        path = self._save_file('allchats', sources, stat, can_add, cant_add)

        return {'success': True, 'chats_found': len(chats),
                'chats_ok': ok_count, 'chats_skipped': skipped,
                'parsed': len(collected),
                'can_add': len(can_add), 'cant_add': len(cant_add), 'file': path,
                'stopped': self._stop}

    # ================= Парсинг по сообщениям =================

    @_run_guard
    async def parse_messages(self, chat_link, limit, progress, phone=None):
        """
        Пройти по истории сообщений чата и собрать всех авторов.
        limit - число сообщений или 'all' для всей истории.
        Повторяющиеся авторы пропускаются автоматически.
        """
        client = await self._pick_client(phone)
        if not client:
            return {'success': False,
                    'error': 'Нет активных сессий. Добавьте хотя бы одну в разделе «Сессии».'}

        chat, error = await self._resolve_chat(client, chat_link)
        if error:
            return {'success': False, 'error': error}

        title = getattr(chat, 'title', 'Unknown')
        count_label = 'все сообщения' if limit == 'all' else f'{limit} сообщений'
        await progress.force_update(
            f'⏳ Парсинг «{title}» по сообщениям ({count_label})...\n'
            f'📊 Проверено сообщений: 0\n👥 Найдено пользователей: 0')

        unique_users = {}  # id -> пользователь
        checked = 0
        tg_limit = None if limit == 'all' else limit

        try:
            async for message in client.iter_messages(chat, limit=tg_limit):
                if self._stop:  # кнопка «⏹ Остановить»
                    break
                checked += 1
                # Отправитель из кеша сообщения - без сетевых запросов.
                # Боты/удалённые аккаунты отмечаются ниже в _split_users.
                sender = message.sender
                if sender and sender.id not in unique_users:  # повтор - пропускаем
                    unique_users[sender.id] = sender
                if checked % 100 == 0:
                    await progress.update(
                        f'⏳ Парсинг «{title}» по сообщениям...\n'
                        f'📊 Проверено сообщений: {checked}\n'
                        f'👥 Найдено пользователей: {len(unique_users)}')
                if checked % 500 == 0:
                    await asyncio.sleep(0.5)
        except FloodWaitError as e:
            return {'success': False,
                    'error': f'Telegram ограничил запросы: подождите ~{e.seconds} сек и попробуйте снова.'}
        except Exception as e:
            logger.error(f'iter_messages: {e}')
            if checked == 0:
                return {'success': False,
                        'error': f'Не удалось прочитать сообщения чата: {e}'}
            # Если часть уже прочитана - сохраняем то, что есть

        if not unique_users:
            if self._stop:
                return {'success': False, 'stopped': True,
                        'error': 'Парсинг остановлен - ничего не собрано.'}
            return {'success': False,
                    'error': 'В просмотренных сообщениях не найдено ни одного пользователя.'}

        await progress.force_update(
            f'🔍 Проверяю, кого можно добавить (найдено: {len(unique_users)})...')
        can_add, cant_add = self._split_users(list(unique_users.values()))

        path = self._save_file(
            'messages',
            [f'Источник: {chat_link}', f'Чат: {title}'],
            ['Метод: по сообщениям',
             f'Проверено сообщений: {checked}',
             f'Уникальных пользователей: {len(unique_users)}',
             f'Можно добавить: {len(can_add)}',
             f'Нельзя добавить: {len(cant_add)}'],
            can_add, cant_add)

        return {'success': True, 'messages_checked': checked,
                'unique_users': len(unique_users),
                'can_add': len(can_add), 'cant_add': len(cant_add), 'file': path,
                'stopped': self._stop}

    # ============ Парсинг по сообщениям: несколько чатов ============

    @_run_guard
    async def parse_messages_multi(self, chat_links, limit, progress,
                                   phone=None):
        """
        Поочерёдно пройтись по истории сообщений нескольких чатов.
        Результат объединяется в один файл, повторы между чатами убираются.
        Ошибка в одном чате не останавливает остальные.
        """
        client = await self._pick_client(phone)
        if not client:
            return {'success': False,
                    'error': 'Нет активных сессий. Добавьте хотя бы одну в разделе «Сессии».'}

        collected, seen_ids = [], set()
        sources, stat_lines, errors = [], [], []
        total_checked = 0

        for i, link in enumerate(chat_links, 1):
            if self._stop:  # кнопка «⏹ Остановить»
                break
            chat, error = await self._resolve_chat(client, link)
            if error:
                errors.append((link, error))
                await progress.force_update(
                    f'❌ Чат {i}/{len(chat_links)}: не получилось. Перехожу к следующему...')
                continue

            title = getattr(chat, 'title', link)
            await progress.force_update(
                f'⏳ Чат {i}/{len(chat_links)}: «{title}»\n'
                f'👥 Всего собрано: {len(collected)}')

            users, checked = await self._scan_messages_with_retry(
                client, chat, limit, progress, f'«{title}»: ', errors, link)
            if users is None:
                continue

            new_in_chat = 0
            for u in users:
                if u.id not in seen_ids:
                    seen_ids.add(u.id)
                    collected.append(u)
                    new_in_chat += 1
            total_checked += checked
            sources.append(f'Источник: {link} - «{title}»')
            stat_lines.append(
                f'{title}: проверено {checked} сообщений, '
                f'найдено {len(users)}, новых {new_in_chat}')
            await asyncio.sleep(1)

        if not collected:
            if self._stop:
                return {'success': False, 'stopped': True,
                        'error': 'Парсинг остановлен - ничего не собрано.'}
            detail = '\n'.join(f'• {ln}: {er}' for ln, er in errors)
            return {'success': False,
                    'error': 'Не удалось собрать пользователей ни в одном из чатов.'
                             + (f'\n\n{detail}' if detail else '')}

        await progress.force_update(
            f'🔍 Проверяю, кого можно добавить (найдено: {len(collected)})...')
        can_add, cant_add = self._split_users(collected)

        count_label = 'вся история' if limit == 'all' else f'до {limit} сообщений с чата'
        stat = ['Метод: по сообщениям, несколько чатов',
                f'Режим: {count_label}',
                f'Чатов обработано: {len(chat_links) - len(errors)} из {len(chat_links)}',
                f'Всего проверено сообщений: {total_checked}',
                f'Уникальных пользователей: {len(collected)}',
                f'Можно добавить: {len(can_add)}',
                f'Нельзя добавить: {len(cant_add)}']
        for ln, er in errors:
            stat.append(f'ПРОПУЩЕН: {ln} ({er})')

        path = self._save_file('messages_multi', sources, stat, can_add, cant_add)

        return {'success': True, 'parsed': len(collected),
                'messages_checked': total_checked,
                'can_add': len(can_add), 'cant_add': len(cant_add),
                'chats_ok': len(chat_links) - len(errors),
                'chats_total': len(chat_links),
                'errors': errors, 'file': path,
                'stopped': self._stop}

    # ============ Парсинг всех чатов аккаунта по сообщениям ============

    @_run_guard
    async def parse_all_chats_messages(self, limit, progress, phone=None):
        """
        Поочерёдно пройтись по истории сообщений ВСЕХ групп и каналов
        аккаунта-сессии (начиная с первого чата и до последнего) и собрать
        авторов в один общий файл без повторов.
        limit - сколько сообщений проверять в каждом чате ('all' = вся история).
        """
        client = await self._pick_client(phone)
        if not client:
            return {'success': False,
                    'error': 'Нет активных сессий. Добавьте хотя бы одну в разделе «Сессии».'}

        await progress.force_update('⏳ Собираю список чатов аккаунта...')
        try:
            chats = await self._get_account_chats(client)
        except Exception as e:
            logger.error(f'get_dialogs: {e}')
            return {'success': False,
                    'error': f'Не удалось получить список диалогов аккаунта: {e}'}

        if not chats:
            return {'success': False,
                    'error': 'В диалогах аккаунта не найдено ни одной группы или канала.'}

        collected, seen_ids = [], set()
        sources, stat_lines = [], []
        ok_count, skipped = 0, 0
        total_checked = 0

        for i, chat in enumerate(chats, 1):
            if self._stop:  # кнопка «⏹ Остановить»
                break
            title = getattr(chat, 'title', 'Unknown')
            await progress.force_update(
                f'⏳ Чат {i}/{len(chats)}: «{title}»\n'
                f'💬 Всего проверено сообщений: {total_checked}\n'
                f'👥 Всего собрано: {len(collected)}')

            errors = []
            users, checked = await self._scan_messages_with_retry(
                client, chat, limit, progress, f'«{title}»: ', errors, title)
            if users is None:
                reason = errors[0][1] if errors else 'нет доступа'
                stat_lines.append(f'ПРОПУЩЕН: {title} ({reason})')
                skipped += 1
                continue
            if not users:
                stat_lines.append(f'ПРОПУЩЕН: {title} (авторы не найдены)')
                skipped += 1
                continue

            new_in_chat = 0
            for u in users:
                if u.id not in seen_ids:
                    seen_ids.add(u.id)
                    collected.append(u)
                    new_in_chat += 1
            ok_count += 1
            total_checked += checked
            sources.append(f'Источник: {self._chat_link(chat)} - «{title}»')
            stat_lines.append(
                f'{title}: проверено {checked} сообщений, '
                f'найдено {len(users)}, новых {new_in_chat}')
            await asyncio.sleep(1)

        if not collected:
            if self._stop:
                return {'success': False, 'stopped': True,
                        'error': 'Парсинг остановлен - ничего не собрано.'}
            return {'success': False,
                    'error': f'Не удалось собрать пользователей ни в одном из {len(chats)} чатов.'}

        await progress.force_update(
            f'🔍 Проверяю, кого можно добавить (найдено: {len(collected)})...')
        can_add, cant_add = self._split_users(collected)

        count_label = 'вся история каждого чата' if limit == 'all' \
            else f'до {limit} сообщений с каждого чата'
        stat = ['Метод: все чаты аккаунта по сообщениям',
                f'Режим: {count_label}',
                f'Чатов найдено: {len(chats)}, обработано: {ok_count}, пропущено: {skipped}',
                f'Всего проверено сообщений: {total_checked}',
                f'Уникальных пользователей: {len(collected)}',
                f'Можно добавить: {len(can_add)}',
                f'Нельзя добавить: {len(cant_add)}']
        stat.extend(stat_lines)

        path = self._save_file('allchats_messages', sources, stat, can_add, cant_add)

        return {'success': True, 'chats_found': len(chats),
                'chats_ok': ok_count, 'chats_skipped': skipped,
                'messages_checked': total_checked, 'parsed': len(collected),
                'can_add': len(can_add), 'cant_add': len(cant_add), 'file': path,
                'stopped': self._stop}
