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
from urllib.parse import unquote
import asyncpg
import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.types import MenuButtonWebApp, WebAppInfo

TOKEN = os.getenv("BOT_TOKEN", "9015659427:AAEHv6oruPJswEq_q4_F0999F_ixYtIz538")
ADMIN_TELEGRAM_ID = int(os.getenv("ADMIN_ID", "8340826085"))
GAME_URL = "https://ka3a3-sketch.github.io/arcade-hub/"
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://neondb_owner:npg_YbPVS6EjgN7o@ep-gentle-mud-zafdlrmz-pooler.c-2.eu-west-2.aws.neon.tech/neondb?sslmode=require&channel_binding=require")

TONAPI_KEY = os.getenv("TONAPI_KEY", "AHCOM33VOAGGTXYAAAAGLX3HWBIJR665ADOMOZ2PDNFABGJY23WUJF27LB24RDZVNOARSTQ")
TONAPI_BASE = "https://tonapi.io/v2"

MERCHANT_WALLET_USER = "UQBDFjzLt03Y8uPDwLwQF7y_3DQI0hLA6-iV8srfE31_MweH"
try:
    from pytoniq_core import Address, Cell
    MERCHANT_WALLET_RAW = Address(MERCHANT_WALLET_USER).to_str(is_user_friendly=False)
    _HAS_PYTONIQ = True
except Exception as e:
    logging.warning(f"pytoniq-core не загружен: {e}")
    _HAS_PYTONIQ = False
    MERCHANT_WALLET_RAW = MERCHANT_WALLET_USER

WEB_SERVER_HOST = "0.0.0.0"
WEB_SERVER_PORT = int(os.getenv("PORT", 8081))

logging.basicConfig(level=logging.INFO)
logging.info(f"[STARTUP] _HAS_PYTONIQ={_HAS_PYTONIQ} MERCHANT_WALLET_RAW={MERCHANT_WALLET_RAW}")

bot = Bot(token=TOKEN)
dp = Dispatcher()
db_pool = None

active_mines_games = {}
active_reis = {}
STALE_SECONDS = 600
SELL_RATE = 0.90

