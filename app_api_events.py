"""Адвент-календарь и розыгрыши."""
import asyncio
import logging
import re
import secrets
from datetime import date, datetime, timedelta, timezone

from aiohttp import web

import app_state as st
import app_db as db

rng = secrets.SystemRandom()
FEE = 0.05
PAID_MIN_DEPOSIT = 0.5


async def init_events():
    async with st.db_pool.acquire() as c:
        await c.execute("""
        ALTER TABLE users ADD COLUMN IF NOT EXISTS adv_bonus_pct DOUBLE PRECISION DEFAULT 0;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS adv_bonus_until TIMESTAMPTZ;
        CREATE TABLE IF NOT EXISTS advent_opens(user_id BIGINT, day INT, paid BOOLEAN,
            kind TEXT, value DOUBLE PRECISION, PRIMARY KEY(user_id, day, paid));
        CREATE TABLE IF NOT EXISTS raffles(id SERIAL PRIMARY KEY, owner_id BIGINT, owner_name TEXT,
            channels TEXT[], price DOUBLE PRECISION, ends_at TIMESTAMPTZ, finished BOOLEAN DEFAULT FALSE);
        CREATE TABLE IF NOT EXISTS raffle_prizes(raffle_id INT, place INT, amount DOUBLE PRECISION,
            name TEXT, slug TEXT, gift_price DOUBLE PRECISION, winner_id BIGINT, PRIMARY KEY(raffle_id, place));
        CREATE TABLE IF NOT EXISTS raffle_entries(raffle_id INT, user_id BIGINT, name TEXT,
            PRIMARY KEY(raffle_id, user_id));
        """)


def err(text, status=400):
    return web.json_response({"error": text}, status=status)


def auth(handler):
    async def wrapped(request):
        user = db.validate_telegram_data(request.headers.get("Authorization", ""))
        if not user:
            return err("Unauthorized", 401)
        uid = int(user["id"])
        if not st.check_rate_limit(uid, handler.__name__, max_calls=40, window=60):
            return err("Слишком много запросов", 429)
        await db.get_user(uid)
        await db.save_user_profile(uid, user)
        try:
            data = await request.json() if request.can_read_body else {}
            return await handler(uid, user, data)
        except (ValueError, TypeError, KeyError):
            return err("Invalid params")
    return wrapped


# ===== АДВЕНТ =====
def today():
    d = datetime.now(st.MSK_TZ).date()
    return d.day if date(2027, 1, 1) <= d <= date(2027, 1, 7) else 0


async def deposited_today(c, uid):
    # created_at в БД хранится в UTC, день считаем по МСК
    return float(await c.fetchval(
        "SELECT COALESCE(SUM(amount),0) FROM deposits WHERE user_id=$1 "
        "AND (created_at + interval '3 hours')::date=$2", uid, datetime.now(st.MSK_TZ).date()))


@auth
async def advent_status(uid, user, data):
    out = {"today": today(), "free": {}, "paid": {}}
    async with st.db_pool.acquire() as c:
        for r in await c.fetch("SELECT * FROM advent_opens WHERE user_id=$1", uid):
            out["paid" if r["paid"] else "free"][str(r["day"])] = {"type": r["kind"], "value": r["value"]}
        out["deposited_today"] = await deposited_today(c, uid)
    return web.json_response(out)


@auth
async def advent_open(uid, user, data):
    day, paid = int(data["day"]), bool(data.get("paid"))
    if not day or day != today():
        return err("Этот подарок сейчас недоступен")
    kind, value = "pct", rng.randint(10, 100)
    if paid:
        kind, value = rng.choices(
            [("none", 0), ("pct", 10), ("pct", 25), ("pct", 50),
             ("gram", .05), ("gram", .1), ("gram", .2), ("gram", .3)],
            weights=[10, 25, 14, 6, 20, 15, 7, 3])[0]
    async with st.db_pool.acquire() as c:
        async with c.transaction():
            if paid and await deposited_today(c, uid) < PAID_MIN_DEPOSIT - 1e-9:
                return err("Сначала пополните от 0.5 TON сегодня")
            new = await c.fetchval(
                "INSERT INTO advent_opens VALUES($1,$2,$3,$4,$5) ON CONFLICT DO NOTHING RETURNING day",
                uid, day, paid, kind, float(value))
            if new is None:
                return err("Подарок уже открыт")
            if kind == "gram":
                await c.execute("UPDATE users SET balance=balance+$1, wager_needed=COALESCE(wager_needed,0)+$1 "
                                "WHERE user_id=$2", value, uid)
            elif kind == "pct":
                # действует больший из активных бонусов
                await c.execute(
                    "UPDATE users SET adv_bonus_pct=$1, adv_bonus_until=now()+interval '24 hours' "
                    "WHERE user_id=$2 AND (adv_bonus_until IS NULL OR adv_bonus_until<now() "
                    "OR COALESCE(adv_bonus_pct,0)<=$1)", float(value), uid)
    return web.json_response({"prize": {"type": kind, "value": value}})


