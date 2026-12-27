# --- START OF FILE app_prices.py ---
"""
Цены NFT (fragment.com), список подарков, кейсы (CASE_DEFS),
фоновые лупы: обновление цен и истечение чеков.
"""
import re
import time
import math
import random
import logging
import asyncio
from datetime import datetime, timedelta

import aiohttp

import app_state as st
import app_db as db


# ===== ПОДАРКИ (те же 45, что в Upgrade) =====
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

# Актуальные fallback-цены (на случай, если fragment.com недоступен)
FALLBACK_PRICES = {
    "bigyear":8,"icecream":8,"candycane":8,"homemadecake":9,"stellarrocket":9,"lushbouquet":10,
    "santahat":10,"berrybox":12,"hangingstar":13,"crystalball":15,"flyingbroom":15,"lovepotion":17,
    "trappedheart":19,"skystilettos":21,"cupidcharm":26,"khabibspapakha":28,"blingbinky":30,
    "rarebird":31,"electricskull":36,"eternalrose":36,"diamondring":37,"toybear":37,"genielamp":41,
    "signetring":41,"voodoodoll":44,"nekohelmet":46,"bondedring":46,"swisswatch":66,"gemsignet":73,
    "minioscar":79,"artisanbrick":86,"westsidesign":129,"lootbag":142,"astralshard":148,
    "mightyarm":151,"heroichelmet":200,"durovsglasses":230,"preciouspeach":291,"scaredcat":300,
    "durovscap":471,"resistancedog":801,"heartlocket":1445,"intelligencecup":3100,
    "algorithmcup":3451,"plushpepe":7001,
}

