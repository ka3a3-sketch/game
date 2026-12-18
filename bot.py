# --- START OF FILE bot.py ---

import os
import hmac
import hashlib
import json
import logging
import random
import asyncio
import re
import math
import time
import sys
from datetime import datetime, timezone, timedelta
from urllib.parse import unquote
import asyncpg
import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.types import MenuButtonWebApp, WebAppInfo

# ==== ЛОГИРОВАНИЕ СНАЧАЛА ====
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    stream=sys.stdout
)
logging.info("=" * 60)
logging.info("[BOOT] script starting")
logging.info(f"[BOOT] python {sys.version.split()[0]}")
logging.info("=" * 60)

TOKEN = os.getenv("BOT_TOKEN", "9015659427:AAEHv6oruPJswEq_q4_F0999F_ixYtIz538")
ADMIN_TELEGRAM_ID = int(os.getenv("ADMIN_ID", "8340826085"))
GAME_URL = "https://ka3a3-sketch.github.io/arcade-hub/"
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://neondb_owner:npg_YbPVS6EjgN7o@ep-gentle-mud-zafdlrmz-pooler.c-2.eu-west-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require")

TONAPI_KEY = os.getenv("TONAPI_KEY", "AHCOM33VOAGGTXYAAAAGLX3HWBIJR665ADOMOZ2PDNFABGJY23WUJF27LB24RDZVNOARSTQ")
TONAPI_BASE = "https://tonapi.io/v2"

logging.info(f"[ENV] TOKEN={'set' if TOKEN else 'MISSING'} DB={'set' if DATABASE_URL else 'MISSING'} TONAPI={'set' if TONAPI_KEY else 'MISSING'}")

MERCHANT_WALLET_USER = "UQBDFjzLt03Y8uPDwLwQF7y_3DQI0hLA6-iV8srfE31_MweH"
try:
    from pytoniq_core import Address, Cell
    MERCHANT_WALLET_RAW = Address(MERCHANT_WALLET_USER).to_str(is_user_friendly=False)
    _HAS_PYTONIQ = True
    logging.info(f"[STARTUP] pytoniq-core OK, MERCHANT_RAW={MERCHANT_WALLET_RAW}")
except Exception as e:
    logging.error(f"[STARTUP] pytoniq-core FAILED: {e}")
    _HAS_PYTONIQ = False
    MERCHANT_WALLET_RAW = MERCHANT_WALLET_USER

WEB_SERVER_HOST = "0.0.0.0"
WEB_SERVER_PORT = int(os.getenv("PORT", 8081))
logging.info(f"[ENV] PORT={WEB_SERVER_PORT}")

try:
    bot = Bot(token=TOKEN)
    dp = Dispatcher()
    logging.info("[STARTUP] aiogram Bot + Dispatcher OK")
except Exception as e:
    logging.error(f"[STARTUP] aiogram Bot init FAILED: {e}")
    bot = None
    dp = None

db_pool = None
active_mines_games = {}
active_reis = {}
STALE_SECONDS = 600
SELL_RATE = 0.90

# Константы реф/бонусов
REF_PERCENT = 0.10
REF_MIN_CLAIM = 3.0
DAILY_AMOUNT = 0.05
DAILY_MIN_MONTHLY_DEPOSIT = 1.5
MSK_TZ = timezone(timedelta(hours=3))

# Константы уровней
LEVEL_COST = 0.15
LEVEL1_REQ_DEPOSIT = 2.0
LEVEL1_REQ_WAGERED = 5.0
LEVEL1_REQ_REFS = 1
LEVEL1_REQ_REF_DEPOSIT = 0.1
LEVEL2_REQ_DEPOSIT = 10.0
LEVEL2_REQ_WAGERED = 25.0
LEVEL2_REQ_REFS = 5

LEVEL2_WEEKLY_LIMIT = 5.0
LEVEL3_WEEKLY_LIMIT = 15.0
WITHDRAW_MIN = 1.0


async def _safe_migrate(conn, sql, name):
    """Выполняет миграцию, не падает при ошибке."""
    try:
        await conn.execute(sql)
        logging.info(f"[MIGRATION] {name}: OK")
    except Exception as e:
        logging.error(f"[MIGRATION] {name}: FAILED - {e}")


