# --- START OF FILE bot.py ---

import os
import hmac
import hashlib
import json
import logging
import random
import asyncio
import re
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

WEB_SERVER_HOST = "0.0.0.0"
WEB_SERVER_PORT = int(os.getenv("PORT", 8081))

logging.basicConfig(level=logging.INFO)

bot = Bot(token=TOKEN)
dp = Dispatcher()
db_pool = None
active_mines_games = {}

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
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS gift_prices (
                slug TEXT PRIMARY KEY,
                name TEXT,
                price DOUBLE PRECISION,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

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
    return web.json_response(await get_user(user_data.get("id")))

async def api_deposit(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    data = await request.json()
    amount = float(data.get("amount", 0))
    if amount > 0:
        new_bal = await update_balance(user_data["id"], amount, is_demo=False)
        return web.json_response({"status": "success", "new_balance": new_bal})
    return web.json_response({"error": "Invalid amount"}, status=400)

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

# --- МИНЫ ---
async def api_mines_start(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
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

# --- ICE UPGRADE (старый) ---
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
    data = await request.json()
    bet = float(data.get("bet", 0.1))
    is_demo = bool(data.get("is_demo", False))
    if bet <= 0: return web.json_response({"error": "Invalid params"}, status=400)
    db_user = await get_user(user_id)
    if (db_user["demo_balance"] if is_demo else db_user["balance"]) < bet:
        return web.json_response({"error": "Insufficient funds"}, status=400)
    new_bal = await update_balance(user_id, -bet, is_demo)
    return web.json_response({"status": "success", "new_balance": new_bal})

async def api_reis_play(request):
    user_data = validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data: return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    data = await request.json()
    bet = float(data.get("bet", 0.1))
    is_demo = bool(data.get("is_demo", False))
    landed = bool(data.get("landed", False))
    collected_mult = float(data.get("collected_multiplier", 1.0))
    if bet <= 0: return web.json_response({"error": "Invalid params"}, status=400)
    MAX_MULT = 200.0
    collected_mult = max(0.0, min(MAX_MULT, collected_mult))
    if not landed:
        win_amount = 0.0
    else:
        win_amount = round(bet * collected_mult, 2)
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
                "INSERT INTO user_gifts (user_id, gift_slug, gift_name, gift_price) VALUES ($1, $2, $3, $4) RETURNING id",
                user_id, gift_slug, gift_name, price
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
            "SELECT id, gift_slug, gift_name, gift_price FROM user_gifts WHERE user_id = $1 ORDER BY id DESC",
            user_id
        )
    return web.json_response({"inventory": [
        {"uid": r["id"], "slug": r["gift_slug"], "name": r["gift_name"], "price": r["gift_price"]}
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
            "SELECT id, gift_price FROM user_gifts WHERE user_id = $1 AND id = ANY($2::int[])",
            user_id, uids
        )
        if not rows: return web.json_response({"error": "No gifts found"}, status=400)
        total = sum(float(r["gift_price"]) for r in rows)
        await conn.execute("DELETE FROM user_gifts WHERE user_id = $1 AND id = ANY($2::int[])", user_id, uids)
    new_bal = await update_balance(user_id, total, is_demo=False)
    return web.json_response({"status": "success", "amount": round(total, 2), "new_balance": new_bal})

# ============================================================
# ICE ARENA — настоящий WebSocket PvP, без ботов,
# таймер запускается только при >= 2 реальных игроках
# ============================================================
ARENA_COLORS = ["#3b82f6", "#a855f7", "#10b981", "#f59e0b", "#ef4444", "#06b6d4", "#ec4899", "#84cc16"]

arena_room = {
    "state": "WAITING",   # WAITING | SPINNING | FINISHED
    "players": {},        # user_id -> {name, color, bet}
    "timer": 15,
    "timer_task": None,
    "lock": asyncio.Lock(),
}
arena_connections = {}    # ws -> {user_id, name}   (авторизованные соединения)

def arena_pick_color(used):
    for c in ARENA_COLORS:
        if c not in used:
            return c
    return ARENA_COLORS[0]

async def arena_broadcast(payload: dict, only_user_ids=None):
    msg = json.dumps(payload, ensure_ascii=False)
    dead = []
    for ws, info in list(arena_connections.items()):
        if only_user_ids is not None and info["user_id"] not in only_user_ids:
            continue
        try:
            if ws.closed:
                dead.append(ws); continue
            await ws.send_str(msg)
        except Exception:
            dead.append(ws)
    for ws in dead:
        arena_connections.pop(ws, None)

def arena_room_state_payload():
    players = []
    for uid, p in arena_room["players"].items():
        players.append({"id": uid, "name": p["name"], "color": p["color"], "bet": p["bet"]})
    total = sum(p["bet"] for p in arena_room["players"].values())
    return {
        "type": "ROOM_UPDATE",
        "players": players,
        "totalBank": round(total, 2),
        "state": arena_room["state"],
    }

async def arena_stop_timer():
    task = arena_room.get("timer_task")
    if task and not task.done():
        task.cancel()
    arena_room["timer_task"] = None
    arena_room["timer"] = 15

async def arena_timer_loop():
    try:
        arena_room["timer"] = 15
        while arena_room["timer"] > 0:
            await arena_broadcast({"type": "TIMER_UPDATE", "timer": arena_room["timer"]})
            await asyncio.sleep(1)
            arena_room["timer"] -= 1
        # время вышло — крутим
        await arena_trigger_spin()
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logging.error(f"[ARENA] timer error: {e}")

async def arena_trigger_spin():
    async with arena_room["lock"]:
        if arena_room["state"] != "WAITING":
            return
        players = dict(arena_room["players"])
        if len(players) < 2:
            await arena_stop_timer()
            await arena_broadcast(arena_room_state_payload())
            return
        arena_room["state"] = "SPINNING"
        total = sum(p["bet"] for p in players.values())
        # взвешенный выбор победителя
        r = random.random() * total
        acc = 0.0
        winner_id = None
        for uid, p in players.items():
            acc += p["bet"]
            if r <= acc:
                winner_id = uid
                break
        if winner_id is None:
            winner_id = list(players.keys())[-1]
        winner = players[winner_id]
        net_win = round(total * 0.95, 2)  # 5% комиссия дома

        # начисляем победителю (ставки уже списаны при JOIN)
        try:
            await update_balance(winner_id, net_win, is_demo=False)
        except Exception as e:
            logging.error(f"[ARENA] payout error: {e}")

        # случайная точка остановки — в секторе победителя
        current_x = 0.0
        sx_start = 0.0
        sx_end = 0.0
        for uid, p in players.items():
            w = 340.0 * (p["bet"] / total)
            if uid == winner_id:
                sx_start = current_x; sx_end = current_x + w
                break
            current_x += w
        stop_x = round(random.uniform(sx_start + 2, max(sx_start + 3, sx_end - 2)), 2)

        await arena_broadcast({
            "type": "SPIN_START",
            "stopX": stop_x,
            "winnerId": winner_id,
            "winnerName": winner["name"],
            "netWin": net_win,
            "totalBank": round(total, 2),
        })

        # каждому — свежий баланс
        for ws, info in list(arena_connections.items()):
            try:
                bal = await get_user(info["user_id"])
                await ws.send_str(json.dumps({"type": "BALANCE_UPDATE", "new_balance": bal["balance"]}))
            except Exception:
                pass

        # через 7 сек — сброс комнаты
        await asyncio.sleep(7)
        arena_room["state"] = "WAITING"
        arena_room["players"] = {}
        arena_room["timer"] = 15
        await arena_broadcast({"type": "RESET_ROOM"})
        await arena_broadcast(arena_room_state_payload())

async def arena_ws_handler(request):
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    logging.info("[ARENA] WS connected")
    try:
        async for msg in ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except Exception:
                continue
            mtype = data.get("type")

            if mtype == "AUTH":
                init_data = data.get("initData", "")
                user = validate_telegram_data(init_data)
                if not user or "id" not in user:
                    await ws.send_str(json.dumps({"type": "ERROR", "message": "Авторизация не удалась"}))
                    await ws.close()
                    return ws
                arena_connections[ws] = {
                    "user_id": int(user["id"]),
                    "name": user.get("first_name") or user.get("username") or "Игрок",
                }
                await ws.send_str(json.dumps({"type": "AUTH_OK"}))
                await ws.send_str(json.dumps(arena_room_state_payload()))
                # если таймер уже идёт — отправим текущий
                if arena_room["timer_task"] and not arena_room["timer_task"].done():
                    await ws.send_str(json.dumps({"type": "TIMER_UPDATE", "timer": arena_room["timer"]}))
                continue

            if ws not in arena_connections:
                await ws.send_str(json.dumps({"type": "ERROR", "message": "Сначала авторизуйтесь"}))
                continue

            info = arena_connections[ws]
            user_id = info["user_id"]

            if mtype == "JOIN_ARENA":
                async with arena_room["lock"]:
                    if arena_room["state"] != "WAITING":
                        await ws.send_str(json.dumps({"type": "ERROR", "message": "Раунд уже идёт"}))
                        continue
                    if user_id in arena_room["players"]:
                        await ws.send_str(json.dumps({"type": "ERROR", "message": "Вы уже в игре"}))
                        continue
                    try:
                        bet = float(data.get("bet", 0))
                    except Exception:
                        bet = 0
                    if bet < 0.25:
                        await ws.send_str(json.dumps({"type": "ERROR", "message": "Минимальная ставка 0.25 GRAM"}))
                        continue
                    bal = await get_user(user_id)
                    if bal["balance"] < bet:
                        await ws.send_str(json.dumps({"type": "ERROR", "message": "Недостаточно GRAM"}))
                        continue
                    # списываем ставку
                    new_bal = await update_balance(user_id, -bet, is_demo=False)
                    used_colors = {p["color"] for p in arena_room["players"].values()}
                    arena_room["players"][user_id] = {
                        "name": info["name"],
                        "color": arena_pick_color(used_colors),
                        "bet": round(bet, 2),
                    }
                    await ws.send_str(json.dumps({"type": "BALANCE_UPDATE", "new_balance": new_bal}))
                    await arena_broadcast(arena_room_state_payload())
                    # запускаем таймер только если >= 2 игроков и таймер ещё не идёт
                    if len(arena_room["players"]) >= 2 and (
                        not arena_room["timer_task"] or arena_room["timer_task"].done()
                    ):
                        arena_room["timer_task"] = asyncio.create_task(arena_timer_loop())
                continue
    except Exception as e:
        logging.error(f"[ARENA] ws error: {e}")
    finally:
        # дисконнект
        info = arena_connections.pop(ws, None)
        if info:
            user_id = info["user_id"]
            async with arena_room["lock"]:
                if user_id in arena_room["players"] and arena_room["state"] == "WAITING":
                    # возвращаем ставку
                    p = arena_room["players"].pop(user_id)
                    try:
                        await update_balance(user_id, p["bet"], is_demo=False)
                    except Exception as e:
                        logging.error(f"[ARENA] refund error: {e}")
                    # если осталось < 2 — стоп таймер
                    if len(arena_room["players"]) < 2:
                        await arena_stop_timer()
                    await arena_broadcast(arena_room_state_payload())
                # если SPINNING — оставляем игрока в players до конца раунда
        logging.info("[ARENA] WS closed")
    return ws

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

    import aiohttp_cors
    cors = aiohttp_cors.setup(app, defaults={"*": aiohttp_cors.ResourceOptions(allow_credentials=True, expose_headers="*", allow_headers="*")})
    for route in list(app.router.routes()): cors.add(route)

    # WS-роут добавляем ПОСЛЕ cors, чтобы cors его не трогал
    app.router.add_get('/api/arena/ws', arena_ws_handler)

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