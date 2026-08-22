"""
Сообщение-индикатор прогресса с защитой от флуд-лимита Telegram:
правки отправляются не чаще одного раза в PROGRESS_MIN_INTERVAL секунд.
Ни одна ошибка правки не роняет основной процесс.
"""
import logging
import time

import config

logger = logging.getLogger(__name__)


class Progress:

    def __init__(self, message, buttons=None):
        self.message = message
        self.buttons = buttons  # кнопки, которые держатся при каждом обновлении
        self._last_edit = 0.0
        self._closed = False

    async def update(self, text):
        """Обновить прогресс (с троттлингом: слишком частые правки пропускаются)."""
        if self._closed:
            return
        now = time.monotonic()
        if now - self._last_edit < config.PROGRESS_MIN_INTERVAL:
            return
        self._last_edit = now
        await self._edit(text, self.buttons)

    async def force_update(self, text):
        """Обновить прогресс немедленно (для важных этапов)."""
        if self._closed:
            return
        self._last_edit = time.monotonic()
        await self._edit(text, self.buttons)

    async def finish(self, text, buttons=None):
        """Финальный текст сообщения (отправляется всегда)."""
        self._closed = True
        self._last_edit = time.monotonic()
        await self._edit(text, buttons if buttons is not None else self.buttons)

    async def _edit(self, text, buttons=None):
        try:
            await self.message.edit(text, buttons=buttons)
        except Exception as e:
            logger.warning(f'Не удалось обновить сообщение прогресса: {e}')