async def init_db():
    global db_pool
    try:
        db_pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=10)
        logging.info("[DB] pool created")
    except Exception as e:
        logging.error(f"[DB] create_pool FAILED: {e}")
        return

    async with db_pool.acquire() as conn:
        # ==== КРИТИЧНЫЕ ТАБЛИЦЫ ====
        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                balance DOUBLE PRECISION DEFAULT 0.0,
                demo_balance DOUBLE PRECISION DEFAULT 1000.0,
                referrer_id BIGINT
            )
        """, "CREATE users")

        await _safe_migrate(conn, "ALTER TABLE users ADD COLUMN IF NOT EXISTS deposit_bonus_pct DOUBLE PRECISION DEFAULT 0", "ADD users.deposit_bonus_pct")
        await _safe_migrate(conn, "ALTER TABLE users ADD COLUMN IF NOT EXISTS ref_balance DOUBLE PRECISION DEFAULT 0", "ADD users.ref_balance")
        await _safe_migrate(conn, "ALTER TABLE users ADD COLUMN IF NOT EXISTS wager_needed DOUBLE PRECISION DEFAULT 0", "ADD users.wager_needed")
        await _safe_migrate(conn, "ALTER TABLE users ADD COLUMN IF NOT EXISTS first_name TEXT", "ADD users.first_name")
        await _safe_migrate(conn, "ALTER TABLE users ADD COLUMN IF NOT EXISTS photo_url TEXT", "ADD users.photo_url")
        await _safe_migrate(conn, "ALTER TABLE users ADD COLUMN IF NOT EXISTS level INT DEFAULT 1", "ADD users.level")
        await _safe_migrate(conn, "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_wagered DOUBLE PRECISION DEFAULT 0", "ADD users.total_wagered")
        await _safe_migrate(conn, "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_deposited DOUBLE PRECISION DEFAULT 0", "ADD users.total_deposited")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS withdrawals (
                id SERIAL PRIMARY KEY,
                user_id BIGINT,
                amount DOUBLE PRECISION,
                wallet TEXT,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """, "CREATE withdrawals")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS user_gifts (
                id SERIAL PRIMARY KEY,
                user_id BIGINT,
                gift_slug TEXT,
                gift_name TEXT,
                gift_price DOUBLE PRECISION,
                is_demo BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """, "CREATE user_gifts")
        await _safe_migrate(conn, "ALTER TABLE user_gifts ADD COLUMN IF NOT EXISTS is_demo BOOLEAN DEFAULT FALSE", "ADD user_gifts.is_demo")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS gift_prices (
                slug TEXT PRIMARY KEY,
                name TEXT,
                price DOUBLE PRECISION,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """, "CREATE gift_prices")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS cow_games (
                user_id BIGINT PRIMARY KEY,
                bet DOUBLE PRECISION,
                step INT DEFAULT 0,
                is_demo BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """, "CREATE cow_games")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS deposits (
                tx_hash TEXT PRIMARY KEY,
                user_id BIGINT,
                amount DOUBLE PRECISION,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """, "CREATE deposits")
        # Для идемпотентности по boc_hash (boc_hash — отдельная колонка, чтобы одна строка = один депозит)
        await _safe_migrate(conn, "ALTER TABLE deposits ADD COLUMN IF NOT EXISTS boc_hash TEXT", "ADD deposits.boc_hash")
        await _safe_migrate(conn, "CREATE INDEX IF NOT EXISTS deposits_boc_hash_idx ON deposits(boc_hash)", "INDEX deposits.boc_hash")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS promo_codes (
                code TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                amount DOUBLE PRECISION DEFAULT 0,
                bonus_pct DOUBLE PRECISION DEFAULT 0,
                max_uses INT,
                used_count INT DEFAULT 0,
                expires_at TIMESTAMP,
                is_active BOOLEAN DEFAULT TRUE,
                created_by BIGINT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """, "CREATE promo_codes")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS promo_activations (
                id SERIAL PRIMARY KEY,
                code TEXT NOT NULL,
                user_id BIGINT NOT NULL,
                amount_credited DOUBLE PRECISION DEFAULT 0,
                bonus_pct DOUBLE PRECISION DEFAULT 0,
                activated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(code, user_id)
            )
        """, "CREATE promo_activations")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS tasks (
                id SERIAL PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT,
                reward DOUBLE PRECISION NOT NULL,
                link TEXT,
                task_type TEXT DEFAULT 'simple',
                is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """, "CREATE tasks")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS task_completions (
                id SERIAL PRIMARY KEY,
                task_id INT NOT NULL,
                user_id BIGINT NOT NULL,
                reward_credited DOUBLE PRECISION,
                completed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(task_id, user_id)
            )
        """, "CREATE task_completions")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS task_clicks (
                id SERIAL PRIMARY KEY,
                task_id INT NOT NULL,
                user_id BIGINT NOT NULL,
                clicked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(task_id, user_id)
            )
        """, "CREATE task_clicks")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS referral_earnings (
                id SERIAL PRIMARY KEY,
                referrer_id BIGINT NOT NULL,
                referral_id BIGINT NOT NULL,
                deposit_amount DOUBLE PRECISION,
                reward_amount DOUBLE PRECISION,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """, "CREATE referral_earnings")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS daily_bonus_claims (
                id SERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                claimed_date DATE NOT NULL,
                amount DOUBLE PRECISION DEFAULT 0.05,
                claimed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, claimed_date)
            )
        """, "CREATE daily_bonus_claims")

    logging.info("[DB] init_db finished")


async def get_user(user_id):
    async with db_pool.acquire() as conn:
        await conn.execute("INSERT INTO users (user_id) VALUES ($1) ON CONFLICT (user_id) DO NOTHING", user_id)
        row = await conn.fetchrow(
            "SELECT balance, demo_balance, wager_needed, ref_balance, level FROM users WHERE user_id = $1",
            user_id
        )
        return {
            "balance": row['balance'],
            "demo_balance": row['demo_balance'],
            "wager_needed": row['wager_needed'] or 0,
            "ref_balance": row['ref_balance'] or 0,
            "level": int(row['level'] or 1),
        }


async def update_balance(user_id, amount, is_demo=False):
    column = "demo_balance" if is_demo else "balance"
    async with db_pool.acquire() as conn:
        await conn.execute(f"UPDATE users SET {column} = {column} + $1 WHERE user_id = $2", amount, user_id)
        row = await conn.fetchrow(f"SELECT {column} FROM users WHERE user_id = $1", user_id)
        return row[0]


async def deduct_bet(user_id, bet, is_demo=False):
    new_bal = await update_balance(user_id, -bet, is_demo)
    if not is_demo:
        try:
            async with db_pool.acquire() as conn:
                w = await conn.fetchval("SELECT wager_needed FROM users WHERE user_id = $1", user_id)
                if w and float(w) > 0:
                    new_w = max(0.0, float(w) - bet)
                    await conn.execute("UPDATE users SET wager_needed = $1 WHERE user_id = $2", new_w, user_id)
                await conn.execute("UPDATE users SET total_wagered = total_wagered + $1 WHERE user_id = $2", bet, user_id)
        except Exception as e:
            logging.error(f"[deduct_bet] extra update failed: {e}")
    return new_bal


async def save_user_profile(user_id, user_data):
    first_name = user_data.get("first_name")
    photo_url = user_data.get("photo_url")
    if first_name or photo_url:
        try:
            async with db_pool.acquire() as conn:
                await conn.execute(
                    "UPDATE users SET first_name = COALESCE($1, first_name), photo_url = COALESCE($2, photo_url) WHERE user_id = $3",
                    first_name, photo_url, user_id
                )
        except Exception as e:
            logging.error(f"[save_user_profile] failed: {e}")


def validate_telegram_data(init_data: str) -> dict:
    if not init_data: return None
    try:
        parsed_data = {}
        for chunk in init_data.split('&'):
            if '=' in chunk:
                k, v = chunk.split('=', 1)
                parsed_data[k] = unquote(v)
        if "hash" not in parsed_data: return None
        hash_received = parsed_data.pop("hash")
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed_data.items()))
        secret_key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        hash_calculated = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        if hash_calculated == hash_received:
            return json.loads(parsed_data.get("user", "{}"))
        return None
    except Exception:
        return None


def calculate_mines_multiplier(total_tiles, mines, revealed):
    if revealed == 0: return 0.80
    probability = 1.0
    for i in range(revealed): probability *= (total_tiles - mines - i) / (total_tiles - i)
    return max(0.80, round((1.0 / probability) * 0.90, 2))


GIFT_SLUGS = [
    ("bigyear","Big Year"),("icecream","Ice Cream"),("candycane","Candy Cane"),("homemadecake","Homemade Cake"),
    ("stellarrocket","Stellar Rocket"),("lushbouquet","Lush Bouquet"),("santahat","Santa Hat"),("berrybox","Berry Box"),
    ("hangingstar","Hanging Star"),("crystalball","Crystal Ball"),("flyingbroom","Flying Broom"),("lovepotion","Love Potion"),
    ("trappedheart","Trapped Heart"),("skystilettos","Sky Stilettos"),("cupidcharm","Cupid Charm"),("khabibspapakha","Khabib’s Papakha"),
    ("blingbinky","Bling Binky"),("rarebird","Rare Bird"),("electricskull","Electric Skull"),("eternalrose","Eternal Rose"),
    ("diamondring","Diamond Ring"),("toybear","Toy Bear"),("genielamp","Genie Lamp"),("signetring","Signet Ring"),
    ("voodoodoll","Voodoo Doll"),("nekohelmet","Neko Helmet"),("bondedring","Bonded Ring"),("swisswatch","Swiss Watch"),
    ("gemsignet","Gem Signet"),("minioscar","Mini Oscar"),("artisanbrick","Artisan Brick"),("westsidesign","Westside Sign"),
    ("lootbag","Loot Bag"),("astralshard","Astral Shard"),("mightyarm","Mighty Arm"),("heroichelmet","Heroic Helmet"),
    ("durovsglasses","Durov’s Glasses"),("preciouspeach","Precious Peach"),("scaredcat","Scared Cat"),("durovscap","Durov’s Cap"),
    ("resistancedog","Resistance Dog"),("heartlocket","Heart Locket"),("intelligencecup","Intelligence Cup"),
    ("algorithmcup","Algorithm Cup"),("plushpepe","Plush Pepe"),
]
FALLBACK_PRICES = {
    "bigyear":5,"icecream":5,"candycane":5,"homemadecake":6,"stellarrocket":6,"lushbouquet":7,"santahat":7,"berrybox":10,
    "hangingstar":11,"crystalball":14,"flyingbroom":14,"lovepotion":16,"trappedheart":18,"skystilettos":20,"cupidcharm":25,
    "khabibspapakha":27,"blingbinky":29,"rarebird":30,"electricskull":35,"eternalrose":35,"diamondring":36,"toybear":36,
    "genielamp":40,"signetring":40,"voodoodoll":43,"nekohelmet":45,"bondedring":45,"swisswatch":65,"gemsignet":72,
    "minioscar":78,"artisanbrick":85,"westsidesign":128,"lootbag":141,"astralshard":147,"mightyarm":150,"heroichelmet":199,
    "durovsglasses":229,"preciouspeach":290,"scaredcat":299,"durovscap":470,"resistancedog":800,"heartlocket":1444,
    "intelligencecup":3099,"algorithmcup":3450,"plushpepe":7000
}


async def fetch_fragment_price(session, slug):
    url = f"https://fragment.com/gift/{slug}"
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200: return None
            html = await resp.text()
        m = re.search(r'"min_price"\s*:\s*"?([0-9.]+)"?', html)
        if m: return float(m.group(1))
        m = re.search(r'class="tm-section-header__price"[^>]*>\s*([0-9.]+)', html)
        if m: return float(m.group(1))
        m = re.search(r'([0-9]+(?:\.[0-9]+)?)\s*TON', html)
        if m: return float(m.group(1))
        return None
    except Exception as e:
        logging.debug(f"[PRICE] {slug}: {e}")
        return None


async def update_prices_once():
    async with aiohttp.ClientSession() as session:
        updated = 0
        for slug, name in GIFT_SLUGS:
            price = await fetch_fragment_price(session, slug)
            if price is None: continue
            async with db_pool.acquire() as conn:
                await conn.execute("""
                    INSERT INTO gift_prices (slug, name, price, updated_at)
                    VALUES ($1, $2, $3, CURRENT_TIMESTAMP)
                    ON CONFLICT (slug) DO UPDATE SET price = EXCLUDED.price, name = EXCLUDED.name, updated_at = CURRENT_TIMESTAMP
                """, slug, name, price)
            updated += 1
            await asyncio.sleep(0.3)
        logging.info(f"[PRICE] Обновлено {updated}/{len(GIFT_SLUGS)} подарков")


async def price_updater_loop():
    try:
        async with db_pool.acquire() as conn:
            cnt = await conn.fetchval("SELECT COUNT(*) FROM gift_prices")
            if cnt == 0:
                for slug, name in GIFT_SLUGS:
                    await conn.execute("""
                        INSERT INTO gift_prices (slug, name, price) VALUES ($1, $2, $3)
                        ON CONFLICT (slug) DO NOTHING
                    """, slug, name, FALLBACK_PRICES.get(slug, 1))
    except Exception as e:
        logging.error(f"[PRICE] init failed: {e}")
    while True:
        try: await update_prices_once()
        except Exception as e: logging.error(f"[PRICE] Ошибка: {e}")
        await asyncio.sleep(2 * 60 * 60)


# ==== API ====
async def api_get_balance(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    await save_user_profile(user_id, user_data)
    result = await get_user(user_id)
    try:
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow("SELECT deposit_bonus_pct FROM users WHERE user_id = $1", user_id)
        result["deposit_bonus_pct"] = float(row["deposit_bonus_pct"] or 0) if row else 0
    except Exception as e:
        logging.error(f"[api_get_balance] bonus fetch failed: {e}")
        result["deposit_bonus_pct"] = 0
    result["withdrawable"] = max(0.0, float(result["balance"]) - float(result["wager_needed"]))
    return web.json_response(result)


# ===== ДЕПОЗИТ =====
def _get_root_cell(res):
    try:
        from pytoniq_core import Cell as _Cell
    except Exception:
        return None
    if isinstance(res, _Cell):
        return res
    if isinstance(res, tuple) and len(res) == 2:
        cells, roots = res
        if isinstance(roots, (list, tuple)) and len(roots) > 0:
            r = roots[0]
            if isinstance(r, _Cell):
                return r
        if isinstance(roots, _Cell):
            return roots
    if isinstance(res, (list, tuple)):
        for item in res:
            if isinstance(item, _Cell):
                return item
    return None


def extract_boc_hash(boc_b64: str):
    if not _HAS_PYTONIQ:
        return None
    try:
        import base64
        raw = base64.b64decode(boc_b64)
        res = Cell.from_boc(raw)
        root = _get_root_cell(res)
        if root is None:
            return None
        return base64.b64encode(root.hash).decode()
    except Exception as e:
        logging.error(f"[DEPOSIT] extract_boc_hash error: {e}")
        return None


async def find_deposit_in_tonapi(amount_ton: float):
    url = f"{TONAPI_BASE}/blockchain/accounts/{MERCHANT_WALLET_RAW}/transactions?limit=100"
    headers = {"Authorization": f"Bearer {TONAPI_KEY}"}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status != 200:
                    logging.warning(f"[DEPOSIT] TonAPI {resp.status}")
                    return None
                data = await resp.json()
    except Exception as e:
        logging.error(f"[DEPOSIT] TonAPI error: {e}")
        return None

    transactions = data.get("transactions", [])
    now = time.time()
    target_nano = amount_ton * 1_000_000_000
    min_val = int(target_nano * 0.90)
    max_val = int(target_nano * 1.10)

    for tx in transactions:
        in_msg = tx.get("in_msg") or {}
        if not in_msg: continue
        if in_msg.get("msg_type") != "int_msg": continue
        dest = (in_msg.get("destination") or {}).get("address", "")
        if dest != MERCHANT_WALLET_RAW: continue
        value = int(in_msg.get("value", 0) or 0)
        if value < min_val or value > max_val: continue
        utime = tx.get("utime", 0)
        if now - utime > 1800: continue
        in_msg_hash = in_msg.get("hash") or tx.get("hash")
        if not in_msg_hash: continue
        return {
            "tx_hash": in_msg_hash,
            "value_nano": value,
            "utime": utime,
            "source": (in_msg.get("source") or {}).get("address", ""),
            "dest": dest,
        }
    return None


async def api_deposit(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    await save_user_profile(user_id, user_data)
    data = await request.json()
    boc = data.get("boc", "")
    amount_ton = float(data.get("amount_ton", 0) or 0)

    if not boc:
        return web.json_response({"error": "Invalid params: boc required"}, status=400)
    if amount_ton <= 0:
        return web.json_response({"error": "Invalid params: amount_ton required"}, status=400)

    boc_hash = extract_boc_hash(boc)
    if not boc_hash:
        return web.json_response({"error": "Invalid BOC"}, status=400)

    async with db_pool.acquire() as conn:
        exists = await conn.fetchval(
            "SELECT 1 FROM deposits WHERE tx_hash = $1 OR boc_hash = $1", boc_hash
        )
        if exists:
            return web.json_response({"error": "Already credited"}, status=400)

    deposit_info = None
    for attempt in range(10):
        deposit_info = await find_deposit_in_tonapi(amount_ton)
        if deposit_info:
            break
        await asyncio.sleep(3)

    if not deposit_info:
        logging.warning(f"[DEPOSIT] Не нашли транзакцию {amount_ton} TON для user {user_id}")
        return web.json_response({"error": "Транзакция ещё не подтверждена, попробуйте через несколько секунд"}, status=400)

    in_msg_hash = deposit_info["tx_hash"]
    value_nano = deposit_info["value_nano"]
    amount_real = value_nano / 1_000_000_000

    logging.info(f"[DEPOSIT] Найдено: hash={in_msg_hash} value={value_nano} ({amount_real} TON) from={deposit_info['source']}")

    async with db_pool.acquire() as conn:
        exists = await conn.fetchval(
            "SELECT 1 FROM deposits WHERE tx_hash = $1 OR boc_hash = $1 OR boc_hash = $2", in_msg_hash, boc_hash
        )
        if exists:
            return web.json_response({"error": "Already credited"}, status=400)

    async with db_pool.acquire() as conn:
        try:
            await conn.execute(
                "INSERT INTO deposits (tx_hash, boc_hash, user_id, amount) VALUES ($1, $2, $3, $4)",
                in_msg_hash, boc_hash, user_id, amount_real
            )
        except Exception as e:
            logging.warning(f"[DEPOSIT] insert conflict: {e}")
            return web.json_response({"error": "Already credited"}, status=400)

        try:
            await conn.execute("UPDATE users SET total_deposited = total_deposited + $1 WHERE user_id = $2", amount_real, user_id)
        except Exception as e:
            logging.error(f"[DEPOSIT] total_deposited update failed: {e}")

        bonus_row = await conn.fetchrow("SELECT deposit_bonus_pct FROM users WHERE user_id = $1", user_id)
        bonus_pct = float(bonus_row["deposit_bonus_pct"] or 0) if bonus_row else 0.0
        bonus_amount = round(amount_real * (bonus_pct / 100.0), 4) if bonus_pct > 0 else 0.0
        if bonus_pct > 0:
            await conn.execute("UPDATE users SET deposit_bonus_pct = 0 WHERE user_id = $1", user_id)

    # РЕФЕРАЛЬНАЯ НАГРАДА
    try:
        async with db_pool.acquire() as conn:
            referrer_id = await conn.fetchval("SELECT referrer_id FROM users WHERE user_id = $1", user_id)
            if referrer_id and int(referrer_id) != int(user_id):
                ref_reward = round(amount_real * REF_PERCENT, 4)
                await conn.execute(
                    "UPDATE users SET ref_balance = ref_balance + $1 WHERE user_id = $2",
                    ref_reward, referrer_id
                )
                await conn.execute(
                    "INSERT INTO referral_earnings (referrer_id, referral_id, deposit_amount, reward_amount) VALUES ($1,$2,$3,$4)",
                    referrer_id, user_id, amount_real, ref_reward
                )
                logging.info(f"[REF] {referrer_id} получил {ref_reward} GRAM от депозита {user_id}")
    except Exception as e:
        logging.error(f"[DEPOSIT] ref reward failed: {e}")

    credited = amount_real + bonus_amount
    new_bal = await update_balance(user_id, credited, is_demo=False)
    return web.json_response({
        "status": "success", "new_balance": new_bal,
        "amount": round(amount_real, 2),
        "bonus_pct": bonus_pct, "bonus_amount": round(bonus_amount, 2)
    })


async def api_withdraw(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    data = await request.json()
    amount = float(data.get("amount", 0))
    wallet = data.get("wallet", "").strip()
    if amount < WITHDRAW_MIN:
        return web.json_response({"error": f"Минималка {WITHDRAW_MIN} GRAM"}, status=400)
    if not wallet:
        return web.json_response({"error": "Некорректный кошелек"}, status=400)

    async with db_pool.acquire() as conn:
        user_row = await conn.fetchrow(
            "SELECT balance, wager_needed, level FROM users WHERE user_id = $1", user_id
        )
        if not user_row:
            return web.json_response({"error": "Пользователь не найден"}, status=400)

        level = int(user_row["level"] or 1)
        if level < 2:
            return web.json_response({"error": "Вывод средств доступен со 2 уровня"}, status=400)

        balance = float(user_row["balance"] or 0)
        wager = float(user_row["wager_needed"] or 0)
        available = balance - wager
        if available < amount:
            if wager > 0:
                return web.json_response({
                    "error": f"Доступно к выводу: {max(0, available):.2f} GRAM. Нужно отыграть ещё {wager:.2f} GRAM"
                }, status=400)
            return web.json_response({"error": "Недостаточно средств"}, status=400)

        weekly_limit = LEVEL2_WEEKLY_LIMIT if level == 2 else LEVEL3_WEEKLY_LIMIT
        week_ago = datetime.now() - timedelta(days=7)
        try:
            used_week = await conn.fetchval("""
                SELECT COALESCE(SUM(amount), 0) FROM withdrawals
                WHERE user_id = $1 AND status = 'completed' AND created_at >= $2
            """, user_id, week_ago)
        except Exception as e:
            logging.error(f"[WITHDRAW] weekly limit check failed: {e}")
            used_week = 0
        used_week = float(used_week or 0)
        if used_week + amount > weekly_limit:
            remaining = max(0, weekly_limit - used_week)
            return web.json_response({
                "error": f"Недельный лимит вывода: {weekly_limit:.0f} GRAM. Доступно ещё: {remaining:.2f} GRAM"
            }, status=400)

        result = await conn.execute(
            "UPDATE users SET balance = balance - $1 WHERE user_id = $2 AND balance >= $1",
            amount, user_id
        )
        if result == "UPDATE 0":
            return web.json_response({"error": "Недостаточно средств"}, status=400)
        row = await conn.fetchrow(
            "INSERT INTO withdrawals (user_id, amount, wallet) VALUES ($1, $2, $3) RETURNING id",
            user_id, amount, wallet
        )
        withdraw_id = row['id']
        row_bal = await conn.fetchrow("SELECT balance FROM users WHERE user_id = $1", user_id)
        new_bal = row_bal['balance']

    try:
        await bot.send_message(
            user_id,
            f"⏳ **Заявка на вывод создана**\nСумма: {amount} GRAM\nКошелек: `{wallet}`\n\nОжидайте решения модератора.",
            parse_mode="Markdown"
        )
    except Exception as e:
        logging.error(f"[WITHDRAW] user notify failed: {e}")

    username = user_data.get("username", "Unknown")
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Принять", callback_data=f"wd_approve_{withdraw_id}")
    builder.button(text="❌ Отклонить", callback_data=f"wd_reject_{withdraw_id}")
    try:
        await bot.send_message(
            ADMIN_TELEGRAM_ID,
            f"🚨 **Новая заявка на вывод #{withdraw_id}**\n"
            f"Игрок: @{username} (`{user_id}`)\n"
            f"Уровень: {level}\n"
            f"Сумма: **{amount} GRAM**\n"
            f"Кошелек: `{wallet}`",
            reply_markup=builder.as_markup(),
            parse_mode="Markdown"
        )
    except Exception as e:
        logging.error(f"[WITHDRAW] admin notify failed: {e}")
    return web.json_response({"status": "success", "new_balance": new_bal, "withdraw_id": withdraw_id})


# ===== РЕФЕРАЛЫ =====
async def api_ref_info(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    async with db_pool.acquire() as conn:
        user = await conn.fetchrow("SELECT ref_balance, wager_needed, balance FROM users WHERE user_id = $1", user_id)
        total = await conn.fetchval("SELECT COALESCE(SUM(reward_amount), 0) FROM referral_earnings WHERE referrer_id = $1", user_id)
        count = await conn.fetchval("SELECT COUNT(*) FROM users WHERE referrer_id = $1", user_id)
        refs = await conn.fetch("""
            SELECT u.user_id, u.first_name, u.photo_url,
                   COALESCE((SELECT SUM(reward_amount) FROM referral_earnings WHERE referrer_id = $1 AND referral_id = u.user_id), 0) as earned
            FROM users u WHERE u.referrer_id = $1
            ORDER BY u.user_id DESC LIMIT 100
        """, user_id)
    ref_balance = float(user["ref_balance"] or 0) if user else 0
    wager_needed = float(user["wager_needed"] or 0) if user else 0
    return web.json_response({
        "ref_balance": ref_balance,
        "wager_needed": wager_needed,
        "total_earned": float(total or 0),
        "ref_count": int(count or 0),
        "can_claim": ref_balance >= REF_MIN_CLAIM,
        "min_claim": REF_MIN_CLAIM,
        "referrals": [dict(r) for r in refs]
    })


async def api_ref_claim(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow("SELECT ref_balance FROM users WHERE user_id = $1", user_id)
        if not row:
            return web.json_response({"error": "Пользователь не найден"}, status=400)
        amount = float(row["ref_balance"] or 0)
        if amount < REF_MIN_CLAIM:
            return web.json_response({
                "error": f"Минимум {REF_MIN_CLAIM} GRAM для вывода. Накоплено: {amount:.2f}"
            }, status=400)
        await conn.execute(
            "UPDATE users SET balance = balance + $1, wager_needed = wager_needed + $1, ref_balance = 0 WHERE user_id = $2",
            amount, user_id
        )
    new_bal = await update_balance(user_id, 0, is_demo=False)
    return web.json_response({
        "status": "success", "amount": amount, "new_balance": new_bal,
        "message": f"Зачислено {amount:.2f} GRAM. Отыграйте {amount:.2f} GRAM для вывода"
    })


# ===== ЕЖЕДНЕВНЫЙ БОНУС =====
async def api_daily_info(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    today_msk = datetime.now(MSK_TZ).date()
    async with db_pool.acquire() as conn:
        already = await conn.fetchval(
            "SELECT 1 FROM daily_bonus_claims WHERE user_id = $1 AND claimed_date = $2",
            user_id, today_msk
        )
        monthly = await conn.fetchval(
            "SELECT COALESCE(SUM(amount), 0) FROM deposits WHERE user_id = $1 AND created_at >= NOW() - INTERVAL '30 days'",
            user_id
        )
    monthly_f = float(monthly or 0)
    qualified = monthly_f >= DAILY_MIN_MONTHLY_DEPOSIT
    can_claim = (not already) and qualified
    return web.json_response({
        "can_claim": can_claim,
        "already_claimed": bool(already),
        "qualified": qualified,
        "monthly_deposit": monthly_f,
        "min_monthly_deposit": DAILY_MIN_MONTHLY_DEPOSIT,
        "amount": DAILY_AMOUNT
    })


async def api_daily_claim(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    today_msk = datetime.now(MSK_TZ).date()
    async with db_pool.acquire() as conn:
        already = await conn.fetchval(
            "SELECT 1 FROM daily_bonus_claims WHERE user_id = $1 AND claimed_date = $2",
            user_id, today_msk
        )
        if already:
            return web.json_response({"error": "Бонус уже получен сегодня"}, status=400)
        monthly = await conn.fetchval(
            "SELECT COALESCE(SUM(amount), 0) FROM deposits WHERE user_id = $1 AND created_at >= NOW() - INTERVAL '30 days'",
            user_id
        )
        if float(monthly or 0) < DAILY_MIN_MONTHLY_DEPOSIT:
            return web.json_response({
                "error": f"Нужно пополнить от {DAILY_MIN_MONTHLY_DEPOSIT} GRAM за последние 30 дней"
            }, status=400)
        try:
            await conn.execute(
                "INSERT INTO daily_bonus_claims (user_id, claimed_date, amount) VALUES ($1, $2, $3)",
                user_id, today_msk, DAILY_AMOUNT
            )
        except Exception:
            return web.json_response({"error": "Бонус уже получен сегодня"}, status=400)
    new_bal = await update_balance(user_id, DAILY_AMOUNT, is_demo=False)
    return web.json_response({"status": "success", "amount": DAILY_AMOUNT, "new_balance": new_bal})


# ===== УРОВНИ =====
async def api_level_info(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    async with db_pool.acquire() as conn:
        user = await conn.fetchrow(
            "SELECT level, total_wagered, total_deposited, balance FROM users WHERE user_id = $1",
            user_id
        )
        if not user:
            return web.json_response({"error": "Пользователь не найден"}, status=400)

        try:
            refs_with_deposit = await conn.fetchval("""
                SELECT COUNT(*) FROM users u
                WHERE u.referrer_id = $1
                AND (SELECT COALESCE(SUM(amount), 0) FROM deposits WHERE user_id = u.user_id) >= $2
            """, user_id, LEVEL1_REQ_REF_DEPOSIT)
        except Exception as e:
            logging.error(f"[LEVEL] refs_with_deposit failed: {e}")
            refs_with_deposit = 0

        try:
            refs_all = await conn.fetchval(
                "SELECT COUNT(*) FROM users WHERE referrer_id = $1", user_id
            )
        except Exception as e:
            logging.error(f"[LEVEL] refs_all failed: {e}")
            refs_all = 0

        try:
            week_ago = datetime.now() - timedelta(days=7)
            used_week = await conn.fetchval("""
                SELECT COALESCE(SUM(amount), 0) FROM withdrawals
                WHERE user_id = $1 AND status = 'completed' AND created_at >= $2
            """, user_id, week_ago)
        except Exception as e:
            logging.error(f"[LEVEL] used_week failed: {e}")
            used_week = 0

    level = int(user["level"] or 1)
    total_wagered = float(user["total_wagered"] or 0)
    total_deposited = float(user["total_deposited"] or 0)
    balance = float(user["balance"] or 0)
    refs_with_deposit = int(refs_with_deposit or 0)
    refs_all = int(refs_all or 0)
    used_week = float(used_week or 0)

    result = {
        "level": level,
        "total_wagered": total_wagered,
        "total_deposited": total_deposited,
        "balance": balance,
        "refs_with_deposit": refs_with_deposit,
        "refs_all": refs_all,
        "cost": LEVEL_COST,
        "weekly_limit_used": used_week,
        "weekly_limit_max": LEVEL2_WEEKLY_LIMIT if level == 2 else (LEVEL3_WEEKLY_LIMIT if level == 3 else 0),
        "can_pay": balance >= LEVEL_COST,
    }

    if level == 1:
        result["next_level"] = 2
        result["req_deposit"] = LEVEL1_REQ_DEPOSIT
        result["req_wagered"] = LEVEL1_REQ_WAGERED
        result["req_refs"] = LEVEL1_REQ_REFS
        result["req_refs_deposit"] = LEVEL1_REQ_REF_DEPOSIT
        result["can_upgrade"] = (
            total_deposited >= LEVEL1_REQ_DEPOSIT
            and total_wagered >= LEVEL1_REQ_WAGERED
            and refs_with_deposit >= LEVEL1_REQ_REFS
        )
    elif level == 2:
        result["next_level"] = 3
        result["req_deposit"] = LEVEL2_REQ_DEPOSIT
        result["req_wagered"] = LEVEL2_REQ_WAGERED
        result["req_refs"] = LEVEL2_REQ_REFS
        result["can_upgrade"] = (
            total_deposited >= LEVEL2_REQ_DEPOSIT
            and total_wagered >= LEVEL2_REQ_WAGERED
            and refs_all >= LEVEL2_REQ_REFS
        )
    else:
        result["next_level"] = None
        result["can_upgrade"] = False

    return web.json_response(result)


async def api_level_upgrade(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    async with db_pool.acquire() as conn:
        user = await conn.fetchrow(
            "SELECT level, total_wagered, total_deposited, balance FROM users WHERE user_id = $1",
            user_id
        )
        if not user:
            return web.json_response({"error": "Пользователь не найден"}, status=400)

        level = int(user["level"] or 1)
        if level >= 3:
            return web.json_response({"error": "Максимальный уровень"}, status=400)

        total_wagered = float(user["total_wagered"] or 0)
        total_deposited = float(user["total_deposited"] or 0)
        balance = float(user["balance"] or 0)

        try:
            refs_with_deposit = await conn.fetchval("""
                SELECT COUNT(*) FROM users u
                WHERE u.referrer_id = $1
                AND (SELECT COALESCE(SUM(amount), 0) FROM deposits WHERE user_id = u.user_id) >= $2
            """, user_id, LEVEL1_REQ_REF_DEPOSIT)
        except Exception:
            refs_with_deposit = 0
        try:
            refs_all = await conn.fetchval(
                "SELECT COUNT(*) FROM users WHERE referrer_id = $1", user_id
            )
        except Exception:
            refs_all = 0
        refs_with_deposit = int(refs_with_deposit or 0)
        refs_all = int(refs_all or 0)

        ok = False
        if level == 1:
            ok = (
                total_deposited >= LEVEL1_REQ_DEPOSIT
                and total_wagered >= LEVEL1_REQ_WAGERED
                and refs_with_deposit >= LEVEL1_REQ_REFS
            )
        elif level == 2:
            ok = (
                total_deposited >= LEVEL2_REQ_DEPOSIT
                and total_wagered >= LEVEL2_REQ_WAGERED
                and refs_all >= LEVEL2_REQ_REFS
            )

        if not ok:
            return web.json_response({"error": "Не выполнены условия для перехода"}, status=400)
        if balance < LEVEL_COST:
            return web.json_response({"error": f"Недостаточно средств (нужно {LEVEL_COST} GRAM)"}, status=400)

        new_level = level + 1
        await conn.execute(
            "UPDATE users SET level = $1, balance = balance - $2 WHERE user_id = $3",
            new_level, LEVEL_COST, user_id
        )

    logging.info(f"[LEVEL] user {user_id} upgraded to L{new_level}")
    return web.json_response({"status": "success", "new_level": new_level})


# ===== ПРОМОКОДЫ =====
async def api_promo_activate(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)
    code = str(data.get("code", "")).strip().upper()
    if not code:
        return web.json_response({"error": "Введите промокод"}, status=400)

    async with db_pool.acquire() as conn:
        promo = await conn.fetchrow("SELECT * FROM promo_codes WHERE code = $1", code)
        if not promo:
            return web.json_response({"error": "Промокод не найден"}, status=400)
        if not promo["is_active"]:
            return web.json_response({"error": "Промокод неактивен"}, status=400)
        if promo["expires_at"] and promo["expires_at"].timestamp() < time.time():
            return web.json_response({"error": "Промокод истёк"}, status=400)
        already = await conn.fetchval(
            "SELECT 1 FROM promo_activations WHERE code = $1 AND user_id = $2", code, user_id
        )
        if already:
            return web.json_response({"error": "Вы уже активировали этот промокод"}, status=400)
        upd = await conn.execute(
            "UPDATE promo_codes SET used_count = used_count + 1 "
            "WHERE code = $1 AND is_active = TRUE AND (max_uses IS NULL OR used_count < max_uses)",
            code
        )
        if upd == "UPDATE 0":
            return web.json_response({"error": "Промокод больше не действует"}, status=400)
        try:
            await conn.execute(
                "INSERT INTO promo_activations (code, user_id, amount_credited, bonus_pct) VALUES ($1,$2,$3,$4)",
                code, user_id,
                float(promo["amount"]) if promo["type"] == "balance" else 0.0,
                float(promo["bonus_pct"]) if promo["type"] == "deposit_bonus" else 0.0
            )
        except Exception:
            await conn.execute("UPDATE promo_codes SET used_count = used_count - 1 WHERE code = $1", code)
            return web.json_response({"error": "Вы уже активировали этот промокод"}, status=400)

    if promo["type"] == "balance":
        amt = float(promo["amount"])
        new_bal = await update_balance(user_id, amt, is_demo=False)
        return web.json_response({
            "status": "success", "type": "balance", "amount": amt,
            "new_balance": new_bal, "message": f"Зачислено {amt} GRAM"
        })
    else:
        pct = float(promo["bonus_pct"])
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE users SET deposit_bonus_pct = deposit_bonus_pct + $1 WHERE user_id = $2",
                pct, user_id
            )
        return web.json_response({
            "status": "success", "type": "deposit_bonus", "bonus_pct": pct,
            "message": f"Бонус +{pct}% на следующий депозит активирован"
        })


# ===== ЗАДАНИЯ =====
async def api_tasks_list(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT t.id, t.title, t.description, t.reward, t.link, t.task_type,
                   CASE WHEN tc.id IS NOT NULL THEN TRUE ELSE FALSE END AS completed,
                   tcl.clicked_at
            FROM tasks t
            LEFT JOIN task_completions tc ON tc.task_id = t.id AND tc.user_id = $1
            LEFT JOIN task_clicks tcl ON tcl.task_id = t.id AND tcl.user_id = $1
            WHERE t.is_active = TRUE
            ORDER BY t.id ASC
        """, user_id)
    now = time.time()
    result = []
    for r in rows:
        task = dict(r)
        clicked_at = task.pop("clicked_at", None)
        if clicked_at is not None:
            elapsed = now - clicked_at.timestamp()
            task["clicked"] = True
            task["can_claim"] = elapsed >= 5.0
        else:
            task["clicked"] = False
            task["can_claim"] = (task["link"] is None or task["link"] == "")
        result.append(task)
    return web.json_response({"tasks": result})


