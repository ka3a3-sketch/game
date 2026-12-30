# --- START OF FILE app_db.py ---
"""
БД: init, users, balance, bets, settings, restrictions, валидация initData.
Использует app_state (db_pool, TOKEN, bot, кэш настроек).
"""
import time
import json
import hmac
import hashlib
import logging
from urllib.parse import unquote

import asyncpg

import app_state as st


async def _safe_migrate(conn, sql, name):
    try:
        await conn.execute(sql)
        logging.info(f"[MIGRATION] {name}: OK")
    except Exception as e:
        logging.error(f"[MIGRATION] {name}: FAILED - {e}")


async def init_db():
    try:
        st.db_pool = await asyncpg.create_pool(st.DATABASE_URL, min_size=1, max_size=10)
        logging.info("[DB] pool created")
    except Exception as e:
        logging.error(f"[DB] create_pool FAILED: {e}")
        return

    async with st.db_pool.acquire() as conn:
        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                balance DOUBLE PRECISION DEFAULT 0.0,
                demo_balance DOUBLE PRECISION DEFAULT 1000.0,
                referrer_id BIGINT
            )
        """, "CREATE users")

        for sql, name in [
            ("ALTER TABLE users ADD COLUMN IF NOT EXISTS deposit_bonus_pct DOUBLE PRECISION DEFAULT 0", "ADD users.deposit_bonus_pct"),
            ("ALTER TABLE users ADD COLUMN IF NOT EXISTS ref_balance DOUBLE PRECISION DEFAULT 0", "ADD users.ref_balance"),
            ("ALTER TABLE users ADD COLUMN IF NOT EXISTS wager_needed DOUBLE PRECISION DEFAULT 0", "ADD users.wager_needed"),
            ("ALTER TABLE users ADD COLUMN IF NOT EXISTS first_name TEXT", "ADD users.first_name"),
            ("ALTER TABLE users ADD COLUMN IF NOT EXISTS photo_url TEXT", "ADD users.photo_url"),
            ("ALTER TABLE users ADD COLUMN IF NOT EXISTS username TEXT", "ADD users.username"),
            ("ALTER TABLE users ADD COLUMN IF NOT EXISTS level INT DEFAULT 1", "ADD users.level"),
            ("ALTER TABLE users ADD COLUMN IF NOT EXISTS total_wagered DOUBLE PRECISION DEFAULT 0", "ADD users.total_wagered"),
            ("ALTER TABLE users ADD COLUMN IF NOT EXISTS total_deposited DOUBLE PRECISION DEFAULT 0", "ADD users.total_deposited"),
            ("ALTER TABLE users ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP", "ADD users.created_at"),
        ]:
            await _safe_migrate(conn, sql, name)

        await _safe_migrate(conn, "CREATE INDEX IF NOT EXISTS users_username_idx ON users(LOWER(username))", "INDEX users.username")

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

        await _safe_migrate(conn, "ALTER TABLE promo_codes ADD COLUMN IF NOT EXISTS case_id TEXT", "ADD promo_codes.case_id")
        await _safe_migrate(conn, "ALTER TABLE promo_codes ADD COLUMN IF NOT EXISTS req_deposit DOUBLE PRECISION DEFAULT 0", "ADD promo_codes.req_deposit")
        await _safe_migrate(conn, "ALTER TABLE promo_codes ADD COLUMN IF NOT EXISTS req_deposit_days INT DEFAULT 30", "ADD promo_codes.req_deposit_days")
        await _safe_migrate(conn, "ALTER TABLE promo_codes ADD COLUMN IF NOT EXISTS req_refs INT DEFAULT 0", "ADD promo_codes.req_refs")
        await _safe_migrate(conn, "ALTER TABLE promo_codes ADD COLUMN IF NOT EXISTS req_refs_days INT DEFAULT 30", "ADD promo_codes.req_refs_days")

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

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS checks (
                id SERIAL PRIMARY KEY,
                token TEXT UNIQUE NOT NULL,
                creator_id BIGINT NOT NULL,
                amount_per_activation DOUBLE PRECISION NOT NULL,
                total_activations INT NOT NULL,
                remaining_activations INT NOT NULL,
                total_amount DOUBLE PRECISION NOT NULL,
                status TEXT DEFAULT 'active',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP NOT NULL,
                cancelled_at TIMESTAMP
            )
        """, "CREATE checks")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS check_activations (
                id SERIAL PRIMARY KEY,
                check_id INT NOT NULL,
                user_id BIGINT NOT NULL,
                amount DOUBLE PRECISION NOT NULL,
                activated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(check_id, user_id)
            )
        """, "CREATE check_activations")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS dice_ladders (
                user_id BIGINT PRIMARY KEY,
                bet DOUBLE PRECISION NOT NULL,
                mult DOUBLE PRECISION NOT NULL,
                choice TEXT NOT NULL,
                safe_used BOOLEAN DEFAULT FALSE,
                round INT DEFAULT 0,
                is_demo BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """, "CREATE dice_ladders")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value JSONB,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """, "CREATE settings")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS user_restrictions (
                user_id BIGINT NOT NULL,
                restriction TEXT NOT NULL,
                until TIMESTAMP,
                reason TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, restriction)
            )
        """, "CREATE user_restrictions")

        await _safe_migrate(conn, "CREATE INDEX IF NOT EXISTS user_restrictions_until_idx ON user_restrictions(until)", "INDEX user_restrictions.until")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS case_openings (
                id SERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                case_id TEXT NOT NULL,
                case_name TEXT,
                prize_name TEXT,
                prize_price DOUBLE PRECISION,
                prize_type TEXT,
                gift_slug TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """, "CREATE case_openings")
        await _safe_migrate(conn, "CREATE INDEX IF NOT EXISTS case_openings_user_idx ON case_openings(user_id)", "INDEX case_openings.user_id")

        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS case_daily_opens (
                id SERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                case_id TEXT NOT NULL,
                opened_date DATE NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, case_id, opened_date)
            )
        """, "CREATE case_daily_opens")

        # ===== PVP games log =====
        await _safe_migrate(conn, """
            CREATE TABLE IF NOT EXISTS pvp_games (
                id SERIAL PRIMARY KEY,
                mode TEXT,
                bank DOUBLE PRECISION,
                winner_id BIGINT,
                payout DOUBLE PRECISION,
                players_json TEXT,
                seed BIGINT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """, "CREATE pvp_games")
        await _safe_migrate(conn,
            "CREATE INDEX IF NOT EXISTS pvp_games_created_idx ON pvp_games(created_at DESC)",
            "INDEX pvp_games.created_at")

    logging.info("[DB] init_db finished")