# ===== КЕЙСЫ =====
# NFT-призы задаются только slug'ом + chance, цена/имя/картинка подставляются
# из gift_prices (актуально) и формулы fragment.com/file/gifts/{slug}/original.webp.
# GRAM-призы — name/price/chance как есть.
# promo_only: True — кейс виден/доступен только по промокоду типа case_unlock.
CASE_DEFS = [
    {"id": "free", "name": "Free Case", "price": 0.0, "chest": "free",
     "bg": "linear-gradient(160deg,#1e2a4a,#070a0f)",
     "prizes": [
         {"type": "ton", "name": "0.01 GRAM", "price": 0.01, "chance": 70},
         {"type": "ton", "name": "0.05 GRAM", "price": 0.05, "chance": 25},
         {"type": "ton", "name": "0.2 GRAM",  "price": 0.2,  "chance": 4.5},
         {"type": "nft", "slug": "toybear",      "chance": 0.25},
         {"type": "nft", "slug": "eternalrose",  "chance": 0.15},
         {"type": "nft", "slug": "santahat",     "chance": 0.10},
     ]},
    {"id": "stone", "name": "Stone Case", "price": 0.5, "chest": "stone",
     "bg": "linear-gradient(160deg,#2a2f3a,#070a0f)",
     "prizes": [
         {"type": "ton", "name": "0.1 GRAM", "price": 0.1, "chance": 55},
         {"type": "ton", "name": "0.5 GRAM", "price": 0.5, "chance": 36},
         {"type": "ton", "name": "2 GRAM",   "price": 2.0, "chance": 7.5},
         {"type": "nft", "slug": "santahat",     "chance": 0.7},
         {"type": "nft", "slug": "candycane",    "chance": 0.5},
         {"type": "nft", "slug": "blingbinky",   "chance": 0.2},
         {"type": "nft", "slug": "toybear",      "chance": 0.1},
     ]},
    {"id": "gold", "name": "Gold Case", "price": 1.0, "chest": "gold",
     "bg": "linear-gradient(160deg,#3a2f12,#070a0f)",
     "prizes": [
         {"type": "ton", "name": "0.3 GRAM", "price": 0.3, "chance": 54},
         {"type": "ton", "name": "1 GRAM",   "price": 1.0, "chance": 37},
         {"type": "ton", "name": "5 GRAM",   "price": 5.0, "chance": 7.5},
         {"type": "nft", "slug": "candycane",    "chance": 0.7},
         {"type": "nft", "slug": "icecream",     "chance": 0.5},
         {"type": "nft", "slug": "bigyear",      "chance": 0.2},
         {"type": "nft", "slug": "homemadecake", "chance": 0.1},
     ]},
    {"id": "diamond", "name": "Diamond Case", "price": 2.0, "chest": "diamond",
     "bg": "linear-gradient(160deg,#0f2a3a,#070a0f)",
     "prizes": [
         {"type": "ton", "name": "0.6 GRAM", "price": 0.6, "chance": 54},
         {"type": "ton", "name": "2 GRAM",   "price": 2.0, "chance": 37},
         {"type": "ton", "name": "10 GRAM",  "price": 10.0,"chance": 7.5},
         {"type": "nft", "slug": "icecream",     "chance": 0.7},
         {"type": "nft", "slug": "homemadecake", "chance": 0.5},
         {"type": "nft", "slug": "berrybox",     "chance": 0.2},
         {"type": "nft", "slug": "hangingstar",  "chance": 0.1},
     ]},
    {"id": "amethyst", "name": "Amethyst Case", "price": 5.0, "chest": "amethyst",
     "bg": "linear-gradient(160deg,#2a1a4a,#070a0f)",
     "prizes": [
         {"type": "ton", "name": "1.5 GRAM", "price": 1.5, "chance": 54},
         {"type": "ton", "name": "5 GRAM",   "price": 5.0, "chance": 37},
         {"type": "ton", "name": "25 GRAM",  "price": 25.0,"chance": 7.5},
         {"type": "nft", "slug": "hangingstar",  "chance": 0.7},
         {"type": "nft", "slug": "crystalball",  "chance": 0.5},
         {"type": "nft", "slug": "lovepotion",   "chance": 0.2},
         {"type": "nft", "slug": "trappedheart", "chance": 0.1},
     ]},
    {"id": "emerald", "name": "Emerald Case", "price": 10.0, "chest": "emerald",
     "bg": "linear-gradient(160deg,#0f3a22,#070a0f)",
     "prizes": [
         {"type": "ton", "name": "3 GRAM",   "price": 3.0, "chance": 54},
         {"type": "ton", "name": "10 GRAM",  "price": 10.0,"chance": 37},
         {"type": "ton", "name": "50 GRAM",  "price": 50.0,"chance": 7.5},
         {"type": "nft", "slug": "trappedheart", "chance": 0.7},
         {"type": "nft", "slug": "skystilettos", "chance": 0.5},
         {"type": "nft", "slug": "rarebird",     "chance": 0.2},
         {"type": "nft", "slug": "electricskull","chance": 0.1},
     ]},
    {"id": "obsidian", "name": "Obsidian Case", "price": 50.0, "chest": "obsidian",
     "bg": "linear-gradient(160deg,#1a1a2a,#070a0f)",
     "prizes": [
         {"type": "ton", "name": "15 GRAM",  "price": 15.0,  "chance": 54},
         {"type": "ton", "name": "50 GRAM",  "price": 50.0,  "chance": 37},
         {"type": "ton", "name": "250 GRAM", "price": 250.0, "chance": 7.5},
         {"type": "nft", "slug": "gemsignet",    "chance": 0.7},
         {"type": "nft", "slug": "minioscar",    "chance": 0.5},
         {"type": "nft", "slug": "durovsglasses","chance": 0.2},
         {"type": "nft", "slug": "heartlocket",  "chance": 0.1},
     ]},
    {"id": "legendary", "name": "Legendary Case", "price": 150.0, "chest": "nether",
     "bg": "linear-gradient(160deg,#3a1414,#070a0f)",
     "prizes": [
         {"type": "ton", "name": "40 GRAM",   "price": 40.0,   "chance": 54},
         {"type": "ton", "name": "150 GRAM",  "price": 150.0,  "chance": 37},
         {"type": "ton", "name": "700 GRAM",  "price": 700.0,  "chance": 7.5},
         {"type": "nft", "slug": "durovscap",       "chance": 0.7},
         {"type": "nft", "slug": "resistancedog",   "chance": 0.5},
         {"type": "nft", "slug": "intelligencecup", "chance": 0.2},
         {"type": "nft", "slug": "plushpepe",       "chance": 0.1},
     ]},
    # ===== НОВЫЕ КЕЙСЫ (перенос из deepseek-макета) =====
    {"id": "romantic", "name": "Romantic Case", "price": 2.0, "chest": "romantic",
     "bg": "linear-gradient(160deg,#4a1028,#070a0f)",
     "prizes": [
         {"type": "ton", "name": "0.6 GRAM", "price": 0.6, "chance": 54},
         {"type": "ton", "name": "2 GRAM",   "price": 2.0, "chance": 37},
         {"type": "ton", "name": "10 GRAM",  "price": 10.0,"chance": 7.5},
         {"type": "nft", "slug": "cupidcharm",   "chance": 0.7},
         {"type": "nft", "slug": "trappedheart", "chance": 0.5},
         {"type": "nft", "slug": "lovepotion",   "chance": 0.2},
         {"type": "nft", "slug": "eternalrose",  "chance": 0.1},
     ]},
    {"id": "crypto", "name": "Crypto Case", "price": 3.0, "chest": "crypto",
     "bg": "linear-gradient(160deg,#0f2440,#070a0f)",
     "prizes": [
         {"type": "ton", "name": "1 GRAM",   "price": 1.0, "chance": 54},
         {"type": "ton", "name": "3 GRAM",   "price": 3.0, "chance": 37},
         {"type": "ton", "name": "15 GRAM",  "price": 15.0,"chance": 7.5},
         {"type": "nft", "slug": "heroichelmet", "chance": 0.7},
         {"type": "nft", "slug": "signetring",   "chance": 0.5},
         {"type": "nft", "slug": "swisswatch",   "chance": 0.2},
         {"type": "nft", "slug": "electricskull","chance": 0.1},
     ]},
    {"id": "minecraft", "name": "Minecraft Case", "price": 1.5, "chest": "minecraft",
     "bg": "linear-gradient(160deg,#1f3a14,#070a0f)",
     "prizes": [
         {"type": "ton", "name": "0.5 GRAM", "price": 0.5, "chance": 50},
         {"type": "ton", "name": "1.5 GRAM", "price": 1.5, "chance": 38},
         {"type": "ton", "name": "6 GRAM",   "price": 6.0, "chance": 8},
         {"type": "nft", "slug": "artisanbrick","chance": 0.7},
         {"type": "nft", "slug": "mightyarm",    "chance": 0.5},
         {"type": "nft", "slug": "toybear",      "chance": 0.2},
         {"type": "nft", "slug": "rarebird",     "chance": 0.1},
     ]},
    {"id": "nether", "name": "Nether Case", "price": 5.0, "chest": "nether",
     "bg": "linear-gradient(160deg,#3a1414,#070a0f)",
     "prizes": [
         {"type": "ton", "name": "1.5 GRAM", "price": 1.5, "chance": 54},
         {"type": "ton", "name": "5 GRAM",   "price": 5.0, "chance": 37},
         {"type": "ton", "name": "25 GRAM",  "price": 25.0,"chance": 7.5},
         {"type": "nft", "slug": "electricskull","chance": 0.7},
         {"type": "nft", "slug": "voodoodoll",    "chance": 0.5},
         {"type": "nft", "slug": "khabibspapakha","chance": 0.2},
         {"type": "nft", "slug": "heroichelmet",  "chance": 0.1},
     ]},
       # ===== ПРОМО-КЕЙС (только по промокоду, бесплатный, 1 открытие) =====
    {"id": "promo", "name": "Promo Case", "price": 0.0, "chest": "crypto",
     "promo_only": True,
     "bg": "linear-gradient(160deg,#0f2440,#070a0f)",
     "prizes": [
         {"type": "ton", "name": "0.05 GRAM", "price": 0.05, "chance": 60},
         {"type": "ton", "name": "0.2 GRAM",  "price": 0.2,  "chance": 30},
         {"type": "ton", "name": "0.5 GRAM",  "price": 0.5,  "chance": 7},
         {"type": "nft", "slug": "candycane", "chance": 1.5},
         {"type": "nft", "slug": "santahat",  "chance": 1.0},
         {"type": "nft", "slug": "bigyear",   "chance": 0.4},
         {"type": "nft", "slug": "icecream",  "chance": 0.1},
     ]},
]