async def api_tasks_click(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    try:
        data = await request.json()
        task_id = int(data.get("task_id", 0))
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)
    if task_id <= 0:
        return web.json_response({"error": "Invalid params"}, status=400)
    async with db_pool.acquire() as conn:
        task = await conn.fetchrow("SELECT id, link, is_active FROM tasks WHERE id = $1", task_id)
        if not task: return web.json_response({"error": "Задание не найдено"}, status=400)
        if not task["is_active"]: return web.json_response({"error": "Задание неактивно"}, status=400)
        if not task["link"]: return web.json_response({"error": "У задания нет ссылки"}, status=400)
        try:
            await conn.execute(
                "INSERT INTO task_clicks (task_id, user_id) VALUES ($1, $2) ON CONFLICT (task_id, user_id) DO NOTHING",
                task_id, user_id
            )
        except Exception:
            pass
    return web.json_response({"status": "ok"})


async def api_tasks_claim(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    try:
        data = await request.json()
        task_id = int(data.get("task_id", 0))
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)
    if task_id <= 0:
        return web.json_response({"error": "Invalid params"}, status=400)
    async with db_pool.acquire() as conn:
        task = await conn.fetchrow("SELECT id, reward, is_active, link FROM tasks WHERE id = $1", task_id)
        if not task: return web.json_response({"error": "Задание не найдено"}, status=400)
        if not task["is_active"]: return web.json_response({"error": "Задание неактивно"}, status=400)
        already = await conn.fetchval(
            "SELECT 1 FROM task_completions WHERE task_id = $1 AND user_id = $2", task_id, user_id
        )
        if already:
            return web.json_response({"error": "Вы уже получили награду за это задание"}, status=400)
        if task["link"]:
            click_row = await conn.fetchrow(
                "SELECT clicked_at FROM task_clicks WHERE task_id = $1 AND user_id = $2",
                task_id, user_id
            )
            if not click_row:
                return web.json_response({"error": "Сначала перейдите по ссылке"}, status=400)
            elapsed = time.time() - click_row["clicked_at"].timestamp()
            if elapsed < 5.0:
                return web.json_response({"error": "Подождите немного после перехода по ссылке"}, status=400)
        try:
            await conn.execute(
                "INSERT INTO task_completions (task_id, user_id, reward_credited) VALUES ($1,$2,$3)",
                task_id, user_id, float(task["reward"])
            )
        except Exception:
            return web.json_response({"error": "Вы уже получили награду за это задание"}, status=400)
    reward = float(task["reward"])
    new_bal = await update_balance(user_id, reward, is_demo=False)
    return web.json_response({"status": "success", "reward": reward, "new_balance": new_bal})


