# -*- coding: utf-8 -*-
"""
Менеджер прокси для инвайтинга.

Хранит список прокси (sessions/proxies.json), умеет:
- добавлять прокси из текста (разные популярные форматы);
- проверять прокси: бот подключается к Telegram ЧЕРЕЗ прокси
  (самая честная проверка) и замеряет пинг;
- чистить нерабочие прокси;
- выдавать рабочие прокси по кругу для сессий при подключении.

Поддерживаются типы: socks5, socks4, http, mtproto.
"""
import asyncio
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime
from urllib.parse import parse_qs, urlparse

import config

logger = logging.getLogger(__name__)

TYPES = ('socks5', 'socks4', 'http', 'mtproto')

# host:port
HOSTPORT_RE = re.compile(r'^([A-Za-z0-9.\-]+):(\d{2,5})$')
# секрет MTProto (32 hex-символа, может начинаться с dd/ee)
SECRET_RE = re.compile(r'^[0-9A-Fa-f]{32}$')


def parse_proxy_line(line):
    """
    Разобрать одну строку с прокси. Возвращает dict-описание или None.

    Понимает форматы:
    - https://t.me/proxy?server=HOST&port=PORT&secret=SECRET (MTProto)
    - tg://proxy?server=HOST&port=PORT&secret=SECRET
    - socks5://user:pass@host:port
    - socks5://host:port
    - http://host:port
    - socks5 host:port:user:pass
    - host:port:user:pass       (по умолчанию socks5)
    - host:port                 (по умолчанию socks5)
    """
    if not line or not isinstance(line, str):
        return None
    raw = line.strip()
    if not raw:
        return None

    # --- Ссылки MTProto: t.me/proxy?... и tg://proxy?... ---
    if re.match(r'^(https?://)?(t\.me|telegram\.me)/(proxy|mtproxy)\?', raw) or \
            raw.lower().startswith('tg://proxy'):
        if '://' not in raw:
            raw = 'https://' + raw
        parsed = urlparse(raw)
        q = parse_qs(parsed.query)
        host = (q.get('server') or [''])[0]
        port = (q.get('port') or [''])[0]
        secret = (q.get('secret') or [''])[0]
        if host and port.isdigit() and SECRET_RE.match(secret):
            return _spec('mtproto', host, int(port), secret=secret)
        return None

    # --- URL-формат: socks5://user:pass@host:port ---
    if '://' in raw:
        parsed = urlparse(raw if '//' in raw else '//' + raw)
        ptype = (parsed.scheme or '').lower()
        if ptype not in TYPES:
            return None
        if not parsed.hostname or not parsed.port:
            return None
        return _spec(ptype, parsed.hostname, parsed.port,
                     parsed.username, parsed.password)

    # --- Текстовые форматы ---
    parts = raw.replace(',', ':').split()
    if len(parts) == 2 and parts[0].lower() in TYPES:
        # 'socks5 host:port[:user[:pass]]'
        ptype = parts[0].lower()
        return _parse_hostport_tail(ptype, parts[1])
    if len(parts) == 1:
        # 'host:port[:user[:pass]]' - тип по умолчанию socks5
        return _parse_hostport_tail('socks5', parts[0])
    return None


def _parse_hostport_tail(default_type, tail):
    """Разобрать 'host:port[:user[:pass]]'."""
    pieces = tail.split(':')
    if len(pieces) < 2:
        return None
    host, port = pieces[0], pieces[1]
    if not re.match(r'^[A-Za-z0-9.\-]+$', host) or not port.isdigit():
        return None
    username = pieces[2] if len(pieces) > 2 and pieces[2] else None
    password = pieces[3] if len(pieces) > 3 and pieces[3] else None
    return _spec(default_type, host, int(port), username, password)


def _spec(ptype, host, port, username=None, password=None, secret=None):
    return {'type': ptype, 'host': host, 'port': int(port),
            'username': username, 'password': password, 'secret': secret,
            'added': datetime.now().strftime('%Y-%m-%d %H:%M'),
            'status': 'unknown',   # unknown / ok / dead
            'ping': None,
            'last_check': None,
            'last_error': None}


def to_telethon(spec):
    """Превратить описание прокси в формат аргумента proxy Telethon."""
    if spec['type'] == 'mtproto':
        return ('mtproto', spec['host'], spec['port'], spec['secret'])
    return (spec['type'], spec['host'], spec['port'], True,
            spec.get('username'), spec.get('password'))


def label(spec):
    """Короткая строка для отображения."""
    base = f"{spec['type']}://{spec['host']}:{spec['port']}"
    return base


