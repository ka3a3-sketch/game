# --- START OF FILE app_handlers.py ---
"""
Все @dp.* хендлеры: inline mode, /start, админ-команды.
"""
import asyncio
import logging
import time
import secrets
from datetime import datetime, timedelta

import asyncpg
from aiogram import types
from aiogram.filters import Command
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.types import (
    InlineQueryResultArticle,
    InputTextMessageContent,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)

import app_state as st
import app_db as db


# ===== INLINE MODE =====

@st.dp.inline_query()
async def inline_query_handler(query: types.InlineQuery):
    text = query.query.strip()
    parts = text.split()
    user_id = query.from_user.id
    await db.get_user(user_id)

    if len(parts) < 1:
        result = InlineQueryResultArticle(
            id="hint",
            title="Введите сумму и кол-во активаций",
            description="Пример: 1.5 3 — 1.5 GRAM × 3 активации",
            input_message_content=InputTextMessageContent(
                message_text="Введите: @" + st.BOT_USERNAME + " <сумма> <активации>\nПример: @" + st.BOT_USERNAME + " 1.5 3"
            )
        )
        await query.answer([result], cache_time=0, is_personal=True)
        return

    try:
        amount = float(parts[0].replace(',', '.'))
        activations = int(parts[1]) if len(parts) > 1 else 1
    except Exception:
        result = InlineQueryResultArticle(
            id="error_format",
            title="❌ Некорректный формат",
            description="Пример: @" + st.BOT_USERNAME + " 1.5 3",
            input_message_content=InputTextMessageContent(
                message_text="❌ Некорректный формат. Пример: @" + st.BOT_USERNAME + " 1.5 3"
            )
        )
        await query.answer([result], cache_time=0, is_personal=True)
        return

    error_msg = None
    if amount < st.CHECK_MIN:
        error_msg = f"Минимум {st.CHECK_MIN} GRAM"
    elif amount > st.CHECK_MAX:
        error_msg = f"Максимум {st.CHECK_MAX} GRAM"
    elif activations < 1:
        error_msg = "Минимум 1 активация"
    elif activations > st.CHECK_MAX_ACTIVATIONS:
        error_msg = f"Максимум {st.CHECK_MAX_ACTIVATIONS} активаций"

    if error_msg:
        result = InlineQueryResultArticle(
            id="error_value",
            title=f"❌ {error_msg}",
            description="Исправьте и попробуйте снова",
            input_message_content=InputTextMessageContent(message_text=f"❌ {error_msg}")
        )
        await query.answer([result], cache_time=0, is_personal=True)
        return

    user = await db.get_user(user_id)
    total = amount * activations

    if user['level'] < 2:
        result = InlineQueryResultArticle(
            id="error_level",
            title="🔒 Чеки доступны со 2 уровня",
            description="Повысьте уровень в профиле",
            input_message_content=InputTextMessageContent(message_text="🔒 Чеки доступны со 2 уровня")
        )
        await query.answer([result], cache_time=0, is_personal=True)
        return

    if user['balance'] < total:
        result = InlineQueryResultArticle(
            id="error_balance",
            title="❌ Недостаточно средств",
            description=f"Нужно {total:.2f} GRAM, на балансе {user['balance']:.2f}",
            input_message_content=InputTextMessageContent(message_text=f"❌ Недостаточно средств (нужно {total:.2f} GRAM)")
        )
        await query.answer([result], cache_time=0, is_personal=True)
        return

    result = InlineQueryResultArticle(
        id=f"c_{amount:.4f}_{activations}",
        title=f"🎁 Чек на {amount} GRAM × {activations}",
        description=f"Списать {total:.2f} GRAM · действует 24ч",
        input_message_content=InputTextMessageContent(
            message_text=f"🎁 Чек на {amount} GRAM × {activations} активаций\n\nСоздаётся..."
        ),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="⏳ Создаём...", callback_data="noop")
        ]])
    )
    await query.answer([result], cache_time=0, is_personal=True)