async def get_user(user_id):
    async with st.db_pool.acquire() as conn:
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
    async with st.db_pool.acquire() as conn:
        await conn.execute(f"UPDATE users SET {column} = {column} + $1 WHERE user_id = $2", amount, user_id)
        row = await conn.fetchrow(f"SELECT {column} FROM users WHERE user_id = $1", user_id)
        return row[0]


async def deduct_bet(user_id, bet, is_demo=False):
    new_bal = await update_balance(user_id, -bet, is_demo)
    if not is_demo:
        try:
            async with st.db_pool.acquire() as conn:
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
    username = user_data.get("username")
    if username:
        username = username.lower()
    if first_name or photo_url or username:
        try:
            async with st.db_pool.acquire() as conn:
                await conn.execute(
                    "UPDATE users SET first_name = COALESCE($1, first_name), photo_url = COALESCE($2, photo_url), username = COALESCE($3, username) WHERE user_id = $4",
                    first_name, photo_url, username, user_id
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

        auth_date = int(parsed_data.get("auth_date", 0))
        if auth_date == 0 or time.time() - auth_date > 86400:
            return None

        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed_data.items()))
        secret_key = hmac.new(b"WebAppData", st.TOKEN.encode(), hashlib.sha256).digest()
        hash_calculated = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        if hash_calculated == hash_received:
            return json.loads(parsed_data.get("user", "{}"))
        return None
    except Exception:
        return None


async def resolve_user(target: str):
    if target is None:
        return None
    t = str(target).strip()
    if not t:
        return None
    if t.isdigit():
        return int(t)
    uname = t[1:] if t.startswith("@") else t
    uname = uname.lower()
    if not uname:
        return None
    try:
        async with st.db_pool.acquire() as conn:
            uid = await conn.fetchval(
                "SELECT user_id FROM users WHERE LOWER(username) = $1 LIMIT 1", uname
            )
        if uid:
            return int(uid)
    except Exception as e:
        logging.error(f"[resolve_user] DB error: {e}")
    try:
        chat = await st.bot.get_chat("@" + uname)
        return int(chat.id)
    except Exception:
        return None


async def get_settings():
    if time.time() - st._settings_cache["ts"] < 10:
        return st._settings_cache["data"]
    try:
        async with st.db_pool.acquire() as conn:
            rows = await conn.fetch("SELECT key, value FROM settings")
        data = {}
        for r in rows:
            v = r["value"]
            if isinstance(v, str):
                try:
                    v = json.loads(v)
                except Exception:
                    pass
            data[r["key"]] = v
        st._settings_cache = {"ts": time.time(), "data": data}
        return data
    except Exception:
        return st._settings_cache["data"]


async def set_setting(key, value):
    try:
        async with st.db_pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO settings (key, value, updated_at) VALUES ($1, $2, NOW())
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
            """, key, value)
        st._settings_cache["ts"] = 0
        return True
    except Exception as e:
        logging.error(f"[SETTINGS] set failed: {e}")
        return False


async def is_maintenance():
    s = await get_settings()
    return bool(s.get("maintenance", False))


async def is_withdraw_disabled():
    s = await get_settings()
    return bool(s.get("withdraw_disabled", False))


async def is_game_disabled(game_name):
    s = await get_settings()
    g = s.get("games_disabled", {})
    if isinstance(g, dict):
        return bool(g.get(game_name, False))
    return False


async def get_user_restrictions(user_id):
    try:
        async with st.db_pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT restriction FROM user_restrictions
                WHERE user_id = $1 AND (until IS NULL OR until > NOW())
            """, user_id)
        return set(r["restriction"] for r in rows)
    except Exception:
        return set()


async def has_restriction(user_id, restriction):
    if await is_maintenance():
        return True
    if restriction == "withdraw" and await is_withdraw_disabled():
        return True
    if restriction in ("mines", "upgrade", "crash", "dice", "escape",
                       "reis", "plinko", "cow", "cases", "pvp", "games"):
        if restriction == "games":
            for g in ("mines", "upgrade", "crash", "dice", "escape",
                      "reis", "plinko", "cow", "cases", "pvp"):
                if await is_game_disabled(g):
                    return True
            restr = await get_user_restrictions(user_id)
            return "games" in restr
        if await is_game_disabled(restriction):
            return True
        restr = await get_user_restrictions(user_id)
        return restriction in restr or "games" in restr
    restr = await get_user_restrictions(user_id)
    return restriction in restr