class ProxyManager:

    def __init__(self):
        self.path = os.path.join(config.SESSIONS_DIR, config.PROXIES_FILE)
        self.proxies = self._load()
        self._rr = 0  # указатель round-robin

    # ================= Хранилище =================

    def _load(self):
        if os.path.exists(self.path):
            try:
                with open(self.path, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception as e:
                logger.error(f'Ошибка чтения proxies.json: {e}')
        return []

    def _save(self):
        try:
            with open(self.path, 'w', encoding='utf-8') as f:
                json.dump(self.proxies, f, indent=2, ensure_ascii=False)
        except Exception as e:
            logger.error(f'Ошибка сохранения proxies.json: {e}')

    # ================= Информация =================

    def get_all(self):
        return list(self.proxies)

    def count(self, status=None):
        if status is None:
            return len(self.proxies)
        return sum(1 for p in self.proxies if p['status'] == status)

    def summary(self):
        return (f"Всего: **{self.count()}** | "
                f"✅ рабочих: **{self.count('ok')}** | "
                f"❌ нерабочих: **{self.count('dead')}** | "
                f"❓ не проверено: **{self.count('unknown')}**")

    # ================= Добавление / удаление =================

    @staticmethod
    def _key(spec):
        return (spec['type'], spec['host'].lower(), spec['port'])

    def add_from_text(self, text):
        """
        Добавить прокси из текста (можно много строк сразу).
        Возвращает (добавлено, ошибок_разбора, дубликатов).
        """
        added = bad = dup = 0
        existing = {self._key(p) for p in self.proxies}
        for line in (text or '').splitlines():
            line = line.strip()
            if not line:
                continue
            spec = parse_proxy_line(line)
            if spec is None:
                bad += 1
                continue
            if self._key(spec) in existing:
                dup += 1
                continue
            existing.add(self._key(spec))
            self.proxies.append(spec)
            added += 1
        if added:
            self._save()
        return added, bad, dup

    def remove(self, idx):
        """Удалить прокси по номеру (с 1). Возвращает True при успехе."""
        if not (1 <= idx <= len(self.proxies)):
            return False
        self.proxies.pop(idx - 1)
        self._save()
        return True

    def clear_all(self):
        n = len(self.proxies)
        self.proxies = []
        self._save()
        return n

    def clean_dead(self):
        """Удалить все нерабочие прокси. Возвращает количество удалённых."""
        before = len(self.proxies)
        self.proxies = [p for p in self.proxies if p['status'] != 'dead']
        removed = before - len(self.proxies)
        if removed:
            self._save()
        return removed

    # ================= Проверка =================

    async def check_one(self, spec):
        """
        Проверить один прокси: реальное подключение к Telegram через него.
        Возвращает (рабочий, пинг_мс, текст_ошибки).
        """
        from telethon import TelegramClient

        name = os.path.join(config.SESSIONS_DIR,
                            f'_proxycheck_{uuid.uuid4().hex[:10]}')
        client = TelegramClient(name, config.API_ID, config.API_HASH,
                                proxy=to_telethon(spec))
        start = time.monotonic()
        try:
            await asyncio.wait_for(client.connect(),
                                   timeout=config.PROXY_CHECK_TIMEOUT)
            ping = int((time.monotonic() - start) * 1000)
            return True, ping, None
        except asyncio.TimeoutError:
            return False, None, 'таймаут'
        except Exception as e:
            return False, None, f'{type(e).__name__}: {str(e)[:50]}'
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass
            for suffix in ('.session', '.session-journal'):
                try:
                    os.remove(name + suffix)
                except OSError:
                    pass

    async def check_all(self, on_progress=None):
        """
        Проверить все прокси (по config.PROXY_CHECK_CONCURRENCY за раз).
        on_progress(done, total, last_label, ok) - для обновления прогресса.
        Возвращает (рабочих, нерабочих).
        """
        total = len(self.proxies)
        if total == 0:
            return 0, 0
        sem = asyncio.Semaphore(config.PROXY_CHECK_CONCURRENCY)
        done = 0
        lock = asyncio.Lock()

        async def task(spec):
            nonlocal done
            async with sem:
                ok, ping, err = await self.check_one(spec)
            spec['status'] = 'ok' if ok else 'dead'
            spec['ping'] = ping
            spec['last_error'] = err
            spec['last_check'] = datetime.now().strftime('%Y-%m-%d %H:%M')
            async with lock:
                done += 1
                current = done
            if on_progress:
                try:
                    await on_progress(current, total, label(spec), ok)
                except Exception:
                    pass

        await asyncio.gather(*(task(p) for p in self.proxies))
        self._save()
        return self.count('ok'), self.count('dead')

    # ================= Выдача для сессий =================

    def next_working(self):
        """Следующий рабочий прокси по кругу (или None)."""
        working = [p for p in self.proxies if p['status'] == 'ok']
        if not working:
            return None
        spec = working[self._rr % len(working)]
        self._rr += 1
        return spec