@st.dp.chosen_inline_result()
async def chosen_inline_handler(chosen: types.ChosenInlineResult):
    logging.info(f"[CHOSEN_INLINE] fired: result_id={chosen.result_id} user={chosen.from_user.id}")

    if not chosen.result_id.startswith("c_"):
        return
    parts = chosen.result_id.split("_")
    if len(parts) != 3:
        return
    try:
        amount = float(parts[1])
        activations = int(parts[2])
    except Exception:
        return

    user_id = chosen.from_user.id
    total = amount * activations

    async def _edit(text, kb=None):
        if not chosen.inline_message_id:
            return
        try:
            await st.bot.edit_message_text(
                text=text,
                inline_message_id=chosen.inline_message_id,
                reply_markup=kb
            )
        except Exception as e:
            logging.error(f"[CHOSEN_INLINE] edit failed: {e}")
            try:
                await asyncio.sleep(1)
                await st.bot.edit_message_text(
                    text=text,
                    inline_message_id=chosen.inline_message_id,
                    reply_markup=kb
                )
            except Exception as e2:
                logging.error(f"[CHOSEN_INLINE] edit retry failed: {e2}")

    token = None
    check_id = None

    try:
        async with st.db_pool.acquire() as conn:
            async with conn.transaction():
                user = await conn.fetchrow(
                    "SELECT balance, level FROM users WHERE user_id = $1 FOR UPDATE", user_id
                )
                if not user:
                    await _edit("❌ Пользователь не найден")
                    return
                level = int(user['level'] or 1)
                if level < 2:
                    await _edit("🔒 Чеки доступны со 2 уровня")
                    return
                if float(user['balance'] or 0) < total:
                    await _edit(f"❌ Недостаточно средств (нужно {total:.2f} GRAM)")
                    return

                result = await conn.execute(
                    "UPDATE users SET balance = balance - $1 WHERE user_id = $2 AND balance >= $1",
                    total, user_id
                )
                if result == "UPDATE 0":
                    await _edit("❌ Недостаточно средств")
                    return

                expires_at = datetime.now() + timedelta(hours=st.CHECK_TTL_HOURS)
                row = None
                for _ in range(5):
                    tok = secrets.token_urlsafe(10)
                    try:
                        row = await conn.fetchrow("""
                            INSERT INTO checks (token, creator_id, amount_per_activation, total_activations,
                                                remaining_activations, total_amount, expires_at)
                            VALUES ($1, $2, $3, $4, $4, $5, $6) RETURNING id, token
                        """, tok, user_id, amount, activations, total, expires_at)
                        break
                    except asyncpg.exceptions.UniqueViolationError:
                        continue

                if not row:
                    raise Exception("token gen failed")

                check_id = row['id']
                token = row['token']
    except Exception as e:
        logging.error(f"[CHOSEN_INLINE] DB error: {e}", exc_info=True)
        await _edit("❌ Ошибка создания чека")
        return

    try:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(
                text=f"🚀 Активировать · {amount} GRAM",
                url=f"https://t.me/{st.BOT_USERNAME}?start=check_{token}"
            )
        ]])
        uname = chosen.from_user.username
        sender = f"@{uname}" if uname else (chosen.from_user.first_name or "user")
        await _edit(
            f"🎁 Чек на {amount} GRAM · {activations} активаций\n\nОтправил {sender}",
            kb
        )
    except Exception as e:
        logging.error(f"[CHOSEN_INLINE] edit outer failed: {e}", exc_info=True)

    try:
        await st.bot.send_message(
            user_id,
            f"✅ Чек создан\n"
            f"Сумма: {amount} GRAM × {activations} активаций\n"
            f"Списано: {total:.2f} GRAM\n"
            f"Действует 24 часа",
            parse_mode="Markdown"
        )
    except Exception as e:
        logging.error(f"[CHOSEN_INLINE] notify failed: {e}")


# ===== /start =====

@st.dp.message(Command("start"))
async def cmd_start(message: types.Message):
    user_id = message.from_user.id
    first_name = message.from_user.first_name
    username = message.from_user.username
    await db.get_user(user_id)

    parts = (message.text or "").split()

    if len(parts) > 1 and parts[1].startswith("check_"):
        token = parts[1].replace("check_", "")
        web_app_url = f"{st.GAME_URL}?check={token}"
        builder = InlineKeyboardBuilder()
        builder.button(text="🎁 Открыть чек", web_app=types.WebAppInfo(url=web_app_url))
        await message.answer(
            "🎁 Вам отправили чек!\n\nНажмите кнопку чтобы открыть и активировать.",
            reply_markup=builder.as_markup()
        )
        return

    if len(parts) > 1 and parts[1].startswith("ref_"):
        try:
            ref_uid = int(parts[1].replace("ref_", ""))
            if ref_uid != user_id:
                async with st.db_pool.acquire() as conn:
                    current = await conn.fetchval(
                        "SELECT referrer_id FROM users WHERE user_id = $1", user_id
                    )
                    if current is None:
                        await conn.execute(
                            "UPDATE users SET referrer_id = $1 WHERE user_id = $2",
                            ref_uid, user_id
                        )
        except Exception as e:
            logging.warning(f"[REF] parse error: {e}")

    try:
        async with st.db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE users SET first_name = COALESCE($1, first_name), username = COALESCE($2, username) WHERE user_id = $3",
                first_name, (username.lower() if username else None), user_id
            )
    except Exception:
        pass

    builder = InlineKeyboardBuilder()
    builder.button(text="Играть в Arcade Hub", web_app=types.WebAppInfo(url=st.GAME_URL))
    builder.button(text="Пополнить баланс", callback_data="deposit_ton")
    builder.adjust(1)
    await message.answer(
        "Привет! Добро пожаловать в Arcade Hub.\nИгры на баланс GRAM.",
        reply_markup=builder.as_markup()
    )


# ===== USER ADMIN COMMANDS =====

