# --- START OF FILE app_api_users.py ---
"""
HTTP API (часть 1): middleware, health, balance, deposit, withdraw,
рефералы, ежедневный бонус. Плюс утилиты для депозита (BOC/TonAPI).
Задания (юзер + админ).
"""
import asyncio
import time
import secrets
import base64
import logging
from datetime import datetime, timedelta, timezone

import asyncpg
import aiohttp
from aiohttp import web

import app_state as st
import app_db as db
from app_prices import FALLBACK_PRICES


# ===== MIDDLEWARE =====

@web.middleware
async def db_middleware(request, handler):
    if st.db_pool is None and request.path != "/api/health":
        return web.json_response({"error": "DB not ready"}, status=503)
    if request.path != "/api/health" and await db.is_maintenance():
        return web.json_response({"error": "Сервер на техобслуживании"}, status=503)
    return await handler(request)


# ===== HEALTH =====

async def api_health(request):
    return web.json_response({
        "status": "ok",
        "ts": time.time(),
        "maintenance": await db.is_maintenance(),
    })


# ===== BALANCE =====

async def api_get_balance(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    await db.save_user_profile(user_id, user_data)
    result = await db.get_user(user_id)

    try:
        async with st.db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT deposit_bonus_pct FROM users WHERE user_id = $1", user_id
            )
        result["deposit_bonus_pct"] = float(row["deposit_bonus_pct"] or 0) if row else 0
    except Exception as e:
        logging.error(f"[api_get_balance] bonus fetch failed: {e}")
        result["deposit_bonus_pct"] = 0

    result["withdrawable"] = max(
        0.0, float(result["balance"]) - float(result["wager_needed"])
    )
    result["is_admin"] = (int(user_id) == int(st.ADMIN_TELEGRAM_ID))
    result["restrictions"] = {
        "withdraw_blocked": await db.has_restriction(user_id, "withdraw"),
        "games_blocked": await db.has_restriction(user_id, "games"),
        "blocked_games": [
            g for g in ("mines", "upgrade", "crash", "dice", "escape",
                        "reis", "plinko", "cow", "cases", "pvp")
            if await db.is_game_disabled(g) or await db.has_restriction(user_id, g)
        ],
    }
    return web.json_response(result)


# ===== DEPOSIT UTILS =====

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
    if not st._HAS_PYTONIQ:
        return None
    try:
        raw = base64.b64decode(boc_b64)
        res = st.Cell.from_boc(raw)
        root = _get_root_cell(res)
        if root is None:
            return None
        return base64.b64encode(root.hash).decode()
    except Exception as e:
        logging.error(f"[DEPOSIT] extract_boc_hash error: {e}")
        return None


async def find_deposit_in_tonapi(amount_ton: float, user_id: int):
    url = f"{st.TONAPI_BASE}/blockchain/accounts/{st.MERCHANT_WALLET_RAW}/transactions?limit=100"
    headers = {"Authorization": f"Bearer {st.TONAPI_KEY}"}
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
        if not in_msg:
            continue
        if in_msg.get("msg_type") != "int_msg":
            continue
        dest = (in_msg.get("destination") or {}).get("address", "")
        if dest != st.MERCHANT_WALLET_RAW:
            continue
        value = int(in_msg.get("value", 0) or 0)
        if value < min_val or value > max_val:
            continue
        utime = tx.get("utime", 0)
        if now - utime > 1800:
            continue
        in_msg_hash = in_msg.get("hash") or tx.get("hash")
        if not in_msg_hash:
            continue
        return {
            "tx_hash": in_msg_hash,
            "value_nano": value,
            "utime": utime,
            "source": (in_msg.get("source") or {}).get("address", ""),
            "dest": dest,
        }
    return None


# ===== DEPOSIT =====