# ===== ПАРСЕР ЦЕН FRAGMENT.COM =====

async def fetch_fragment_price(session, slug):
    """Тянет цену с fragment.com. Возвращает float или None."""
    url = f"https://fragment.com/gift/{slug}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://fragment.com/",
    }
    try:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status != 200:
                logging.debug(f"[PRICE] {slug}: status {resp.status}")
                return None
            html = await resp.text()
        for pat in (
            r'"min_price"\s*:\s*"?([0-9]+\.?[0-9]*)"?',
            r'"minPrice"\s*:\s*"?([0-9]+\.?[0-9]*)"?',
            r'tm-section-header__price[^>]*>\s*([0-9]+\.?[0-9]*)',
            r'([0-9]+\.?[0-9]*)\s*TON',
        ):
            m = re.search(pat, html)
            if m:
                try:
                    return float(m.group(1))
                except Exception:
                    pass
        return None
    except Exception as e:
        logging.debug(f"[PRICE] {slug}: {e}")
        return None


async def update_prices_once():
    """Проходит по всем GIFT_SLUGS, обновляет gift_prices."""
    async with aiohttp.ClientSession() as session:
        updated = 0
        for slug, name in GIFT_SLUGS:
            price = await fetch_fragment_price(session, slug)
            if price is None:
                continue
            async with st.db_pool.acquire() as conn:
                await conn.execute("""
                    INSERT INTO gift_prices (slug, name, price, updated_at)
                    VALUES ($1, $2, $3, CURRENT_TIMESTAMP)
                    ON CONFLICT (slug) DO UPDATE
                    SET price = EXCLUDED.price,
                        name = EXCLUDED.name,
                        updated_at = CURRENT_TIMESTAMP
                """, slug, name, price)
            updated += 1
            await asyncio.sleep(0.3)
        logging.info(f"[PRICE] Обновлено {updated}/{len(GIFT_SLUGS)}")