# ===== РОЗЫГРЫШИ =====
async def member_status(channel, uid):
    try:
        m = await st.bot.get_chat_member(channel, uid)
    except Exception as e:
        logging.warning(f"[RAFFLE] get_chat_member {channel}: {e}")
        return None
    if m.status == "restricted" and not m.is_member:
        return "left"
    return str(getattr(m.status, "value", m.status))


async def subscribed(channels, uid):
    for ch in channels:
        if await member_status(ch, uid) not in ("creator", "administrator", "member", "restricted"):
            return False
    return True


@auth
async def raffle_create(uid, user, data):
    channels = list(dict.fromkeys(str(x) for x in data["channels"]))
    grams = [round(float(x), 2) for x in data.get("grams", [])]
    nfts = list({int(x) for x in data.get("nft_uids", [])})
    price, days = float(data.get("price", 0)), int(data["days"])
    if not 1 <= len(channels) <= 5 or not all(re.fullmatch(r"@\w{4,32}", c) for c in channels):
        return err("Укажите от 1 до 5 каналов в виде @name")
    if not 1 <= len(grams) + len(nfts) <= 15 or not all(0.01 <= g <= 100000 for g in grams):
        return err("Нужно от 1 до 15 призов")
    if not (price == 0 or 0.1 <= price <= 0.3) or not 1 <= days <= 30:
        return err("Неверная цена участия или срок")
    me = (await st.bot.me()).id
    for ch in channels:
        if await member_status(ch, me) != "administrator":
            return err(f"Добавьте бота админом в {ch}")
    if await member_status(channels[0], uid) not in ("creator", "administrator"):
        return err("Первый канал должен быть вашим (вы админ)")

    total = round(sum(grams), 2)
    async with st.db_pool.acquire() as c:
        async with c.transaction():
            bal = await c.fetchval("SELECT balance FROM users WHERE user_id=$1 FOR UPDATE", uid)
            if float(bal or 0) < total:
                return err("Недостаточно средств")
            gifts = await c.fetch(
                "SELECT * FROM user_gifts WHERE id=ANY($1::int[]) AND user_id=$2 AND NOT is_demo FOR UPDATE",
                nfts, uid)
            if len(gifts) != len(nfts):
                return err("NFT не найден в инвентаре")
            await c.execute("UPDATE users SET balance=balance-$1 WHERE user_id=$2", total, uid)
            await c.execute("DELETE FROM user_gifts WHERE id=ANY($1::int[])", nfts)
            rid = await c.fetchval(
                "INSERT INTO raffles(owner_id,owner_name,channels,price,ends_at) VALUES($1,$2,$3,$4,$5) RETURNING id",
                uid, user.get("first_name", "Игрок"), channels, price,
                datetime.now(timezone.utc) + timedelta(days=days))
            rows = [(g, f"{g} GRAM", None, None, False, None) for g in grams]
            rows += [(0.0, g["gift_name"], g["gift_slug"], g["gift_price"], g["is_deposit"], g["nft_name"]) for g in gifts]
            await c.executemany(
                "INSERT INTO raffle_prizes(raffle_id,place,amount,name,slug,gift_price,is_deposit,nft_name) "
                "VALUES($1,$2,$3,$4,$5,$6,$7,$8)",
                [(rid, i + 1, *row) for i, row in enumerate(rows)])
    return web.json_response({"status": "success"})


@auth
async def raffle_join(uid, user, data):
    rid = int(data["id"])
    async with st.db_pool.acquire() as c:
        r = await c.fetchrow("SELECT * FROM raffles WHERE id=$1", rid)
    if not r or r["finished"] or r["ends_at"] <= datetime.now(timezone.utc):
        return err("Розыгрыш завершён")
    if r["price"] and await db.has_restriction(uid, "games"):
        return err("Игры временно заблокированы", 403)
    if not await subscribed(r["channels"], uid):
        return err("Подпишитесь на все каналы розыгрыша")
    price = r["price"]
    async with st.db_pool.acquire() as c:
        async with c.transaction():
            open_ = await c.fetchval(
                "SELECT 1 FROM raffles WHERE id=$1 AND NOT finished AND ends_at>now() FOR UPDATE", rid)
            if not open_:
                return err("Розыгрыш завершён")
            bal = await c.fetchval("SELECT balance FROM users WHERE user_id=$1 FOR UPDATE", uid)
            if float(bal or 0) < price:
                return err("Недостаточно средств")
            new = await c.fetchval(
                "INSERT INTO raffle_entries VALUES($1,$2,$3) ON CONFLICT DO NOTHING RETURNING user_id",
                rid, uid, user.get("first_name", "Игрок"))
            if new is None:
                return err("Вы уже участвуете")
            if price:
                await c.execute(
                    "UPDATE users SET balance=balance-$1, total_wagered=COALESCE(total_wagered,0)+$1, "
                    "wager_needed=GREATEST(COALESCE(wager_needed,0)-$1,0) WHERE user_id=$2", price, uid)
                await c.execute("UPDATE users SET balance=balance+$1 WHERE user_id=$2",
                                round(price - FEE, 4), r["owner_id"])
    return web.json_response({"status": "success"})