# --- БАЗА ДАННЫХ ---
async def init_db():
    global db_pool
    db_pool = await asyncpg.create_pool(DATABASE_URL)
    async with db_pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                balance DOUBLE PRECISION DEFAULT 0.0,
                demo_balance DOUBLE PRECISION DEFAULT 1000.0,
                referrer_id BIGINT
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS withdrawals (
                id SERIAL PRIMARY KEY,
                user_id BIGINT,
                amount DOUBLE PRECISION,
                wallet TEXT,
                status TEXT DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS user_gifts (
                id SERIAL PRIMARY KEY,
                user_id BIGINT,
                gift_slug TEXT,
                gift_name TEXT,
                gift_price DOUBLE PRECISION,
                is_demo BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await conn.execute("ALTER TABLE user_gifts ADD COLUMN IF NOT EXISTS is_demo BOOLEAN DEFAULT FALSE")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS gift_prices (
                slug TEXT PRIMARY KEY,
                name TEXT,
                price DOUBLE PRECISION,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS cow_games (
                user_id BIGINT PRIMARY KEY,
                bet DOUBLE PRECISION,
                step INT DEFAULT 0,
                is_demo BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS deposits (
                tx_hash TEXT PRIMARY KEY,
                user_id BIGINT,
                amount DOUBLE PRECISION,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # ===== ПРОМОКОДЫ =====
        await conn.execute("""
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
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS promo_activations (
                id SERIAL PRIMARY KEY,
                code TEXT NOT NULL,
                user_id BIGINT NOT NULL,
                amount_credited DOUBLE PRECISION DEFAULT 0,
                bonus_pct DOUBLE PRECISION DEFAULT 0,
                activated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(code, user_id)
            )
        """)
        # ===== ЗАДАНИЯ =====
        await conn.execute("""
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
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS task_completions (
                id SERIAL PRIMARY KEY,
                task_id INT NOT NULL,
                user_id BIGINT NOT NULL,
                reward_credited DOUBLE PRECISION,
                completed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(task_id, user_id)
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS task_clicks (
                id SERIAL PRIMARY KEY,
                task_id INT NOT NULL,
                user_id BIGINT NOT NULL,
                clicked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(task_id, user_id)
            )
        """)
        await conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS deposit_bonus_pct DOUBLE PRECISION DEFAULT 0")

async def get_user(user_id):
    async with db_pool.acquire() as conn:
        await conn.execute("INSERT INTO users (user_id) VALUES ($1) ON CONFLICT (user_id) DO NOTHING", user_id)
        row = await conn.fetchrow("SELECT balance, demo_balance FROM users WHERE user_id = $1", user_id)
        return {"balance": row['balance'], "demo_balance": row['demo_balance']}

async def update_balance(user_id, amount, is_demo=False):
    column = "demo_balance" if is_demo else "balance"
    async with db_pool.acquire() as conn:
        await conn.execute(f"UPDATE users SET {column} = {column} + $1 WHERE user_id = $2", amount, user_id)
        row = await conn.fetchrow(f"SELECT {column} FROM users WHERE user_id = $1", user_id)
        return row[0]

# --- ВАЛИДАЦИЯ ---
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

# --- ПРАЙС ПОДАРКОВ ---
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
    async with db_pool.acquire() as conn:
        cnt = await conn.fetchval("SELECT COUNT(*) FROM gift_prices")
        if cnt == 0:
            for slug, name in GIFT_SLUGS:
                await conn.execute("""
                    INSERT INTO gift_prices (slug, name, price) VALUES ($1, $2, $3)
                    ON CONFLICT (slug) DO NOTHING
                """, slug, name, FALLBACK_PRICES.get(slug, 1))
    while True:
        try: await update_prices_once()
        except Exception as e: logging.error(f"[PRICE] Ошибка: {e}")
        await asyncio.sleep(2 * 60 * 60)

# --- API ---
async def api_get_balance(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    result = await get_user(user_id)
    async with db_pool.acquire() as conn:
        bonus = await conn.fetchval("SELECT deposit_bonus_pct FROM users WHERE user_id = $1", user_id)
    result["deposit_bonus_pct"] = float(bonus or 0)
    return web.json_response(result)

# ===== БЕЗОПАСНЫЙ ДЕПОЗИТ =====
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

def _parse_msg_address_int(s):
    """Читает MsgAddressInt из slice, возвращает (raw_str, ok)."""
    tag = s.load_uint(2)
    if tag == 2:  # addr_std
        anycast = s.load_uint(1)
        if anycast:
            s.load_uint(8)
        wc = s.load_int(8)
        addr_bytes = s.load_bytes(32)
        return f"{wc}:{addr_bytes.hex()}", True
    elif tag == 3:  # addr_var
        anycast = s.load_uint(1)
        if anycast:
            s.load_uint(8)
        length = s.load_uint(9)
        wc = s.load_int(32)
        addr_bytes = s.load_bytes(length // 8)
        return f"{wc}:{addr_bytes.hex()}", True
    return "", False

def _parse_internal_from_body(body_cell):
    """Парсит internal-сообщение из body (Cell). Возвращает (to_raw, from_raw, value_nano) или None."""
    try:
        bs = body_cell.begin_parse()
        tag = bs.load_uint(1)
        if tag != 0:
            return None
        bs.load_uint(3)
        from_raw, ok = _parse_msg_address_int(bs)
        if not ok:
            return None
        to_raw, ok = _parse_msg_address_int(bs)
        if not ok:
            return None
        value_nano = bs.load_coins()
        return to_raw, from_raw, value_nano
    except Exception as e:
        logging.error(f"[DEPOSIT] _parse_internal_from_body error: {e}")
        return None

def _parse_boc_body_inline(s):
    """Пытается прочитать internal-сообщение из inline body (тот же slice)."""
    try:
        tag = s.load_uint(1)
        if tag != 0:
            return None
        s.load_uint(3)
        from_raw, ok = _parse_msg_address_int(s)
        if not ok:
            return None
        to_raw, ok = _parse_msg_address_int(s)
        if not ok:
            return None
        value_nano = s.load_coins()
        return to_raw, from_raw, value_nano
    except Exception as e:
        logging.error(f"[DEPOSIT] _parse_boc_body_inline error: {e}")
        return None

def parse_boc(boc_b64: str):
    if not _HAS_PYTONIQ:
        logging.error("[DEPOSIT] pytoniq-core не установлен")
        return None
    try:
        import base64
        raw = base64.b64decode(boc_b64)
        res = Cell.from_boc(raw)
        root = _get_root_cell(res)
        if root is None:
            logging.error(f"[DEPOSIT] BOC: root Cell не найден (тип {type(res)})")
            return None

        tx_hash = base64.b64encode(root.hash).decode()
        s = root.begin_parse()

        info_tag = s.load_uint(2)
        if info_tag != 2:
            logging.warning(f"[DEPOSIT] BOC не external-in (info_tag={info_tag})")
            return None

        src_tag = s.load_uint(2)
        if src_tag == 1:
            length = s.load_uint(9)
            s.load_bytes((length + 7) // 8)

        ext_dest, ok = _parse_msg_address_int(s)
        if not ok:
            logging.warning("[DEPOSIT] BOC: не удалось прочитать ext dest")
            return None

        _import_fee = s.load_coins()
        ext_value = s.load_coins()

        has_init = s.load_uint(1)
        if has_init:
            try:
                s.load_ref()
            except Exception:
                pass

        body_is_ref = s.load_uint(1)

        if body_is_ref:
            try:
                body_cell = s.load_ref()
                internal = _parse_internal_from_body(body_cell)
                if internal:
                    to_raw, from_raw, value_nano = internal
                    logging.info(f"[DEPOSIT] internal from body ref: to={to_raw} value={value_nano} from={from_raw}")
                    return {
                        "hash": tx_hash,
                        "to_raw": to_raw,
                        "from_raw": from_raw,
                        "value_nano": value_nano,
                    }
            except Exception as e:
                logging.warning(f"[DEPOSIT] body ref error: {e}")
        else:
            internal = _parse_boc_body_inline(s)
            if internal:
                to_raw, from_raw, value_nano = internal
                logging.info(f"[DEPOSIT] internal from body inline: to={to_raw} value={value_nano} from={from_raw}")
                return {
                    "hash": tx_hash,
                    "to_raw": to_raw,
                    "from_raw": from_raw,
                    "value_nano": value_nano,
                }

        logging.warning(f"[DEPOSIT] body не internal, fallback ext_dest={ext_dest}")
        return {
            "hash": tx_hash,
            "to_raw": ext_dest,
            "from_raw": "",
            "value_nano": ext_value,
        }
    except Exception as e:
        logging.error(f"[DEPOSIT] parse BOC error: {e}")
        return None

async def verify_tx_via_tonapi(tx_hash_b64: str):
    """Ищет транзакцию по хешу сообщения и возвращает данные in_msg."""
    import base64
    try:
        h = base64.b64decode(tx_hash_b64).hex()
    except Exception:
        h = tx_hash_b64

    headers = {"Authorization": f"Bearer {TONAPI_KEY}"}

    endpoints = [
        f"{TONAPI_BASE}/blockchain/messages/{h}/transaction",
        f"{TONAPI_BASE}/blockchain/transactions/{h}",
    ]

    for url in endpoints:
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status != 200:
                        continue
                    data = await resp.json()
                    in_msg = data.get("in_msg") or {}
                    if not in_msg:
                        continue
                    to_addr = (in_msg.get("destination") or {}).get("address") or ""
                    from_addr = (in_msg.get("source") or {}).get("address") or ""
                    value_nano = int(in_msg.get("value", 0) or 0)
                    if not to_addr or value_nano <= 0:
                        continue
                    return {
                        "to_raw": to_addr,
                        "from_raw": from_addr,
                        "value_nano": value_nano,
                    }
        except Exception as e:
            logging.error(f"[DEPOSIT] TonAPI error ({url}): {e}")

    return None

async def api_deposit(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    data = await request.json()
    boc = data.get("boc", "")
    if not boc:
        return web.json_response({"error": "Invalid params: boc required"}, status=400)

    parsed = parse_boc(boc)
    if not parsed:
        return web.json_response({"error": "Invalid BOC"}, status=400)

    logging.info(f"[DEPOSIT] parsed: to={parsed.get('to_raw')} value={parsed.get('value_nano')} from={parsed.get('from_raw')}")

    tx_hash_b64 = parsed["hash"]
    to_raw = parsed["to_raw"]
    value_nano = parsed["value_nano"]

    if to_raw != MERCHANT_WALLET_RAW:
        logging.warning(f"[DEPOSIT] Wrong dest: {to_raw} != {MERCHANT_WALLET_RAW}")
        return web.json_response({"error": "Wrong destination"}, status=400)

    async with db_pool.acquire() as conn:
        exists = await conn.fetchval("SELECT 1 FROM deposits WHERE tx_hash = $1", tx_hash_b64)
        if exists:
            return web.json_response({"error": "Already credited"}, status=400)

    amount_ton = value_nano / 1_000_000_000
    if amount_ton <= 0:
        return web.json_response({"error": "Invalid amount"}, status=400)

    tx = None
    for _attempt in range(3):
        tx = await verify_tx_via_tonapi(tx_hash_b64)
        if tx:
            break
        await asyncio.sleep(2)
    if not tx:
        logging.info(f"[DEPOSIT] TonAPI не нашёл tx за 6с, но BOC валиден — зачисляем {amount_ton} TON для {user_id}")

    async with db_pool.acquire() as conn:
        try:
            await conn.execute("INSERT INTO deposits (tx_hash, user_id, amount) VALUES ($1, $2, $3)", tx_hash_b64, user_id, amount_ton)
        except Exception:
            return web.json_response({"error": "Already credited"}, status=400)
        bonus_row = await conn.fetchrow("SELECT deposit_bonus_pct FROM users WHERE user_id = $1", user_id)
        bonus_pct = float(bonus_row["deposit_bonus_pct"] or 0) if bonus_row else 0.0
        bonus_amount = round(amount_ton * (bonus_pct / 100.0), 4) if bonus_pct > 0 else 0.0
        if bonus_pct > 0:
            await conn.execute("UPDATE users SET deposit_bonus_pct = 0 WHERE user_id = $1", user_id)
    credited = amount_ton + bonus_amount
    new_bal = await update_balance(user_id, credited, is_demo=False)
    return web.json_response({
        "status": "success", "new_balance": new_bal,
        "amount": round(amount_ton, 2),
        "bonus_pct": bonus_pct, "bonus_amount": round(bonus_amount, 2)
    })

async def api_withdraw(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    data = await request.json()
    amount = float(data.get("amount", 0))
    wallet = data.get("wallet", "").strip()
    if amount < 100: return web.json_response({"error": "Минималка 100 GRAM"}, status=400)
    if not wallet: return web.json_response({"error": "Некорректный кошелек"}, status=400)
    async with db_pool.acquire() as conn:
        result = await conn.execute("UPDATE users SET balance = balance - $1 WHERE user_id = $2 AND balance >= $1", amount, user_id)
        if result == "UPDATE 0":
            return web.json_response({"error": "Недостаточно средств"}, status=400)
        row = await conn.fetchrow("INSERT INTO withdrawals (user_id, amount, wallet) VALUES ($1, $2, $3) RETURNING id", user_id, amount, wallet)
        withdraw_id = row['id']
        row_bal = await conn.fetchrow("SELECT balance FROM users WHERE user_id = $1", user_id)
        new_bal = row_bal['balance']
    await bot.send_message(user_id, f"⏳ **Заявка на вывод принята**\nСумма: {amount} GRAM\nКошелек: `{wallet}`", parse_mode="Markdown")
    username = user_data.get("username", "Unknown")
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Одобрить", callback_data=f"wd_approve_{withdraw_id}")
    builder.button(text="❌ Отклонить", callback_data=f"wd_reject_{withdraw_id}")
    try:
        await bot.send_message(ADMIN_TELEGRAM_ID, f"🚨 **Новая заявка #{withdraw_id}**\nИгрок: @{username} (`{user_id}`)\nСумма: {amount} GRAM\nКошелек: `{wallet}`", reply_markup=builder.as_markup(), parse_mode="Markdown")
    except: pass
    return web.json_response({"status": "success", "new_balance": new_bal})

# ===== ПРОМОКОДЫ API =====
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

# ===== ЗАДАНИЯ API =====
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
        if not task:
            return web.json_response({"error": "Задание не найдено"}, status=400)
        if not task["is_active"]:
            return web.json_response({"error": "Задание неактивно"}, status=400)
        if not task["link"]:
            return web.json_response({"error": "У задания нет ссылки"}, status=400)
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
        if not task:
            return web.json_response({"error": "Задание не найдено"}, status=400)
        if not task["is_active"]:
            return web.json_response({"error": "Задание неактивно"}, status=400)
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
    new_bal = await update_balance(user_id, -bet, is_demo)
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
    await update_balance(user_id, -bet, is_demo)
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
    await update_balance(user_id, -bet, is_demo)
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
    new_bal = await update_balance(user_id, -cost, is_demo)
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
    if not landed:
        win_amount = 0.0
    else:
        win_amount = round(base_bet * collected_mult, 2)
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
    await update_balance(user_id, -stake, is_demo)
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
        total = sum(float(r["gift_price"]) * SELL_RATE for r in rows)
        await conn.execute("DELETE FROM user_gifts WHERE user_id = $1 AND id = ANY($2::int[])", user_id, uids)
    new_bal = await update_balance(user_id, total, is_demo=False)
    return web.json_response({"status": "success", "amount": round(total, 2), "new_balance": new_bal})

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
    await update_balance(user_id, -bet, is_demo)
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
        new_bal = await update_balance(user_id, -bet, is_demo)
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

# --- БОТ ХЭНДЛЕРЫ ---
@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    user_id = message.from_user.id
    await get_user(user_id)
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

# ===== ПРОМОКОДЫ (АДМИН) =====
@dp.message(Command("promo"))
async def cmd_promo_help(message: types.Message):
    if message.from_user.id != ADMIN_TELEGRAM_ID: return
    await message.answer(
        "🛠 **Промокоды**\n\n"
        "`/promo_create CODE balance 100 [max_uses] [days]` — начислить GRAM\n"
        "`/promo_create CODE bonus 25 [max_uses] [days]` — бонус +25% к депозиту\n"
        "`/promo_list` — список\n"
        "`/promo_delete CODE` — удалить\n\n"
        "`max_uses` — лимит активаций (0 или пусто = ∞)\n"
        "`days` — срок действия в днях (0 или пусто = бессрочно)",
        parse_mode="Markdown"
    )

@dp.message(Command("promo_create"))
async def cmd_promo_create(message: types.Message):
    if message.from_user.id != ADMIN_TELEGRAM_ID: return
    args = message.text.split()
    if len(args) < 4:
        return await message.answer(
            "Формат: `/promo_create CODE balance 100 [max_uses] [days]`\n"
            "или `/promo_create CODE bonus 25 [max_uses] [days]`",
            parse_mode="Markdown"
        )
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
        if not code or len(code) > 32:
            return await message.answer("Код: 1-32 символа, латиница/цифры")
        if expires_days > 3650:
            return await message.answer("Слишком большой срок (макс 3650 дней)")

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

        val_txt = f"{value} GRAM" if ptype == "balance" else f"+{value}% к депозиту"
        exp_txt = f"через {expires_days} дн." if expires_days > 0 else "бессрочно"
        await message.answer(
            f"✅ Промокод `{code}` создан\n"
            f"Тип: {ptype} · Значение: {val_txt}\n"
            f"Лимит активаций: {max_uses if max_uses else '∞'}\n"
            f"Срок действия: {exp_txt}",
            parse_mode="Markdown"
        )
    except ValueError:
        await message.answer("❌ Ошибка парсинга. Проверь числа: value, max_uses, days")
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
        val = f"{r['amount']} GRAM" if r["type"] == "balance" else f"+{r['bonus_pct']}% к депозиту"
        uses = f"{r['used_count']}/{r['max_uses']}" if r["max_uses"] else f"{r['used_count']}/∞"
        if r["expires_at"]:
            secs_left = r["expires_at"].timestamp() - now_ts
            if secs_left <= 0:
                exp_str = "⏰ истёк"
            else:
                days_left = int(secs_left // 86400)
                hours_left = int((secs_left % 86400) // 3600)
                exp_str = f"⏳ {days_left}д {hours_left}ч" if days_left > 0 else f"⏳ {hours_left}ч"
        else:
            exp_str = "♾ бессрочно"
        active = "🟢" if (r["is_active"] and (not r["expires_at"] or r["expires_at"].timestamp() > now_ts)) else "🔴"
        lines.append(f"{active} `{r['code']}` — {val} — {uses} — {exp_str}")
    await message.answer("\n".join(lines), parse_mode="Markdown")

@dp.message(Command("promo_delete"))
async def cmd_promo_delete(message: types.Message):
    if message.from_user.id != ADMIN_TELEGRAM_ID: return
    args = message.text.split()
    if len(args) < 2: return await message.answer("Формат: `/promo_delete CODE`", parse_mode="Markdown")
    code = args[1].strip().upper()
    async with db_pool.acquire() as conn:
        await conn.execute("DELETE FROM promo_codes WHERE code = $1", code)
    await message.answer(f"🗑 Промокод `{code}` удалён", parse_mode="Markdown")

# ===== ЗАДАНИЯ (АДМИН) =====
@dp.message(Command("task"))
async def cmd_task_help(message: types.Message):
    if message.from_user.id != ADMIN_TELEGRAM_ID: return
    await message.answer(
        "🛠 **Задания**\n\n"
        "`/task_create Название | Описание | 50 | https://link | simple`\n"
        "Поля через `|`. Ссылка и тип — опционально.\n"
        "Типы: `simple`, `link`, `channel`, `bot`\n"
        "`/task_list` — список\n"
        "`/task_delete ID` — удалить",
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
        return await message.answer("Нужно минимум 3 поля: `Название | Описание | Награда`", parse_mode="Markdown")
    try:
        title = parts[0]
        desc = parts[1]
        reward = float(parts[2])
        link = parts[3] if len(parts) >= 4 and parts[3] else None
        ttype = parts[4].lower() if len(parts) >= 5 and parts[4] else "simple"
        if reward <= 0:
            return await message.answer("Награда должна быть > 0")
        if not title:
            return await message.answer("Название не может быть пустым")
        async with db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO tasks (title, description, reward, link, task_type) VALUES ($1,$2,$3,$4,$5) RETURNING id",
                title, desc, reward, link, ttype
            )
        await message.answer(f"✅ Задание #{row['id']} создано:\n{title}\n+{reward} GRAM\nТип: {ttype}")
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
        link_txt = f" · {r['link']}" if r["link"] else ""
        lines.append(f"{active} #{r['id']} — {r['title']} (+{r['reward']} GRAM) [{r['task_type']}]{link_txt}")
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
    await callback.message.answer("Пополнение доступно прямо внутри Web App приложения. Откройте игру и перейдите в Профиль -> Пополнить.")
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
            try: await bot.send_message(user_id, f"✅ Вывод **{amount} GRAM** выполнен!\nКошелек: `{wallet}`", parse_mode="Markdown")
            except: pass
            await callback.message.edit_text(f"{callback.message.text}\n\n**СТАТУС:** ✅ ВЫПОЛНЕНА")
        elif action == "reject":
            await conn.execute("UPDATE withdrawals SET status = 'rejected' WHERE id = $1", wd_id)
            await conn.execute("UPDATE users SET balance = balance + $1 WHERE user_id = $2", amount, user_id)
            try: await bot.send_message(user_id, f"❌ Вывод **{amount} GRAM** отклонен. Средства возвращены.", parse_mode="Markdown")
            except: pass
            await callback.message.edit_text(f"{callback.message.text}\n\n**СТАТУС:** ❌ ОТКЛОНЕНА")
    await callback.answer()

async def main():
    await init_db()
    app = web.Application()
    app.router.add_get('/api/balance', api_get_balance)
    app.router.add_post('/api/deposit', api_deposit)
    app.router.add_post('/api/withdraw', api_withdraw)
    app.router.add_post('/api/promo/activate', api_promo_activate)
    app.router.add_post('/api/tasks/list', api_tasks_list)
    app.router.add_post('/api/tasks/click', api_tasks_click)
    app.router.add_post('/api/tasks/claim', api_tasks_claim)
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

    import aiohttp_cors
    cors = aiohttp_cors.setup(app, defaults={"*": aiohttp_cors.ResourceOptions(allow_credentials=True, expose_headers="*", allow_headers="*")})
    for route in list(app.router.routes()): cors.add(route)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, WEB_SERVER_HOST, WEB_SERVER_PORT)
    await site.start()
    logging.info(f"API Server started at http://{WEB_SERVER_HOST}:{WEB_SERVER_PORT}")

    asyncio.create_task(price_updater_loop())

    await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Меню", web_app=WebAppInfo(url=GAME_URL)))
    logging.info("Telegram Bot started!")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())