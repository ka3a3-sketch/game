# --- START OF FILE app_api_pvp.py ---
"""
PVP Arena (Ice Arena) — глобальная очередь на режим + серверная физика.
Все пользователи попадают в ОДНУ и ту же игру (без ботов).

RACE-FIX: _start_match синхронно ставит started=True и room до любых await.
REFUND-FIX: при любой ошибке (payout, БД, отмена, потеря очереди) — возврат ставки.
WATCHER: /api/pvp/queue/watch отдаёт состояние очередей для наблюдателей.
"""
import math
import time
import secrets
import logging
import json as _json

from aiohttp import web

import app_state as st
import app_db as db

# ===== КОНСТАНТЫ (должны совпадать с pvp.js) =====
PVP_WORLD = 800
PVP_RADIUS = 26
PVP_FRICTION = 0.985
PVP_PEDESTAL = 70
PVP_COMMISSION = 0.08
PVP_MIN_BET = 0.25
PVP_MAX_BET = 2.0
PVP_TIMER_SEC = 15
PVP_LOCK_ADD_SEC = 5
PVP_JOIN_WINDOW_SEC = 10
PVP_CURSOR_START = 0.125

PVP_MODES = {
    "quick": {"min": 2, "max": 10, "label": "Быстрая игра"},
    "br":    {"min": 2, "max": 10, "label": "Королевская битва"},
}

# ===== PRNG (mulberry32, портирован с JS) =====
def _mulberry32(seed):
    state = [(seed or 0) & 0xFFFFFFFF]
    def nxt():
        state[0] = (state[0] + 0x6D2B79F5) & 0xFFFFFFFF
        a = state[0]
        t = ((a ^ (a >> 15)) * (1 | a)) & 0xFFFFFFFF
        t = (t + (((t ^ (t >> 7)) * (61 | t)) & 0xFFFFFFFF)) & 0xFFFFFFFF
        return ((t ^ (t >> 14)) & 0xFFFFFFFF) / 4294967296.0
    return nxt

def _weighted_pick(weights, r):
    total = sum(weights)
    if total <= 0:
        return 0
    acc = 0.0
    last_positive = 0
    for i, w in enumerate(weights):
        if w > 0:
            last_positive = i
        acc += w / total
        if r < acc:
            return i
    return last_positive

# ===== ФИЗИКА =====
def _simulate_path(x, y, angle, speed, max_len=3000):
    path = []
    r = PVP_RADIUS
    wx = wy = PVP_WORLD
    vx = math.cos(angle) * speed
    vy = math.sin(angle) * speed
    for _ in range(max_len):
        vx *= PVP_FRICTION
        vy *= PVP_FRICTION
        x += vx
        y += vy
        b = 0
        if x < r: x = r; vx = -vx; b = 1
        elif x > wx - r: x = wx - r; vx = -vx; b = 1
        if y < r: y = r; vy = -vy; b = 1
        elif y > wy - r: y = wy - r; vy = -vy; b = 1
        path.append((x, y, b))
        if vx * vx + vy * vy < 0.0025:
            break
    return path

def _plan_shot(sx, sy, tx, ty, rand, want_bounces=5,
               min_speed=18, max_speed=60, max_len=1600, tries=400):
    base_angle = math.atan2(ty - sy, tx - sx)
    best = None
    best_score = float("inf")
    for i in range(tries):
        spread = 0.3 if i < 100 else (0.8 if i < 250 else 1.5)
        angle = base_angle + (rand() * 2 - 1) * spread
        speed = min_speed + rand() * (max_speed - min_speed)
        path = _simulate_path(sx, sy, angle, speed, max_len=max_len + 1)
        if len(path) > max_len:
            continue
        end = path[-1]
        d = math.hypot(end[0] - tx, end[1] - ty)
        bounces = sum(1 for p in path if p[2])
        score = d
        if bounces < want_bounces:
            score += (want_bounces - bounces) * 6
        if bounces > want_bounces:
            score -= min(bounces - want_bounces, 10) * 1.5
        if score < best_score:
            best_score = score
            best = (path, angle, end, bounces, d)
        if d < 22 and bounces >= want_bounces:
            break
    if not best:
        path = _simulate_path(sx, sy, base_angle, max_speed * 0.6, max_len=max_len)
        end = path[-1]
        best = (path, base_angle, end, 0, math.hypot(end[0] - tx, end[1] - ty))
    return best

