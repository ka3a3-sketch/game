"""NFT-депозиты через релеера, вывод NFT, лидерборды, привязка рефералов."""
import asyncio, json, logging, os, re
from datetime import datetime, timedelta, timezone

import aiohttp
from aiohttp import web
from aiogram.types import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb

import app_state as st
import app_db as db
import app_prices as prices
from app_api_events import auth, err

RELAYER_ID = int(os.environ.get("RELAYER_ID", "0"))
FEE_EMOJI = ("🧸", "💝")
METRICS = {"deposit": "депозиту", "turnover": "обороту", "refs": "рефералам"}


async def init_extra():
    async with st.db_pool.acquire() as c:
        await c.execute("""
        ALTER TABLE user_gifts ADD COLUMN IF NOT EXISTS is_deposit BOOLEAN DEFAULT FALSE;
        ALTER TABLE user_gifts ADD COLUMN IF NOT EXISTS nft_name TEXT;
        ALTER TABLE raffle_prizes ADD COLUMN IF NOT EXISTS is_deposit BOOLEAN DEFAULT FALSE;
        ALTER TABLE raffle_prizes ADD COLUMN IF NOT EXISTS nft_name TEXT;
        UPDATE users SET ref_balance=0 WHERE ref_balance IS NULL;
        CREATE TABLE IF NOT EXISTS dep_fees(key TEXT PRIMARY KEY, user_id BIGINT, used BOOLEAN DEFAULT FALSE);
        CREATE TABLE IF NOT EXISTS nft_deps(id SERIAL PRIMARY KEY, key TEXT UNIQUE, user_id BIGINT,
            slug TEXT, name TEXT, nft_name TEXT, price DOUBLE PRECISION, status TEXT DEFAULT 'wait');
        CREATE TABLE IF NOT EXISTS nft_withdrawals(id SERIAL PRIMARY KEY, user_id BIGINT, slug TEXT, name TEXT,
            nft_name TEXT, price DOUBLE PRECISION, status TEXT DEFAULT 'pending');
        CREATE TABLE IF NOT EXISTS lb(id SERIAL PRIMARY KEY, metric TEXT, ends_at TIMESTAMPTZ,
            prizes DOUBLE PRECISION[], result TEXT);
        CREATE TABLE IF NOT EXISTS lb_base(lb_id INT, user_id BIGINT, value DOUBLE PRECISION, PRIMARY KEY(lb_id,user_id));
        """)


async def say(chat, text, **kw):
    try:
        await st.bot.send_message(chat, text, **kw)
    except Exception as e:
        logging.warning(f"[EXTRA] send {chat}: {e}")


# ===== NFT ДЕПОЗИТ =====
async def settle(uid):
    done = []
    async with st.db_pool.acquire() as c:
        async with c.transaction():
            await c.execute("SELECT pg_advisory_xact_lock($1)", uid)
            for n in await c.fetch("SELECT * FROM nft_deps WHERE user_id=$1 AND status='wait' "
                                   "AND price IS NOT NULL ORDER BY id", uid):
                fees = await c.fetch("SELECT key FROM dep_fees WHERE user_id=$1 AND NOT used LIMIT 2", uid)
                if len(fees) < 2:
                    break
                await c.execute("UPDATE dep_fees SET used=TRUE WHERE key=ANY($1::text[])", [f["key"] for f in fees])
                await c.execute("INSERT INTO user_gifts(user_id,gift_slug,gift_name,gift_price,is_demo,is_deposit,nft_name) "
                                "VALUES($1,$2,$3,$4,FALSE,TRUE,$5)", uid, n["slug"], n["name"], n["price"], n["nft_name"])
                await c.execute("UPDATE nft_deps SET status='done' WHERE id=$1", n["id"])
                done.append(n)
    for n in done:
        await say(uid, f"✅ {n['name']} зачислен в инвентарь")
        await say(st.ADMIN_TELEGRAM_ID, f"📥 NFT-депозит от {uid}: t.me/nft/{n['nft_name']}, оценка {n['price']} GRAM")


