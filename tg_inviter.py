"""
Инвайтер: добавление пользователей в чат с нескольких сессий.

Логика "максимально возможного количества":
- перед инвайтингом каждая сессия АВТОМАТИЧЕСКИ входит в чат,
  если ещё не состоит в нём (по публичной или пригласительной ссылке);
- после каждого запроса бот ПРОВЕРЯЕТ, что пользователь реально
  оказался в чате: «тихие» отказы Telegram (запрос принят, но никто
  не добавлен) НЕ считаются успехом, а сессия после серии таких
  отказов переключается;
- бот идёт по всему списку из файла до конца;
- каждая сессия делает не более MAX_INVITES_PER_SESSION инвайтов,
  затем происходит ротация (50 тут, 50 там и т.д.);
- при спам-блоке (PeerFlood) сессия переключается сразу и уходит
  «отдыхать» на SPAMBLOCK_COOLDOWN секунд, чтобы не усугубить блок;
- если все сессии в блоке несколько кругов подряд - инвайтинг
  останавливается с предупреждением, а недобавленные пользователи
  СОХРАНЯЮТСЯ: потом можно продолжить с места остановки
  (кнопка «Продолжить» работает даже после перезапуска бота).
"""
import asyncio
import json
import logging
import os
import random
import time
from datetime import datetime

from telethon.errors import (
    AuthKeyError,
    ChannelPrivateError,
    ChannelsTooMuchError,
    ChatAdminRequiredError,
    ChatForbiddenError,
    ChatWriteForbiddenError,
    FloodWaitError,
    InputUserDeactivatedError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    PeerFloodError,
    UserAlreadyParticipantError,
    UserBannedInChannelError,
    UserChannelsTooMuchError,
    UserKickedError,
    UserNotMutualContactError,
    UserNotParticipantError,
    UserPrivacyRestrictedError,
    UsersTooMuchError,
)
from telethon.tl.functions.channels import (
    GetParticipantRequest,
    InviteToChannelRequest,
    JoinChannelRequest,
)
from telethon.tl.functions.contacts import ResolveUsernameRequest
from telethon.tl.functions.messages import AddChatUserRequest, ImportChatInviteRequest
from telethon.tl.types import Channel, Chat, InputPeerSelf

import config
from validators import normalize_username

logger = logging.getLogger(__name__)

SEP = '#' + '=' * 60