def _player_positions(players, chances):
    n = len(players)
    if n == 0:
        return []
    ch = list(chances) if chances and len(chances) == n else [1.0 / n] * n
    total = sum(ch) or 1.0
    ch = [x / total for x in ch]
    cx = cy = PVP_WORLD / 2.0
    perim = 4 * PVP_WORLD

    def perim_pt(t):
        t = ((t % 1) + 1) % 1
        d = t * perim
        side = int(d // PVP_WORLD)
        loc = d - side * PVP_WORLD
        if side == 0: return (loc, 0.0)
        if side == 1: return (PVP_WORLD, loc)
        if side == 2: return (PVP_WORLD - loc, PVP_WORLD)
        return (0.0, PVP_WORLD - loc)

    cursor = PVP_CURSOR_START
    out = []
    for i in range(n):
        c = ch[i]
        t1, t2 = cursor, cursor + c
        cursor = t2
        mx, my = perim_pt((t1 + t2) / 2)
        dx, dy = cx - mx, cy - my
        dd = math.hypot(dx, dy) or 1.0
        px = mx + (dx / dd) * PVP_PEDESTAL
        py = my + (dy / dd) * PVP_PEDESTAL
        px = max(48.0, min(PVP_WORLD - 48.0, px))
        py = max(48.0, min(PVP_WORLD - 48.0, py))
        out.append((px, py))
    return out

def _compute_chances(players, mode):
    n = len(players)
    if n == 0:
        return []
    bank = sum(p["bet"] for p in players) or 1.0
    if mode == "quick":
        return [p["bet"] / bank for p in players]
    inv = sum(1.0 / p["bet"] for p in players if p["bet"] > 0) or 1.0
    return [(1.0 / p["bet"]) / inv for p in players]

def _generate_result(mode, players, bank, seed):
    rand = _mulberry32(seed)
    win_ch = _compute_chances(players, "quick")
    elim_ch = _compute_chances(players, "br")
    payout = round(bank - bank * PVP_COMMISSION, 4)
    chances = elim_ch if mode == "br" else win_ch
    positions = _player_positions(players, chances)

    if mode == "quick":
        winner_idx = _weighted_pick(win_ch, rand())
        tx, ty = positions[winner_idx]
        path, angle, end, _b, _d = _plan_shot(
            PVP_WORLD / 2, PVP_WORLD / 2, tx, ty, rand,
            want_bounces=25, min_speed=28, max_speed=78,
            max_len=900, tries=400,
        )
        return {
            "mode": "quick",
            "winner_idx": winner_idx,
            "payout": payout,
            "bank": bank,
            "chances": win_ch,
            "rounds": [{
                "target_idx": winner_idx,
                "path": [[x, y, b] for (x, y, b) in path],
                "end": [end[0], end[1]],
                "angle": angle,
            }],
        }

    alive = list(range(len(players)))
    elim_order = []
    while len(alive) > 1:
        weights = [1.0 / players[i]["bet"] for i in alive]
        pick = _weighted_pick(weights, rand())
        elim_order.append(alive.pop(pick))
    winner_idx = alive[0]

    rounds = []
    cx = cy = PVP_WORLD / 2
    for k, idx in enumerate(elim_order):
        tx, ty = positions[idx]
        sub_rand = _mulberry32(seed + k * 7919 + 13)
        path, angle, end, _b, _d = _plan_shot(
            cx, cy, tx, ty, sub_rand,
            want_bounces=5, min_speed=22, max_speed=62,
            max_len=1400, tries=250,
        )
        rounds.append({
            "target_idx": idx,
            "path": [[x, y, b] for (x, y, b) in path],
            "end": [end[0], end[1]],
            "angle": angle,
        })
        cx, cy = end[0], end[1]   # ФИКС: end — кортеж (x, y, bounced)
    return {
        "mode": "br",
        "winner_idx": winner_idx,
        "payout": payout,
        "bank": bank,
        "chances": elim_ch,
        "rounds": rounds,
    }

# ===== ХЕЛПЕРЫ =====
def _find_queue(queue_id):
    return st.pvp_queues.get(queue_id)

def _find_queue_for_mode(mode):
    for q in st.pvp_queues.values():
        if q["mode"] == mode and not q.get("started"):
            return q
    return None

def _players_public(queue_or_room, mode):
    players = queue_or_room["players"]
    chances = _compute_chances(players, mode)
    pos = _player_positions(players, chances)
    return [
        {
            "id": p["id"],
            "name": p["name"],
            "bet": p["bet"],
            "chance": chances[i],
            "x": pos[i][0],
            "y": pos[i][1],
            "idx": i,
        }
        for i, p in enumerate(players)
    ]

async def _refund_players(players):
    for p in players:
        try:
            await db.update_balance(int(p["id"]), p["bet"], is_demo=False)
        except Exception as e:
            logging.error(f"[PVP] refund failed for {p['id']}: {e}")
        st.pvp_active.pop(int(p["id"]), None)

async def _start_match(queue):
    if queue.get("started"):
        return queue.get("room")

    queue["started"] = True
    queue["room"] = None

    players = queue["players"]
    bank = round(sum(p["bet"] for p in players), 4)
    seed = secrets.randbelow(10 ** 9)
    logging.info(f"[PVP] _start_match: mode={queue['mode']} players={len(players)} seed={seed}")

    try:
        result = _generate_result(queue["mode"], players, bank, seed)
    except Exception as e:
        logging.error(f"[PVP] _generate_result failed: {e}", exc_info=True)
        await _refund_players(players)
        queue["started"] = False
        queue["room"] = None
        queue["players"] = []
        queue["timer_start"] = None
        return None

    room = {
        "room_id": f"room_{secrets.token_hex(4)}",
        "mode": queue["mode"],
        "players": list(players),
        "bank": bank,
        "seed": seed,
        "result": result,
        "started_at": time.time(),
    }
    queue["room"] = room

    winner = players[result["winner_idx"]]
    try:
        await db.update_balance(int(winner["id"]), result["payout"], is_demo=False)
    except Exception as e:
        logging.error(f"[PVP] payout failed: {e}; refunding all", exc_info=True)
        await _refund_players(players)
        queue["started"] = False
        queue["room"] = None
        queue["players"] = []
        queue["timer_start"] = None
        return None

    try:
        async with st.db_pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO pvp_games (mode, bank, winner_id, payout, players_json, seed) "
                "VALUES ($1,$2,$3,$4,$5,$6)",
                queue["mode"], bank, int(winner["id"]),
                result["payout"], _json.dumps(players), seed
            )
    except Exception as e:
        logging.error(f"[PVP] pvp_games log failed: {e}", exc_info=True)

    for p in players:
        st.pvp_active.pop(int(p["id"]), None)

    return room