async def api_deposit(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    if not st.check_rate_limit(user_id, "deposit", max_calls=20, window=60):
        return web.json_response({"error": "Слишком много запросов, попробуйте позже"}, status=429)

    await db.save_user_profile(user_id, user_data)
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

    async with st.db_pool.acquire() as conn:
        exists = await conn.fetchval(
            "SELECT 1 FROM deposits WHERE tx_hash = $1 OR boc_hash = $1", boc_hash
        )
        if exists:
            return web.json_response({"error": "Already credited"}, status=400)

    deposit_info = None
    for attempt in range(10):
        deposit_info = await find_deposit_in_tonapi(amount_ton, user_id)
        if deposit_info:
            break
        await asyncio.sleep(3)

    if not deposit_info:
        logging.warning(f"[DEPOSIT] Не нашли транзакцию {amount_ton} TON для user {user_id}")
        return web.json_response(
            {"error": "Транзакция ещё не подтверждена, попробуйте через несколько секунд"},
            status=400
        )

    in_msg_hash = deposit_info["tx_hash"]
    value_nano = deposit_info["value_nano"]
    amount_real = value_nano / 1_000_000_000

    async with st.db_pool.acquire() as conn:
        exists = await conn.fetchval(
            "SELECT 1 FROM deposits WHERE tx_hash = $1 OR boc_hash = $1 OR boc_hash = $2",
            in_msg_hash, boc_hash
        )
        if exists:
            return web.json_response({"error": "Already credited"}, status=400)

    async with st.db_pool.acquire() as conn:
        try:
            await conn.execute(
                "INSERT INTO deposits (tx_hash, boc_hash, user_id, amount) VALUES ($1, $2, $3, $4)",
                in_msg_hash, boc_hash, user_id, amount_real
            )
        except Exception:
            return web.json_response({"error": "Already credited"}, status=400)

        try:
            await conn.execute(
                "UPDATE users SET total_deposited = total_deposited + $1 WHERE user_id = $2",
                amount_real, user_id
            )
        except Exception as e:
            logging.error(f"[DEPOSIT] total_deposited update failed: {e}")

        bonus_row = await conn.fetchrow(
            "SELECT deposit_bonus_pct FROM users WHERE user_id = $1", user_id
        )
        bonus_pct = float(bonus_row["deposit_bonus_pct"] or 0) if bonus_row else 0.0
        bonus_amount = round(amount_real * (bonus_pct / 100.0), 4) if bonus_pct > 0 else 0.0
        if bonus_pct > 0:
            await conn.execute(
                "UPDATE users SET deposit_bonus_pct = 0 WHERE user_id = $1", user_id
            )

    try:
        async with st.db_pool.acquire() as conn:
            referrer_id = await conn.fetchval(
                "SELECT referrer_id FROM users WHERE user_id = $1", user_id
            )
            if referrer_id and int(referrer_id) != int(user_id):
                ref_reward = round(amount_real * st.REF_PERCENT, 4)
                await conn.execute(
                    "UPDATE users SET ref_balance = ref_balance + $1 WHERE user_id = $2",
                    ref_reward, referrer_id
                )
                await conn.execute(
                    "INSERT INTO referral_earnings (referrer_id, referral_id, deposit_amount, reward_amount) VALUES ($1,$2,$3,$4)",
                    referrer_id, user_id, amount_real, ref_reward
                )
    except Exception as e:
        logging.error(f"[DEPOSIT] ref reward failed: {e}")

    # бонус из адвент-календаря: одноразовый, 24 часа, максимум 10 GRAM
    async with st.db_pool.acquire() as conn:
        adv_pct = await conn.fetchval(
            "WITH old AS (SELECT user_id, adv_bonus_pct FROM users WHERE user_id = $1 "
            "AND adv_bonus_until > now() AND adv_bonus_pct > 0 FOR UPDATE) "
            "UPDATE users u SET adv_bonus_pct = 0 FROM old WHERE u.user_id = old.user_id "
            "RETURNING old.adv_bonus_pct", user_id
        )
    if adv_pct:
        bonus_amount += round(min(amount_real * float(adv_pct) / 100.0, 10.0), 4)
        bonus_pct += float(adv_pct)

    credited = amount_real + bonus_amount
    new_bal = await db.update_balance(user_id, credited, is_demo=False)
    return web.json_response({
        "status": "success",
        "new_balance": new_bal,
        "amount": round(amount_real, 2),
        "bonus_pct": bonus_pct,
        "bonus_amount": round(bonus_amount, 2),
    })


# ===== WITHDRAW =====

async def api_withdraw(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    if not st.check_rate_limit(user_id, "withdraw", max_calls=5, window=60):
        return web.json_response({"error": "Слишком много запросов"}, status=429)

    if await db.has_restriction(user_id, "withdraw"):
        return web.json_response({"error": "Вывод средств временно заблокирован"}, status=403)

    data = await request.json()
    amount = float(data.get("amount", 0))
    wallet = data.get("wallet", "").strip()
    if amount < st.WITHDRAW_MIN:
        return web.json_response({"error": f"Минималка {st.WITHDRAW_MIN} GRAM"}, status=400)
    if not wallet:
        return web.json_response({"error": "Некорректный кошелек"}, status=400)

    async with st.db_pool.acquire() as conn:
        async with conn.transaction():
            user_row = await conn.fetchrow(
                "SELECT balance, wager_needed, level FROM users WHERE user_id = $1 FOR UPDATE",
                user_id
            )
            if not user_row:
                return web.json_response({"error": "Пользователь не найден"}, status=400)
            level = int(user_row["level"] or 1)
            if level < 2:
                return web.json_response(
                    {"error": "Вывод средств доступен со 2 уровня"}, status=400
                )
            balance = float(user_row["balance"] or 0)
            wager = float(user_row["wager_needed"] or 0)
            available = balance - wager
            if available < amount:
                if wager > 0:
                    return web.json_response({
                        "error": f"Доступно к выводу: {max(0, available):.2f} GRAM. Нужно отыграть ещё {wager:.2f} GRAM"
                    }, status=400)
                return web.json_response({"error": "Недостаточно средств"}, status=400)

            weekly_limit = (
                st.LEVEL2_WEEKLY_LIMIT if level == 2 else st.LEVEL3_WEEKLY_LIMIT
            )
            week_ago = datetime.now() - timedelta(days=7)
            try:
                used_week = await conn.fetchval("""
                    SELECT COALESCE(SUM(amount), 0) FROM withdrawals
                    WHERE user_id = $1 AND status = 'completed' AND created_at >= $2
                """, user_id, week_ago)
            except Exception:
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
            row_bal = await conn.fetchrow(
                "SELECT balance FROM users WHERE user_id = $1", user_id
            )
            new_bal = row_bal['balance']

    try:
        await st.bot.send_message(
            user_id,
            f"⏳ **Заявка на вывод создана**\nСумма: {amount} GRAM\nКошелек: `{wallet}`\n\nОжидайте решения модератора.",
            parse_mode="Markdown"
        )
    except Exception:
        pass

    username = user_data.get("username", "Unknown")

    from aiogram.utils.keyboard import InlineKeyboardBuilder
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Принять", callback_data=f"wd_approve_{withdraw_id}")
    builder.button(text="❌ Отклонить", callback_data=f"wd_reject_{withdraw_id}")
    try:
        await st.bot.send_message(
            st.ADMIN_TELEGRAM_ID,
            f"🚨 **Новая заявка на вывод #{withdraw_id}**\n"
            f"Игрок: @{username} (`{user_id}`)\n"
            f"Уровень: {level}\n"
            f"Сумма: **{amount} GRAM**\n"
            f"Кошелек: `{wallet}`",
            reply_markup=builder.as_markup(),
            parse_mode="Markdown"
        )
    except Exception:
        pass

    return web.json_response({
        "status": "success",
        "new_balance": new_bal,
        "withdraw_id": withdraw_id,
    })


# ===== REFERRALS =====

async def api_ref_info(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    async with st.db_pool.acquire() as conn:
        user = await conn.fetchrow(
            "SELECT ref_balance, wager_needed, balance FROM users WHERE user_id = $1",
            user_id
        )
        total = await conn.fetchval(
            "SELECT COALESCE(SUM(reward_amount), 0) FROM referral_earnings WHERE referrer_id = $1",
            user_id
        )
        count = await conn.fetchval(
            "SELECT COUNT(*) FROM users WHERE referrer_id = $1", user_id
        )
        refs = await conn.fetch("""
            SELECT u.user_id, u.first_name, u.photo_url,
                   COALESCE((SELECT SUM(reward_amount) FROM referral_earnings
                             WHERE referrer_id = $1 AND referral_id = u.user_id), 0) as earned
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
        "can_claim": ref_balance >= st.REF_MIN_CLAIM,
        "min_claim": st.REF_MIN_CLAIM,
        "referrals": [dict(r) for r in refs],
    })


async def api_ref_claim(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    async with st.db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT ref_balance FROM users WHERE user_id = $1 FOR UPDATE", user_id
        )
        if not row:
            return web.json_response({"error": "Пользователь не найден"}, status=400)
        amount = float(row["ref_balance"] or 0)
        if amount < st.REF_MIN_CLAIM:
            return web.json_response({
                "error": f"Минимум {st.REF_MIN_CLAIM} GRAM для вывода. Накоплено: {amount:.2f}"
            }, status=400)
        await conn.execute(
            "UPDATE users SET balance = balance + $1, wager_needed = wager_needed + $1, ref_balance = 0 WHERE user_id = $2",
            amount, user_id
        )
    new_bal = await db.update_balance(user_id, 0, is_demo=False)
    return web.json_response({
        "status": "success",
        "amount": amount,
        "new_balance": new_bal,
        "message": f"Зачислено {amount:.2f} GRAM. Отыграйте {amount:.2f} GRAM для вывода",
    })


# ===== DAILY BONUS =====

async def api_daily_info(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    today_msk = datetime.now(st.MSK_TZ).date()

    async with st.db_pool.acquire() as conn:
        already = await conn.fetchval(
            "SELECT 1 FROM daily_bonus_claims WHERE user_id = $1 AND claimed_date = $2",
            user_id, today_msk
        )
        monthly = await conn.fetchval(
            "SELECT COALESCE(SUM(amount), 0) FROM deposits WHERE user_id = $1 AND created_at >= NOW() - INTERVAL '30 days'",
            user_id
        )

    monthly_f = float(monthly or 0)
    qualified = monthly_f >= st.DAILY_MIN_MONTHLY_DEPOSIT
    can_claim = (not already) and qualified
    return web.json_response({
        "can_claim": can_claim,
        "already_claimed": bool(already),
        "qualified": qualified,
        "monthly_deposit": monthly_f,
        "min_monthly_deposit": st.DAILY_MIN_MONTHLY_DEPOSIT,
        "amount": st.DAILY_AMOUNT,
    })


async def api_daily_claim(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    today_msk = datetime.now(st.MSK_TZ).date()

    async with st.db_pool.acquire() as conn:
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
        if float(monthly or 0) < st.DAILY_MIN_MONTHLY_DEPOSIT:
            return web.json_response({
                "error": f"Нужно пополнить от {st.DAILY_MIN_MONTHLY_DEPOSIT} GRAM за последние 30 дней"
            }, status=400)
        try:
            await conn.execute(
                "INSERT INTO daily_bonus_claims (user_id, claimed_date, amount) VALUES ($1, $2, $3)",
                user_id, today_msk, st.DAILY_AMOUNT
            )
        except Exception:
            return web.json_response({"error": "Бонус уже получен сегодня"}, status=400)

    new_bal = await db.update_balance(user_id, st.DAILY_AMOUNT, is_demo=False)
    return web.json_response({
        "status": "success",
        "amount": st.DAILY_AMOUNT,
        "new_balance": new_bal,
    })


# ===== LEVEL =====

async def api_level_info(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    async with st.db_pool.acquire() as conn:
        user = await conn.fetchrow(
            "SELECT level, total_wagered, total_deposited, balance FROM users WHERE user_id = $1",
            user_id
        )
        if not user:
            return web.json_response({"error": "Пользователь не найден"}, status=400)

        try:
            refs_all = await conn.fetchval(
                "SELECT COUNT(*) FROM users WHERE referrer_id = $1", user_id
            )
        except Exception:
            refs_all = 0

        try:
            week_ago = datetime.now() - timedelta(days=7)
            used_week = await conn.fetchval("""
                SELECT COALESCE(SUM(amount), 0) FROM withdrawals
                WHERE user_id = $1 AND status = 'completed' AND created_at >= $2
            """, user_id, week_ago)
        except Exception:
            used_week = 0

    level = int(user["level"] or 1)
    total_wagered = float(user["total_wagered"] or 0)
    total_deposited = float(user["total_deposited"] or 0)
    balance = float(user["balance"] or 0)
    refs_all = int(refs_all or 0)
    used_week = float(used_week or 0)

    result = {
        "level": level,
        "total_wagered": total_wagered,
        "total_deposited": total_deposited,
        "balance": balance,
        "refs_all": refs_all,
        "cost": st.LEVEL_COST,
        "weekly_limit_used": used_week,
        "weekly_limit_max": st.LEVEL2_WEEKLY_LIMIT if level == 2 else (st.LEVEL3_WEEKLY_LIMIT if level == 3 else 0),
        "can_pay": balance >= st.LEVEL_COST,
    }

    if level == 1:
        result["next_level"] = 2
        result["req_deposit"] = st.LEVEL1_REQ_DEPOSIT
        result["req_wagered"] = st.LEVEL1_REQ_WAGERED
        result["can_upgrade"] = (
            total_deposited >= st.LEVEL1_REQ_DEPOSIT
            and total_wagered >= st.LEVEL1_REQ_WAGERED
        )
    elif level == 2:
        result["next_level"] = 3
        result["req_deposit"] = st.LEVEL2_REQ_DEPOSIT
        result["req_wagered"] = st.LEVEL2_REQ_WAGERED
        result["req_refs"] = st.LEVEL2_REQ_REFS
        result["can_upgrade"] = (
            total_deposited >= st.LEVEL2_REQ_DEPOSIT
            and total_wagered >= st.LEVEL2_REQ_WAGERED
            and refs_all >= st.LEVEL2_REQ_REFS
        )
    else:
        result["next_level"] = None
        result["can_upgrade"] = False

    return web.json_response(result)


async def api_level_upgrade(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    async with st.db_pool.acquire() as conn:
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
            refs_all = await conn.fetchval(
                "SELECT COUNT(*) FROM users WHERE referrer_id = $1", user_id
            )
        except Exception:
            refs_all = 0
        refs_all = int(refs_all or 0)

        ok = False
        if level == 1:
            ok = (
                total_deposited >= st.LEVEL1_REQ_DEPOSIT
                and total_wagered >= st.LEVEL1_REQ_WAGERED
            )
        elif level == 2:
            ok = (
                total_deposited >= st.LEVEL2_REQ_DEPOSIT
                and total_wagered >= st.LEVEL2_REQ_WAGERED
                and refs_all >= st.LEVEL2_REQ_REFS
            )

        if not ok:
            return web.json_response({"error": "Не выполнены условия для перехода"}, status=400)
        if balance < st.LEVEL_COST:
            return web.json_response({"error": f"Недостаточно средств (нужно {st.LEVEL_COST} GRAM)"}, status=400)

        new_level = level + 1
        await conn.execute(
            "UPDATE users SET level = $1, balance = balance - $2 WHERE user_id = $3",
            new_level, st.LEVEL_COST, user_id
        )

    return web.json_response({"status": "success", "new_level": new_level})


# ===== PROMO =====

async def api_promo_activate(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)
    code = str(data.get("code", "")).strip().upper()
    if not code:
        return web.json_response({"error": "Введите промокод"}, status=400)

    async with st.db_pool.acquire() as conn:
        promo = await conn.fetchrow("SELECT * FROM promo_codes WHERE code = $1", code)
        if not promo:
            return web.json_response({"error": "Промокод не найден"}, status=400)
        if not promo["is_active"]:
            return web.json_response({"error": "Промокод неактивен"}, status=400)
        if promo["expires_at"] and promo["expires_at"].timestamp() < time.time():
            return web.json_response({"error": "Промокод истёк"}, status=400)
        already = await conn.fetchval(
            "SELECT 1 FROM promo_activations WHERE code = $1 AND user_id = $2",
            code, user_id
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
            await conn.execute(
                "UPDATE promo_codes SET used_count = used_count - 1 WHERE code = $1", code
            )
            return web.json_response({"error": "Вы уже активировали этот промокод"}, status=400)

    if promo["type"] == "balance":
        amt = float(promo["amount"])
        new_bal = await db.update_balance(user_id, amt, is_demo=False)
        return web.json_response({
            "status": "success", "type": "balance",
            "amount": amt, "new_balance": new_bal,
            "message": f"Зачислено {amt} GRAM",
        })
    elif promo["type"] == "case_unlock":
        return web.json_response({
            "status": "success", "type": "case_unlock",
            "case_id": promo["case_id"] or "promo",
            "message": f"Кейс {promo['case_id'] or 'promo'} разблокирован",
        })
    else:
        pct = float(promo["bonus_pct"])
        async with st.db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE users SET deposit_bonus_pct = deposit_bonus_pct + $1 WHERE user_id = $2",
                pct, user_id
            )
        return web.json_response({
            "status": "success", "type": "deposit_bonus",
            "bonus_pct": pct,
            "message": f"Бонус +{pct}% на следующий депозит активирован",
        })


# ===== TASKS (USER) =====

async def api_tasks_list(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    async with st.db_pool.acquire() as conn:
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
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    try:
        data = await request.json()
        task_id = int(data.get("task_id", 0))
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)
    if task_id <= 0:
        return web.json_response({"error": "Invalid params"}, status=400)

    async with st.db_pool.acquire() as conn:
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
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    try:
        data = await request.json()
        task_id = int(data.get("task_id", 0))
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)
    if task_id <= 0:
        return web.json_response({"error": "Invalid params"}, status=400)

    async with st.db_pool.acquire() as conn:
        task = await conn.fetchrow(
            "SELECT id, reward, is_active, link FROM tasks WHERE id = $1", task_id
        )
        if not task:
            return web.json_response({"error": "Задание не найдено"}, status=400)
        if not task["is_active"]:
            return web.json_response({"error": "Задание неактивно"}, status=400)
        already = await conn.fetchval(
            "SELECT 1 FROM task_completions WHERE task_id = $1 AND user_id = $2",
            task_id, user_id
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
    new_bal = await db.update_balance(user_id, reward, is_demo=False)
    return web.json_response({"status": "success", "reward": reward, "new_balance": new_bal})


# ===== ADMIN TASKS =====

TASK_TYPES = ("simple", "link", "channel", "bot")


def _is_admin(user_data):
    return bool(user_data) and int(user_data.get("id", 0)) == int(st.ADMIN_TELEGRAM_ID)


def _validate_task_payload(data):
    """Возвращает (ok, error_text, clean_dict)."""
    if not isinstance(data, dict):
        return False, "Invalid params", None

    title = (data.get("title") or "").strip()
    if not title:
        return False, "title не может быть пустым", None

    description = (data.get("description") or "").strip()

    try:
        reward = float(data.get("reward", 0))
    except Exception:
        return False, "reward должен быть числом", None
    if reward <= 0:
        return False, "reward должен быть > 0", None

    task_type = str(data.get("task_type", "simple") or "simple").strip().lower()
    if task_type not in TASK_TYPES:
        return False, f"task_type должен быть одним из: {', '.join(TASK_TYPES)}", None

    link = data.get("link")
    if link is not None:
        link = str(link).strip()
        if link == "":
            link = None

    is_active = data.get("is_active", True)
    if isinstance(is_active, str):
        is_active = is_active.strip().lower() in ("1", "true", "yes", "on")
    is_active = bool(is_active)

    return True, None, {
        "title": title,
        "description": description,
        "reward": reward,
        "link": link,
        "task_type": task_type,
        "is_active": is_active,
    }


async def api_admin_tasks_list(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not _is_admin(user_data):
        return web.json_response({"error": "Forbidden"}, status=403)

    async with st.db_pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, title, description, reward, link, task_type, is_active, created_at
            FROM tasks
            ORDER BY id DESC
        """)

    out = []
    for r in rows:
        d = dict(r)
        d["created_at"] = r["created_at"].isoformat() if r["created_at"] else None
        out.append(d)
    return web.json_response({"tasks": out})


async def api_admin_tasks_create(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not _is_admin(user_data):
        return web.json_response({"error": "Forbidden"}, status=403)

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)

    ok, err, clean = _validate_task_payload(data)
    if not ok:
        return web.json_response({"error": err}, status=400)

    async with st.db_pool.acquire() as conn:
        row = await conn.fetchrow("""
            INSERT INTO tasks (title, description, reward, link, task_type, is_active)
            VALUES ($1, $2, $3, $4, $5, $6)
            RETURNING id, title, description, reward, link, task_type, is_active, created_at
        """, clean["title"], clean["description"], clean["reward"],
            clean["link"], clean["task_type"], clean["is_active"])

    d = dict(row)
    d["created_at"] = row["created_at"].isoformat() if row["created_at"] else None
    return web.json_response({"status": "success", "task": d})


async def api_admin_tasks_update(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not _is_admin(user_data):
        return web.json_response({"error": "Forbidden"}, status=403)

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)

    try:
        task_id = int(data.get("id", 0))
    except Exception:
        return web.json_response({"error": "Invalid params: id"}, status=400)
    if task_id <= 0:
        return web.json_response({"error": "Invalid params: id"}, status=400)

    ok, err, clean = _validate_task_payload(data)
    if not ok:
        return web.json_response({"error": err}, status=400)

    async with st.db_pool.acquire() as conn:
        exists = await conn.fetchval("SELECT 1 FROM tasks WHERE id = $1", task_id)
        if not exists:
            return web.json_response({"error": "Задание не найдено"}, status=404)

        row = await conn.fetchrow("""
            UPDATE tasks
            SET title = $2, description = $3, reward = $4,
                link = $5, task_type = $6, is_active = $7
            WHERE id = $1
            RETURNING id, title, description, reward, link, task_type, is_active, created_at
        """, task_id, clean["title"], clean["description"], clean["reward"],
            clean["link"], clean["task_type"], clean["is_active"])

    d = dict(row)
    d["created_at"] = row["created_at"].isoformat() if row["created_at"] else None
    return web.json_response({"status": "success", "task": d})


async def api_admin_tasks_toggle(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not _is_admin(user_data):
        return web.json_response({"error": "Forbidden"}, status=403)

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)

    try:
        task_id = int(data.get("id", 0))
    except Exception:
        return web.json_response({"error": "Invalid params: id"}, status=400)
    if task_id <= 0:
        return web.json_response({"error": "Invalid params: id"}, status=400)

    is_active = data.get("is_active", True)
    if isinstance(is_active, str):
        is_active = is_active.strip().lower() in ("1", "true", "yes", "on")
    is_active = bool(is_active)

    async with st.db_pool.acquire() as conn:
        row = await conn.fetchrow(
            "UPDATE tasks SET is_active = $2 WHERE id = $1 "
            "RETURNING id, title, description, reward, link, task_type, is_active, created_at",
            task_id, is_active
        )
        if not row:
            return web.json_response({"error": "Задание не найдено"}, status=404)

    d = dict(row)
    d["created_at"] = row["created_at"].isoformat() if row["created_at"] else None
    return web.json_response({"status": "success", "task": d})


async def api_admin_tasks_delete(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not _is_admin(user_data):
        return web.json_response({"error": "Forbidden"}, status=403)

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)

    try:
        task_id = int(data.get("id", 0))
    except Exception:
        return web.json_response({"error": "Invalid params: id"}, status=400)
    if task_id <= 0:
        return web.json_response({"error": "Invalid params: id"}, status=400)

    async with st.db_pool.acquire() as conn:
        exists = await conn.fetchval("SELECT 1 FROM tasks WHERE id = $1", task_id)
        if not exists:
            return web.json_response({"error": "Задание не найдено"}, status=404)

        await conn.execute("DELETE FROM task_clicks WHERE task_id = $1", task_id)
        await conn.execute("DELETE FROM task_completions WHERE task_id = $1", task_id)
        await conn.execute("DELETE FROM tasks WHERE id = $1", task_id)

    return web.json_response({"status": "success"})


# ===== CHECKS =====

async def api_checks_create(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    if not st.check_rate_limit(user_id, "check_create", max_calls=10, window=60):
        return web.json_response({"error": "Слишком много запросов"}, status=429)

    await db.save_user_profile(user_id, user_data)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)

    try:
        amount = float(data.get("amount", 0))
        activations = int(data.get("activations", 1))
    except Exception:
        return web.json_response({"error": "Некорректные параметры"}, status=400)

    if amount < st.CHECK_MIN:
        return web.json_response({"error": f"Минимум {st.CHECK_MIN} GRAM"}, status=400)
    if amount > st.CHECK_MAX:
        return web.json_response({"error": f"Максимум {st.CHECK_MAX} GRAM"}, status=400)
    if activations < 1 or activations > st.CHECK_MAX_ACTIVATIONS:
        return web.json_response(
            {"error": f"Активаций: от 1 до {st.CHECK_MAX_ACTIVATIONS}"}, status=400
        )

    total = round(amount * activations, 4)

    async with st.db_pool.acquire() as conn:
        async with conn.transaction():
            user = await conn.fetchrow(
                "SELECT balance, level FROM users WHERE user_id = $1 FOR UPDATE", user_id
            )
            if not user:
                return web.json_response({"error": "Пользователь не найден"}, status=400)
            if int(user['level'] or 1) < 2:
                return web.json_response({"error": "Чеки доступны со 2 уровня"}, status=400)
            if float(user['balance'] or 0) < total:
                return web.json_response({"error": "Недостаточно средств"}, status=400)

            result = await conn.execute(
                "UPDATE users SET balance = balance - $1 WHERE user_id = $2 AND balance >= $1",
                total, user_id
            )
            if result == "UPDATE 0":
                return web.json_response({"error": "Недостаточно средств"}, status=400)

            expires_at = datetime.now() + timedelta(hours=st.CHECK_TTL_HOURS)

            row = None
            for _ in range(5):
                token = secrets.token_urlsafe(10)
                try:
                    row = await conn.fetchrow("""
                        INSERT INTO checks (token, creator_id, amount_per_activation, total_activations,
                                            remaining_activations, total_amount, expires_at)
                        VALUES ($1, $2, $3, $4, $4, $5, $6) RETURNING id, token
                    """, token, user_id, amount, activations, total, expires_at)
                    break
                except asyncpg.exceptions.UniqueViolationError:
                    continue

            if not row:
                raise Exception("token generation failed")

            check_id = row['id']
            token = row['token']

    try:
        await st.bot.send_message(
            user_id,
            f"✅ Чек создан\n"
            f"Сумма: {amount} GRAM × {activations} активаций\n"
            f"Списано: {total:.2f} GRAM\n"
            f"Действует 24 часа",
            parse_mode="Markdown"
        )
    except Exception:
        pass

    return web.json_response({
        "status": "success",
        "id": check_id,
        "token": token,
        "amount": amount,
        "activations": activations,
        "total": total,
        "link": f"https://t.me/{st.BOT_USERNAME}?start=check_{token}",
    })


async def api_checks_list(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    async with st.db_pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, token, amount_per_activation, total_activations, remaining_activations,
                   total_amount, status, created_at, expires_at
            FROM checks WHERE creator_id = $1
            ORDER BY created_at DESC LIMIT 100
        """, user_id)

    result = []
    now = time.time()
    for r in rows:
        d = dict(r)
        d["created_at"] = r["created_at"].isoformat() if r["created_at"] else None
        d["expires_at"] = r["expires_at"].isoformat() if r["expires_at"] else None
        d["is_expired"] = bool(r["expires_at"] and r["expires_at"].timestamp() < now)
        d["link"] = f"https://t.me/{st.BOT_USERNAME}?start=check_{r['token']}"
        result.append(d)
    return web.json_response({"checks": result})


async def api_checks_cancel(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    try:
        data = await request.json()
        check_id = int(data.get("id", 0))
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)

    async with st.db_pool.acquire() as conn:
        async with conn.transaction():
            check = await conn.fetchrow(
                "SELECT * FROM checks WHERE id = $1 AND creator_id = $2 FOR UPDATE",
                check_id, user_id
            )
            if not check:
                return web.json_response({"error": "Чек не найден"}, status=400)
            if check['status'] != 'active':
                return web.json_response({"error": "Чек уже неактивен"}, status=400)
            remaining = int(check['remaining_activations'] or 0)
            if remaining <= 0:
                return web.json_response({"error": "Нет неиспользованных активаций"}, status=400)
            refund = round(remaining * float(check['amount_per_activation']), 4)

            await conn.execute(
                "UPDATE checks SET status = 'cancelled', cancelled_at = NOW() WHERE id = $1",
                check_id
            )
            await conn.execute(
                "UPDATE users SET balance = balance + $1 WHERE user_id = $2", refund, user_id
            )

    try:
        await st.bot.send_message(
            user_id,
            f"❌ Чек отменён.\nВозвращено: {refund:.2f} GRAM",
            parse_mode="Markdown"
        )
    except Exception:
        pass

    return web.json_response({"status": "success", "refunded": refund})


async def api_checks_info(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")
    try:
        data = await request.json()
        token = str(data.get("token", "")).strip()
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)

    if not token:
        return web.json_response({"error": "Введите код чека"}, status=400)

    async with st.db_pool.acquire() as conn:
        check = await conn.fetchrow("""
            SELECT c.*, u.first_name, u.photo_url, u.user_id as creator_uid
            FROM checks c JOIN users u ON u.user_id = c.creator_id
            WHERE c.token = $1
        """, token)
        if not check:
            return web.json_response({"error": "Чек не найден"}, status=400)

        already = await conn.fetchval(
            "SELECT 1 FROM check_activations WHERE check_id = $1 AND user_id = $2",
            check['id'], user_id
        )

    is_own = int(check['creator_uid']) == int(user_id)
    remaining = int(check['remaining_activations'] or 0)
    status = check['status']
    is_expired = check['expires_at'].timestamp() < time.time()

    can_activate = (
        status == 'active'
        and remaining > 0
        and not already
        and not is_own
        and not is_expired
    )

    reason = None
    if status == 'cancelled':
        reason = "Чек отменён создателем"
    elif status == 'expired':
        reason = "Чек истёк"
    elif status == 'exhausted':
        reason = "Все активации использованы"
    elif is_expired and status == 'active':
        reason = "Чек истёк"
    elif remaining <= 0:
        reason = "Все активации использованы"
    elif already:
        reason = "Вы уже активировали этот чек"
    elif is_own:
        reason = "Нельзя активировать свой чек"

    return web.json_response({
        "amount": float(check['amount_per_activation']),
        "total_activations": int(check['total_activations']),
        "remaining": remaining,
        "creator_name": check['first_name'],
        "creator_photo": check['photo_url'],
        "status": status,
        "is_expired": is_expired,
        "can_activate": can_activate,
        "reason": reason,
        "already_activated": bool(already),
        "is_own": is_own,
    })


async def api_checks_activate(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = user_data.get("id")

    if not st.check_rate_limit(user_id, "check_activate", max_calls=20, window=60):
        return web.json_response({"error": "Слишком много запросов"}, status=429)

    await db.save_user_profile(user_id, user_data)
    try:
        data = await request.json()
        token = str(data.get("token", "")).strip()
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)

    if not token:
        return web.json_response({"error": "Введите код чека"}, status=400)

    async with st.db_pool.acquire() as conn:
        async with conn.transaction():
            check = await conn.fetchrow(
                "SELECT * FROM checks WHERE token = $1 FOR UPDATE", token
            )
            if not check:
                return web.json_response({"error": "Чек не найден"}, status=400)
            if check['status'] != 'active':
                return web.json_response({"error": "Чек неактивен"}, status=400)
            if check['expires_at'].timestamp() < time.time():
                return web.json_response({"error": "Чек истёк"}, status=400)
            if int(check['creator_id']) == int(user_id):
                return web.json_response({"error": "Нельзя активировать свой чек"}, status=400)

            already = await conn.fetchval(
                "SELECT 1 FROM check_activations WHERE check_id = $1 AND user_id = $2",
                check['id'], user_id
            )
            if already:
                return web.json_response({"error": "Вы уже активировали этот чек"}, status=400)

            if int(check['remaining_activations'] or 0) <= 0:
                return web.json_response({"error": "Все активации использованы"}, status=400)

            upd = await conn.execute("""
                UPDATE checks
                SET remaining_activations = remaining_activations - 1,
                    status = CASE WHEN remaining_activations - 1 <= 0 THEN 'exhausted' ELSE status END
                WHERE id = $1 AND remaining_activations > 0 AND status = 'active'
            """, check['id'])
            if upd == "UPDATE 0":
                return web.json_response({"error": "Все активации использованы"}, status=400)

            try:
                await conn.execute(
                    "INSERT INTO check_activations (check_id, user_id, amount) VALUES ($1, $2, $3)",
                    check['id'], user_id, float(check['amount_per_activation'])
                )
            except Exception:
                return web.json_response({"error": "Вы уже активировали этот чек"}, status=400)

            amount = float(check['amount_per_activation'])
            await conn.execute(
                "UPDATE users SET balance = balance + $1 WHERE user_id = $2", amount, user_id
            )

            new_remaining = int(check['remaining_activations']) - 1

    try:
        await st.bot.send_message(
            user_id,
            f"✅ Вы активировали чек и получили **{amount:.2f} GRAM**",
            parse_mode="Markdown"
        )
    except Exception:
        pass

    try:
        uname = user_data.get('username')
        who = f"@{uname}" if uname else (user_data.get('first_name') or f"ID {user_id}")
        await st.bot.send_message(
            int(check['creator_id']),
            f"🎉 Ваш чек активирован!\n"
            f"Кто активировал: {who}\n"
            f"Осталось активаций: {new_remaining}",
            parse_mode="Markdown"
        )
    except Exception:
        pass

    return web.json_response({
        "status": "success",
        "amount": amount,
        "remaining": new_remaining,
    })