# --- МИНЫ ---
async def api_mines_start(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    if user_id in active_mines_games:
        del active_mines_games[user_id]
    data = await request.json()
    bet, mines_count, is_demo = float(data.get("bet", 0.25)), int(data.get("mines", 3)), bool(data.get("is_demo", False))
    db_user = await get_user(user_id)
    if (db_user["demo_balance"] if is_demo else db_user["balance"]) < bet: return web.json_response({"error": "Insufficient funds"}, status=400)
    new_bal = await deduct_bet(user_id, bet, is_demo)
    board = ['safe'] * 25
    planted = 0
    while planted < mines_count:
        idx = random.randint(0, 24)
        if board[idx] == 'safe': board[idx] = 'mine'; planted += 1
    active_mines_games[user_id] = {"board": board, "bet": bet, "mines_count": mines_count, "revealed": 0, "is_demo": is_demo}
    return web.json_response({"status": "started", "new_balance": new_bal})


async def api_mines_click(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    if user_id not in active_mines_games: return web.json_response({"error": "No active game"}, status=400)
    game = active_mines_games[user_id]
    cell_index = int((await request.json()).get("index", -1))
    if cell_index < 0 or cell_index > 24: return web.json_response({"error": "Invalid params"}, status=400)
    if game["board"][cell_index] == 'mine':
        board_copy = game["board"]; del active_mines_games[user_id]
        return web.json_response({"status": "loss", "board": board_copy})
    else:
        game["revealed"] += 1
        mult = calculate_mines_multiplier(25, game["mines_count"], game["revealed"])
        if game["revealed"] == (25 - game["mines_count"]):
            winnings = round(game["bet"] * mult, 2)
            new_bal = await update_balance(user_id, winnings, game["is_demo"])
            board_copy = game["board"]; del active_mines_games[user_id]
            return web.json_response({"status": "win", "winnings": winnings, "board": board_copy, "new_balance": new_bal})
        return web.json_response({"status": "continue", "multiplier": mult})


async def api_mines_cashout(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    if user_id not in active_mines_games: return web.json_response({"error": "No active game"}, status=400)
    game = active_mines_games[user_id]
    winnings = round(game["bet"] * calculate_mines_multiplier(25, game["mines_count"], game["revealed"]), 2)
    new_bal = await update_balance(user_id, winnings, game["is_demo"])
    board_copy = game["board"]; del active_mines_games[user_id]
    return web.json_response({"status": "cashed_out", "winnings": winnings, "board": board_copy, "new_balance": new_bal})


# --- ICE UPGRADE ---
async def api_upgrade_play_ice(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    data = await request.json()
    bet, chance, is_demo = float(data.get("bet", 0.25)), int(data.get("chance", 50)), bool(data.get("is_demo", False))
    db_user = await get_user(user_id)
    if (db_user["demo_balance"] if is_demo else db_user["balance"]) < bet: return web.json_response({"error": "Insufficient funds"}, status=400)
    await deduct_bet(user_id, bet, is_demo)
    is_win = random.randint(1, 100) <= chance
    win_amount = round(bet * round(98.0 / chance, 2), 2) if is_win else 0.0
    new_bal = await update_balance(user_id, win_amount, is_demo)
    return web.json_response({"status": "success", "is_win": is_win, "win_amount": win_amount, "new_balance": new_bal})


# --- ESCAPE ---
async def api_escape_play(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    data = await request.json()
    bet, is_demo = float(data.get("bet", 0.25)), bool(data.get("is_demo", False))
    db_user = await get_user(user_id)
    if (db_user["demo_balance"] if is_demo else db_user["balance"]) < bet: return web.json_response({"error": "Insufficient funds"}, status=400)
    await deduct_bet(user_id, bet, is_demo)
    is_win = random.random() < 0.40
    multiplier = round(random.uniform(1.20, 3.50), 2) if is_win else round(random.uniform(1.01, 1.49), 2)
    win_amount = round(bet * multiplier, 2) if is_win else 0.0
    new_bal = await update_balance(user_id, win_amount, is_demo)
    return web.json_response({"status": "success", "is_win": is_win, "multiplier": multiplier, "win_amount": win_amount, "new_balance": new_bal})


# --- РЕЙС ---
async def api_reis_bet(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    now = time.time()
    if user_id in active_reis:
        old = active_reis.pop(user_id)
        if now - old.get("ts", 0) < STALE_SECONDS:
            try: await update_balance(user_id, old["cost"], old["is_demo"])
            except Exception as e: logging.error(f"[REIS] refund error: {e}")
    data = await request.json()
    cost = float(data.get("cost", data.get("bet", 0.1)))
    base_bet = float(data.get("base_bet", cost))
    is_demo = bool(data.get("is_demo", False))
    if cost <= 0: return web.json_response({"error": "Invalid params"}, status=400)
    db_user = await get_user(user_id)
    if (db_user["demo_balance"] if is_demo else db_user["balance"]) < cost:
        return web.json_response({"error": "Insufficient funds"}, status=400)
    new_bal = await deduct_bet(user_id, cost, is_demo)
    active_reis[user_id] = {"cost": cost, "bet": base_bet, "is_demo": is_demo, "ts": now}
    return web.json_response({"status": "success", "new_balance": new_bal})


async def api_reis_play(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    if user_id not in active_reis:
        return web.json_response({"error": "Сначала сделайте ставку"}, status=400)
    data = await request.json()
    landed = bool(data.get("landed", False))
    collected_mult = float(data.get("collected_multiplier", 1.0))
    game = active_reis.pop(user_id)
    base_bet = game["bet"]
    is_demo = game["is_demo"]
    MAX_MULT = 200.0
    collected_mult = max(0.0, min(MAX_MULT, collected_mult))
    win_amount = round(base_bet * collected_mult, 2) if landed else 0.0
    new_bal = await update_balance(user_id, win_amount, is_demo)
    return web.json_response({
        "status": "success", "is_win": win_amount > 0,
        "multiplier": round(collected_mult, 2) if landed else 0,
        "win_amount": win_amount, "new_balance": new_bal
    })


# --- АПГРЕЙД-КОЛЕСО ---
async def api_giftwheel_prices(request):
    async with db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT slug, name, price FROM gift_prices ORDER BY price ASC")
    if not rows:
        return web.json_response({"prices": [
            {"slug": s, "name": n, "price": FALLBACK_PRICES.get(s, 1)} for s, n in GIFT_SLUGS
        ]})
    return web.json_response({"prices": [
        {"slug": r["slug"], "name": r["name"], "price": r["price"]} for r in rows
    ]})


async def api_giftwheel_play(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    data = await request.json()
    stake = float(data.get("stake", 0))
    price = float(data.get("price", 0))
    gift_name = str(data.get("name", "Gift"))
    gift_slug = str(data.get("slug", "gift"))
    is_demo = bool(data.get("is_demo", False))
    if stake <= 0 or price <= 0: return web.json_response({"error": "Invalid params"}, status=400)
    chance = max(0.005, min(0.95, stake / price))
    db_user = await get_user(user_id)
    if (db_user["demo_balance"] if is_demo else db_user["balance"]) < stake:
        return web.json_response({"error": "Insufficient funds"}, status=400)
    await deduct_bet(user_id, stake, is_demo)
    angle = random.random() * 360.0
    w = chance * 360.0
    win = (180 - w / 2) <= angle <= (180 + w / 2)
    gift_id = None
    if win:
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO user_gifts (user_id, gift_slug, gift_name, gift_price, is_demo) VALUES ($1, $2, $3, $4, $5) RETURNING id",
                user_id, gift_slug, gift_name, price, is_demo
            )
            gift_id = row["id"]
    row_bal = await get_user(user_id)
    new_bal = row_bal["demo_balance"] if is_demo else row_bal["balance"]
    return web.json_response({
        "win": win, "angle": angle, "chance": chance,
        "new_balance": new_bal, "gift_id": gift_id,
        "gift": {"name": gift_name, "slug": gift_slug, "price": price} if win else None
    })


async def api_giftwheel_inventory(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, gift_slug, gift_name, gift_price, is_demo FROM user_gifts WHERE user_id = $1 ORDER BY id DESC",
            user_id
        )
    return web.json_response({"inventory": [
        {"uid": r["id"], "slug": r["gift_slug"], "name": r["gift_name"], "price": r["gift_price"], "is_demo": r["is_demo"]}
        for r in rows
    ]})


async def api_giftwheel_sell(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    data = await request.json()
    uids = data.get("uids", [])
    if not uids: return web.json_response({"error": "Invalid params"}, status=400)

    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, gift_price, is_demo FROM user_gifts WHERE user_id = $1 AND id = ANY($2::int[])",
            user_id, uids
        )
        if not rows: return web.json_response({"error": "No gifts found"}, status=400)

        real_total = 0.0
        demo_total = 0.0
        for r in rows:
            price = float(r["gift_price"]) * SELL_RATE
            if r["is_demo"]:
                demo_total += price
            else:
                real_total += price

        await conn.execute("DELETE FROM user_gifts WHERE user_id = $1 AND id = ANY($2::int[])", user_id, uids)

    real_bal = None
    demo_bal = None
    if real_total > 0:
        real_bal = await update_balance(user_id, real_total, is_demo=False)
    if demo_total > 0:
        demo_bal = await update_balance(user_id, demo_total, is_demo=True)

    new_balance = real_bal if real_bal is not None else (demo_bal if demo_bal is not None else 0)

    return web.json_response({
        "status": "success",
        "amount": round(real_total + demo_total, 2),
        "amount_real": round(real_total, 2),
        "amount_demo": round(demo_total, 2),
        "new_balance": new_balance
    })


# --- ПЛИНКО ---
PLINKO_HT = {
    "8": { "low": [5.6, 2.1, 1.1, 1, .5], "med": [13, 3, 1.3, .7, .4], "high": [29, 4, 1.5, .3, .2] },
    "10": { "low": [8.9, 3, 1.4, 1.1, 1, .5], "med": [22, 5, 2, 1.4, .6, .4], "high": [76, 10, 3, .9, .3, .2] },
    "12": { "low": [10, 3, 1.6, 1.4, 1.1, 1, .5], "med": [33, 11, 4, 2, 1.1, .6, .3], "high": [170, 24, 8.1, 2, .7, .2, .2] },
    "14": { "low": [7.1, 4, 1.9, 1.4, 1.3, 1.1, 1, .5], "med": [58, 15, 7, 4, 1.9, 1, .5, .2], "high": [420, 56, 18, 5, 1.9, .3, .2, .2] },
    "16": { "low": [16, 9, 2, 1.4, 1.4, 1.2, 1.1, 1, .5], "med": [110, 41, 10, 5, 3, 1.5, 1, .5, .3], "high": [1000, 130, 26, 9, 4, 2, .2, .2, .2] },
}
PLINKO_TARGET = 0.97
def _plinko_round(v):
    if v >= 100: return float(round(v))
    if v >= 10: return round(v * 10) / 10
    return round(v * 100) / 100
def plinko_table(rows: int, risk: str):
    h = PLINKO_HT[str(rows)][risk]
    m = h + h[-2::-1]
    n = rows
    probs = [math.comb(n, i) / (2 ** n) for i in range(n + 1)]
    raw = sum(m[i] * probs[i] for i in range(n + 1))
    scale = PLINKO_TARGET / raw
    return [_plinko_round(v * scale) for v in m]


async def api_plinko_play(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    data = await request.json()
    try:
        bet = float(data.get("bet", 0))
        rows = int(data.get("rows", 16))
        risk = str(data.get("risk", "med"))
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)
    if bet <= 0 or rows not in (8, 10, 12, 14, 16) or risk not in ("low", "med", "high"):
        return web.json_response({"error": "Invalid params"}, status=400)
    is_demo = bool(data.get("is_demo", False))
    db_user = await get_user(user_id)
    if (db_user["demo_balance"] if is_demo else db_user["balance"]) < bet:
        return web.json_response({"error": "Insufficient funds"}, status=400)
    await deduct_bet(user_id, bet, is_demo)
    bits = [random.random() < 0.5 for _ in range(rows)]
    slot = sum(1 for b in bits if b)
    table = plinko_table(rows, risk)
    mult = table[slot]
    payout = round(bet * mult, 2)
    new_bal = await update_balance(user_id, payout, is_demo)
    return web.json_response({
        "status": "success", "bits": [1 if b else 0 for b in bits],
        "slot": slot, "mult": mult, "payout": payout, "new_balance": new_bal,
    })


# --- КОРОВКА ---
COW_N = 25
def cow_pr(k: int) -> float:
    return 0.94 - 0.51 * ((k - 1) / 24) ** 2.2
COW_XS = [1.0]
_acc = 1.0
for _k in range(1, COW_N + 1):
    _acc *= cow_pr(_k)
    COW_XS.append(0.97 / _acc)


async def api_cow_start(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    data = await request.json()
    try: bet = float(data.get("bet", 0))
    except Exception: return web.json_response({"error": "Invalid params"}, status=400)
    if bet < 0.1 or bet > 3:
        return web.json_response({"error": "Invalid params"}, status=400)
    is_demo = bool(data.get("is_demo", False))
    async with db_pool.acquire() as conn:
        old = await conn.fetchrow("SELECT bet, is_demo FROM cow_games WHERE user_id = $1", user_id)
        if old:
            await conn.execute("DELETE FROM cow_games WHERE user_id = $1", user_id)
            try: await update_balance(user_id, old["bet"], old["is_demo"])
            except Exception as e: logging.error(f"[COW] refund error: {e}")
        db_user = await get_user(user_id)
        if (db_user["demo_balance"] if is_demo else db_user["balance"]) < bet:
            return web.json_response({"error": "Insufficient funds"}, status=400)
        new_bal = await deduct_bet(user_id, bet, is_demo)
        await conn.execute("INSERT INTO cow_games (user_id, bet, step, is_demo) VALUES ($1, $2, 0, $3)", user_id, bet, is_demo)
    return web.json_response({"status": "success", "new_balance": new_bal})


async def api_cow_step(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    data = await request.json()
    try: step = int(data.get("step", 0))
    except Exception: return web.json_response({"error": "Invalid params"}, status=400)
    async with db_pool.acquire() as conn:
        game = await conn.fetchrow("SELECT bet, step, is_demo FROM cow_games WHERE user_id = $1", user_id)
        if not game: return web.json_response({"error": "Сначала начните игру"}, status=400)
        if step != game["step"] + 1 or step > COW_N: return web.json_response({"error": "Invalid params"}, status=400)
        passed = random.random() < cow_pr(step)
        if passed: await conn.execute("UPDATE cow_games SET step = $1 WHERE user_id = $2", step, user_id)
        else: await conn.execute("DELETE FROM cow_games WHERE user_id = $1", user_id)
    return web.json_response({"pass": passed, "step": step, "next_x": COW_XS[step] if passed else None})


async def api_cow_cash(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    data = await request.json()
    try: step = int(data.get("step", 0))
    except Exception: return web.json_response({"error": "Invalid params"}, status=400)
    async with db_pool.acquire() as conn:
        game = await conn.fetchrow("SELECT bet, step, is_demo FROM cow_games WHERE user_id = $1", user_id)
        if not game: return web.json_response({"error": "Нет активной игры"}, status=400)
        if step < 0 or step > game["step"] or step > COW_N: return web.json_response({"error": "Invalid params"}, status=400)
        await conn.execute("DELETE FROM cow_games WHERE user_id = $1", user_id)
    payout = round(game["bet"] * COW_XS[step], 2)
    new_bal = await update_balance(user_id, payout, game["is_demo"])
    return web.json_response({"status": "success", "payout": payout, "x": COW_XS[step], "new_balance": new_bal})


# --- HEALTHCHECK ---
async def api_health(request):
    return web.json_response({"status": "ok", "ts": time.time()})


# --- БОТ ХЭНДЛЕРЫ ---
if dp is not None:
    @dp.message(Command("start"))
    async def cmd_start(message: types.Message):
        user_id = message.from_user.id
        first_name = message.from_user.first_name
        await get_user(user_id)

        parts = (message.text or "").split()
        if len(parts) > 1 and parts[1].startswith("ref_"):
            try:
                ref_uid = int(parts[1].replace("ref_", ""))
                if ref_uid != user_id:
                    async with db_pool.acquire() as conn:
                        current = await conn.fetchval("SELECT referrer_id FROM users WHERE user_id = $1", user_id)
                        if current is None:
                            await conn.execute("UPDATE users SET referrer_id = $1 WHERE user_id = $2", ref_uid, user_id)
                            logging.info(f"[REF] user {user_id} закреплён за реферером {ref_uid}")
            except Exception as e:
                logging.warning(f"[REF] parse error: {e}")

        if first_name:
            try:
                async with db_pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE users SET first_name = COALESCE($1, first_name) WHERE user_id = $2",
                        first_name, user_id
                    )
            except Exception:
                pass

        builder = InlineKeyboardBuilder()
        builder.button(text="Играть в Arcade Hub", web_app=WebAppInfo(url=GAME_URL))
        builder.button(text="Пополнить баланс", callback_data="deposit_ton")
        builder.adjust(1)
        await message.answer("Привет! Добро пожаловать в Arcade Hub.\nИгры на баланс GRAM.", reply_markup=builder.as_markup())

    @dp.message(Command("addbalance"))
    async def cmd_addbalance(message: types.Message):
        if message.from_user.id != ADMIN_TELEGRAM_ID: return
        args = message.text.split()
        if len(args) < 2: return await message.answer("🛠 Использование: `/addbalance 500`", parse_mode="Markdown")
        try:
            amount = float(args[1])
            await get_user(message.from_user.id)
            new_bal = await update_balance(message.from_user.id, amount, is_demo=False)
            await message.answer(f"✅ Зачислено: `{amount}`\nНовый баланс: `{new_bal}`", parse_mode="Markdown")
        except Exception as e:
            await message.answer(f"❌ Ошибка: {e}")

    @dp.message(Command("promo"))
    async def cmd_promo_help(message: types.Message):
        if message.from_user.id != ADMIN_TELEGRAM_ID: return
        await message.answer(
            "🛠 **Промокоды**\n\n"
            "`/promo_create CODE balance 100 [max_uses] [days]` — начислить GRAM\n"
            "`/promo_create CODE bonus 25 [max_uses] [days]` — бонус +25% к депозиту\n"
            "`/promo_list` — список\n"
            "`/promo_delete CODE` — удалить",
            parse_mode="Markdown"
        )

    @dp.message(Command("promo_create"))
    async def cmd_promo_create(message: types.Message):
        if message.from_user.id != ADMIN_TELEGRAM_ID: return
        args = message.text.split()
        if len(args) < 4:
            return await message.answer("Формат: `/promo_create CODE balance 100 [max_uses] [days]` или `... bonus 25 ...`", parse_mode="Markdown")
        try:
            code = args[1].strip().upper()
            ptype = args[2].lower()
            value = float(args[3])
            max_uses = int(args[4]) if len(args) >= 5 and int(args[4]) > 0 else None
            expires_days = int(args[5]) if len(args) >= 6 and int(args[5]) > 0 else 0
            if ptype not in ("balance", "bonus"):
                return await message.answer("Тип должен быть balance или bonus")
            if value <= 0:
                return await message.answer("Значение должно быть > 0")
            db_type = "balance" if ptype == "balance" else "deposit_bonus"
            amount = value if db_type == "balance" else 0.0
            bonus_pct = value if db_type == "deposit_bonus" else 0.0
            async with db_pool.acquire() as conn:
                if expires_days > 0:
                    await conn.execute("""
                        INSERT INTO promo_codes (code, type, amount, bonus_pct, max_uses, created_by, expires_at)
                        VALUES ($1,$2,$3,$4,$5,$6, NOW() + ($7 || ' days')::interval)
                        ON CONFLICT (code) DO UPDATE SET
                            type = EXCLUDED.type, amount = EXCLUDED.amount,
                            bonus_pct = EXCLUDED.bonus_pct, max_uses = EXCLUDED.max_uses,
                            is_active = TRUE, used_count = 0, expires_at = EXCLUDED.expires_at
                    """, code, db_type, amount, bonus_pct, max_uses, message.from_user.id, str(expires_days))
                else:
                    await conn.execute("""
                        INSERT INTO promo_codes (code, type, amount, bonus_pct, max_uses, created_by, expires_at)
                        VALUES ($1,$2,$3,$4,$5,$6, NULL)
                        ON CONFLICT (code) DO UPDATE SET
                            type = EXCLUDED.type, amount = EXCLUDED.amount,
                            bonus_pct = EXCLUDED.bonus_pct, max_uses = EXCLUDED.max_uses,
                            is_active = TRUE, used_count = 0, expires_at = NULL
                    """, code, db_type, amount, bonus_pct, max_uses, message.from_user.id)
            await message.answer(f"✅ Промокод `{code}` создан", parse_mode="Markdown")
        except Exception as e:
            await message.answer(f"❌ Ошибка: {e}")

    @dp.message(Command("promo_list"))
    async def cmd_promo_list(message: types.Message):
        if message.from_user.id != ADMIN_TELEGRAM_ID: return
        async with db_pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM promo_codes ORDER BY created_at DESC")
        if not rows: return await message.answer("Промокодов нет")
        now_ts = time.time()
        lines = ["📋 **Промокоды:**\n"]
        for r in rows:
            val = f"{r['amount']} GRAM" if r["type"] == "balance" else f"+{r['bonus_pct']}%"
            uses = f"{r['used_count']}/{r['max_uses']}" if r["max_uses"] else f"{r['used_count']}/∞"
            exp_str = "♾" if not r["expires_at"] else ("⏰" if r["expires_at"].timestamp() < now_ts else "⏳")
            active = "🟢" if r["is_active"] else "🔴"
            lines.append(f"{active} `{r['code']}` — {val} — {uses} — {exp_str}")
        await message.answer("\n".join(lines), parse_mode="Markdown")

    @dp.message(Command("promo_delete"))
    async def cmd_promo_delete(message: types.Message):
        if message.from_user.id != ADMIN_TELEGRAM_ID: return
        args = message.text.split()
        if len(args) < 2: return await message.answer("Формат: `/promo_delete CODE`", parse_mode="Markdown")
        async with db_pool.acquire() as conn:
            await conn.execute("DELETE FROM promo_codes WHERE code = $1", args[1].strip().upper())
        await message.answer(f"🗑 Промокод удалён")

    @dp.message(Command("task"))
    async def cmd_task_help(message: types.Message):
        if message.from_user.id != ADMIN_TELEGRAM_ID: return
        await message.answer(
            "🛠 **Задания**\n\n"
            "`/task_create Название | Описание | 50 | https://link | simple`\n"
            "Типы: `simple`, `link`, `channel`, `bot`\n"
            "`/task_list`, `/task_delete ID`",
            parse_mode="Markdown"
        )

    @dp.message(Command("task_create"))
    async def cmd_task_create(message: types.Message):
        if message.from_user.id != ADMIN_TELEGRAM_ID: return
        parts_cmd = message.text.split(" ", 1)
        if len(parts_cmd) < 2:
            return await message.answer("Формат: `/task_create Название | Описание | 50 | https://link | simple`", parse_mode="Markdown")
        parts = [p.strip() for p in parts_cmd[1].split("|")]
        if len(parts) < 3:
            return await message.answer("Минимум 3 поля: `Название | Описание | Награда`", parse_mode="Markdown")
        try:
            title, desc, reward = parts[0], parts[1], float(parts[2])
            link = parts[3] if len(parts) >= 4 and parts[3] else None
            ttype = parts[4].lower() if len(parts) >= 5 and parts[4] else "simple"
            if reward <= 0 or not title:
                return await message.answer("Награда > 0, название не пустое")
            async with db_pool.acquire() as conn:
                row = await conn.fetchrow(
                    "INSERT INTO tasks (title, description, reward, link, task_type) VALUES ($1,$2,$3,$4,$5) RETURNING id",
                    title, desc, reward, link, ttype
                )
            await message.answer(f"✅ Задание #{row['id']} создано")
        except Exception as e:
            await message.answer(f"❌ Ошибка: {e}")

    @dp.message(Command("task_list"))
    async def cmd_task_list(message: types.Message):
        if message.from_user.id != ADMIN_TELEGRAM_ID: return
        async with db_pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM tasks ORDER BY id DESC")
        if not rows: return await message.answer("Заданий нет")
        lines = ["📋 **Задания:**\n"]
        for r in rows:
            active = "🟢" if r["is_active"] else "🔴"
            lines.append(f"{active} #{r['id']} — {r['title']} (+{r['reward']} GRAM)")
        await message.answer("\n".join(lines), parse_mode="Markdown")

    @dp.message(Command("task_delete"))
    async def cmd_task_delete(message: types.Message):
        if message.from_user.id != ADMIN_TELEGRAM_ID: return
        args = message.text.split()
        if len(args) < 2: return await message.answer("Формат: `/task_delete ID`", parse_mode="Markdown")
        try:
            tid = int(args[1])
            async with db_pool.acquire() as conn:
                await conn.execute("DELETE FROM tasks WHERE id = $1", tid)
                await conn.execute("DELETE FROM task_clicks WHERE task_id = $1", tid)
                await conn.execute("DELETE FROM task_completions WHERE task_id = $1", tid)
            await message.answer(f"🗑 Задание #{tid} удалено")
        except Exception as e:
            await message.answer(f"❌ Ошибка: {e}")

    @dp.callback_query(lambda c: c.data == "deposit_ton")
    async def process_payments(callback: types.CallbackQuery):
        await callback.message.answer("Пополнение доступно внутри Web App: Профиль → Пополнить.")
        await callback.answer()

    @dp.callback_query(lambda c: c.data.startswith("wd_"))
    async def process_withdrawal_admin(callback: types.CallbackQuery):
        if callback.from_user.id != ADMIN_TELEGRAM_ID: return await callback.answer("Нет прав", show_alert=True)
        action, wd_id = callback.data.split("_")[1], int(callback.data.split("_")[2])
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow("SELECT user_id, amount, wallet, status FROM withdrawals WHERE id = $1", wd_id)
            if not row or row['status'] != 'pending': return await callback.answer("Заявка уже обработана!", show_alert=True)
            user_id, amount, wallet = row['user_id'], row['amount'], row['wallet']
            if action == "approve":
                await conn.execute("UPDATE withdrawals SET status = 'completed' WHERE id = $1", wd_id)
                try:
                    await bot.send_message(
                        user_id,
                        f"✅ Ваша заявка на вывод **{amount} GRAM** в обработке.\n"
                        f"Обработка занимает до недели.\n"
                        f"В случае вопросов пишите в поддержку @Gl_moderator",
                        parse_mode="Markdown"
                    )
                except Exception as e:
                    logging.error(f"[WITHDRAW] approve user notify failed: {e}")
                await callback.message.edit_text(f"{callback.message.text}\n\n**СТАТУС:** ✅ ПРИНЯТА")
            elif action == "reject":
                await conn.execute("UPDATE withdrawals SET status = 'rejected' WHERE id = $1", wd_id)
                await conn.execute("UPDATE users SET balance = balance + $1 WHERE user_id = $2", amount, user_id)
                try:
                    await bot.send_message(
                        user_id,
                        f"❌ Ваша заявка на вывод **{amount} GRAM** отклонена.\n"
                        f"Средства возвращены на баланс.",
                        parse_mode="Markdown"
                    )
                except Exception as e:
                    logging.error(f"[WITHDRAW] reject user notify failed: {e}")
                await callback.message.edit_text(f"{callback.message.text}\n\n**СТАТУС:** ❌ ОТКЛОНЕНА")
        await callback.answer()


async def main():
    logging.info("[MAIN] start")
    try:
        logging.info("[MAIN] init_db...")
        await init_db()

        if db_pool is None:
            logging.error("[MAIN] db_pool is None — web server still will start (health only)")

        logging.info("[MAIN] creating web app...")
        app = web.Application()
        app.router.add_get('/api/health', api_health)
        app.router.add_get('/api/balance', api_get_balance)
        app.router.add_post('/api/deposit', api_deposit)
        app.router.add_post('/api/withdraw', api_withdraw)
        app.router.add_post('/api/promo/activate', api_promo_activate)
        app.router.add_post('/api/tasks/list', api_tasks_list)
        app.router.add_post('/api/tasks/click', api_tasks_click)
        app.router.add_post('/api/tasks/claim', api_tasks_claim)
        app.router.add_post('/api/ref/info', api_ref_info)
        app.router.add_post('/api/ref/claim', api_ref_claim)
        app.router.add_post('/api/daily/info', api_daily_info)
        app.router.add_post('/api/daily/claim', api_daily_claim)
        app.router.add_post('/api/level/info', api_level_info)
        app.router.add_post('/api/level/upgrade', api_level_upgrade)
        app.router.add_post('/api/mines/start', api_mines_start)
        app.router.add_post('/api/mines/click', api_mines_click)
        app.router.add_post('/api/mines/cashout', api_mines_cashout)
        app.router.add_post('/api/upgrade/play', api_upgrade_play_ice)
        app.router.add_post('/api/giftwheel/play', api_giftwheel_play)
        app.router.add_post('/api/giftwheel/prices', api_giftwheel_prices)
        app.router.add_post('/api/giftwheel/inventory', api_giftwheel_inventory)
        app.router.add_post('/api/giftwheel/sell', api_giftwheel_sell)
        app.router.add_post('/api/escape/play', api_escape_play)
        app.router.add_post('/api/reis/bet', api_reis_bet)
        app.router.add_post('/api/reis/play', api_reis_play)
        app.router.add_post('/api/plinko/play', api_plinko_play)
        app.router.add_post('/api/cow/start', api_cow_start)
        app.router.add_post('/api/cow/step', api_cow_step)
        app.router.add_post('/api/cow/cash', api_cow_cash)

        try:
            import aiohttp_cors
            cors = aiohttp_cors.setup(app, defaults={"*": aiohttp_cors.ResourceOptions(allow_credentials=True, expose_headers="*", allow_headers="*")})
            for route in list(app.router.routes()): cors.add(route)
            logging.info("[MAIN] CORS setup OK")
        except Exception as e:
            logging.warning(f"[MAIN] CORS failed (не критично): {e}")

        logging.info("[MAIN] starting runner...")
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, WEB_SERVER_HOST, WEB_SERVER_PORT)
        await site.start()
        logging.info(f"[MAIN] ✅ API Server LISTENING on {WEB_SERVER_HOST}:{WEB_SERVER_PORT}")

        # Healthcheck — попробовать сам себя (в логах увидим, что сервер точно отвечает)
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"http://127.0.0.1:{WEB_SERVER_PORT}/api/health", timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    logging.info(f"[MAIN] self-healthcheck: status={resp.status}")
        except Exception as e:
            logging.warning(f"[MAIN] self-healthcheck failed: {e}")

        logging.info("[MAIN] starting price_updater_loop...")
        asyncio.create_task(price_updater_loop())

        if bot is not None:
            try:
                logging.info("[MAIN] set menu button...")
                await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Меню", web_app=WebAppInfo(url=GAME_URL)))
                logging.info("[MAIN] menu button OK")
            except Exception as e:
                logging.error(f"[MAIN] menu button failed: {e}")

            logging.info("[MAIN] ✅ starting polling...")
            await dp.start_polling(bot)
        else:
            logging.error("[MAIN] bot is None — polling skipped")
            # Держим сервер живым
            while True:
                await asyncio.sleep(3600)

    except Exception as e:
        logging.error(f"[MAIN] ❌ FATAL: {e}", exc_info=True)
        raise


if __name__ == "__main__":
    logging.info("[IF-MAIN] entering asyncio.run(main())")
    try:
        asyncio.run(main())
    except Exception as e:
        logging.error(f"[IF-MAIN] ❌ CRASHED: {e}", exc_info=True)
        raise