@st.dp.business_message()
async def on_relayer_message(m):
    u = m.from_user
    if not (m.gift or m.unique_gift) or not u or u.is_bot:
        return
    conn = await st.bot.get_business_connection(m.business_connection_id)
    # только аккаунт релеера, только входящие личные сообщения, без пересылок
    if conn.user.id != RELAYER_ID or u.id == RELAYER_ID or m.chat.id != u.id or m.forward_origin:
        return
    key = f"{m.chat.id}:{m.message_id}"
    await db.get_user(u.id)
    await db.save_user_profile(u.id, {"first_name": u.first_name, "username": u.username})
    if m.gift:
        g = m.gift.gift
        if g.star_count != 15 or not any(e in (g.sticker.emoji or "") for e in FEE_EMOJI):
            return
        async with st.db_pool.acquire() as c:
            await c.execute("INSERT INTO dep_fees(key,user_id) VALUES($1,$2) ON CONFLICT DO NOTHING", key, u.id)
    else:
        if str(m.unique_gift.origin) not in ("transfer", "resale", "offer"):
            return
        ug = m.unique_gift.gift
        slug = re.sub(r"[^a-z0-9]", "", ug.base_name.lower())
        async with st.db_pool.acquire() as c:
            price = await c.fetchval("SELECT price FROM gift_prices WHERE slug=$1", slug)
        if not price:
            async with aiohttp.ClientSession() as s:
                price = await prices.fetch_fragment_price(s, slug)
        async with st.db_pool.acquire() as c:
            nid = await c.fetchval("INSERT INTO nft_deps(key,user_id,slug,name,nft_name,price) VALUES($1,$2,$3,$4,$5,$6) "
                                   "ON CONFLICT DO NOTHING RETURNING id", key, u.id, slug, ug.base_name, ug.name, price or None)
        if nid and not price:
            await say(st.ADMIN_TELEGRAM_ID, f"Нет цены для {ug.name}. Отправьте: /nft_price {nid} ЦЕНА")
        if nid:
            await say(u.id, "NFT получен. Для зачисления нужны 2 мишки или 2 сердечка по 15 ⭐")
    await settle(u.id)


# ===== ВЫВОД NFT =====
@auth
async def nft_list(uid, user, data):
    async with st.db_pool.acquire() as c:
        rows = await c.fetch("SELECT id,gift_name,gift_price FROM user_gifts WHERE user_id=$1 AND is_deposit AND NOT is_demo", uid)
    return web.json_response({"items": [dict(r) for r in rows]})


@auth
async def nft_withdraw(uid, user, data):
    if await db.has_restriction(uid, "withdraw"):
        return err("Вывод временно заблокирован", 403)
    async with st.db_pool.acquire() as c:
        async with c.transaction():
            g = await c.fetchrow("DELETE FROM user_gifts WHERE id=$1 AND user_id=$2 AND is_deposit AND NOT is_demo "
                                 "RETURNING *", int(data["id"]), uid)
            if not g:
                return err("NFT не найден")
            wid = await c.fetchval("INSERT INTO nft_withdrawals(user_id,slug,name,nft_name,price) VALUES($1,$2,$3,$4,$5) "
                                   "RETURNING id", uid, g["gift_slug"], g["gift_name"], g["nft_name"], g["gift_price"])
    await say(st.ADMIN_TELEGRAM_ID,
              f"📤 Вывод NFT #{wid}\nИгрок: {uid} @{user.get('username', '')}\nt.me/nft/{g['nft_name']}\n"
              "Сначала отправьте NFT, потом нажмите «Отправил».",
              reply_markup=Kb(inline_keyboard=[[Btn(text="✅ Отправил", callback_data=f"nftw:ok:{wid}"),
                                                Btn(text="❌ Отклонить", callback_data=f"nftw:no:{wid}")]]))
    return web.json_response({"status": "success"})