# ===== PUBLIC API =====

async def api_pvp_queue_join(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = int(user_data.get("id"))

    if await db.has_restriction(user_id, "pvp"):
        return web.json_response({"error": "Игра временно недоступна"}, status=403)

    if not st.check_rate_limit(user_id, "pvp_queue_join", max_calls=10, window=60):
        return web.json_response({"error": "Слишком много запросов"}, status=429)

    try:
        data = await request.json()
        mode = str(data.get("mode", "quick")).strip().lower()
        bet = float(data.get("bet", 0))
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)

    if mode not in PVP_MODES:
        return web.json_response({"error": "Invalid mode"}, status=400)
    if bet < PVP_MIN_BET:
        return web.json_response({"error": f"Мин. ставка {PVP_MIN_BET} GRAM"}, status=400)
    if bet > PVP_MAX_BET:
        return web.json_response({"error": f"Макс. ставка {PVP_MAX_BET} GRAM"}, status=400)

    await db.save_user_profile(user_id, user_data)

    existing = st.pvp_active.get(user_id)
    if existing:
        q_old = _find_queue(existing.get("queue_id"))
        if q_old and not q_old.get("started"):
            if q_old["mode"] != mode:
                return web.json_response(
                    {"error": "Вы уже в очереди другого режима. Отмените или дождитесь матча."},
                    status=400
                )
            me = next((p for p in q_old["players"] if int(p["id"]) == user_id), None)
            return web.json_response({
                "queue_id": q_old["id"],
                "mode": mode,
                "bet": me["bet"] if me else bet,
                "already": True,
            })
        else:
            st.pvp_active.pop(user_id, None)

    q = _find_queue_for_mode(mode)
    if q and q.get("timer_start"):
        elapsed = time.time() - q["timer_start"]
        if elapsed > PVP_JOIN_WINDOW_SEC:
            return web.json_response({"error": "Время входа в очередь истекло"}, status=400)

    db_user = await db.get_user(user_id)
    if not db_user:
        return web.json_response({"error": "Пользователь не найден"}, status=400)
    if float(db_user["balance"]) < bet:
        return web.json_response({"error": "Недостаточно GRAM на балансе"}, status=400)

    try:
        await db.deduct_bet(user_id, bet, is_demo=False)
    except Exception as e:
        logging.error(f"[PVP] deduct_bet failed: {e}", exc_info=True)
        return web.json_response({"error": "Ошибка списания"}, status=500)

    fname = user_data.get("first_name") or f"Игрок {user_id}"
    player = {"id": str(user_id), "name": fname[:20], "bet": bet}

    if not q:
        q = {
            "id": f"q_{secrets.token_hex(6)}",
            "mode": mode,
            "players": [],
            "timer_start": None,
            "started": False,
            "room": None,
            "created_at": time.time(),
        }
        st.pvp_queues[q["id"]] = q
    else:
        q["players"] = [p for p in q["players"] if p["id"] != str(user_id)]

    q["players"].append(player)
    if not q["timer_start"] and len(q["players"]) >= 2:
        q["timer_start"] = time.time()

    st.pvp_active[user_id] = {"queue_id": q["id"], "mode": mode, "bet": bet}

    return web.json_response({
        "queue_id": q["id"], "mode": mode, "bet": bet, "already": False,
    })