async def price_updater_loop():
    """Первичное заполнение + фоновое обновление раз в 30 минут."""
    try:
        async with st.db_pool.acquire() as conn:
            cnt = await conn.fetchval("SELECT COUNT(*) FROM gift_prices")
            if cnt == 0:
                for slug, name in GIFT_SLUGS:
                    await conn.execute("""
                        INSERT INTO gift_prices (slug, name, price)
                        VALUES ($1, $2, $3)
                        ON CONFLICT (slug) DO NOTHING
                    """, slug, name, FALLBACK_PRICES.get(slug, 1))
    except Exception as e:
        logging.error(f"[PRICE] init failed: {e}")

    while True:
        try:
            await update_prices_once()
        except Exception as e:
            logging.error(f"[PRICE] Ошибка: {e}")
        await asyncio.sleep(30 * 60)


async def check_expiration_loop():
    """Каждые 5 минут ищет истёкшие чеки, возвращает остаток создателю."""
    while True:
        try:
            async with st.db_pool.acquire() as conn:
                async with conn.transaction():
                    expired = await conn.fetch("""
                        SELECT id, creator_id, remaining_activations, amount_per_activation
                        FROM checks
                        WHERE status = 'active' AND expires_at < NOW()
                        FOR UPDATE
                    """)
                    for ch in expired:
                        remaining = int(ch['remaining_activations'] or 0)
                        if remaining > 0:
                            refund = remaining * float(ch['amount_per_activation'])
                            await conn.execute(
                                "UPDATE users SET balance = balance + $1 WHERE user_id = $2",
                                refund, ch['creator_id']
                            )
                        await conn.execute(
                            "UPDATE checks SET status = 'expired' WHERE id = $1",
                            ch['id']
                        )
                        try:
                            refund_txt = (
                                f"\nВозвращено: {remaining * float(ch['amount_per_activation']):.2f} GRAM"
                                if remaining > 0 else ""
                            )
                            await st.bot.send_message(
                                int(ch['creator_id']),
                                f"⏰ Чек истёк (24 часа прошло).{refund_txt}",
                                parse_mode="Markdown"
                            )
                        except Exception:
                            pass
        except Exception as e:
            logging.error(f"[CHECK_EXP] error: {e}")
        await asyncio.sleep(300)