@auth
async def raffle_list(uid, user, data):
    out = []
    async with st.db_pool.acquire() as c:
        for r in await c.fetch("SELECT * FROM raffles ORDER BY finished, id DESC LIMIT 30"):
            entries = await c.fetch("SELECT * FROM raffle_entries WHERE raffle_id=$1 ORDER BY user_id", r["id"])
            prizes = await c.fetch("SELECT * FROM raffle_prizes WHERE raffle_id=$1 ORDER BY place", r["id"])
            names = {e["user_id"]: e["name"] for e in entries}
            out.append({
                "id": r["id"], "owner_name": r["owner_name"], "channels": r["channels"], "price": r["price"],
                "official": r["owner_id"] == st.ADMIN_TELEGRAM_ID, "mine": r["owner_id"] == uid,
                "joined": uid in names, "participants": list(names.values()),
                "prizes": [{"name": p["name"]} for p in prizes],
                "winners": [names[p["winner_id"]] for p in prizes if p["winner_id"] in names],
                "ends_at": int(r["ends_at"].timestamp() * 1000), "finished": r["finished"],
            })
    return web.json_response({"raffles": out})


async def finish_raffle(r):
    async with st.db_pool.acquire() as c:
        ids = [e["user_id"] for e in await c.fetch("SELECT user_id FROM raffle_entries WHERE raffle_id=$1", r["id"])]
        count = await c.fetchval("SELECT COUNT(*) FROM raffle_prizes WHERE raffle_id=$1", r["id"])
    rng.shuffle(ids)
    # если создатель убрал бота из канала, этот канал не проверяем (иначе он вернул бы себе призы)
    me = (await st.bot.me()).id
    channels = [ch for ch in r["channels"] if await member_status(ch, me) == "administrator"]
    winners = []
    for uid in ids:  # отписавшиеся не выигрывают
        if len(winners) >= count:
            break
        if await subscribed(channels, uid):
            winners.append(uid)
        await asyncio.sleep(0.05)
    async with st.db_pool.acquire() as c:
        async with c.transaction():
            done = await c.fetchval(
                "UPDATE raffles SET finished=TRUE WHERE id=$1 AND NOT finished RETURNING id", r["id"])
            if not done:
                return
            prizes = await c.fetch("SELECT * FROM raffle_prizes WHERE raffle_id=$1 ORDER BY place", r["id"])
            for i, p in enumerate(prizes):
                winner = winners[i] if i < len(winners) else None
                to = winner or r["owner_id"]  # неразыгранное возвращается создателю
                if p["slug"]:
                    await c.execute(
                        "INSERT INTO user_gifts(user_id,gift_slug,gift_name,gift_price,is_demo,is_deposit,nft_name) "
                        "VALUES($1,$2,$3,$4,FALSE,$5,$6)", to, p["slug"], p["name"], p["gift_price"],
                        p["is_deposit"], p["nft_name"])
                else:
                    await c.execute("UPDATE users SET balance=balance+$1 WHERE user_id=$2", p["amount"], to)
                await c.execute("UPDATE raffle_prizes SET winner_id=$1 WHERE raffle_id=$2 AND place=$3",
                                winner, r["id"], p["place"])
    for i, uid in enumerate(winners):
        try:
            await st.bot.send_message(uid, f"🎉 Вы заняли {i + 1} место в розыгрыше: {prizes[i]['name']}")
        except Exception:
            pass


async def raffle_loop():
    while True:
        try:
            async with st.db_pool.acquire() as c:
                due = await c.fetch("SELECT * FROM raffles WHERE NOT finished AND ends_at<=now()")
            for r in due:
                await finish_raffle(r)
        except Exception as e:
            logging.error(f"[RAFFLE] loop: {e}", exc_info=True)
        await asyncio.sleep(30)


def setup(r):
    r.add_get("/api/advent/status", advent_status)
    r.add_post("/api/advent/open", advent_open)
    r.add_get("/api/raffle/list", raffle_list)
    r.add_post("/api/raffle/create", raffle_create)
    r.add_post("/api/raffle/join", raffle_join)