async def api_pvp_queue_poll(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = int(user_data.get("id"))

    try:
        data = await request.json()
        queue_id = str(data.get("queue_id", "")).strip()
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)

    if not queue_id:
        return web.json_response({"error": "Invalid params"}, status=400)

    q = _find_queue(queue_id)
    if not q:
        active = st.pvp_active.get(user_id)
        if active and active.get("queue_id") == queue_id:
            bet_to_refund = active.get("bet")
            if bet_to_refund:
                try:
                    await db.update_balance(user_id, float(bet_to_refund), is_demo=False)
                except Exception as e:
                    logging.error(f"[PVP] refund on lost queue failed: {e}")
            st.pvp_active.pop(user_id, None)
        return web.json_response({"status": "cancelled"})

    now = time.time()
    timer_start = q.get("timer_start")
    elapsed = now - timer_start if timer_start else 0
    time_left = max(0.0, PVP_TIMER_SEC - elapsed) if timer_start else None

    if timer_start and elapsed >= PVP_TIMER_SEC and not q.get("started"):
        if len(q["players"]) < 2:
            await _refund_players(q["players"])
            st.pvp_queues.pop(q["id"], None)
            return web.json_response({"status": "cancelled"})
        else:
            await _start_match(q)

    if not q.get("started"):
        cfg = PVP_MODES[q["mode"]]
        if len(q["players"]) >= cfg["max"]:
            await _start_match(q)

    players_public = _players_public(q, q["mode"]) if q["players"] else []
    can_join = (not timer_start) or elapsed <= PVP_JOIN_WINDOW_SEC
    can_cancel = not timer_start
    can_add_bet = (
        (not timer_start)
        or (elapsed <= PVP_JOIN_WINDOW_SEC and time_left and time_left > PVP_LOCK_ADD_SEC)
    )

    resp = {
        "status": "matched" if q.get("started") else "waiting",
        "queue_id": q["id"],
        "mode": q["mode"],
        "players": players_public,
        "timer_started": bool(timer_start),
        "time_left": time_left,
        "can_join": can_join,
        "can_cancel": can_cancel,
        "can_add_bet": can_add_bet,
    }

    if q.get("started") and q.get("room"):
        room = q["room"]
        result = room["result"]
        resp["room"] = {
            "room_id": room["room_id"],
            "mode": room["mode"],
            "bank": room["bank"],
            "seed": room["seed"],
            "players": _players_public(room, room["mode"]),
            "winner_idx": result["winner_idx"],
            "payout": result["payout"],
            "chances": result["chances"],
            "rounds": result["rounds"],
            "started_at": room["started_at"],
        }

    return web.json_response(resp)

async def api_pvp_queue_cancel(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = int(user_data.get("id"))

    try:
        data = await request.json()
        queue_id = str(data.get("queue_id", "")).strip()
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)

    q = _find_queue(queue_id)
    if not q:
        st.pvp_active.pop(user_id, None)
        return web.json_response({"status": "ok"})

    if q.get("timer_start"):
        return web.json_response({"error": "Матч уже начался, отмена невозможна"}, status=400)

    for p in q["players"]:
        if int(p["id"]) == user_id:
            try:
                await db.update_balance(user_id, p["bet"], is_demo=False)
            except Exception as e:
                logging.error(f"[PVP] refund failed: {e}")
            q["players"].remove(p)
            break

    st.pvp_active.pop(user_id, None)

    if len(q["players"]) < 2 and q.get("timer_start"):
        q["timer_start"] = None

    if len(q["players"]) == 0:
        st.pvp_queues.pop(queue_id, None)

    return web.json_response({"status": "ok"})

