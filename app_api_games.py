# --- START OF FILE app_api_games.py ---
"""
HTTP API: игры (mines, upgrade, escape, reis, crash, dice, giftwheel,
plinko, cow) + новый режим cases + промо-кейс + админ-логи кейсов.
"""
import time
import math
import random
import asyncio
import logging
import secrets
from datetime import datetime

from aiohttp import web

import app_state as st
import app_db as db
from app_prices import (
    GIFT_SLUGS, FALLBACK_PRICES, CASE_DEFS,
    update_prices_once,
)


# ===== MINES =====

def calculate_mines_multiplier(total_tiles, mines, revealed):
    if revealed == 0:
        return 0.80
    probability = 1.0
    for i in range(revealed):
        probability *= (total_tiles - mines - i) / (total_tiles - i)
    return max(0.80, round((1.0 / probability) * 0.90, 2))


async def api_mines_start(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    if await db.has_restriction(user_id, "mines"):
        return web.json_response({"error": "Игра временно недоступна"}, status=403)
    if user_id in st.active_mines_games:
        del st.active_mines_games[user_id]
    data = await request.json()
    bet = float(data.get("bet", 0.25))
    mines_count = int(data.get("mines", 3))
    is_demo = bool(data.get("is_demo", False))
    db_user = await db.get_user(user_id)
    if (db_user["demo_balance"] if is_demo else db_user["balance"]) < bet:
        return web.json_response({"error": "Insufficient funds"}, status=400)
    new_bal = await db.deduct_bet(user_id, bet, is_demo)
    board = ['safe'] * 25
    planted = 0
    while planted < mines_count:
        idx = random.randint(0, 24)
        if board[idx] == 'safe':
            board[idx] = 'mine'
            planted += 1
    st.active_mines_games[user_id] = {
        "board": board, "bet": bet, "mines_count": mines_count,
        "revealed": 0, "is_demo": is_demo,
    }
    return web.json_response({"status": "started", "new_balance": new_bal})


async def api_mines_click(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    if user_id not in st.active_mines_games:
        return web.json_response({"error": "No active game"}, status=400)
    game = st.active_mines_games[user_id]
    cell_index = int((await request.json()).get("index", -1))
    if cell_index < 0 or cell_index > 24:
        return web.json_response({"error": "Invalid params"}, status=400)
    if game["board"][cell_index] == 'mine':
        board_copy = game["board"]
        del st.active_mines_games[user_id]
        return web.json_response({"status": "loss", "board": board_copy})
    else:
        game["revealed"] += 1
        mult = calculate_mines_multiplier(25, game["mines_count"], game["revealed"])
        if game["revealed"] == (25 - game["mines_count"]):
            winnings = round(game["bet"] * mult, 2)
            new_bal = await db.update_balance(user_id, winnings, game["is_demo"])
            board_copy = game["board"]
            del st.active_mines_games[user_id]
            return web.json_response({
                "status": "win", "winnings": winnings,
                "board": board_copy, "new_balance": new_bal,
            })
        return web.json_response({"status": "continue", "multiplier": mult})


async def api_mines_cashout(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    if user_id not in st.active_mines_games:
        return web.json_response({"error": "No active game"}, status=400)
    game = st.active_mines_games[user_id]
    winnings = round(
        game["bet"] * calculate_mines_multiplier(25, game["mines_count"], game["revealed"]), 2
    )
    new_bal = await db.update_balance(user_id, winnings, game["is_demo"])
    board_copy = game["board"]
    del st.active_mines_games[user_id]
    return web.json_response({
        "status": "cashed_out", "winnings": winnings,
        "board": board_copy, "new_balance": new_bal,
    })


# ===== ICE UPGRADE =====

async def api_upgrade_play_ice(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    if await db.has_restriction(user_id, "upgrade"):
        return web.json_response({"error": "Игра временно недоступна"}, status=403)
    data = await request.json()
    bet = float(data.get("bet", 0.25))
    chance = int(data.get("chance", 50))
    is_demo = bool(data.get("is_demo", False))
    db_user = await db.get_user(user_id)
    if (db_user["demo_balance"] if is_demo else db_user["balance"]) < bet:
        return web.json_response({"error": "Insufficient funds"}, status=400)
    await db.deduct_bet(user_id, bet, is_demo)
    is_win = random.randint(1, 100) <= chance
    win_amount = round(bet * round(98.0 / chance, 2), 2) if is_win else 0.0
    new_bal = await db.update_balance(user_id, win_amount, is_demo)
    return web.json_response({
        "status": "success", "is_win": is_win,
        "win_amount": win_amount, "new_balance": new_bal,
    })


# ===== ESCAPE =====

async def api_escape_play(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    if await db.has_restriction(user_id, "escape"):
        return web.json_response({"error": "Игра временно недоступна"}, status=403)
    data = await request.json()
    bet = float(data.get("bet", 0.25))
    is_demo = bool(data.get("is_demo", False))
    db_user = await db.get_user(user_id)
    if (db_user["demo_balance"] if is_demo else db_user["balance"]) < bet:
        return web.json_response({"error": "Insufficient funds"}, status=400)
    await db.deduct_bet(user_id, bet, is_demo)
    is_win = random.random() < 0.40
    multiplier = round(random.uniform(1.20, 3.50), 2) if is_win else round(random.uniform(1.01, 1.49), 2)
    win_amount = round(bet * multiplier, 2) if is_win else 0.0
    new_bal = await db.update_balance(user_id, win_amount, is_demo)
    return web.json_response({
        "status": "success", "is_win": is_win,
        "multiplier": multiplier, "win_amount": win_amount,
        "new_balance": new_bal,
    })


# ===== REIS =====

async def api_reis_bet(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    if await db.has_restriction(user_id, "reis"):
        return web.json_response({"error": "Игра временно недоступна"}, status=403)
    now = time.time()
    if user_id in st.active_reis:
        old = st.active_reis.pop(user_id)
        if now - old.get("ts", 0) < st.STALE_SECONDS:
            try:
                await db.update_balance(user_id, old["cost"], old["is_demo"])
            except Exception:
                pass
    data = await request.json()
    cost = float(data.get("cost", data.get("bet", 0.1)))
    base_bet = float(data.get("base_bet", cost))
    is_demo = bool(data.get("is_demo", False))
    if cost <= 0:
        return web.json_response({"error": "Invalid params"}, status=400)
    db_user = await db.get_user(user_id)
    if (db_user["demo_balance"] if is_demo else db_user["balance"]) < cost:
        return web.json_response({"error": "Insufficient funds"}, status=400)
    new_bal = await db.deduct_bet(user_id, cost, is_demo)
    st.active_reis[user_id] = {
        "cost": cost, "bet": base_bet, "is_demo": is_demo, "ts": now,
    }
    return web.json_response({"status": "success", "new_balance": new_bal})


async def api_reis_play(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    if user_id not in st.active_reis:
        return web.json_response({"error": "Сначала сделайте ставку"}, status=400)
    data = await request.json()
    landed = bool(data.get("landed", False))
    collected_mult = float(data.get("collected_multiplier", 1.0))
    game = st.active_reis.pop(user_id)
    base_bet = game["bet"]
    is_demo = game["is_demo"]
    collected_mult = max(0.0, min(200.0, collected_mult))
    win_amount = round(base_bet * collected_mult, 2) if landed else 0.0
    new_bal = await db.update_balance(user_id, win_amount, is_demo)
    return web.json_response({
        "status": "success", "is_win": win_amount > 0,
        "multiplier": round(collected_mult, 2) if landed else 0,
        "win_amount": win_amount, "new_balance": new_bal,
    })


# ===== CRASH (V.ESCAPE) =====

def generate_crash_point():
    S1 = 0.96
    P2 = 0.33
    QQ = 1.3
    MM = S1 / P2 - 1
    u = random.random()
    if u >= S1:
        return 1.0
    X = 1 + ((S1 / u - 1) / MM) ** (1 / QQ)
    return max(1.0, min(1000.0, math.floor(X * 100) / 100))


async def api_crash_start(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    if await db.has_restriction(user_id, "crash"):
        return web.json_response({"error": "Игра временно недоступна"}, status=403)

    if not st.check_rate_limit(user_id, "crash_start", max_calls=30, window=60):
        return web.json_response({"error": "Слишком много запросов"}, status=429)

    now = time.time()

    if user_id in st.active_crash_games:
        old = st.active_crash_games.pop(user_id)
        try:
            await db.update_balance(user_id, old["bet"], old["is_demo"])
        except Exception as e:
            logging.error(f"[CRASH] refund failed: {e}")

    for uid in list(st.active_crash_games.keys()):
        if now - st.active_crash_games[uid].get("ts", 0) > st.STALE_SECONDS:
            del st.active_crash_games[uid]

    data = await request.json()
    bet = float(data.get("bet", 0.1))
    is_demo = bool(data.get("is_demo", False))
    if bet < 0.1 or bet > 3:
        return web.json_response({"error": "Ставка должна быть 0.1–3 GRAM"}, status=400)

    db_user = await db.get_user(user_id)
    if (db_user["demo_balance"] if is_demo else db_user["balance"]) < bet:
        return web.json_response({"error": "Insufficient funds"}, status=400)

    new_bal = await db.deduct_bet(user_id, bet, is_demo)
    crash = generate_crash_point()
    game_id = secrets.token_hex(8)
    st.active_crash_games[user_id] = {
        "game_id": game_id, "crash": crash, "bet": bet,
        "is_demo": is_demo, "ts": now,
    }
    return web.json_response({
        "status": "success", "game_id": game_id,
        "crash": crash, "new_balance": new_bal,
    })


async def api_crash_cashout(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    data = await request.json()
    game_id = str(data.get("game_id", ""))

    if user_id not in st.active_crash_games:
        return web.json_response({"error": "No active game"}, status=400)
    game = st.active_crash_games[user_id]
    if game["game_id"] != game_id:
        return web.json_response({"error": "Game expired"}, status=400)

    elapsed = time.time() - game["ts"]
    if elapsed > st.STALE_SECONDS:
        del st.active_crash_games[user_id]
        return web.json_response({"error": "Game expired"}, status=400)

    crash = game["crash"]
    bet = game["bet"]
    is_demo = game["is_demo"]

    actual_x = math.exp(0.11 * elapsed)

    if actual_x >= crash:
        del st.active_crash_games[user_id]
        db_user = await db.get_user(user_id)
        return web.json_response({
            "status": "crashed", "is_win": False,
            "crash": crash, "win_amount": 0,
            "new_balance": db_user["demo_balance"] if is_demo else db_user["balance"],
        })

    multiplier = round(actual_x * 100) / 100
    if multiplier < 1.0:
        multiplier = 1.0

    win_amount = round(bet * multiplier, 2)
    new_bal = await db.update_balance(user_id, win_amount, is_demo)
    del st.active_crash_games[user_id]
    return web.json_response({
        "status": "success", "is_win": True,
        "multiplier": multiplier, "crash": crash,
        "win_amount": win_amount, "new_balance": new_bal,
    })


# ===== DICE =====

def dice_rand_100():
    return random.random() * 100


def dice_1to6():
    return random.randint(1, 6)


def dice_v1_stats(threshold):
    threshold = max(0.01, min(99.99, threshold))
    chance = (100.0 - threshold) / 100.0
    if chance <= 0:
        chance = 0.0001
    mult = st.DICE_EDGE / chance
    return chance, mult


def dice_check(n, choice, bet_type):
    if bet_type in ("evenodd", "ladder"):
        is_even = (n % 2 == 0)
        return is_even if choice == "even" else not is_even
    if bet_type == "half":
        return (n <= 3) if choice == "low" else (n >= 4)
    if bet_type == "exact":
        return n == int(choice)
    return False


async def api_dice_play(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    if await db.has_restriction(user_id, "dice"):
        return web.json_response({"error": "Игра временно недоступна"}, status=403)

    if not st.check_rate_limit(user_id, "dice_play", max_calls=60, window=60):
        return web.json_response({"error": "Слишком много запросов"}, status=429)

    data = await request.json()
    mode = str(data.get("mode", "v1"))
    bet = float(data.get("bet", 0))
    is_demo = bool(data.get("is_demo", False))

    if bet < 0.1 or bet > 100:
        return web.json_response({"error": "Ставка должна быть 0.1–100 GRAM"}, status=400)

    db_user = await db.get_user(user_id)
    if (db_user["demo_balance"] if is_demo else db_user["balance"]) < bet:
        return web.json_response({"error": "Insufficient funds"}, status=400)

    if mode == "v1":
        threshold = float(data.get("threshold", 59.44))
        threshold = max(0.01, min(99.99, threshold))
        chance, mult = dice_v1_stats(threshold)

        await db.deduct_bet(user_id, bet, is_demo)
        roll = dice_rand_100()
        is_win = roll > threshold
        payout = round(bet * mult, 2) if is_win else 0.0
        new_bal = await db.update_balance(user_id, payout, is_demo)
        return web.json_response({
            "status": "success", "mode": "v1",
            "roll": round(roll, 2), "threshold": threshold,
            "is_win": is_win, "multiplier": round(mult, 2),
            "payout": payout, "new_balance": new_bal,
        })

    elif mode == "v2":
        bet_type = str(data.get("bet_type", "evenodd"))
        value = data.get("value", "even")

        if bet_type not in ("evenodd", "half", "exact"):
            return web.json_response({"error": "Invalid bet_type"}, status=400)

        if bet_type == "evenodd":
            if value not in ("even", "odd"):
                return web.json_response({"error": "Invalid value"}, status=400)
            mult = 1.88
        elif bet_type == "half":
            if value not in ("low", "high"):
                return web.json_response({"error": "Invalid value"}, status=400)
            mult = 1.88
        elif bet_type == "exact":
            try:
                value_int = int(value)
            except Exception:
                return web.json_response({"error": "Invalid value"}, status=400)
            if value_int < 1 or value_int > 6:
                return web.json_response({"error": "Invalid value"}, status=400)
            value = str(value_int)
            mult = st.DICE_EXACT_MULT

        await db.deduct_bet(user_id, bet, is_demo)
        n = dice_1to6()
        is_win = dice_check(n, value, bet_type)
        payout = round(bet * mult, 2) if is_win else 0.0
        new_bal = await db.update_balance(user_id, payout, is_demo)
        return web.json_response({
            "status": "success", "mode": "v2",
            "bet_type": bet_type, "value": value,
            "dice": n, "is_win": is_win,
            "multiplier": mult, "payout": payout,
            "new_balance": new_bal,
        })

    return web.json_response({"error": "Invalid mode"}, status=400)


async def api_dice_ladder_start(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    if await db.has_restriction(user_id, "dice"):
        return web.json_response({"error": "Игра временно недоступна"}, status=403)

    data = await request.json()
    bet = float(data.get("bet", 0))
    choice = str(data.get("choice", "even"))
    is_demo = bool(data.get("is_demo", False))

    if bet < 0.1 or bet > 100:
        return web.json_response({"error": "Ставка должна быть 0.1–100 GRAM"}, status=400)
    if choice not in ("even", "odd"):
        return web.json_response({"error": "Invalid choice"}, status=400)

    async with st.db_pool.acquire() as conn:
        existing = await conn.fetchrow(
            "SELECT * FROM dice_ladders WHERE user_id = $1 FOR UPDATE", user_id
        )
        if existing:
            await conn.execute("DELETE FROM dice_ladders WHERE user_id = $1", user_id)
            try:
                await db.update_balance(
                    user_id, float(existing['bet']), bool(existing['is_demo'])
                )
            except Exception:
                pass

        db_user = await db.get_user(user_id)
        if (db_user["demo_balance"] if is_demo else db_user["balance"]) < bet:
            return web.json_response({"error": "Insufficient funds"}, status=400)

        new_bal = await db.deduct_bet(user_id, bet, is_demo)
        await conn.execute("""
            INSERT INTO dice_ladders (user_id, bet, mult, choice, safe_used, round, is_demo)
            VALUES ($1, $2, $3, $4, FALSE, 0, $5)
        """, user_id, bet, st.DICE_LADDER_STEP, choice, is_demo)

    return web.json_response({
        "status": "success", "new_balance": new_bal,
        "mult": st.DICE_LADDER_STEP, "bet": bet, "choice": choice,
    })


async def api_dice_ladder_step(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    if await db.has_restriction(user_id, "dice"):
        return web.json_response({"error": "Игра временно недоступна"}, status=403)

    if not st.check_rate_limit(user_id, "dice_ladder", max_calls=60, window=60):
        return web.json_response({"error": "Слишком много запросов"}, status=429)

    async with st.db_pool.acquire() as conn:
        async with conn.transaction():
            ladder = await conn.fetchrow(
                "SELECT * FROM dice_ladders WHERE user_id = $1 FOR UPDATE", user_id
            )
            if not ladder:
                return web.json_response({"error": "Лестница не активна"}, status=400)

            bet = float(ladder['bet'])
            mult = float(ladder['mult'])
            choice = ladder['choice']
            safe_used = bool(ladder['safe_used'])
            is_demo = bool(ladder['is_demo'])
            round_num = int(ladder['round'])

            n = dice_1to6()
            is_win = dice_check(n, choice, "ladder")

            if is_win:
                current_payout = round(bet * mult / st.DICE_LADDER_STEP, 2)
                new_mult = mult * st.DICE_LADDER_STEP
                await conn.execute("""
                    UPDATE dice_ladders SET mult = $1, round = round + 1 WHERE user_id = $2
                """, new_mult, user_id)
                return web.json_response({
                    "status": "win", "dice": n,
                    "mult": new_mult, "current_payout": current_payout,
                    "round": round_num + 1,
                })
            else:
                safe_triggered = False
                if not safe_used:
                    safe_triggered = random.random() < st.DICE_SAFE_CHANCE

                if safe_triggered:
                    new_mult = mult * st.DICE_LADDER_STEP
                    await conn.execute("""
                        UPDATE dice_ladders SET mult = $1, safe_used = TRUE, round = round + 1 WHERE user_id = $2
                    """, new_mult, user_id)
                    return web.json_response({
                        "status": "safe", "dice": n,
                        "mult": new_mult, "round": round_num + 1,
                    })
                else:
                    await conn.execute("DELETE FROM dice_ladders WHERE user_id = $1", user_id)
                    db_user = await db.get_user(user_id)
                    return web.json_response({
                        "status": "lost", "dice": n,
                        "lost": bet,
                        "new_balance": db_user["demo_balance"] if is_demo else db_user["balance"],
                    })


async def api_dice_ladder_cashout(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    async with st.db_pool.acquire() as conn:
        async with conn.transaction():
            ladder = await conn.fetchrow(
                "SELECT * FROM dice_ladders WHERE user_id = $1 FOR UPDATE", user_id
            )
            if not ladder:
                return web.json_response({"error": "Лестница не активна"}, status=400)

            bet = float(ladder['bet'])
            mult = float(ladder['mult'])
            is_demo = bool(ladder['is_demo'])
            round_num = int(ladder['round'])

            if round_num < 1:
                return web.json_response(
                    {"error": "Сначала сделайте хотя бы 1 бросок"}, status=400
                )

            payout = round(bet * mult / st.DICE_LADDER_STEP, 2)
            await conn.execute("DELETE FROM dice_ladders WHERE user_id = $1", user_id)

    new_bal = await db.update_balance(user_id, payout, is_demo)
    return web.json_response({
        "status": "success", "payout": payout, "new_balance": new_bal,
    })


# ===== GIFTWHEEL =====

async def api_giftwheel_prices(request):
    try:
        async with st.db_pool.acquire() as conn:
            last = await conn.fetchval("SELECT MAX(updated_at) FROM gift_prices")
        if not last or (datetime.now() - last).total_seconds() > 7200:
            asyncio.create_task(update_prices_once())
    except Exception:
        pass

    async with st.db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT slug, name, price FROM gift_prices ORDER BY price ASC")
    if not rows:
        return web.json_response({
            "prices": [
                {"slug": s, "name": n, "price": FALLBACK_PRICES.get(s, 1)}
                for s, n in GIFT_SLUGS
            ]
        })
    return web.json_response({
        "prices": [{"slug": r["slug"], "name": r["name"], "price": r["price"]} for r in rows]
    })


async def api_giftwheel_play(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    if await db.has_restriction(user_id, "upgrade"):
        return web.json_response({"error": "Игра временно недоступна"}, status=403)
    data = await request.json()
    stake = float(data.get("stake", 0))
    price = float(data.get("price", 0))
    gift_name = str(data.get("name", "Gift"))
    gift_slug = str(data.get("slug", "gift"))
    is_demo = bool(data.get("is_demo", False))
    if stake <= 0 or price <= 0:
        return web.json_response({"error": "Invalid params"}, status=400)
    chance = max(0.005, min(0.95, stake / price))
    db_user = await db.get_user(user_id)
    if (db_user["demo_balance"] if is_demo else db_user["balance"]) < stake:
        return web.json_response({"error": "Insufficient funds"}, status=400)
    await db.deduct_bet(user_id, stake, is_demo)
    angle = random.random() * 360.0
    w = chance * 360.0
    win = (180 - w / 2) <= angle <= (180 + w / 2)
    gift_id = None
    if win:
        async with st.db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO user_gifts (user_id, gift_slug, gift_name, gift_price, is_demo) VALUES ($1, $2, $3, $4, $5) RETURNING id",
                user_id, gift_slug, gift_name, price, is_demo
            )
            gift_id = row["id"]
    row_bal = await db.get_user(user_id)
    new_bal = row_bal["demo_balance"] if is_demo else row_bal["balance"]
    return web.json_response({
        "win": win, "angle": angle, "chance": chance,
        "new_balance": new_bal, "gift_id": gift_id,
        "gift": {"name": gift_name, "slug": gift_slug, "price": price} if win else None,
    })


async def api_giftwheel_inventory(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    async with st.db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, gift_slug, gift_name, gift_price, is_demo, is_deposit FROM user_gifts WHERE user_id = $1 ORDER BY id DESC",
            user_id
        )
    return web.json_response({"inventory": [
        {"uid": r["id"], "slug": r["gift_slug"], "name": r["gift_name"],
         "price": r["gift_price"], "is_demo": r["is_demo"], "is_deposit": r["is_deposit"]}
        for r in rows
    ]})


async def api_giftwheel_sell(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    data = await request.json()
    uids = data.get("uids", [])
    if not uids:
        return web.json_response({"error": "Invalid params"}, status=400)

    async with st.db_pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, gift_price, is_demo FROM user_gifts WHERE user_id = $1 AND id = ANY($2::int[])",
            user_id, uids
        )
        if not rows:
            return web.json_response({"error": "No gifts found"}, status=400)

        real_total = 0.0
        demo_total = 0.0
        for r in rows:
            price = float(r["gift_price"]) * st.SELL_RATE
            if r["is_demo"]:
                demo_total += price
            else:
                real_total += price

        dep_value = await conn.fetchval(
            "SELECT COALESCE(SUM(gift_price), 0) FROM user_gifts WHERE user_id = $1 "
            "AND id = ANY($2::int[]) AND is_deposit AND NOT is_demo", user_id, uids
        )
        if dep_value:  # проданный депозитный NFT тоже нужно отыграть
            await conn.execute(
                "UPDATE users SET wager_needed = COALESCE(wager_needed, 0) + $1 WHERE user_id = $2",
                float(dep_value) * st.SELL_RATE * st.DEPOSIT_WAGER, user_id
            )
        await conn.execute(
            "DELETE FROM user_gifts WHERE user_id = $1 AND id = ANY($2::int[])", user_id, uids
        )

    real_bal = None
    demo_bal = None
    if real_total > 0:
        real_bal = await db.update_balance(user_id, real_total, is_demo=False)
    if demo_total > 0:
        demo_bal = await db.update_balance(user_id, demo_total, is_demo=True)
    new_balance = real_bal if real_bal is not None else (demo_bal if demo_bal is not None else 0)

    return web.json_response({
        "status": "success",
        "amount": round(real_total + demo_total, 2),
        "amount_real": round(real_total, 2),
        "amount_demo": round(demo_total, 2),
        "new_balance": new_balance,
    })


# ===== PLINKO =====

PLINKO_HT = {
    "8":  {"low": [5.6, 2.1, 1.1, 1, .5], "med": [13, 3, 1.3, .7, .4], "high": [29, 4, 1.5, .3, .2]},
    "10": {"low": [8.9, 3, 1.4, 1.1, 1, .5], "med": [22, 5, 2, 1.4, .6, .4], "high": [76, 10, 3, .9, .3, .2]},
    "12": {"low": [10, 3, 1.6, 1.4, 1.1, 1, .5], "med": [33, 11, 4, 2, 1.1, .6, .3], "high": [170, 24, 8.1, 2, .7, .2, .2]},
    "14": {"low": [7.1, 4, 1.9, 1.4, 1.3, 1.1, 1, .5], "med": [58, 15, 7, 4, 1.9, 1, .5, .2], "high": [420, 56, 18, 5, 1.9, .3, .2, .2]},
    "16": {"low": [16, 9, 2, 1.4, 1.4, 1.2, 1.1, 1, .5], "med": [110, 41, 10, 5, 3, 1.5, 1, .5, .3], "high": [1000, 130, 26, 9, 4, 2, .2, .2, .2]},
}
PLINKO_TARGET = 0.97


def _plinko_round(v):
    if v >= 100:
        return float(round(v))
    if v >= 10:
        return round(v * 10) / 10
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
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    if await db.has_restriction(user_id, "plinko"):
        return web.json_response({"error": "Игра временно недоступна"}, status=403)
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
    db_user = await db.get_user(user_id)
    if (db_user["demo_balance"] if is_demo else db_user["balance"]) < bet:
        return web.json_response({"error": "Insufficient funds"}, status=400)
    await db.deduct_bet(user_id, bet, is_demo)
    bits = [random.random() < 0.5 for _ in range(rows)]
    slot = sum(1 for b in bits if b)
    table = plinko_table(rows, risk)
    mult = table[slot]
    payout = round(bet * mult, 2)
    new_bal = await db.update_balance(user_id, payout, is_demo)
    return web.json_response({
        "status": "success", "bits": [1 if b else 0 for b in bits],
        "slot": slot, "mult": mult, "payout": payout, "new_balance": new_bal,
    })


# ===== COW =====

COW_N = 25


def cow_pr(k: int) -> float:
    return 0.94 - 0.51 * ((k - 1) / 24) ** 2.2


COW_XS = [1.0]
_acc = 1.0
for _k in range(1, COW_N + 1):
    _acc *= cow_pr(_k)
    COW_XS.append(0.97 / _acc)


async def api_cow_start(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    if await db.has_restriction(user_id, "cow"):
        return web.json_response({"error": "Игра временно недоступна"}, status=403)
    data = await request.json()
    try:
        bet = float(data.get("bet", 0))
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)
    if bet < 0.1 or bet > 3:
        return web.json_response({"error": "Invalid params"}, status=400)
    is_demo = bool(data.get("is_demo", False))
    async with st.db_pool.acquire() as conn:
        old = await conn.fetchrow(
            "SELECT bet, is_demo FROM cow_games WHERE user_id = $1", user_id
        )
        if old:
            await conn.execute("DELETE FROM cow_games WHERE user_id = $1", user_id)
            try:
                await db.update_balance(user_id, old["bet"], old["is_demo"])
            except Exception:
                pass
        db_user = await db.get_user(user_id)
        if (db_user["demo_balance"] if is_demo else db_user["balance"]) < bet:
            return web.json_response({"error": "Insufficient funds"}, status=400)
        new_bal = await db.deduct_bet(user_id, bet, is_demo)
        await conn.execute(
            "INSERT INTO cow_games (user_id, bet, step, is_demo) VALUES ($1, $2, 0, $3)",
            user_id, bet, is_demo
        )
    return web.json_response({"status": "success", "new_balance": new_bal})


async def api_cow_step(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    data = await request.json()
    try:
        step = int(data.get("step", 0))
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)
    async with st.db_pool.acquire() as conn:
        game = await conn.fetchrow(
            "SELECT bet, step, is_demo FROM cow_games WHERE user_id = $1", user_id
        )
        if not game:
            return web.json_response({"error": "Сначала начните игру"}, status=400)
        if step != game["step"] + 1 or step > COW_N:
            return web.json_response({"error": "Invalid params"}, status=400)
        passed = random.random() < cow_pr(step)
        if passed:
            await conn.execute("UPDATE cow_games SET step = $1 WHERE user_id = $2", step, user_id)
        else:
            await conn.execute("DELETE FROM cow_games WHERE user_id = $1", user_id)
    return web.json_response({
        "pass": passed, "step": step,
        "next_x": COW_XS[step] if passed else None,
    })


async def api_cow_cash(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    data = await request.json()
    try:
        step = int(data.get("step", 0))
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)
    async with st.db_pool.acquire() as conn:
        game = await conn.fetchrow(
            "SELECT bet, step, is_demo FROM cow_games WHERE user_id = $1", user_id
        )
        if not game:
            return web.json_response({"error": "Нет активной игры"}, status=400)
        if step < 0 or step > game["step"] or step > COW_N:
            return web.json_response({"error": "Invalid params"}, status=400)
        await conn.execute("DELETE FROM cow_games WHERE user_id = $1", user_id)
    payout = round(game["bet"] * COW_XS[step], 2)
    new_bal = await db.update_balance(user_id, payout, game["is_demo"])
    return web.json_response({
        "status": "success", "payout": payout,
        "x": COW_XS[step], "new_balance": new_bal,
    })


# ===== CASES =====

def _case_prize_full(p, price_map):
    if p.get("type") == "nft":
        slug = p["slug"]
        row = price_map.get(slug)
        name = row["name"] if row else None
        if not name:
            for s, n in GIFT_SLUGS:
                if s == slug:
                    name = n
                    break
        if not name:
            name = slug
        price = float(row["price"]) if row else float(FALLBACK_PRICES.get(slug, 1))
        return {
            "type": "nft",
            "slug": slug,
            "name": name,
            "price": price,
            "chance": float(p["chance"]),
            "img": f"https://fragment.com/file/gifts/{slug}/original.webp",
        }
    return {
        "type": "ton",
        "name": p["name"],
        "price": float(p["price"]),
        "chance": float(p["chance"]),
        "img": None,
    }


async def _promo_case_conditions(user_id, act):
    """Считает условия промо-кейса для юзера. Возвращает список {label, have, need, days, ok}."""
    async with st.db_pool.acquire() as conn:
        dep = 0.0
        req_dep = float(act["req_deposit"] or 0)
        dep_days = int(act["req_deposit_days"] or 30)
        if req_dep > 0:
            dep = await conn.fetchval("""
                SELECT COALESCE(SUM(amount), 0) FROM deposits
                WHERE user_id = $1 AND created_at >= NOW() - ($2 || ' days')::interval
            """, int(user_id), str(dep_days)) or 0

        refs = 0
        req_refs = int(act["req_refs"] or 0)
        refs_days = int(act["req_refs_days"] or 30)
        if req_refs > 0:
            refs = await conn.fetchval("""
                SELECT COUNT(*) FROM users
                WHERE referrer_id = $1 AND created_at >= NOW() - ($2 || ' days')::interval
            """, int(user_id), str(refs_days)) or 0

    return [
        {"label": "Депозит", "have": float(dep), "need": req_dep,
         "days": dep_days, "ok": float(dep) >= req_dep},
        {"label": "Рефералы", "have": int(refs), "need": req_refs,
         "days": refs_days, "ok": int(refs) >= req_refs},
    ]


async def api_cases_list(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    user_id = user_data.get("id") if user_data else None

    async with st.db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT slug, name, price FROM gift_prices")
    price_map = {r["slug"]: r for r in rows}

    # ===== free daily check =====
    free_daily_used = False
    today_msk = datetime.now(st.MSK_TZ).date()
    if user_id:
        try:
            async with st.db_pool.acquire() as conn:
                used = await conn.fetchval(
                    "SELECT 1 FROM case_daily_opens WHERE user_id = $1 AND case_id = 'free' AND opened_date = $2",
                    int(user_id), today_msk
                )
            free_daily_used = bool(used)
        except Exception:
            free_daily_used = False

    out = []
    for c in CASE_DEFS:
        prizes = [_case_prize_full(p, price_map) for p in c["prizes"]]

        if c.get("promo_only"):
            if not user_id:
                continue
            async with st.db_pool.acquire() as conn:
                act = await conn.fetchrow("""
                    SELECT p.req_deposit, p.req_deposit_days, p.req_refs, p.req_refs_days
                    FROM promo_activations pa
                    JOIN promo_codes p ON p.code = pa.code
                    WHERE pa.user_id = $1 AND p.case_id = $2 AND p.type = 'case_unlock'
                    LIMIT 1
                """, int(user_id), c["id"])
            if not act:
                continue
            conditions = await _promo_case_conditions(int(user_id), act)
            out.append({
                "id": c["id"], "name": c["name"], "price": c["price"],
                "chest": c["chest"], "bg": c["bg"], "prizes": prizes,
                "promo_only": True, "unlocked": True,
                "conditions": conditions,
                "conditions_met": all(x["ok"] for x in conditions),
            })
            continue

        entry = {
            "id": c["id"], "name": c["name"], "price": c["price"],
            "chest": c["chest"], "bg": c["bg"], "prizes": prizes,
        }
        if c["id"] == "free":
            entry["daily_limit"] = True
            entry["daily_used"] = free_daily_used
        out.append(entry)
    return web.json_response({"cases": out})


async def api_cases_open(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    if not st.check_rate_limit(user_id, "cases_open", max_calls=30, window=60):
        return web.json_response({"error": "Слишком много запросов"}, status=429)

    # ===== Проверка блокировки КЕЙСОВ (отдельно от других игр) =====
    if await db.has_restriction(user_id, "cases"):
        return web.json_response({"error": "Кейсы временно недоступны"}, status=403)

    try:
        data = await request.json()
        case_id = str(data.get("case_id", ""))
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)

    case = next((c for c in CASE_DEFS if c["id"] == case_id), None)
    if not case:
        return web.json_response({"error": "Кейс не найден"}, status=400)

    # ===== Free кейс: 1 раз в день =====
    today_msk = datetime.now(st.MSK_TZ).date()
    if case["id"] == "free":
        async with st.db_pool.acquire() as conn:
            row = await conn.fetchrow("""
                INSERT INTO case_daily_opens (user_id, case_id, opened_date)
                VALUES ($1, 'free', $2)
                ON CONFLICT (user_id, case_id, opened_date) DO NOTHING
                RETURNING id
            """, int(user_id), today_msk)
        if not row:
            return web.json_response({"error": "Free кейс уже открыт сегодня"}, status=400)

    # ===== Промо-кейс: активация + условия =====
    promo_code_to_consume = None
    if case.get("promo_only"):
        async with st.db_pool.acquire() as conn:
            act = await conn.fetchrow("""
                SELECT pa.code, p.req_deposit, p.req_deposit_days, p.req_refs, p.req_refs_days
                FROM promo_activations pa
                JOIN promo_codes p ON p.code = pa.code
                WHERE pa.user_id = $1 AND p.case_id = $2 AND p.type = 'case_unlock'
                LIMIT 1
            """, int(user_id), case["id"])
        if not act:
            return web.json_response({"error": "Кейс доступен только по промокоду"}, status=403)
        conditions = await _promo_case_conditions(int(user_id), act)
        if not all(x["ok"] for x in conditions):
            unmet = [f"{x['label']}: {x['have']:.2f}/{x['need']}" for x in conditions if not x["ok"]]
            return web.json_response(
                {"error": "Условия не выполнены: " + ", ".join(unmet)}, status=403
            )
        promo_code_to_consume = act["code"]

    async with st.db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT slug, name, price FROM gift_prices")
    price_map = {r["slug"]: r for r in rows}

    prizes = [_case_prize_full(p, price_map) for p in case["prizes"]]

    chances_raw = [max(0.0001, float(p["chance"])) for p in prizes]
    total_ch = sum(chances_raw) or 1.0
    chances = [c / total_ch for c in chances_raw]

    cost = float(case["price"])
    db_user = await db.get_user(user_id)
    if float(db_user["balance"] or 0) < cost:
        # откат free-отметки при нехватке средств
        if case["id"] == "free":
            try:
                async with st.db_pool.acquire() as conn:
                    await conn.execute(
                        "DELETE FROM case_daily_opens WHERE user_id=$1 AND case_id='free' AND opened_date=$2",
                        int(user_id), today_msk
                    )
            except Exception:
                pass
        return web.json_response({"error": "Недостаточно средств"}, status=400)

    if cost > 0:
        await db.deduct_bet(user_id, cost, is_demo=False)

    r = random.random()
    acc = 0.0
    chosen = prizes[-1]
    for i, p in enumerate(prizes):
        acc += chances[i]
        if r < acc:
            chosen = p
            break

    gift_id = None
    if chosen["type"] == "nft":
        async with st.db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO user_gifts (user_id, gift_slug, gift_name, gift_price, is_demo) "
                "VALUES ($1,$2,$3,$4,FALSE) RETURNING id",
                user_id, chosen["slug"], chosen["name"], chosen["price"]
            )
            gift_id = row["id"]
    else:
        await db.update_balance(user_id, float(chosen["price"]), is_demo=False)

    async with st.db_pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO case_openings (user_id, case_id, case_name, prize_name, prize_price, prize_type, gift_slug) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7)",
            user_id, case["id"], case["name"], chosen["name"],
            chosen["price"], chosen["type"], chosen.get("slug")
        )

    # ===== Промо-кейс: 1 открытие = удаляем активацию =====
    if promo_code_to_consume:
        try:
            async with st.db_pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM promo_activations WHERE code = $1 AND user_id = $2",
                    promo_code_to_consume, int(user_id)
                )
        except Exception as e:
            logging.error(f"[CASES] consume promo failed: {e}")

    fresh = await db.get_user(user_id)
    return web.json_response({
        "status": "success",
        "prize": chosen,
        "gift_id": gift_id,
        "new_balance": fresh["balance"],
    })


async def api_cases_history(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    async with st.db_pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT case_id, case_name, prize_name, prize_price, prize_type, gift_slug, created_at
            FROM case_openings WHERE user_id = $1
            ORDER BY id DESC LIMIT 100
        """, user_id)

    out = []
    for r in rows:
        d = dict(r)
        d["created_at"] = r["created_at"].isoformat() if r["created_at"] else None
        if d.get("prize_type") == "nft" and d.get("gift_slug"):
            d["img"] = f"https://fragment.com/file/gifts/{d['gift_slug']}/original.webp"
        else:
            d["img"] = None
        out.append(d)
    return web.json_response({"history": out})


# ===== АДМИН-ЛОГИ КЕЙСОВ =====

async def api_admin_cases_logs(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data or int(user_data.get("id", 0)) != int(st.ADMIN_TELEGRAM_ID):
        return web.json_response({"error": "Forbidden"}, status=403)
    async with st.db_pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT user_id, case_id, case_name, prize_name, prize_price, prize_type, gift_slug, created_at
            FROM case_openings ORDER BY id DESC LIMIT 100
        """)
    out = []
    for r in rows:
        d = dict(r)
        d["created_at"] = r["created_at"].isoformat() if r["created_at"] else None
        if d.get("prize_type") == "nft" and d.get("gift_slug"):
            d["img"] = f"https://fragment.com/file/gifts/{d['gift_slug']}/original.webp"
        else:
            d["img"] = None
        out.append(d)
    return web.json_response({"logs": out})