async def on_callback(handler, cb, data):
    if not (cb.data or "").startswith("nftw:"):
        return await handler(cb, data)
    if cb.from_user.id != st.ADMIN_TELEGRAM_ID:
        return await cb.answer("Нет доступа")
    _, act, wid = cb.data.split(":")
    async with st.db_pool.acquire() as c:
        async with c.transaction():
            w = await c.fetchrow("UPDATE nft_withdrawals SET status=$1 WHERE id=$2 AND status='pending' RETURNING *",
                                 "completed" if act == "ok" else "rejected", int(wid))
            if w and act == "no":
                await c.execute("INSERT INTO user_gifts(user_id,gift_slug,gift_name,gift_price,is_demo,is_deposit,nft_name) "
                                "VALUES($1,$2,$3,$4,FALSE,TRUE,$5)",
                                w["user_id"], w["slug"], w["name"], w["price"], w["nft_name"])
    if w:
        await say(w["user_id"], f"{w['name']}: " + ("NFT отправлен ✅" if act == "ok" else "вывод отклонён, NFT возвращён"))
        await cb.message.edit_reply_markup(reply_markup=None)
    await cb.answer("Готово" if w else "Уже обработано")


# ===== ЛИДЕРБОРДЫ =====
async def totals(c, metric):
    q = {"deposit": "SELECT user_id u, SUM(v) s FROM (SELECT user_id, amount v FROM deposits UNION ALL "
                    "SELECT user_id, price FROM nft_deps WHERE status='done') t GROUP BY 1",
         "turnover": "SELECT user_id u, COALESCE(total_wagered,0) s FROM users",
         "refs": "SELECT referrer_id u, COUNT(*) s FROM users WHERE referrer_id IS NOT NULL GROUP BY 1"}[metric]
    return {r["u"]: float(r["s"] or 0) for r in await c.fetch(q)}


async def ranking(c, b):
    base = {r["user_id"]: r["value"] for r in await c.fetch("SELECT * FROM lb_base WHERE lb_id=$1", b["id"])}
    scores = [(u, round(v - base.get(u, 0), 2)) for u, v in (await totals(c, b["metric"])).items()]
    return sorted([x for x in scores if x[1] > 0], key=lambda x: (-x[1], x[0]))


async def board_json(c, b, uid=None):
    rank = await ranking(c, b)
    ids = [u for u, _ in rank[:20]]
    info = {r["user_id"]: r for r in await c.fetch(
        "SELECT user_id,first_name,photo_url FROM users WHERE user_id=ANY($1::bigint[])", ids)}
    top = [{"name": info[u]["first_name"] or "Игрок", "photo": info[u]["photo_url"], "score": s, "me": u == uid}
           for u, s in rank[:20] if u in info]
    me = next(({"place": i + 1, "score": s} for i, (u, s) in enumerate(rank) if u == uid), None)
    return {"top": top, "me": me}


@auth
async def leaders(uid, user, data):
    out = []
    async with st.db_pool.acquire() as c:
        for b in await c.fetch("SELECT * FROM lb ORDER BY (result IS NOT NULL), id DESC LIMIT 6"):
            body = json.loads(b["result"]) if b["result"] else await board_json(c, b, uid)
            out.append({"id": b["id"], "metric": b["metric"], "prizes": list(b["prizes"]),
                        "ends_at": int(b["ends_at"].timestamp() * 1000), "finished": bool(b["result"]), **body})
    return web.json_response({"boards": out})


async def finish(c, lb_id):
    async with c.transaction():
        b = await c.fetchrow("SELECT * FROM lb WHERE id=$1 AND result IS NULL FOR UPDATE", lb_id)
        if not b:
            return False
        rank = await ranking(c, b)
        for (u, _), prize in zip(rank, b["prizes"]):
            await c.execute("UPDATE users SET balance=balance+$1, wager_needed=COALESCE(wager_needed,0)+$1 "
                            "WHERE user_id=$2", prize, u)
        body = await board_json(c, b)
        await c.execute("UPDATE lb SET result=$1, ends_at=LEAST(ends_at,now()) WHERE id=$2", json.dumps(body), lb_id)
    return True