class TgInviter:

    def __init__(self, session_manager):
        self.sm = session_manager
        # Статистика за всё время работы бота
        self.total_stats = {'success': 0, 'errors': 0, 'skipped': 0, 'total': 0}
        # Остаток прошлой очереди - чтобы продолжить инвайтинг с места остановки
        self.last_queue = self._load_queue()
        # Живые данные текущего (или последнего) инвайтинга - для кнопки
        # «Выгрузить логи» на сообщении прогресса
        self._live = None
        # Остановка по кнопке «⏹ Остановить»
        self._stop_requested = False
        self._fast_stop = None  # ссылка на stop-словарь параллельного режима

    def request_stop(self):
        """Кнопка «⏹ Остановить»: прервать текущий инвайтинг."""
        self._stop_requested = True
        if self._fast_stop is not None:
            self._fast_stop['flag'] = True
        logger.info('Запрошена остановка инвайтинга')

    def _mark(self, client, status, spamblock_seconds=None, reason=None):
        """Пометить статус сессии по её клиенту (для меню «Сессии»)."""
        try:
            phone = self.sm.phone_of(client)
            if phone:
                self.sm.set_status(phone, status,
                                   spamblock_seconds=spamblock_seconds,
                                   reason=reason)
        except Exception as e:
            logger.debug(f'Не удалось пометить статус сессии: {e}')

    async def _sleep_stoppable(self, seconds):
        """Ожидание, прерываемое запросом остановки (проверка раз в 2 сек)."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self._stop_requested:
                return
            await asyncio.sleep(min(2, end - time.monotonic()))

    def get_statistics(self):
        return dict(self.total_stats)

    def get_last_queue(self):
        """Сохранённый остаток очереди для продолжения (или None)."""
        return self.last_queue

    @staticmethod
    def _load_queue():
        """Прочитать сохранённый остаток очереди (переживает перезапуск бота)."""
        path = os.path.join(config.RESULTS_DIR, config.LAST_QUEUE_FILE)
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if data.get('usernames') and data.get('chat_link'):
                return data
        except (OSError, ValueError):
            pass
        return None

    def _save_queue(self, chat_link, remaining):
        """
        Сохранить недобавленных пользователей, чтобы продолжить позже.
        Если остатка нет - удалить сохранение.
        """
        path = os.path.join(config.RESULTS_DIR, config.LAST_QUEUE_FILE)
        if not remaining:
            self.last_queue = None
            try:
                os.remove(path)
            except OSError:
                pass
            return
        self.last_queue = {'chat_link': chat_link,
                           'usernames': remaining,
                           'saved': datetime.now().strftime('%Y-%m-%d %H:%M')}
        try:
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(self.last_queue, f, ensure_ascii=False, indent=2)
        except OSError as e:
            logger.error(f'Не удалось сохранить остаток очереди: {e}')

    @staticmethod
    def _next_session(idx, clients, cooldown_until):
        """
        Следующая сессия по кругу, пропуская отдыхающие после спам-блока.
        Возвращает (индекс, все_ли_сессии_в_блоке).
        """
        now = time.monotonic()
        for _ in range(len(clients)):
            idx = (idx + 1) % len(clients)
            if cooldown_until.get(idx, 0) <= now:
                return idx, False
        # Все отдыхают - возвращаем следующую по кругу
        return (idx + 1) % len(clients), True

    # ================= Вспомогательные =================

    async def _resolve_chats(self, clients, link):
        """
        Получить чат ОТДЕЛЬНО для каждой сессии.

        Telegram выдаёт access_hash сущности под конкретный аккаунт,
        поэтому чат, полученный одной сессией, НЕ работает у другой
        (ошибка CHANNEL_INVALID). Возвращает (список_чатов, None) -
        для сессий, не видящих чат, в списке None; либо (None, ошибка).
        """
        chats = [None] * len(clients)
        last_error = 'неизвестная ошибка'
        ok_any = False
        for i, client in enumerate(clients):
            try:
                chat = await client.get_entity(link.strip())
                if not isinstance(chat, (Channel, Chat)):
                    return None, 'Ссылка ведёт не на группу/канал.'
                chats[i] = chat
                ok_any = True
            except Exception as e:
                last_error = e
                logger.warning(f'Сессия {i + 1} не смогла получить чат: {e}')
        if not ok_any:
            return None, f'Не удалось получить чат ни одной из сессий: {last_error}'
        return chats, None

    @staticmethod
    async def _try_invite(client, chat, user):
        """Сам запрос приглашения (для каналов/супергрупп и обычных групп)."""
        if isinstance(chat, Channel):
            return await client(InviteToChannelRequest(chat, [user]))
        return await client(AddChatUserRequest(chat.id, user.id, fwd_limit=0))

    @staticmethod
    async def _confirm_joined(client, chat, user):
        """
        Проверить, что пользователь РЕАЛЬНО оказался в чате.
        True - состоит, False - не состоит, None - проверить нельзя.
        """
        if not isinstance(chat, Channel):
            return None  # для обычных групп дешёвой проверки нет
        try:
            await asyncio.sleep(2)  # дать Telegram время обработать инвайт
            await client(GetParticipantRequest(chat, user))
            return True
        except UserNotParticipantError:
            return False
        except Exception:
            return None

    async def _ensure_member(self, client, chat, link):
        """
        Автовход сессии в чат: если сессия ещё не в чате - войти
        по публичной ссылке или пригласительной (t.me/+hash).
        Возвращает (True, None) или (False, причина).
        """
        # Проверка членства через GetParticipantRequest(InputPeerSelf()) -
        # надёжно работает и для каналов, и для супергрупп (метода get_dialog
        # в Telethon не существует - не использовать)
        try:
            await client(GetParticipantRequest(chat, InputPeerSelf()))
            return True, None  # уже состоит в чате
        except UserNotParticipantError:
            pass  # не состоит - пробуем войти ниже
        except FloodWaitError:
            raise  # флуд-лимит обработает вызывающий код
        except Exception as e:
            logger.warning(f'Не удалось проверить членство в чате: {e}')

        try:
            await self._join(client, chat, link)
            logger.info(f'Сессия вошла в чат: {link}')
            return True, None
        except UserAlreadyParticipantError:
            return True, None
        except FloodWaitError as e:
            if e.seconds <= 300:
                await asyncio.sleep(e.seconds)
                try:
                    await self._join(client, chat, link)
                    return True, None
                except Exception as e2:
                    return False, self._explain_error(e2)
            return False, f'FloodWait {e.seconds} сек'
        except Exception as e:
            return False, self._explain_error(e)

    @staticmethod
    async def _join(client, chat, link):
        """Вход в чат: по публичной ссылке или пригласительной (t.me/+hash)."""
        tail = link.strip().rstrip('/').rsplit('/', 1)[-1]
        if tail.startswith('+') and len(tail) > 1:
            await client(ImportChatInviteRequest(tail[1:]))
        elif isinstance(chat, Channel):
            await client(JoinChannelRequest(chat))
        else:
            raise ChannelPrivateError(
                'в обычную группу вход только по пригласительной ссылке')

    @staticmethod
    def _explain_error(e):
        """Человекочитаемое объяснение ошибки Telegram."""
        texts = {
            'ChannelPrivateError': 'чат приватный, сессия не может войти без приглашения',
            'ChannelInvalidError': 'чат не найден или у сессии нет к нему доступа',
            'InviteHashExpiredError': 'пригласительная ссылка истекла',
            'InviteHashInvalidError': 'пригласительная ссылка неверна',
            'ChatForbiddenError': 'чат заблокирован для этой сессии',
            'UserChannelsTooMuchError': 'у сессии уже максимум чатов (500)',
            'ChannelsTooMuchError': 'у сессии достигнут лимит вступлений в чаты/каналы (500) - она не может войти ещё в один чат',
            'UserKickedError': 'сессия кикнута из этого чата',
            'InviteRequestSentError': 'чат с заявками на вступление: заявка отправлена, нужно одобрение админа',
            'ChatAdminInviteRequiredError': 'в этот чат могут приглашать только админы',
            'AuthKeyError': 'сессия недействительна, нужно авторизоваться заново',
            'UserDeactivatedBanError': 'аккаунт заблокирован Telegram',
            'PhoneNumberBannedError': 'номер аккаунта заблокирован Telegram',
            'SessionPasswordNeededError': 'у сессии включена 2FA, авторизация не завершена',
        }
        return texts.get(type(e).__name__, f'{type(e).__name__}: {str(e)[:60]}')

    @staticmethod
    async def _resolve_user(clients, start_idx, username):
        """
        Найти пользователя по username: сначала на рабочей сессии,
        при сбое - по очереди на остальных (смена сессии при ошибке).
        Возвращает (user, None, None) либо (None, описание, вид),
        где вид: 'session' (проблема с сессией/связью) или
        'lookup' (username действительно не найден).
        """
        order = ([clients[start_idx]] +
                 [c for j, c in enumerate(clients) if j != start_idx])
        last_error = None
        kind = 'lookup'
        for client in order:
            try:
                return await client.get_entity(username), None, None
            except FloodWaitError:
                raise  # флуд-лимит обрабатывается отдельно в основном цикле
            except (AuthKeyError, ConnectionError, OSError,
                    asyncio.TimeoutError) as e:
                last_error, kind = e, 'session'
                logger.warning(f'Поиск @{username}: проблема с сессией: {e}')
                continue
            except Exception as e:
                last_error, kind = e, 'lookup'
                logger.warning(f'Поиск @{username} не удался: {e}')
                # Запасной вариант: прямой запрос резолва username
                try:
                    res = await client(ResolveUsernameRequest(username))
                    users = getattr(res, 'users', None) or []
                    if users:
                        return users[0], None, None
                except FloodWaitError:
                    raise
                except (AuthKeyError, ConnectionError, OSError,
                        asyncio.TimeoutError) as e2:
                    last_error, kind = e2, 'session'
                except Exception as e2:
                    last_error, kind = e2, 'lookup'
        return None, f'{type(last_error).__name__}: {str(last_error)[:60]}', kind

    @staticmethod
    def _save_report(chat_link, title, added, errors_count, skipped, total,
                     detail_ok, detail_fail):
        """Отчёт по каждому пользователю в results/."""
        try:
            ts = datetime.now().strftime('%Y%m%d_%H%M%S')
            path = os.path.join(config.RESULTS_DIR, f'invite_{ts}.txt')
            with open(path, 'w', encoding='utf-8') as f:
                f.write('# Отчёт об инвайтинге\n')
                f.write(f'# Чат: {chat_link} ({title})\n')
                f.write(f"# Дата: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write(f'# Добавлено: {added} | Ошибок: {errors_count} | '
                        f'Пропущено: {skipped} | Всего: {total}\n')
                f.write(SEP + '\n\n')
                if detail_ok:
                    f.write('# === ДОБАВЛЕНЫ ===\n')
                    for u in detail_ok:
                        f.write(f'{u}\n')
                    f.write('\n')
                if detail_fail:
                    f.write('# === НЕ ДОБАВЛЕНЫ (с причинами) ===\n')
                    for u, reason in detail_fail:
                        f.write(f'# {u} - {reason}\n')
            return path
        except Exception as e:
            logger.error(f'Не удалось сохранить отчёт: {e}')
            return None

    # ================= Живой лог (кнопка «Выгрузить логи») =================

    def _start_live(self, chat_link, title, mode, total, detail_ok, detail_fail):
        """Начать отслеживание деталей инвайтинга в реальном времени."""
        self._live = {'running': True, 'chat_link': chat_link, 'title': title,
                      'mode': mode, 'total': total, 'done': 0,
                      'added': 0, 'errors': 0, 'skipped': 0, 'silent': 0,
                      'detail_ok': detail_ok, 'detail_fail': detail_fail,
                      'started': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}

    def _sync_live(self, added, errors_count, skipped, silent, done,
                   running=None):
        """Синхронизировать счётчики для живого лога."""
        if not self._live:
            return
        self._live.update(added=added, errors=errors_count, skipped=skipped,
                          silent=silent, done=done)
        if running is not None:
            self._live['running'] = running

    def is_running(self):
        """Идёт ли инвайтинг прямо сейчас."""
        return bool(self._live and self._live['running'])

    def get_live_report(self):
        """
        Снимок текущего инвайтинга: файл с тем, кого уже добавили,
        кого и почему не получилось, и прочей статистикой.
        Возвращает путь к файлу или None, если данных нет.
        """
        live = self._live
        if not live:
            return None
        status = '🔄 инвайтинг ещё идёт' if live['running'] \
            else '✅ инвайтинг завершён'
        ts = datetime.now().strftime('%Y%m%d_%H%M%S')
        path = os.path.join(config.RESULTS_DIR,
                            f'live_snapshot_{ts}.txt')
        try:
            with open(path, 'w', encoding='utf-8') as f:
                f.write('# Лог инвайтинга (снимок на текущий момент)\n')
                f.write(f"# Чат: {live['chat_link']} ({live['title']})\n")
                f.write(f"# Режим: {live['mode']}\n")
                f.write(f"# Начат: {live['started']}\n")
                f.write(f'# Статус: {status}\n')
                f.write(f"# Добавлено: {live['added']} | "
                        f"Ошибок: {live['errors']} | "
                        f"Пропущено: {live['skipped']} | "
                        f"Тихих отказов: {live['silent']}\n")
                f.write(f"# Обработано: {live['done']}/{live['total']}\n")
                f.write(SEP + '\n\n')
                if live['detail_ok']:
                    f.write('# === ДОБАВЛЕНЫ ===\n')
                    for u in live['detail_ok']:
                        f.write(f'{u}\n')
                    f.write('\n')
                if live['detail_fail']:
                    f.write('# === НЕ ДОБАВЛЕНЫ (с причинами) ===\n')
                    for u, reason in live['detail_fail']:
                        f.write(f'# {u} - {reason}\n')
                    f.write('\n')
                if not live['detail_ok'] and not live['detail_fail']:
                    f.write('# Пока ни один пользователь не обработан.\n')
            return path
        except OSError as e:
            logger.error(f'Не удалось сохранить снимок лога: {e}')
            return None

    # ================= Инвайтинг =================

    async def invite(self, chat_link, usernames, progress):
        """
        Добавить максимум возможных пользователей из списка usernames
        в чат chat_link, чередуя сессии.
        """
        self._stop_requested = False
        clients = await self.sm.get_clients()
        if not clients:
            return {'success': False,
                    'error': 'Нет активных сессий. Добавьте хотя бы одну в разделе «Сессии».'}

        chats, error = await self._resolve_chats(clients, chat_link)
        if error:
            return {'success': False, 'error': error}

        title = getattr(next(c for c in chats if c), 'title', 'Unknown')

        queue = list(usernames)  # очередь (может расти за счёт переноса в конец)
        total = len(queue)

        added = errors_count = skipped = 0
        detail_ok, detail_fail = [], []
        retryables = []         # кого стоит попробовать ещё раз позже
        idx = 0                 # индекс текущей сессии
        invites_in_session = 0  # сколько инвайтов сделала текущая сессия
        flood_cycles = 0        # сколько полных кругов все сессии в спам-блоке
        requeued = set()        # пользователи, уже поставленные в конец очереди
        requeued_lookup = set() # то же самое для повторного поиска username
        session_fails = 0       # круги, когда все сессии не могут искать юзеров
        cooldown_until = {}     # индекс сессии -> когда ей снова можно работать
        joined = set()          # индексы сессий, уже вошедших в чат
        silent = 0              # сколько «тихих» отказов (запрос принят, но не в чате)
        silent_streak = 0       # тихих отказов подряд на текущей сессии
        consec_errors = 0       # ошибок подряд на текущей сессии
        warning = None
        fatal = None            # фатальная ошибка, после которой продолжать нельзя
        tail_start = len(queue) # с какого элемента очередь осталась необработанной

        # Живой лог для кнопки «Выгрузить логи»
        self._start_live(chat_link, title, 'обычный (сессии по очереди)',
                         total, detail_ok, detail_fail)

        await progress.force_update(
            f'⏳ Добавляю пользователей в «{title}»...\n\n'
            f'📊 Прогресс: 0/{total}\n'
            f'✅ Добавлено: 0\n'
            f'❌ Ошибок: 0\n'
            f'⏭️ Пропущено: 0\n'
            f'🔄 Сессия: 1/{len(clients)}')

        i = 0
        while i < len(queue):
            if self._stop_requested:  # кнопка «⏹ Остановить»
                tail_start = i
                break
            raw = queue[i]
            username = normalize_username(raw)
            if not username:
                skipped += 1
                detail_fail.append((str(raw)[:50], 'не похоже на username'))
                i += 1
                continue

            # Ротация: не больше MAX_INVITES_PER_SESSION на сессию
            # (следующая сессия выбирается из неотдыхающих после спам-блока)
            if invites_in_session >= config.MAX_INVITES_PER_SESSION:
                idx, _ = self._next_session(idx, clients, cooldown_until)
                invites_in_session = 0
                logger.info(f'Ротация: переключаюсь на сессию {idx + 1}/{len(clients)}')
                await asyncio.sleep(5)

            client = clients[idx]

            # Чат текущей сессии: access_hash уникален для каждого аккаунта,
            # поэтому каждая сессия работает со своей сущностью чата
            if chats[idx] is None:
                switched = False
                for shift in range(1, len(clients)):
                    j2 = (idx + shift) % len(clients)
                    if (chats[j2] is not None
                            and cooldown_until.get(j2, 0) <= time.monotonic()):
                        idx, switched = j2, True
                        invites_in_session = 0
                        break
                if not switched:
                    fatal = 'Ни одна доступная сессия не видит этот чат.'
                    tail_start = i
                    break
                client = clients[idx]

            # Автовход: сессия обязана состоять в чате, иначе инвайтить
            # в него нельзя. Входим один раз за прогон для каждой сессии.
            if idx not in joined:
                ok, err = await self._ensure_member(client, chats[idx],
                                                    chat_link)
                if not ok:
                    # Пробуем войти другой сессией
                    for shift in range(1, len(clients)):
                        j2 = (idx + shift) % len(clients)
                        if chats[j2] is None:
                            continue
                        if j2 in joined:
                            idx, ok, err = j2, True, None
                            break
                        ok, err = await self._ensure_member(
                            clients[j2], chats[j2], chat_link)
                        if ok:
                            idx = j2
                            break
                if not ok:
                    fatal = f'Не удалось войти в чат ни одной из сессий: {err}'
                    tail_start = i
                    break
                joined.add(idx)
                invites_in_session = 0
                client = clients[idx]

            chat = chats[idx]  # своя копия сущности для этой сессии

            try:
                # Ищем пользователя по username (с защитой от флуд-лимита:
                # при FloodWait ждём и повторяем поиск, а не теряем пользователя;
                # при сбое сессии поиск повторяется на остальных сессиях)
                user, resolve_error, resolve_kind = None, None, None
                try:
                    user, resolve_error, resolve_kind = \
                        await self._resolve_user(clients, idx, username)
                except FloodWaitError as e:
                    wait = min(e.seconds, 300)
                    await progress.force_update(
                        f'⏸️ Ограничение Telegram: жду {wait} сек...')
                    await self._sleep_stoppable(wait)
                    if not self._stop_requested:
                        try:
                            user, resolve_error, resolve_kind = \
                                await self._resolve_user(clients, idx, username)
                        except Exception as e2:
                            resolve_error = f'{type(e2).__name__}: {e2}'
                            resolve_kind = 'session'
                if user is None:
                    if resolve_kind == 'session':
                        # Проблема с сессией/связью: пользователя НЕ теряем,
                        # сессию отправляем отдыхать, юзера - в остаток
                        errors_count += 1
                        detail_fail.append((username,
                                            f'ошибка поиска: {resolve_error}'))
                        retryables.append(raw)
                        cooldown_until[idx] = (time.monotonic() +
                                               config.SPAMBLOCK_COOLDOWN)
                        idx, all_blocked = self._next_session(idx, clients,
                                                              cooldown_until)
                        invites_in_session = 0
                        if all_blocked:
                            session_fails += 1
                            if session_fails >= config.MAX_FLOOD_CYCLES:
                                fatal = ('Сессии не могут искать пользователей '
                                         '(потеря связи или недействительные '
                                         'сессии). Добавьте/пересоздайте сессии.')
                                tail_start = i + 1
                                break
                            wait = max(int(min(cooldown_until.values()) -
                                           time.monotonic()), 1)
                            await progress.force_update(
                                f'⚠️ Все сессии дают сбой при поиске. '
                                f'Жду {wait} сек...')
                            await self._sleep_stoppable(wait)
                    elif raw not in requeued_lookup:
                        # Первая неудача поиска: возможно, временный сбой -
                        # попробуем этого юзера ещё раз в конце очереди
                        requeued_lookup.add(raw)
                        queue.append(raw)
                        total = len(queue)
                        logger.warning(
                            f'@{username} не найден с первого раза '
                            f'({resolve_error}) - перенесён в конец очереди')
                    else:
                        skipped += 1
                        detail_fail.append(
                            (username, f'username не найден ({resolve_error})'))
                    i += 1
                    continue

                if getattr(user, 'bot', False):
                    skipped += 1
                    detail_fail.append((username, 'это бот'))
                    i += 1
                    continue
                if getattr(user, 'deleted', False):
                    skipped += 1
                    detail_fail.append((username, 'аккаунт удалён'))
                    i += 1
                    continue

                # Пробуем добавить
                try:
                    await self._try_invite(client, chat, user)
                    # Не верим ответу на слово: проверяем, что пользователь
                    # реально появился в чате (защита от «тихих» отказов)
                    confirmed = await self._confirm_joined(client, chat, user)
                    if confirmed is False:
                        silent += 1
                        errors_count += 1
                        detail_fail.append((
                            username,
                            'запрос принят, но пользователь не оказался в чате '
                            '(тихий отказ: аккаунт ограничен или юзер сразу вышел)'))
                        retryables.append(raw)  # позже попробуем другой сессией
                        silent_streak += 1
                        consec_errors = 0
                        if silent_streak >= 3:
                            # Сессия «вхолостую» принимает запросы - на отдых
                            self._mark(client, 'spamblock',
                                       spamblock_seconds=config.SPAMBLOCK_COOLDOWN,
                                       reason='подозрение на теневой бан («тихие» отказы)')
                            cooldown_until[idx] = (time.monotonic() +
                                                   config.SPAMBLOCK_COOLDOWN)
                            idx, _ = self._next_session(idx, clients,
                                                        cooldown_until)
                            invites_in_session = 0
                            silent_streak = 0
                            await progress.force_update(
                                '⚠️ Сессия получает «тихие» отказы Telegram '
                                '(пользователи не появляются в чате). '
                                'Переключаю сессию...')
                    else:
                        added += 1
                        invites_in_session += 1
                        silent_streak = 0
                        consec_errors = 0
                        suffix = '' if confirmed else ' (состав не проверен)'
                        detail_ok.append(username + suffix)
                        logger.info(f'Добавлен: {username} (сессия {idx + 1})')

                except UserAlreadyParticipantError:
                    skipped += 1
                    detail_fail.append((username, 'уже в чате'))
                except UserPrivacyRestrictedError:
                    errors_count += 1
                    detail_fail.append((username, 'запрещено настройками приватности'))
                except UserNotMutualContactError:
                    errors_count += 1
                    detail_fail.append((username, 'нужен взаимный контакт'))
                except (UserChannelsTooMuchError, UsersTooMuchError):
                    errors_count += 1
                    detail_fail.append((username, 'у пользователя слишком много групп/каналов'))
                except UserBannedInChannelError:
                    errors_count += 1
                    detail_fail.append((username, 'забанен в этом чате'))
                except UserKickedError:
                    skipped += 1
                    detail_fail.append((username, 'кикнут из этого чата'))
                except InputUserDeactivatedError:
                    skipped += 1
                    detail_fail.append((username, 'аккаунт деактивирован'))
                except ChatAdminRequiredError:
                    fatal = 'Для добавления пользователей нужны права администратора в этом чате.'
                    tail_start = i  # текущий не добавлен - пусть останется в очереди
                    break
                except (ChatWriteForbiddenError, ChatForbiddenError):
                    fatal = 'У сессий нет прав добавлять пользователей в этот чат.'
                    tail_start = i
                    break
                except PeerFloodError:
                    errors_count += 1
                    detail_fail.append((username, 'спам-блок Telegram (PeerFlood)'))
                    retryables.append(raw)  # попробуем позже другой сессией
                    # Сессия уходит «отдыхать», переключаемся на свободную
                    self._mark(client, 'spamblock',
                               spamblock_seconds=config.SPAMBLOCK_COOLDOWN,
                               reason='спам-блок Telegram (PeerFlood)')
                    cooldown_until[idx] = time.monotonic() + config.SPAMBLOCK_COOLDOWN
                    idx, all_blocked = self._next_session(idx, clients, cooldown_until)
                    invites_in_session = 0
                    if all_blocked:
                        # Все сессии в спам-блоке
                        flood_cycles += 1
                        if flood_cycles >= config.MAX_FLOOD_CYCLES:
                            warning = ('⚠️ Инвайтинг остановлен: все сессии получают '
                                       f'спам-блок Telegram. Успели добавить: {added}. '
                                       'Остаток сохранён - нажмите «Продолжить», '
                                       'когда сессии отдохнут, или добавьте новые сессии.')
                            tail_start = i + 1  # текущий уже учтён выше
                            break
                        wait = max(int(min(cooldown_until.values()) - time.monotonic()), 1)
                        await progress.force_update(
                            f'⚠️ Все сессии в спам-блоке. Жду {wait} сек '
                            f'(~{wait // 60} мин)...\n✅ Добавлено: {added}')
                        await self._sleep_stoppable(wait)
                    else:
                        await progress.force_update(
                            f'⚠️ Спам-блок Telegram. Сессия переключена и отдыхает '
                            f'{config.SPAMBLOCK_COOLDOWN // 60} мин, жду 60 сек...\n'
                            f'✅ Добавлено: {added}')
                        await self._sleep_stoppable(60)
                except FloodWaitError as e:
                    if e.seconds <= 300:
                        # Ждём и повторяем попытку для этого же пользователя
                        await progress.force_update(
                            f'⏸️ Ограничение Telegram: жду {e.seconds} сек...')
                        await self._sleep_stoppable(e.seconds)
                        if self._stop_requested:
                            # Остановка во время ожидания: пользователя
                            # не теряем - в остаток для продолжения
                            retryables.append(raw)
                        else:
                            try:
                                await self._try_invite(client, chat, user)
                                confirmed = await self._confirm_joined(client, chat, user)
                                if confirmed is False:
                                    silent += 1
                                    errors_count += 1
                                    detail_fail.append((
                                        username,
                                        'запрос принят, но пользователь не оказался в чате'))
                                    retryables.append(raw)
                                else:
                                    added += 1
                                    invites_in_session += 1
                                    detail_ok.append(username)
                            except Exception:
                                errors_count += 1
                                detail_fail.append((username, 'ошибка после ожидания'))
                                retryables.append(raw)
                    else:
                        # Долгий FloodWait - переключаемся на другую сессию,
                        # а этого пользователя попробуем ещё раз в конце
                        # (строго один раз, чтобы не зациклиться)
                        if raw not in requeued:
                            requeued.add(raw)
                            queue.append(raw)
                            total = len(queue)
                        else:
                            errors_count += 1
                            detail_fail.append((username, f'FloodWait {e.seconds} сек'))
                            retryables.append(raw)
                        idx, _ = self._next_session(idx, clients, cooldown_until)
                        invites_in_session = 0

            except (AuthKeyError, ConnectionError, OSError,
                    asyncio.TimeoutError) as e:
                # Проблема с самой сессией/связью - переключаем её на отдых
                logger.error(f'Проблема с сессией {idx + 1}: {e}')
                if isinstance(e, AuthKeyError):
                    self._mark(client, 'dead',
                               reason='сессия недействительна (AuthKey)')
                errors_count += 1
                detail_fail.append((username, f'проблема с сессией: {self._explain_error(e)}'))
                retryables.append(raw)
                cooldown_until[idx] = time.monotonic() + config.SPAMBLOCK_COOLDOWN
                idx, _ = self._next_session(idx, clients, cooldown_until)
                invites_in_session = 0
            except Exception as e:
                logger.error(f'Непредвиденная ошибка для {username}: {e}')
                errors_count += 1
                detail_fail.append((username, f'ошибка: {self._explain_error(e)}'))
                retryables.append(raw)
                consec_errors += 1
                if consec_errors >= 3:
                    # У сессии пошли ошибки подряд - пробуем другую
                    idx, _ = self._next_session(idx, clients, cooldown_until)
                    invites_in_session = 0
                    consec_errors = 0

            i += 1

            # Пауза между попытками + обновление прогресса
            delay = random.randint(config.INVITE_DELAY_MIN, config.INVITE_DELAY_MAX)
            if i % 5 == 0 or i == len(queue):
                self._sync_live(added, errors_count, skipped, silent,
                                len(detail_ok) + len(detail_fail))
                await progress.update(
                    f'⏳ Добавляю в «{title}»...\n\n'
                    f'📊 Прогресс: {i}/{len(queue)}\n'
                    f'✅ Добавлено: {added}\n'
                    f'❌ Ошибок: {errors_count}\n'
                    f'⏭️ Пропущено: {skipped}\n'
                    f'🔄 Сессия: {idx + 1}/{len(clients)}\n'
                    f'⏱️ Пауза {delay} сек...')
            await asyncio.sleep(delay)

        # ----- Недобавленные пользователи: сохранить для продолжения -----
        self._sync_live(added, errors_count, skipped, silent,
                        len(detail_ok) + len(detail_fail), running=False)
        seen, remaining = set(), []
        for raw in retryables + queue[tail_start:]:
            key = (normalize_username(raw) or str(raw)).lower()
            if key not in seen:
                seen.add(key)
                remaining.append(str(raw))
        self._save_queue(chat_link, remaining)

        # Фатальная ошибка и ничего не добавлено - считаем запуском с ошибкой
        if fatal and added == 0:
            return {'success': False, 'error': fatal, 'remaining': len(remaining)}
        if fatal:
            warning = f'⚠️ Инвайтинг прерван: {fatal}'
        if self._stop_requested:
            note = ('⏹ Инвайтинг остановлен пользователем. Недобавленные '
                    'пользователи сохранены - можно продолжить позже '
                    'кнопкой «Продолжить».')
            warning = f'{warning}\n{note}' if warning else note
        if silent and not added:
            note = ('⚠️ Telegram принимал запросы, но пользователи так и не '
                    f'появились в чате («тихих» отказов: {silent}). Возможные '
                    'причины: аккаунт ограничен Telegram (теневой бан), '
                    'аккаунт слишком новый/не прогрет, либо пользователи сразу '
                    'покидают чат. Добавьте другие сессии и попробуйте ими.')
            warning = f'{warning}\n{note}' if warning else note

        # Статистика за всё время
        self.total_stats['success'] += added
        self.total_stats['errors'] += errors_count
        self.total_stats['skipped'] += skipped
        self.total_stats['total'] += total

        result_file = self._save_report(chat_link, title, added, errors_count,
                                        skipped, total, detail_ok, detail_fail)

        return {'success': True, 'added': added, 'errors': errors_count,
                'skipped': skipped, 'total': total, 'silent': silent,
                'remaining': len(remaining),
                'warning': warning, 'result_file': result_file,
                'stopped': self._stop_requested}

    # ================= Параллельный инвайтинг =================

    async def invite_fast(self, chat_link, usernames, progress):
        """
        «Эффективный» режим: все сессии инвайтят ОДНОВРЕМЕННО, каждая
        в своём темпе и со своими паузами. Скорость растёт пропорционально
        числу сессий, а для Telegram это выглядит как действия разных людей.

        Все защиты сохранены: кулдауны после спам-блока, проверка
        «тихих» отказов, сохранение остатка для продолжения.
        """
        self._stop_requested = False
        clients = await self.sm.get_clients()
        if not clients:
            return {'success': False,
                    'error': 'Нет активных сессий. Добавьте хотя бы одну в разделе «Сессии».'}
        if len(clients) == 1:
            # Одна сессия - параллелить нечего, обычный режим
            return await self.invite(chat_link, usernames, progress)

        chats, error = await self._resolve_chats(clients, chat_link)
        if error:
            return {'success': False, 'error': error}
        title = getattr(next(c for c in chats if c), 'title', 'Unknown')

        queue = asyncio.Queue()
        for raw in usernames:
            queue.put_nowait(raw)

        st = {'added': 0, 'errors': 0, 'skipped': 0, 'silent': 0,
              'done': 0, 'flood_cycles': 0}
        total = len(usernames)
        detail_ok, detail_fail, retryables = [], [], []
        # Живой лог для кнопки «Выгрузить логи»
        self._start_live(chat_link, title,
                         '⚡ параллельный (все сессии одновременно)',
                         total, detail_ok, detail_fail)
        requeued_lookup = set()   # повторный поиск username (одна попытка)
        requeued_flood = set()    # повтор после долгого FloodWait (одна попытка)
        cooldown_until = {}       # индекс воркера -> отдых до
        stop = {'flag': False, 'fatal': None, 'flood': False}
        self._fast_stop = stop  # чтобы request_stop() мог прервать воркеров
        lock = asyncio.Lock()

        async def bump(force=False):
            self._sync_live(st['added'], st['errors'], st['skipped'],
                            st['silent'], st['done'])
            text = (f'⚡ Параллельный инвайтинг в «{title}»\n\n'
                    f"📊 Прогресс: {st['done']}/{total}\n"
                    f"✅ Добавлено: {st['added']}\n"
                    f"❌ Ошибок: {st['errors']}\n"
                    f"⏭️ Пропущено: {st['skipped']}\n"
                    f"👻 Тихих отказов: {st['silent']}\n"
                    f"🔄 Сессий одновременно: {len(clients)}")
            if force:
                await progress.force_update(text)
            else:
                await progress.update(text)

        async def worker(widx):
            chat = chats[widx]
            if chat is None:
                logger.warning(f'Параллельный инвайт: сессия {widx + 1} '
                               'не видит чат - пропускаем её')
                return
            client = clients[widx]
            joined = False
            silent_streak = 0
            while not stop['flag']:
                # Отдых сессии после спам-блока / сбоя
                while (cooldown_until.get(widx, 0) > time.monotonic()
                       and not stop['flag']):
                    await asyncio.sleep(2)
                if stop['flag'] or queue.empty():
                    break
                raw = queue.get_nowait()
                username = normalize_username(raw)
                if not username:
                    async with lock:
                        st['skipped'] += 1
                        st['done'] += 1
                        detail_fail.append((str(raw)[:50], 'не похоже на username'))
                    continue

                # Автовход в чат (один раз на сессию)
                if not joined:
                    ok, err = await self._ensure_member(client, chat, chat_link)
                    if not ok:
                        # Сессия не может войти в чат (лимит каналов,
                        # приватный чат и т.п.) - воркер завершается,
                        # пользователи достанутся остальным сессиям
                        logger.warning(f'Параллельный инвайт: сессия {widx + 1} '
                                       f'не смогла войти в чат: {err}')
                        async with lock:
                            st['errors'] += 1
                            st['done'] += 1
                            detail_fail.append((username,
                                                f'не удалось войти в чат: {err}'))
                            retryables.append(raw)
                        break
                    joined = True

                try:
                    silent_streak = await self._fast_try_user(
                        client, widx, clients, raw, username, chat, queue, st,
                        detail_ok, detail_fail, retryables, requeued_lookup,
                        requeued_flood, cooldown_until, stop, lock,
                        silent_streak, bump)
                except (AuthKeyError, ConnectionError, OSError,
                        asyncio.TimeoutError) as e:
                    # Сессия «умерла» - юзера в остаток, воркер завершается
                    logger.error(f'Параллельный инвайт: сессия {widx + 1} '
                                 f'вышла из строя: {e}')
                    if isinstance(e, AuthKeyError):
                        self._mark(client, 'dead',
                                   reason='сессия недействительна (AuthKey)')
                    async with lock:
                        st['errors'] += 1
                        st['done'] += 1
                        detail_fail.append((username,
                                            f'проблема с сессией: {self._explain_error(e)}'))
                        retryables.append(raw)
                    break
                except Exception as e:
                    logger.error(f'Параллельный инвайт, сессия {widx + 1}, '
                                 f'{username}: {e}')
                    async with lock:
                        st['errors'] += 1
                        st['done'] += 1
                        detail_fail.append((username,
                                            f'ошибка: {self._explain_error(e)}'))
                        retryables.append(raw)

                # Пауза сессии между попытками (у каждой своя)
                delay = random.randint(config.INVITE_FAST_DELAY_MIN,
                                       config.INVITE_FAST_DELAY_MAX)
                await bump()
                await asyncio.sleep(delay)

        await bump(force=True)
        await asyncio.gather(*(worker(j) for j in range(len(clients))))
        self._fast_stop = None
        self._sync_live(st['added'], st['errors'], st['skipped'],
                        st['silent'], st['done'], running=False)

        # ----- Остаток: недобавленные + необработанные, без уже добавленных -----
        added_norm = {normalize_username(u).lower() for u in detail_ok
                      if normalize_username(u)}
        seen, remaining = set(), []
        # asyncio.Queue: внутренняя дека - _queue (атрибут .queue убрали в Py3.14)
        leftovers = retryables + list(getattr(queue, '_queue', []))
        for raw in leftovers:
            key = (normalize_username(raw) or str(raw)).lower()
            if key in seen or key in added_norm:
                continue
            seen.add(key)
            remaining.append(str(raw))
        self._save_queue(chat_link, remaining)

        added, errors_count = st['added'], st['errors']
        skipped, silent = st['skipped'], st['silent']
        warning = None

        if stop['fatal'] and added == 0:
            return {'success': False, 'error': stop['fatal'],
                    'remaining': len(remaining)}
        if stop['fatal']:
            warning = f"⚠️ Инвайтинг прерван: {stop['fatal']}"
        if self._stop_requested:
            note = ('⏹ Инвайтинг остановлен пользователем. Недобавленные '
                    'пользователи сохранены - можно продолжить позже '
                    'кнопкой «Продолжить».')
            warning = f'{warning}\n{note}' if warning else note
        if stop['flood']:
            note = ('⚠️ Инвайтинг остановлен: все сессии получают спам-блок '
                    f'Telegram. Успели добавить: {added}. Остаток сохранён - '
                    'нажмите «Продолжить», когда сессии отдохнут.')
            warning = f'{warning}\n{note}' if warning else note
        if silent and not added:
            note = ('⚠️ Telegram принимал запросы, но пользователи так и не '
                    f'появились в чате («тихих» отказов: {silent}). Возможные '
                    'причины: аккаунты ограничены Telegram, слишком новые, '
                    'либо пользователи сразу покидают чат.')
            warning = f'{warning}\n{note}' if warning else note

        # Статистика за всё время
        self.total_stats['success'] += added
        self.total_stats['errors'] += errors_count
        self.total_stats['skipped'] += skipped
        self.total_stats['total'] += total

        result_file = self._save_report(chat_link, title, added, errors_count,
                                        skipped, total, detail_ok, detail_fail)

        return {'success': True, 'added': added, 'errors': errors_count,
                'skipped': skipped, 'total': total, 'silent': silent,
                'remaining': len(remaining),
                'warning': warning, 'result_file': result_file,
                'stopped': self._stop_requested}

    async def _fast_try_user(self, client, widx, clients, raw, username, chat,
                             queue, st, detail_ok, detail_fail, retryables,
                             requeued_lookup, requeued_flood, cooldown_until,
                             stop, lock, silent_streak, bump):
        """
        Обработка одного пользователя в параллельном режиме.
        Возвращает обновлённый silent_streak. Все изменения общих
        счётчиков/списков - под lock.
        """
        # --- Поиск пользователя (по всем сессиям по очереди) ---
        user, resolve_error, resolve_kind = None, None, None
        try:
            user, resolve_error, resolve_kind = \
                await self._resolve_user(clients, widx, username)
        except FloodWaitError as e:
            wait = min(e.seconds, 300)
            await bump(force=True)
            await self._sleep_stoppable(wait)
            if not self._stop_requested:
                try:
                    user, resolve_error, resolve_kind = \
                        await self._resolve_user(clients, widx, username)
                except Exception as e2:
                    resolve_error = f'{type(e2).__name__}: {e2}'
                    resolve_kind = 'session'

        if user is None:
            async with lock:
                st['done'] += 1
                if resolve_kind == 'session':
                    st['errors'] += 1
                    detail_fail.append((username, f'ошибка поиска: {resolve_error}'))
                    retryables.append(raw)
                elif raw not in requeued_lookup:
                    requeued_lookup.add(raw)
                    queue.put_nowait(raw)  # вторая попытка позже
                else:
                    st['skipped'] += 1
                    detail_fail.append(
                        (username, f'username не найден ({resolve_error})'))
            return silent_streak

        if getattr(user, 'bot', False) or getattr(user, 'deleted', False):
            reason = 'это бот' if user.bot else 'аккаунт удалён'
            async with lock:
                st['skipped'] += 1
                st['done'] += 1
                detail_fail.append((username, reason))
            return silent_streak

        # --- Сам инвайт ---
        try:
            await self._try_invite(client, chat, user)
            confirmed = await self._confirm_joined(client, chat, user)
            async with lock:
                st['done'] += 1
                if confirmed is False:
                    st['silent'] += 1
                    st['errors'] += 1
                    detail_fail.append((
                        username,
                        'запрос принят, но пользователь не оказался в чате '
                        '(тихий отказ: аккаунт ограничен или юзер сразу вышел)'))
                    retryables.append(raw)
            if confirmed is False:
                silent_streak += 1
                if silent_streak >= 3:
                    # Сессия «вхолостую» принимает запросы - на отдых
                    self._mark(client, 'spamblock',
                               spamblock_seconds=config.SPAMBLOCK_COOLDOWN,
                               reason='подозрение на теневой бан («тихие» отказы)')
                    cooldown_until[widx] = (time.monotonic() +
                                            config.SPAMBLOCK_COOLDOWN)
                    silent_streak = 0
                    await bump(force=True)
            else:
                async with lock:
                    st['added'] += 1
                    suffix = '' if confirmed else ' (состав не проверен)'
                    detail_ok.append(username + suffix)
                silent_streak = 0
                logger.info(f'Добавлен: {username} (сессия {widx + 1})')
            return silent_streak

        except UserAlreadyParticipantError:
            async with lock:
                st['skipped'] += 1
                st['done'] += 1
                detail_fail.append((username, 'уже в чате'))
        except UserPrivacyRestrictedError:
            async with lock:
                st['errors'] += 1
                st['done'] += 1
                detail_fail.append((username, 'запрещено настройками приватности'))
        except UserNotMutualContactError:
            async with lock:
                st['errors'] += 1
                st['done'] += 1
                detail_fail.append((username, 'нужен взаимный контакт'))
        except (UserChannelsTooMuchError, UsersTooMuchError):
            async with lock:
                st['errors'] += 1
                st['done'] += 1
                detail_fail.append((username, 'у пользователя слишком много групп/каналов'))
        except UserBannedInChannelError:
            async with lock:
                st['errors'] += 1
                st['done'] += 1
                detail_fail.append((username, 'забанен в этом чате'))
        except UserKickedError:
            async with lock:
                st['skipped'] += 1
                st['done'] += 1
                detail_fail.append((username, 'кикнут из этого чата'))
        except InputUserDeactivatedError:
            async with lock:
                st['skipped'] += 1
                st['done'] += 1
                detail_fail.append((username, 'аккаунт деактивирован'))
        except ChatAdminRequiredError:
            async with lock:
                stop['flag'] = True
                stop['fatal'] = ('Для добавления пользователей нужны права '
                                 'администратора в этом чате.')
                retryables.append(raw)
        except (ChatWriteForbiddenError, ChatForbiddenError):
            async with lock:
                stop['flag'] = True
                stop['fatal'] = 'У сессий нет прав добавлять пользователей в этот чат.'
                retryables.append(raw)
        except PeerFloodError:
            async with lock:
                st['errors'] += 1
                st['done'] += 1
                detail_fail.append((username, 'спам-блок Telegram (PeerFlood)'))
                retryables.append(raw)
            self._mark(client, 'spamblock',
                       spamblock_seconds=config.SPAMBLOCK_COOLDOWN,
                       reason='спам-блок Telegram (PeerFlood)')
            cooldown_until[widx] = time.monotonic() + config.SPAMBLOCK_COOLDOWN
            # Если теперь отдыхают ВСЕ сессии - считаем круг блока
            if all(cooldown_until.get(j, 0) > time.monotonic()
                   for j in range(len(clients))):
                async with lock:
                    st['flood_cycles'] += 1
                    if st['flood_cycles'] >= config.MAX_FLOOD_CYCLES:
                        stop['flag'] = True
                        stop['flood'] = True
                await bump(force=True)
        except FloodWaitError as e:
            if e.seconds <= 300:
                await self._sleep_stoppable(e.seconds)
                if self._stop_requested:
                    # Остановка во время ожидания: юзера не теряем
                    async with lock:
                        retryables.append(raw)
                else:
                    try:
                        await self._try_invite(client, chat, user)
                        confirmed = await self._confirm_joined(client, chat, user)
                        async with lock:
                            st['done'] += 1
                            if confirmed is False:
                                st['silent'] += 1
                                st['errors'] += 1
                                detail_fail.append((username,
                                                    'запрос принят, но пользователь не в чате'))
                                retryables.append(raw)
                            else:
                                st['added'] += 1
                                detail_ok.append(username)
                    except Exception:
                        async with lock:
                            st['errors'] += 1
                            st['done'] += 1
                            detail_fail.append((username, 'ошибка после ожидания'))
                            retryables.append(raw)
            else:
                # Долгий FloodWait: юзер возвращается в конец очереди один раз
                async with lock:
                    if raw not in requeued_flood:
                        requeued_flood.add(raw)
                        queue.put_nowait(raw)
                    else:
                        st['errors'] += 1
                        st['done'] += 1
                        detail_fail.append((username, f'FloodWait {e.seconds} сек'))
                        retryables.append(raw)
                cooldown_until[widx] = (time.monotonic() + min(e.seconds, 300))
        return silent_streak
