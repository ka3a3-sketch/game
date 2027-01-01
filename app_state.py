# --- START OF FILE app_state.py ---
"""
Состояние и константы приложения.
Не импортирует другие app_* модули — только stdlib и aiogram.
"""
import os
import time
from datetime import timezone, timedelta
from aiogram import Bot, Dispatcher

# ===== ENV =====
TOKEN = os.environ["BOT_TOKEN"]
ADMIN_TELEGRAM_ID = int(os.environ.get("ADMIN_ID", "8340826085"))
GAME_URL = os.environ.get("GAME_URL", "https://ka3a3-sketch.github.io/arcade-hub/")
BOT_USERNAME = os.environ.get("BOT_USERNAME", "StarsPulserbot")
DATABASE_URL = os.environ["DATABASE_URL"]
TONAPI_KEY = os.environ["TONAPI_KEY"]
TONAPI_BASE = "https://tonapi.io/v2"

MERCHANT_WALLET_USER = os.environ.get(
    "MERCHANT_WALLET_USER",
    "UQBDFjzLt03Y8uPDwLwQF7y_3DQI0hLA6-iV8srfE31_MweH"
)
try:
    from pytoniq_core import Address, Cell
    MERCHANT_WALLET_RAW = Address(MERCHANT_WALLET_USER).to_str(is_user_friendly=False)
    _HAS_PYTONIQ = True
except Exception:
    _HAS_PYTONIQ = False
    MERCHANT_WALLET_RAW = MERCHANT_WALLET_USER

WEB_SERVER_HOST = "0.0.0.0"
WEB_SERVER_PORT = int(os.getenv("PORT", 8081))

# ===== OBJECTS =====
bot = Bot(token=TOKEN)
dp = Dispatcher()
db_pool = None

# ===== ACTIVE GAMES =====
active_mines_games = {}
active_reis = {}
active_crash_games = {}
STALE_SECONDS = 600
SELL_RATE = 0.90

# ===== PVP ARENA STATE =====
pvp_queues = {}   # queue_id -> dict
pvp_active = {}   # user_id (int) -> {"queue_id": str, "mode": str}

# ===== BUSINESS CONSTANTS =====
REF_PERCENT = 0.10
REF_MIN_CLAIM = 3.0
DAILY_AMOUNT = 0.05
DAILY_MIN_MONTHLY_DEPOSIT = 1.5
MSK_TZ = timezone(timedelta(hours=3))

LEVEL_COST = 0.15
LEVEL1_REQ_DEPOSIT = 2.0
LEVEL1_REQ_WAGERED = 5.0
LEVEL1_REQ_REFS = 0
LEVEL1_REQ_REF_DEPOSIT = 0.0
LEVEL2_REQ_DEPOSIT = 10.0
LEVEL2_REQ_WAGERED = 25.0
LEVEL2_REQ_REFS = 5
LEVEL2_WEEKLY_LIMIT = 2.0
DEPOSIT_WAGER = 1.5  # во сколько раз прокрутить пополнение до вывода
LEVEL3_WEEKLY_LIMIT = 15.0
WITHDRAW_MIN = 1.0

CHECK_MIN = 0.2
CHECK_MAX = 10.0
CHECK_MAX_ACTIVATIONS = 100
CHECK_TTL_HOURS = 24

# ===== DICE =====
DICE_EDGE = 0.94
DICE_LADDER_STEP = 1.88
DICE_SAFE_CHANCE = 0.01
DICE_EXACT_MULT = 5.60

# ===== IN-MEMORY STATE =====
RATE_LIMITS = {}
_settings_cache = {"ts": 0, "data": {}}


def check_rate_limit(user_id, endpoint, max_calls=30, window=60):
    key = (int(user_id), endpoint)
    now = time.time()
    calls = RATE_LIMITS.setdefault(key, [])
    calls = [t for t in calls if now - t < window]
    RATE_LIMITS[key] = calls
    if len(calls) >= max_calls:
        return False
    calls.append(now)
    return True