async def api_pvp_queue_add_bet(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)
    user_id = int(user_data.get("id"))

    try:
        data = await request.json()
        queue_id = str(data.get("queue_id", "")).strip()
        delta = float(data.get("delta", 0))
    except Exception:
        return web.json_response({"error": "Invalid params"}, status=400)

    if delta <= 0:
        return web.json_response({"error": "Invalid delta"}, status=400)

    q = _find_queue(queue_id)
    if not q:
        return web.json_response({"error": "Очередь не найдена"}, status=400)

    if q.get("started"):
        return web.json_response({"error": "Матч уже стартовал"}, status=400)

    timer_start = q.get("timer_start")
    if timer_start:
        elapsed = time.time() - timer_start
        if elapsed > PVP_JOIN_WINDOW_SEC:
            return web.json_response({"error": "Время добавления истекло"}, status=400)
        if PVP_TIMER_SEC - elapsed <= PVP_LOCK_ADD_SEC:
            return web.json_response({"error": "Слишком поздно добавлять"}, status=400)

    me = None
    for p in q["players"]:
        if int(p["id"]) == user_id:
            me = p
            break
    if not me:
        return web.json_response({"error": "Вы не в очереди"}, status=400)

    if me["bet"] + delta > PVP_MAX_BET:
        return web.json_response({"error": f"Макс. ставка {PVP_MAX_BET} GRAM"}, status=400)

    db_user = await db.get_user(user_id)
    if not db_user:
        return web.json_response({"error": "Пользователь не найден"}, status=400)
    if float(db_user["balance"]) < delta:
        return web.json_response({"error": "Недостаточно GRAM на балансе"}, status=400)

    try:
        await db.deduct_bet(user_id, delta, is_demo=False)
    except Exception as e:
        logging.error(f"[PVP] add_bet deduct failed: {e}")
        return web.json_response({"error": "Ошибка списания"}, status=500)

    me["bet"] = round(me["bet"] + delta, 4)
    active = st.pvp_active.get(user_id)
    if active:
        active["bet"] = me["bet"]
    return web.json_response({"status": "ok", "bet": me["bet"]})

async def api_pvp_queue_watch(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)

    out = {}
    for mode in PVP_MODES:
        q = _find_queue_for_mode(mode)
        if not q:
            out[mode] = {
                "players": [],
                "timer_started": False,
                "time_left": None,
                "started": False,
            }
            continue
        timer_start = q.get("timer_start")
        elapsed = time.time() - timer_start if timer_start else 0
        time_left = max(0.0, PVP_TIMER_SEC - elapsed) if timer_start else None
        out[mode] = {
            "players": _players_public(q, mode) if q["players"] else [],
            "timer_started": bool(timer_start),
            "time_left": time_left,
            "started": bool(q.get("started")),
        }
    return web.json_response({"queues": out})

async def api_pvp_history(request):
    user_data = db.validate_telegram_data(request.headers.get("Authorization", ""))
    if not user_data:
        return web.json_response({"error": "Unauthorized"}, status=401)

    try:
        async with st.db_pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT id, mode, bank, winner_id, payout, players_json, created_at
                FROM pvp_games ORDER BY id DESC LIMIT 100
            """)
    except Exception as e:
        logging.error(f"[PVP] history fetch failed: {e}")
        return web.json_response({"history": []})

    out = []
    for r in rows:
        try:
            players = _json.loads(r["players_json"] or "[]")
        except Exception:
            players = []
        winner_name = "—"
        for p in players:
            if int(p.get("id", 0)) == int(r["winner_id"]):
                winner_name = p.get("name", "—")
                break
        out.append({
            "id": r["id"],
            "mode": r["mode"],
            "bank": float(r["bank"]),
            "winner_id": int(r["winner_id"]),
            "winner_name": winner_name,
            "payout": float(r["payout"]),
            "players_count": len(players),
            "players": players,
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        })
    return web.json_response({"history": out})