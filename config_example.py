# ============================================================
# ШАБЛОН НАСТРОЕК: скопируйте этот файл в config.py
# и впишите свои данные
# ============================================================

# Bot Token от @BotFather
BOT_TOKEN = 'ВАШ_ТОКЕН_БОТА'

# API ID и API Hash с https://my.telegram.org
# ВАЖНО: API_ID должен быть числом, без кавычек
API_ID = 12345
API_HASH = 'ВАШ_API_HASH'

# Ваш Telegram ID (зарезервировано под админ-функции)
ADMIN_ID = 0

# --- Папки проекта ---
SESSIONS_DIR = 'sessions'
PARSED_DIR = 'parsed'
RESULTS_DIR = 'results'
LOGS_DIR = 'logs'

# --- Инвайтинг ---
MAX_INVITES_PER_SESSION = 50
INVITE_DELAY_MIN = 30
INVITE_DELAY_MAX = 60
MAX_FLOOD_CYCLES = 3

# --- Парсинг ---
PARSE_MEMBER_OPTIONS = [100, 300, 500, 700, 1000,
                        1500, 2000, 2500, 3000, 3500, 4000, 4500, 5000]
PARSE_MESSAGE_OPTIONS = [5000, 10000, 20000, 50000, 'all']

# --- Сообщения прогресса ---
PROGRESS_MIN_INTERVAL = 2.0

# Создание папок при импорте
import os
for _d in (SESSIONS_DIR, PARSED_DIR, RESULTS_DIR, LOGS_DIR):
    os.makedirs(_d, exist_ok=True)