async def lb_loop():
    while True:
        try:
            async with st.db_pool.acquire() as c:
                for r in await c.fetch("SELECT id FROM lb WHERE result IS NULL AND ends_at<=now()"):
                    await finish(c, r["id"])
        except Exception as e:
            logging.error(f"[LB] {e}", exc_info=True)
        await asyncio.sleep(60)


# ===== КОМАНДЫ И РЕФЕРАЛЫ =====
async def bind_ref(m, ref):
    uid = m.from_user.id
    if ref == uid:
        return
    await db.get_user(uid)
    async with st.db_pool.acquire() as c:
        await c.execute(
            "UPDATE users SET referrer_id=$1 WHERE user_id=$2 AND referrer_id IS NULL "
            "AND EXISTS(SELECT 1 FROM users WHERE user_id=$1 AND referrer_id IS DISTINCT FROM $2) "
            "AND NOT EXISTS(SELECT 1 FROM deposits WHERE user_id=$2)", ref, uid)


async def admin_command(m, cmd, args):
    async with st.db_pool.acquire() as c:
        if cmd == "/lb_new":
            metric, days, pr = args[0], float(args[1]), [float(x) for x in args[2:]]
            if metric not in METRICS or not 0 < days <= 365 or any(p < 0 for p in pr):
                raise ValueError
            async with c.transaction():
                lid = await c.fetchval("INSERT INTO lb(metric,ends_at,prizes) VALUES($1,$2,$3) RETURNING id",
                                       metric, datetime.now(timezone.utc) + timedelta(days=days), pr)
                await c.executemany("INSERT INTO lb_base VALUES($1,$2,$3)",
                                    [(lid, u, v) for u, v in (await totals(c, metric)).items()])
            return f"Лидерборд #{lid} по {METRICS[metric]} создан на {days:g} дн."
        if cmd == "/lb_stop":
            return "Завершён, призы выданы" if await finish(c, int(args[0])) else "Не найден"
        if cmd == "/lb_list":
            rows = await c.fetch("SELECT * FROM lb WHERE result IS NULL ORDER BY id")
            return "\n".join(f"#{r['id']} по {METRICS[r['metric']]}, до {r['ends_at']:%d.%m %H:%M} UTC" for r in rows) or "Пусто"
        price = float(args[1])
        if price <= 0:
            raise ValueError
        uid = await c.fetchval("UPDATE nft_deps SET price=$1 WHERE id=$2 AND status='wait' RETURNING user_id",
                               price, int(args[0]))
    if uid:
        await settle(uid)
    return "Цена сохранена" if uid else "Не найдено"


async def on_message(handler, m, data):
    parts = (m.text or "").split()
    if not parts or not m.from_user:
        return await handler(m, data)
    cmd = parts[0].split("@")[0]
    if cmd == "/start" and len(parts) > 1 and re.fullmatch(r"ref_\d{1,15}", parts[1]):
        try:
            await bind_ref(m, int(parts[1][4:]))
        except Exception as e:
            logging.error(f"[REF] {e}")
    if m.from_user.id == st.ADMIN_TELEGRAM_ID and cmd in ("/lb_new", "/lb_stop", "/lb_list", "/nft_price"):
        try:
            return await m.answer(await admin_command(m, cmd, parts[1:]))
        except (ValueError, IndexError):
            return await m.answer("/lb_new deposit|turnover|refs ДНЕЙ [приз1 приз2 ...]\n/lb_stop ID\n/lb_list\n/nft_price ID ЦЕНА")
    return await handler(m, data)


st.dp.message.outer_middleware(on_message)
st.dp.callback_query.outer_middleware(on_callback)


def setup(r):
    r.add_get("/api/leaders", leaders)
    r.add_post("/api/nft/list", nft_list)
    r.add_post("/api/nft/withdraw", nft_withdraw)
