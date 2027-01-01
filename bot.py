# --- START OF FILE bot.py ---
"""
Entry point. Вся логика в app_* модулях.
"""
import logging
import asyncio
import sys

from aiohttp import web
from aiogram.types import MenuButtonWebApp, WebAppInfo

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    stream=sys.stdout,
)
logging.info("=" * 60)
logging.info("[BOOT] script starting")
logging.info("=" * 60)

# 1) state + db + prices — база
import app_state as st
import app_db as db
import app_prices as prices

# 2) api-модули — регистрируют api_* функции
import app_api_users as api_users
import app_api_games as api_games
import app_api_pvp as api_pvp
import app_api_events as api_events
import app_api_extra as api_extra

# 3) хендлеры — регистрируют @dp.* (важно импортировать до start_polling)
import app_handlers as handlers  # noqa: F401


# ===== WEB ROUTES =====

def setup_routes(app: web.Application):
    r = app.router

    # базовое
    r.add_get("/api/health", api_users.api_health)
    r.add_get("/api/balance", api_users.api_get_balance)

    # юзер / деньги
    r.add_post("/api/deposit", api_users.api_deposit)
    r.add_post("/api/withdraw", api_users.api_withdraw)

    # рефы / daily
    r.add_post("/api/ref/info", api_users.api_ref_info)
    r.add_post("/api/ref/claim", api_users.api_ref_claim)
    r.add_post("/api/daily/info", api_users.api_daily_info)
    r.add_post("/api/daily/claim", api_users.api_daily_claim)

    # уровень / промо
    r.add_post("/api/level/info", api_users.api_level_info)
    r.add_post("/api/level/upgrade", api_users.api_level_upgrade)
    r.add_post("/api/promo/activate", api_users.api_promo_activate)

    # задания (юзер)
    r.add_post("/api/tasks/list", api_users.api_tasks_list)
    r.add_post("/api/tasks/click", api_users.api_tasks_click)
    r.add_post("/api/tasks/claim", api_users.api_tasks_claim)

    # задания (админ)
    r.add_post("/api/admin/tasks_list", api_users.api_admin_tasks_list)
    r.add_post("/api/admin/tasks_create", api_users.api_admin_tasks_create)
    r.add_post("/api/admin/tasks_update", api_users.api_admin_tasks_update)
    r.add_post("/api/admin/tasks_toggle", api_users.api_admin_tasks_toggle)
    r.add_post("/api/admin/tasks_delete", api_users.api_admin_tasks_delete)

    # чеки
    r.add_post("/api/checks/create", api_users.api_checks_create)
    r.add_post("/api/checks/list", api_users.api_checks_list)
    r.add_post("/api/checks/cancel", api_users.api_checks_cancel)
    r.add_post("/api/checks/info", api_users.api_checks_info)
    r.add_post("/api/checks/activate", api_users.api_checks_activate)

    # игры — mines
    r.add_post("/api/mines/start", api_games.api_mines_start)
    r.add_post("/api/mines/click", api_games.api_mines_click)
    r.add_post("/api/mines/cashout", api_games.api_mines_cashout)

    # ice upgrade
    r.add_post("/api/upgrade/play", api_games.api_upgrade_play_ice)

    # escape / reis
    r.add_post("/api/escape/play", api_games.api_escape_play)
    r.add_post("/api/reis/bet", api_games.api_reis_bet)
    r.add_post("/api/reis/play", api_games.api_reis_play)

    # crash
    r.add_post("/api/crash/start", api_games.api_crash_start)
    r.add_post("/api/crash/cashout", api_games.api_crash_cashout)

    # dice
    r.add_post("/api/dice/play", api_games.api_dice_play)
    r.add_post("/api/dice/ladder/start", api_games.api_dice_ladder_start)
    r.add_post("/api/dice/ladder/step", api_games.api_dice_ladder_step)
    r.add_post("/api/dice/ladder/cashout", api_games.api_dice_ladder_cashout)

    # giftwheel
    r.add_post("/api/giftwheel/prices", api_games.api_giftwheel_prices)
    r.add_post("/api/giftwheel/play", api_games.api_giftwheel_play)
    r.add_post("/api/giftwheel/inventory", api_games.api_giftwheel_inventory)
    r.add_post("/api/giftwheel/sell", api_games.api_giftwheel_sell)

    # plinko / cow
    r.add_post("/api/plinko/play", api_games.api_plinko_play)
    r.add_post("/api/cow/start", api_games.api_cow_start)
    r.add_post("/api/cow/step", api_games.api_cow_step)
    r.add_post("/api/cow/cash", api_games.api_cow_cash)

    # cases
    r.add_get("/api/cases/list", api_games.api_cases_list)
    r.add_post("/api/cases/list", api_games.api_cases_list)
    r.add_post("/api/cases/open", api_games.api_cases_open)
    r.add_post("/api/cases/history", api_games.api_cases_history)

    # админ-логи кейсов
    r.add_post("/api/admin/cases_logs", api_games.api_admin_cases_logs)

    # ===== PVP ARENA =====
    r.add_post("/api/pvp/queue/join", api_pvp.api_pvp_queue_join)
    r.add_post("/api/pvp/queue/poll", api_pvp.api_pvp_queue_poll)
    r.add_post("/api/pvp/queue/cancel", api_pvp.api_pvp_queue_cancel)
    r.add_post("/api/pvp/queue/add_bet", api_pvp.api_pvp_queue_add_bet)
    r.add_post("/api/pvp/queue/watch", api_pvp.api_pvp_queue_watch)
    r.add_post("/api/pvp/history", api_pvp.api_pvp_history)