@st.dp.message(Command("addbalance"))
async def cmd_addbalance(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split(maxsplit=2)
    if len(args) < 3:
        return await message.answer(
            "🛠 Использование: `/addbalance <@username|id> <amount>`",
            parse_mode="Markdown"
        )
    target = args[1]
    try:
        amount = float(args[2].replace(",", "."))
    except Exception:
        return await message.answer("❌ Сумма должна быть числом")
    uid = await db.resolve_user(target)
    if not uid:
        return await message.answer(f"❌ Не нашёл пользователя `{target}`", parse_mode="Markdown")
    await db.get_user(uid)
    new_bal = await db.update_balance(uid, amount, is_demo=False)
    await message.answer(
        f"✅ Зачислено `{amount}` пользователю `{target}` (id `{uid}`)\nНовый баланс: `{new_bal}`",
        parse_mode="Markdown"
    )


@st.dp.message(Command("setbalance"))
async def cmd_setbalance(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split(maxsplit=2)
    if len(args) < 3:
        return await message.answer(
            "🛠 Использование: `/setbalance <@username|id> <amount>`",
            parse_mode="Markdown"
        )
    target = args[1]
    try:
        amount = float(args[2].replace(",", "."))
    except Exception:
        return await message.answer("❌ Сумма должна быть числом")
    uid = await db.resolve_user(target)
    if not uid:
        return await message.answer(f"❌ Не нашёл пользователя `{target}`", parse_mode="Markdown")
    await db.get_user(uid)
    async with st.db_pool.acquire() as conn:
        await conn.execute("UPDATE users SET balance = $1 WHERE user_id = $2", amount, uid)
    await message.answer(
        f"✅ Баланс пользователя `{target}` (id `{uid}`) установлен на `{amount}` GRAM",
        parse_mode="Markdown"
    )


@st.dp.message(Command("users"))
async def cmd_users(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split()
    page = 1
    if len(args) >= 2 and args[1].isdigit():
        page = max(1, int(args[1]))
    per_page = 20
    offset = (page - 1) * per_page

    async with st.db_pool.acquire() as conn:
        total = await conn.fetchval("SELECT COUNT(*) FROM users")
        rows = await conn.fetch("""
            SELECT user_id, username, first_name, balance, level, total_deposited, total_wagered
            FROM users
            ORDER BY user_id DESC
            LIMIT $1 OFFSET $2
        """, per_page, offset)

    if total == 0:
        return await message.answer("👥 Пользователей пока нет.")

    total_pages = max(1, (total + per_page - 1) // per_page)
    lines = [f"👥 **Игроки** (стр. {page}/{total_pages}, всего {total}):\n"]
    for r in rows:
        uname = f"@{r['username']}" if r['username'] else "—"
        fname = r['first_name'] or "—"
        lines.append(
            f"`{r['user_id']}` · {uname} · {fname} · 💰 {float(r['balance'] or 0):.2f} · "
            f"L{r['level'] or 1} · 📥 {float(r['total_deposited'] or 0):.2f} · "
            f"🎲 {float(r['total_wagered'] or 0):.2f}"
        )
    if page < total_pages:
        lines.append(f"\nСтр.: `/users {page+1}`")
    else:
        lines.append("\nЭто последняя страница.")
    await message.answer("\n".join(lines), parse_mode="Markdown")


@st.dp.message(Command("userinfo", "find"))
async def cmd_userinfo(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        return await message.answer(
            "🛠 Использование: `/userinfo <@username|id>`",
            parse_mode="Markdown"
        )
    target = args[1].strip()
    uid = await db.resolve_user(target)
    if not uid:
        return await message.answer(f"❌ Не нашёл пользователя `{target}`", parse_mode="Markdown")

    async with st.db_pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT user_id, username, first_name, balance, demo_balance, wager_needed, ref_balance,
                   level, total_deposited, total_wagered, deposit_bonus_pct, referrer_id
            FROM users WHERE user_id = $1
        """, uid)
        refs = await conn.fetchval("SELECT COUNT(*) FROM users WHERE referrer_id = $1", uid)
        restr = await conn.fetch("""
            SELECT restriction, until, reason FROM user_restrictions
            WHERE user_id = $1 AND (until IS NULL OR until > NOW())
            ORDER BY restriction
        """, uid)

    if not row:
        return await message.answer(f"❌ Пользователь `{uid}` не найден в БД", parse_mode="Markdown")

    uname = f"@{row['username']}" if row['username'] else "—"
    lines = [
        f"👤 **Карточка игрока**",
        f"ID: `{row['user_id']}`",
        f"Юзернейм: {uname}",
        f"Имя: {row['first_name'] or '—'}",
        f"Баланс: `{float(row['balance'] or 0):.2f}` GRAM",
        f"Демо: `{float(row['demo_balance'] or 0):.2f}`",
        f"Отыграть: `{float(row['wager_needed'] or 0):.2f}`",
        f"Реф. баланс: `{float(row['ref_balance'] or 0):.2f}`",
        f"Уровень: `{row['level'] or 1}`",
        f"Депозит всего: `{float(row['total_deposited'] or 0):.2f}`",
        f"Оборот: `{float(row['total_wagered'] or 0):.2f}`",
        f"Бонус к депозиту: `{float(row['deposit_bonus_pct'] or 0):.0f}%`",
        f"Реферер: `{row['referrer_id'] or '—'}`",
        f"Рефералов: `{refs}`",
    ]
    if restr:
        lines.append("\n🚫 **Активные ограничения:**")
        for r in restr:
            until = r['until']
            until_txt = "навсегда" if not until else until.strftime('%Y-%m-%d %H:%M')
            lines.append(f"• `{r['restriction']}` — {until_txt} — {r['reason'] or ''}")
    await message.answer("\n".join(lines), parse_mode="Markdown")


@st.dp.message(Command("resetuser"))
async def cmd_resetuser(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        return await message.answer(
            "🛠 Использование: `/resetuser <@username|id>`\nСбросит wager_needed, ref_balance, deposit_bonus_pct",
            parse_mode="Markdown"
        )
    target = args[1].strip()
    uid = await db.resolve_user(target)
    if not uid:
        return await message.answer(f"❌ Не нашёл пользователя `{target}`", parse_mode="Markdown")
    async with st.db_pool.acquire() as conn:
        res = await conn.execute(
            "UPDATE users SET wager_needed = 0, ref_balance = 0, deposit_bonus_pct = 0 WHERE user_id = $1",
            uid
        )
    await message.answer(
        f"✅ Сброшено для `{target}` (id `{uid}`): {res}",
        parse_mode="Markdown"
    )


# ===== PROMO =====

@st.dp.message(Command("promo"))
async def cmd_promo_help(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    await message.answer(
        "🛠 **Промокоды**\n\n"
        "`/promo_create CODE balance 100 [max_uses] [days]`\n"
        "`/promo_create CODE bonus 25 [max_uses] [days]`\n"
        "`/promo_case CODE req_deposit dep_days req_refs refs_days [max_uses] [days]` — промо-кейс\n"
        "`/promo_list`, `/promo_delete CODE`",
        parse_mode="Markdown"
    )


@st.dp.message(Command("promo_create"))
async def cmd_promo_create(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split()
    if len(args) < 4:
        return await message.answer(
            "Формат: `/promo_create CODE balance 100 [max_uses] [days]`",
            parse_mode="Markdown"
        )
    try:
        code = args[1].strip().upper()
        ptype = args[2].lower()
        value = float(args[3])
        max_uses = int(args[4]) if len(args) >= 5 and int(args[4]) > 0 else None
        expires_days = int(args[5]) if len(args) >= 6 and int(args[5]) > 0 else 0
        if ptype not in ("balance", "bonus"):
            return await message.answer("Тип: balance или bonus")
        db_type = "balance" if ptype == "balance" else "deposit_bonus"
        amount = value if db_type == "balance" else 0.0
        bonus_pct = value if db_type == "deposit_bonus" else 0.0
        async with st.db_pool.acquire() as conn:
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


@st.dp.message(Command("promo_case"))
async def cmd_promo_case(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split()
    if len(args) < 6:
        return await message.answer(
            "Формат: `/promo_case CODE req_deposit dep_days req_refs refs_days [max_uses] [days]`\n"
            "Пример: `/promo_case PROMO1 5 30 3 30 100 7`\n"
            "— депозит ≥5 GRAM за 30 дн., ≥3 реф. за 30 дн., макс 100 активаций, срок 7 дн.",
            parse_mode="Markdown"
        )
    try:
        code = args[1].strip().upper()
        req_dep = float(args[2].replace(",", "."))
        dep_days = int(args[3])
        req_refs = int(args[4])
        refs_days = int(args[5])
        max_uses = int(args[6]) if len(args) >= 7 and int(args[6]) > 0 else None
        expires_days = int(args[7]) if len(args) >= 8 and int(args[7]) > 0 else 0
    except Exception as e:
        return await message.answer(f"❌ Ошибка парсинга: {e}")

    async with st.db_pool.acquire() as conn:
        if expires_days > 0:
            await conn.execute("""
                INSERT INTO promo_codes (code, type, case_id, req_deposit, req_deposit_days,
                                         req_refs, req_refs_days, max_uses, created_by, expires_at)
                VALUES ($1,'case_unlock','promo',$2,$3,$4,$5,$6,$7, NOW() + ($8 || ' days')::interval)
                ON CONFLICT (code) DO UPDATE SET
                    type='case_unlock', case_id='promo',
                    req_deposit=EXCLUDED.req_deposit, req_deposit_days=EXCLUDED.req_deposit_days,
                    req_refs=EXCLUDED.req_refs, req_refs_days=EXCLUDED.req_refs_days,
                    max_uses=EXCLUDED.max_uses, is_active=TRUE, used_count=0,
                    expires_at=EXCLUDED.expires_at
            """, code, req_dep, dep_days, req_refs, refs_days, max_uses, message.from_user.id, str(expires_days))
        else:
            await conn.execute("""
                INSERT INTO promo_codes (code, type, case_id, req_deposit, req_deposit_days,
                                         req_refs, req_refs_days, max_uses, created_by, expires_at)
                VALUES ($1,'case_unlock','promo',$2,$3,$4,$5,$6,$7, NULL)
                ON CONFLICT (code) DO UPDATE SET
                    type='case_unlock', case_id='promo',
                    req_deposit=EXCLUDED.req_deposit, req_deposit_days=EXCLUDED.req_deposit_days,
                    req_refs=EXCLUDED.req_refs, req_refs_days=EXCLUDED.req_refs_days,
                    max_uses=EXCLUDED.max_uses, is_active=TRUE, used_count=0,
                    expires_at=NULL
            """, code, req_dep, dep_days, req_refs, refs_days, max_uses, message.from_user.id)

    await message.answer(
        f"✅ Промокод `{code}` для промо-кейса создан.\n"
        f"Условия: депозит ≥ {req_dep} GRAM за {dep_days} дн., рефералов ≥ {req_refs} за {refs_days} дн.",
        parse_mode="Markdown"
    )


@st.dp.message(Command("promo_list"))
async def cmd_promo_list(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    async with st.db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM promo_codes ORDER BY created_at DESC")
    if not rows:
        return await message.answer("Промокодов нет")
    now_ts = time.time()
    lines = ["📋 **Промокоды:**\n"]
    for r in rows:
        if r["type"] == "balance":
            val = f"{r['amount']} GRAM"
        elif r["type"] == "case_unlock":
            val = f"case:{r['case_id'] or 'promo'} (деп {r['req_deposit'] or 0}/{r['req_deposit_days'] or 30}д, реф {r['req_refs'] or 0}/{r['req_refs_days'] or 30}д)"
        else:
            val = f"+{r['bonus_pct']}%"
        uses = f"{r['used_count']}/{r['max_uses']}" if r["max_uses"] else f"{r['used_count']}/∞"
        exp_str = "♾" if not r["expires_at"] else ("⏰" if r["expires_at"].timestamp() < now_ts else "⏳")
        active = "🟢" if r["is_active"] else "🔴"
        lines.append(f"{active} `{r['code']}` — {val} — {uses} — {exp_str}")
    await message.answer("\n".join(lines), parse_mode="Markdown")


@st.dp.message(Command("promo_delete"))
async def cmd_promo_delete(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split()
    if len(args) < 2:
        return await message.answer("Формат: `/promo_delete CODE`", parse_mode="Markdown")
    async with st.db_pool.acquire() as conn:
        await conn.execute("DELETE FROM promo_codes WHERE code = $1", args[1].strip().upper())
    await message.answer("🗑 Промокод удалён")


# ===== TASKS =====

@st.dp.message(Command("task"))
async def cmd_task_help(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    await message.answer(
        "🛠 **Задания**\n\n"
        "`/task_create Название | Описание | 50 | https://link | simple`\n"
        "Типы: `simple`, `link`, `channel`, `bot`\n"
        "`/task_list`, `/task_delete ID`",
        parse_mode="Markdown"
    )


@st.dp.message(Command("task_create"))
async def cmd_task_create(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    parts_cmd = message.text.split(" ", 1)
    if len(parts_cmd) < 2:
        return await message.answer(
            "Формат: `/task_create Название | Описание | 50 | https://link | simple`",
            parse_mode="Markdown"
        )
    parts = [p.strip() for p in parts_cmd[1].split("|")]
    if len(parts) < 3:
        return await message.answer("Минимум 3 поля", parse_mode="Markdown")
    try:
        title, desc, reward = parts[0], parts[1], float(parts[2])
        link = parts[3] if len(parts) >= 4 and parts[3] else None
        ttype = parts[4].lower() if len(parts) >= 5 and parts[4] else "simple"
        async with st.db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO tasks (title, description, reward, link, task_type) VALUES ($1,$2,$3,$4,$5) RETURNING id",
                title, desc, reward, link, ttype
            )
        await message.answer(f"✅ Задание #{row['id']} создано")
    except Exception as e:
        await message.answer(f"❌ Ошибка: {e}")


@st.dp.message(Command("task_list"))
async def cmd_task_list(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    async with st.db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM tasks ORDER BY id DESC")
    if not rows:
        return await message.answer("Заданий нет")
    lines = ["📋 **Задания:**\n"]
    for r in rows:
        active = "🟢" if r["is_active"] else "🔴"
        lines.append(f"{active} #{r['id']} — {r['title']} (+{r['reward']} GRAM)")
    await message.answer("\n".join(lines), parse_mode="Markdown")


@st.dp.message(Command("task_delete"))
async def cmd_task_delete(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split()
    if len(args) < 2:
        return await message.answer("Формат: `/task_delete ID`", parse_mode="Markdown")
    try:
        tid = int(args[1])
        async with st.db_pool.acquire() as conn:
            await conn.execute("DELETE FROM tasks WHERE id = $1", tid)
            await conn.execute("DELETE FROM task_clicks WHERE task_id = $1", tid)
            await conn.execute("DELETE FROM task_completions WHERE task_id = $1", tid)
        await message.answer(f"🗑 Задание #{tid} удалено")
    except Exception as e:
        await message.answer(f"❌ Ошибка: {e}")


# ===== ADMIN RESTRICTIONS =====

GAMES_LIST = ("mines", "upgrade", "crash", "dice", "escape", "reis", "plinko", "cow", "cases", "pvp")


def _parse_duration_days(arg):
    if not arg:
        return None
    if arg.lower() in ("inf", "infinity", "∞", "forever"):
        return None
    try:
        d = int(arg)
        if d <= 0:
            return None
        return d
    except Exception:
        return None


@st.dp.message(Command("admin", "help_admin"))
async def cmd_admin_help(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    await message.answer(
        "🛠 **Админ-команды**\n\n"
        "**Блокировки игроков** (можно `@username` или числовой id):\n"
        "`/ban_withdraw <@username|id|all> [days] [reason]`\n"
        "`/unban_withdraw <@username|id|all>`\n"
        "`/ban_game <game|all> <@username|id|all> [days] [reason]`\n"
        "`/unban_game <game|all> <@username|id|all>`\n"
        "`/ban_user <@username|id> [days] [reason]` — всё сразу\n"
        "`/unban_user <@username|id>`\n"
        "`/restrictions <@username|id>` — показать ограничения\n\n"
        "**Игроки:**\n"
        "`/users [page]` — список игроков\n"
        "`/userinfo <@username|id>` — карточка игрока\n"
        "`/addbalance <@username|id> <amount>` — прибавить\n"
        "`/setbalance <@username|id> <amount>` — установить\n"
        "`/resetuser <@username|id>` — сбросить wager/ref/bonus\n"
        "`/pending_withdraws` — pending-заявки на вывод\n"
        "`/active_games` — активные игры\n\n"
        "**Промокоды:**\n"
        "`/promo` — справка\n"
        "`/promo_create CODE balance|bonus VALUE [max_uses] [days]`\n"
        "`/promo_case CODE req_deposit dep_days req_refs refs_days [max_uses] [days]`\n"
        "`/promo_list`, `/promo_delete CODE`\n\n"
        "**Рассылка / статистика:**\n"
        "`/broadcast <текст>` или реплаем — рассылка всем\n"
        "`/stats` — общая статистика\n"
        "`/update_prices` — обновить цены NFT\n\n"
        "**Глобально:**\n"
        "`/maintenance on|off`\n"
        "`/settings` — показать настройки\n\n"
        "**Игры:** " + ", ".join(GAMES_LIST),
        parse_mode="Markdown"
    )


@st.dp.message(Command("ban_withdraw"))
async def cmd_ban_withdraw(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split(maxsplit=3)
    if len(args) < 2:
        return await message.answer(
            "Формат: `/ban_withdraw <@username|id|all> [days] [reason]`",
            parse_mode="Markdown"
        )
    target = args[1]
    days = _parse_duration_days(args[2]) if len(args) >= 3 else None
    reason = args[3] if len(args) >= 4 else "Решение администрации"

    if target.lower() == "all":
        await db.set_setting("withdraw_disabled", True)
        await message.answer("🚫 Вывод средств **заблокирован глобально**", parse_mode="Markdown")
        return

    uid = await db.resolve_user(target)
    if not uid:
        return await message.answer(f"❌ Не нашёл пользователя `{target}`", parse_mode="Markdown")

    until = datetime.now() + timedelta(days=days) if days else None
    async with st.db_pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO user_restrictions (user_id, restriction, until, reason) VALUES ($1, 'withdraw', $2, $3)
            ON CONFLICT (user_id, restriction) DO UPDATE SET until = EXCLUDED.until, reason = EXCLUDED.reason
        """, uid, until, reason)
    until_txt = f"до {until.strftime('%Y-%m-%d %H:%M')}" if until else "навсегда"
    await message.answer(
        f"🚫 Вывод для `{target}` (id `{uid}`) заблокирован {until_txt}\nПричина: {reason}",
        parse_mode="Markdown"
    )


@st.dp.message(Command("unban_withdraw"))
async def cmd_unban_withdraw(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split()
    if len(args) < 2:
        return await message.answer(
            "Формат: `/unban_withdraw <@username|id|all>`",
            parse_mode="Markdown"
        )
    target = args[1]

    if target.lower() == "all":
        await db.set_setting("withdraw_disabled", False)
        async with st.db_pool.acquire() as conn:
            await conn.execute("DELETE FROM user_restrictions WHERE restriction = 'withdraw'")
        await message.answer("✅ Глобальная блокировка вывода снята")
        return

    uid = await db.resolve_user(target)
    if not uid:
        return await message.answer(f"❌ Не нашёл пользователя `{target}`", parse_mode="Markdown")

    async with st.db_pool.acquire() as conn:
        await conn.execute(
            "DELETE FROM user_restrictions WHERE user_id = $1 AND restriction = 'withdraw'", uid
        )
    await message.answer(
        f"✅ Вывод для `{target}` (id `{uid}`) разблокирован",
        parse_mode="Markdown"
    )


@st.dp.message(Command("ban_game"))
async def cmd_ban_game(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split(maxsplit=4)
    if len(args) < 3:
        return await message.answer(
            "Формат: `/ban_game <game|all> <@username|id|all> [days] [reason]`",
            parse_mode="Markdown"
        )
    game = args[1].lower()
    target = args[2]
    days = _parse_duration_days(args[3]) if len(args) >= 4 else None
    reason = args[4] if len(args) >= 5 else "Решение администрации"

    if game != "all" and game not in GAMES_LIST:
        return await message.answer(f"❌ Неизвестная игра. Доступные: {', '.join(GAMES_LIST)}")

    if target.lower() == "all":
        s = await db.get_settings()
        g = dict(s.get("games_disabled", {}))
        if game == "all":
            for gg in GAMES_LIST:
                g[gg] = True
        else:
            g[game] = True
        await db.set_setting("games_disabled", g)
        await message.answer(
            f"🚫 Игры **{game if game != 'all' else 'все'}** заблокированы глобально",
            parse_mode="Markdown"
        )
        return

    uid = await db.resolve_user(target)
    if not uid:
        return await message.answer(f"❌ Не нашёл пользователя `{target}`", parse_mode="Markdown")

    until = datetime.now() + timedelta(days=days) if days else None
    restrictions_to_add = GAMES_LIST if game == "all" else [game]
    async with st.db_pool.acquire() as conn:
        for r in restrictions_to_add:
            await conn.execute("""
                INSERT INTO user_restrictions (user_id, restriction, until, reason) VALUES ($1, $2, $3, $4)
                ON CONFLICT (user_id, restriction) DO UPDATE SET until = EXCLUDED.until, reason = EXCLUDED.reason
            """, uid, r, until, reason)

    until_txt = f"до {until.strftime('%Y-%m-%d %H:%M')}" if until else "навсегда"
    await message.answer(
        f"🚫 Игра/игры `{game}` для `{target}` (id `{uid}`) заблокированы {until_txt}\nПричина: {reason}",
        parse_mode="Markdown"
    )


@st.dp.message(Command("unban_game"))
async def cmd_unban_game(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split()
    if len(args) < 3:
        return await message.answer(
            "Формат: `/unban_game <game|all> <@username|id|all>`",
            parse_mode="Markdown"
        )
    game = args[1].lower()
    target = args[2]

    if target.lower() == "all":
        if game == "all":
            await db.set_setting("games_disabled", {})
        else:
            s = await db.get_settings()
            g = dict(s.get("games_disabled", {}))
            g[game] = False
            await db.set_setting("games_disabled", g)
        await message.answer(f"✅ Глобальная блокировка игры `{game}` снята", parse_mode="Markdown")
        return

    uid = await db.resolve_user(target)
    if not uid:
        return await message.answer(f"❌ Не нашёл пользователя `{target}`", parse_mode="Markdown")

    async with st.db_pool.acquire() as conn:
        if game == "all":
            await conn.execute(
                "DELETE FROM user_restrictions WHERE user_id = $1 AND restriction = ANY($2::text[])",
                uid, list(GAMES_LIST)
            )
        else:
            await conn.execute(
                "DELETE FROM user_restrictions WHERE user_id = $1 AND restriction = $2", uid, game
            )
    await message.answer(
        f"✅ Игра `{game}` для `{target}` (id `{uid}`) разблокирована",
        parse_mode="Markdown"
    )


@st.dp.message(Command("ban_user"))
async def cmd_ban_user(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split(maxsplit=3)
    if len(args) < 2:
        return await message.answer("Формат: `/ban_user <@username|id> [days] [reason]`", parse_mode="Markdown")
    target = args[1]
    uid = await db.resolve_user(target)
    if not uid:
        return await message.answer(f"❌ Не нашёл пользователя `{target}`", parse_mode="Markdown")
    days = _parse_duration_days(args[2]) if len(args) >= 3 else None
    reason = args[3] if len(args) >= 4 else "Решение администрации"
    until = datetime.now() + timedelta(days=days) if days else None

    restrictions_to_add = list(GAMES_LIST) + ["withdraw"]
    async with st.db_pool.acquire() as conn:
        for r in restrictions_to_add:
            await conn.execute("""
                INSERT INTO user_restrictions (user_id, restriction, until, reason) VALUES ($1, $2, $3, $4)
                ON CONFLICT (user_id, restriction) DO UPDATE SET until = EXCLUDED.until, reason = EXCLUDED.reason
            """, uid, r, until, reason)

    until_txt = f"до {until.strftime('%Y-%m-%d %H:%M')}" if until else "навсегда"
    await message.answer(
        f"🚫 Пользователь `{target}` (id `{uid}`) заблокирован {until_txt}\n"
        f"Вывод + все игры\nПричина: {reason}",
        parse_mode="Markdown"
    )


@st.dp.message(Command("unban_user"))
async def cmd_unban_user(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split()
    if len(args) < 2:
        return await message.answer("Формат: `/unban_user <@username|id>`", parse_mode="Markdown")
    target = args[1]
    uid = await db.resolve_user(target)
    if not uid:
        return await message.answer(f"❌ Не нашёл пользователя `{target}`", parse_mode="Markdown")
    async with st.db_pool.acquire() as conn:
        await conn.execute("DELETE FROM user_restrictions WHERE user_id = $1", uid)
    await message.answer(
        f"✅ Пользователь `{target}` (id `{uid}`) разблокирован полностью",
        parse_mode="Markdown"
    )


@st.dp.message(Command("restrictions"))
async def cmd_restrictions(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split()
    if len(args) < 2:
        return await message.answer("Формат: `/restrictions <@username|id>`", parse_mode="Markdown")
    target = args[1]
    uid = await db.resolve_user(target)
    if not uid:
        return await message.answer(f"❌ Не нашёл пользователя `{target}`", parse_mode="Markdown")

    async with st.db_pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT restriction, until, reason FROM user_restrictions
            WHERE user_id = $1 AND (until IS NULL OR until > NOW())
            ORDER BY restriction
        """, uid)

    if not rows:
        return await message.answer(
            f"✅ У `{target}` (id `{uid}`) нет активных ограничений",
            parse_mode="Markdown"
        )

    lines = [f"🚫 **Ограничения `{target}` (id `{uid}`):**\n"]
    for r in rows:
        until = r['until']
        until_txt = "навсегда" if not until else until.strftime('%Y-%m-%d %H:%M')
        lines.append(f"• `{r['restriction']}` — {until_txt} — {r['reason'] or ''}")
    await message.answer("\n".join(lines), parse_mode="Markdown")


# ===== GLOBAL SETTINGS =====

@st.dp.message(Command("maintenance"))
async def cmd_maintenance(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    args = message.text.split()
    if len(args) < 2 or args[1].lower() not in ("on", "off"):
        return await message.answer("Формат: `/maintenance on|off`", parse_mode="Markdown")
    val = args[1].lower() == "on"
    await db.set_setting("maintenance", val)
    await message.answer(
        f"{'🔧 Сервер на техобслуживании (API закрыт)' if val else '✅ Техобслуживание выключено'}",
        parse_mode="Markdown"
    )


@st.dp.message(Command("settings"))
async def cmd_settings(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    s = await db.get_settings()
    lines = ["⚙️ **Текущие настройки:**\n"]
    lines.append(f"maintenance: `{s.get('maintenance', False)}`")
    lines.append(f"withdraw_disabled: `{s.get('withdraw_disabled', False)}`")
    games = s.get("games_disabled", {})
    if isinstance(games, dict):
        active = [k for k, v in games.items() if v]
        if active:
            lines.append(f"games_disabled: `{', '.join(active)}`")
        else:
            lines.append("games_disabled: `—`")
    await message.answer("\n".join(lines), parse_mode="Markdown")


# ===== STATS / BROADCAST / GAMES / WITHDRAWS / UPDATE_PRICES =====

@st.dp.message(Command("pending_withdraws"))
async def cmd_pending_withdraws(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    async with st.db_pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT w.id, w.user_id, w.amount, w.wallet, w.created_at, u.username, u.first_name
            FROM withdrawals w LEFT JOIN users u ON u.user_id = w.user_id
            WHERE w.status = 'pending'
            ORDER BY w.id ASC LIMIT 50
        """)
    if not rows:
        return await message.answer("📭 Нет pending-заявок на вывод.")
    lines = [f"📤 **Pending-выводы ({len(rows)}):**\n"]
    for r in rows:
        uname = f"@{r['username']}" if r['username'] else (r['first_name'] or "—")
        lines.append(f"#{r['id']} · {uname} (`{r['user_id']}`) · **{float(r['amount']):.2f} GRAM** · `{r['wallet']}`")
    await message.answer("\n".join(lines), parse_mode="Markdown")


@st.dp.message(Command("active_games"))
async def cmd_active_games(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    try:
        async with st.db_pool.acquire() as conn:
            dl = await conn.fetchval("SELECT COUNT(*) FROM dice_ladders")
            cow = await conn.fetchval("SELECT COUNT(*) FROM cow_games")
    except Exception:
        dl, cow = 0, 0
    lines = [
        "🎮 **Активные игры в памяти:**",
        f"• Mines: `{len(st.active_mines_games)}`",
        f"• Reis: `{len(st.active_reis)}`",
        f"• Crash: `{len(st.active_crash_games)}`",
        f"• Dice Ladder (БД): `{dl}`",
        f"• Cow (БД): `{cow}`",
    ]
    await message.answer("\n".join(lines), parse_mode="Markdown")


@st.dp.message(Command("stats"))
async def cmd_stats(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    async with st.db_pool.acquire() as conn:
        users_total = await conn.fetchval("SELECT COUNT(*) FROM users")
        dep_sum = await conn.fetchval("SELECT COALESCE(SUM(amount), 0) FROM deposits")
        dep_cnt = await conn.fetchval("SELECT COUNT(*) FROM deposits")
        wd_pending = await conn.fetchval("SELECT COUNT(*) FROM withdrawals WHERE status = 'pending'")
        wd_done = await conn.fetchval("SELECT COUNT(*) FROM withdrawals WHERE status = 'completed'")
        wd_sum = await conn.fetchval("SELECT COALESCE(SUM(amount), 0) FROM withdrawals WHERE status = 'completed'")
        games_bal = await conn.fetchval("SELECT COALESCE(SUM(balance), 0) FROM users")
        promo_cnt = await conn.fetchval("SELECT COUNT(*) FROM promo_codes")
        task_cnt = await conn.fetchval("SELECT COUNT(*) FROM tasks")
        checks_active = await conn.fetchval("SELECT COUNT(*) FROM checks WHERE status = 'active'")

    lines = [
        "📊 **Статистика**",
        f"👥 Пользователей: `{users_total}`",
        f"💰 Суммарный баланс: `{float(games_bal or 0):.2f}` GRAM",
        f"📥 Депозитов: `{dep_cnt}` на `{float(dep_sum or 0):.2f}` GRAM",
        f"📤 Выводов: pending `{wd_pending}`, completed `{wd_done}` на `{float(wd_sum or 0):.2f}` GRAM",
        f"🎟 Активных чеков: `{checks_active}`",
        f"🎁 Промокодов: `{promo_cnt}`",
        f"📋 Заданий: `{task_cnt}`",
    ]
    await message.answer("\n".join(lines), parse_mode="Markdown")


@st.dp.message(Command("broadcast"))
async def cmd_broadcast(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
    import asyncio as _aio

    text = None
    if message.reply_to_message:
        text = message.reply_to_message.text or message.reply_to_message.caption or ""
    else:
        parts = message.text.split(maxsplit=1)
        if len(parts) >= 2:
            text = parts[1]

    if not text:
        return await message.answer(
            "🛠 Использование: `/broadcast <текст>` или реплаем на сообщение с текстом.",
            parse_mode="Markdown"
        )

    async with st.db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM users")

    total = len(rows)
    if total == 0:
        return await message.answer("👥 Нет пользователей для рассылки.")

    await message.answer(f"📣 Начинаю рассылку на `{total}` пользователей...", parse_mode="Markdown")

    sent = 0
    failed = 0
    blocked = 0
    for i, r in enumerate(rows, 1):
        uid = int(r['user_id'])
        try:
            await st.bot.send_message(uid, text)
            sent += 1
        except TelegramForbiddenError:
            blocked += 1
        except TelegramRetryAfter as e:
            await _aio.sleep(int(e.retry_after) + 1)
            try:
                await st.bot.send_message(uid, text)
                sent += 1
            except Exception:
                failed += 1
        except Exception as e:
            failed += 1
            logging.warning(f"[BROADCAST] {uid}: {e}")
        if i % 25 == 0:
            try:
                await message.answer(
                    f"⏳ Прогресс: {i}/{total} (отправлено {sent}, ошибок {failed}, заблокировали {blocked})"
                )
            except Exception:
                pass
            await _aio.sleep(1.0)

    await message.answer(
        f"✅ Рассылка завершена.\n"
        f"Отправлено: `{sent}`\n"
        f"Ошибок: `{failed}`\n"
        f"Заблокировали бота: `{blocked}`",
        parse_mode="Markdown"
    )


@st.dp.message(Command("update_prices"))
async def cmd_update_prices(message: types.Message):
    if message.from_user.id != st.ADMIN_TELEGRAM_ID:
        return
    from app_prices import update_prices_once
    await message.answer("⏳ Обновляю цены с fragment.com…")
    try:
        await update_prices_once()
        async with st.db_pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT slug, price, updated_at FROM gift_prices ORDER BY price ASC LIMIT 5"
            )
        lines = ["✅ Цены обновлены. Топ-5 дешёвых:"]
        for r in rows:
            lines.append(f"• `{r['slug']}` — `{r['price']}` GRAM ({r['updated_at']:%H:%M})")
        await message.answer("\n".join(lines), parse_mode="Markdown")
    except Exception as e:
        await message.answer(f"❌ Ошибка: {e}")


# ===== CALLBACKS =====

@st.dp.callback_query(lambda c: c.data == "deposit_ton")
async def process_payments(callback: types.CallbackQuery):
    await callback.message.answer("Пополнение: Web App → Профиль → Пополнить.")
    await callback.answer()


@st.dp.callback_query(lambda c: c.data == "noop")
async def process_noop(callback: types.CallbackQuery):
    await callback.answer()


@st.dp.callback_query(lambda c: c.data.startswith("wd_"))
async def process_withdrawal_admin(callback: types.CallbackQuery):
    if callback.from_user.id != st.ADMIN_TELEGRAM_ID:
        return await callback.answer("Нет прав", show_alert=True)
    action, wd_id = callback.data.split("_")[1], int(callback.data.split("_")[2])
    async with st.db_pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT user_id, amount, wallet, status FROM withdrawals WHERE id = $1 FOR UPDATE", wd_id
            )
            if not row or row['status'] != 'pending':
                return await callback.answer("Заявка уже обработана!", show_alert=True)
            user_id, amount, wallet = row['user_id'], row['amount'], row['wallet']
            if action == "approve":
                await conn.execute("UPDATE withdrawals SET status = 'completed' WHERE id = $1", wd_id)
            elif action == "reject":
                await conn.execute("UPDATE withdrawals SET status = 'rejected' WHERE id = $1", wd_id)
                await conn.execute("UPDATE users SET balance = balance + $1 WHERE user_id = $2", amount, user_id)

    if action == "approve":
        try:
            await st.bot.send_message(
                user_id,
                f"✅ Ваша заявка на вывод **{amount} GRAM** в обработке.\n"
                f"Обработка занимает до недели.\n"
                f"В случае вопросов пишите в поддержку @Gl_moderator",
                parse_mode="Markdown"
            )
        except Exception:
            pass
        await callback.message.edit_text(f"{callback.message.text}\n\n**СТАТУС:** ✅ ПРИНЯТА")
    elif action == "reject":
        try:
            await st.bot.send_message(
                user_id,
                f"❌ Ваша заявка на вывод **{amount} GRAM** отклонена.\n"
                f"Средства возвращены на баланс.",
                parse_mode="Markdown"
            )
        except Exception:
            pass
        await callback.message.edit_text(f"{callback.message.text}\n\n**СТАТУС:** ❌ ОТКЛОНЕНА")
    await callback.answer()