# ===== MAIN =====

async def main():
    logging.info("[MAIN] start")
    try:
        # 1) БД
        await db.init_db()
        if st.db_pool is None:
            logging.error("[MAIN] ❌ db_pool is None — aborting")
            return

        # 2) Веб-сервер
        app = web.Application(middlewares=[api_users.db_middleware])
        setup_routes(app)
        await api_events.init_events()
        api_events.setup(app.router)
        await api_extra.init_extra()
        api_extra.setup(app.router)

        # 3) CORS
        try:
            import aiohttp_cors
            cors = aiohttp_cors.setup(app, defaults={
                "*": aiohttp_cors.ResourceOptions(
                    allow_credentials=True,
                    expose_headers="*",
                    allow_headers="*",
                )
            })
            for route in list(app.router.routes()):
                cors.add(route)
            logging.info("[MAIN] CORS setup OK")
        except Exception as e:
            logging.warning(f"[MAIN] CORS failed: {e}")

        # 4) Запуск сервера
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, st.WEB_SERVER_HOST, st.WEB_SERVER_PORT)
        await site.start()
        logging.info(f"[MAIN] ✅ API Server LISTENING on {st.WEB_SERVER_HOST}:{st.WEB_SERVER_PORT}")

        # 5) Фоновые лупы
        asyncio.create_task(prices.price_updater_loop())
        asyncio.create_task(prices.check_expiration_loop())
        asyncio.create_task(api_events.raffle_loop())
        asyncio.create_task(api_extra.lb_loop())

        # 6) Кнопка меню (WebApp)
        try:
            await st.bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(
                    text="Меню",
                    web_app=WebAppInfo(url=st.GAME_URL),
                )
            )
            logging.info("[MAIN] menu button set")
        except Exception as e:
            logging.error(f"[MAIN] menu button failed: {e}")

        # 7) Polling
        logging.info("[MAIN] ✅ starting polling...")
        try:
            allowed = st.dp.resolve_used_update_types()
            logging.info(f"[MAIN] allowed_updates: {allowed}")
        except Exception as e:
            logging.warning(f"[MAIN] resolve_used_update_types failed: {e}")
            allowed = ["message", "callback_query", "inline_query", "chosen_inline_result"]

        await st.dp.start_polling(st.bot, allowed_updates=allowed)

    except Exception as e:
        logging.error(f"[MAIN] ❌ FATAL: {e}", exc_info=True)
        raise


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as e:
        logging.error(f"[IF-MAIN] ❌ CRASHED: {e}", exc_info=True)
        raise