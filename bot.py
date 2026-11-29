import asyncio
import json
import logging
import os
import re
from pathlib import Path

from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0").strip() or "0")
ENV_PROXY = os.getenv("PROXY_URL", "").strip()

if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")
if not ADMIN_ID:
    raise RuntimeError("Не задана переменная окружения ADMIN_ID")

STATE_FILE = Path("state.json")

DEFAULT_CONFIG = {
    "url": os.getenv("TARGET_URL", "https://playerok.com/telegram/nft?sort=price_ASC").strip(),
    "min_price": int(os.getenv("MIN_PRICE", "150")),
    "max_price": int(os.getenv("MAX_PRICE", "1500")),
    "check_interval": int(os.getenv("CHECK_INTERVAL", "60")),
    "proxy_url": ENV_PROXY,
}

DEFAULT_STOP_WORDS = [
    "доплата", "доплат", "бот", "из бота", "в боте", "рандом",
    "рулетка", "кейс", "крутка", "шанс", "аккаунт", "канал",
    "звезд", "stars", "премиум", "подписка", "услуга", "помощь",
    "гайд", "обучение", "обмен", "скупка", "куплю", "аренда",
    "не нфт", "обычный", "без улучшения", "не улучшен", "розыгрыш"
]

NFT_MARKERS = [
    "t.me/nft", "pepe", "durov", "calendar", "candle", "lol pop",
    "cake", "ring", "cigar", "loot bag", "input key", "skull",
    "star notepad", "jelly bunny", "spy agaric", "kissed frog",
    "vintage", "plush", "candy cane", "whip cupcake", "lunar snake",
    "коллекцион", "улучшен", "мишка", "пепе"
]

CONFIG = dict(DEFAULT_CONFIG)
STOP_WORDS = set(DEFAULT_STOP_WORDS)
SEEN_LOTS: set[str] = set()

GAME_QUERY = """
query Game($slug: String!) {
  game(slug: $slug) {
    id
    slug
    name
    categories {
      id
      slug
      name
    }
  }
}
"""

ITEMS_QUERY = """
query Items($pagination: Pagination, $filter: ItemFilter, $sort: Sort) {
  items(pagination: $pagination, filter: $filter, sort: $sort) {
    edges {
      node {
        id
        slug
        name
        price
        rawPrice
      }
    }
  }
}
"""


def load_state() -> None:
    if not STATE_FILE.exists():
        return
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        saved_cfg = data.get("config", {})
        CONFIG.update(saved_cfg)
        if not CONFIG.get("proxy_url") and ENV_PROXY:
            CONFIG["proxy_url"] = ENV_PROXY
        if "stop_words" in data:
            STOP_WORDS.clear()
            STOP_WORDS.update(data["stop_words"])
    except Exception as e:
        logging.warning(f"Не удалось загрузить state.json: {e}")


def save_state() -> None:
    try:
        payload = {
            "config": CONFIG,
            "stop_words": sorted(STOP_WORDS),
        }
        STATE_FILE.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        logging.warning(f"Не удалось сохранить state.json: {e}")


load_state()

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


def is_junk(title: str, price: float) -> bool:
    """Проверяет, является ли лот мусором."""
    if price < CONFIG["min_price"] or price > CONFIG["max_price"]:
        return True

    text = title.lower()
    for word in STOP_WORDS:
        if word in text:
            return True

    return False


def has_nft_marker(title: str) -> bool:
    """Проверяет явные признаки официального NFT-подарка."""
    text = title.lower()
    if re.search(r"#\d+", text):
        return True
    return any(marker in text for marker in NFT_MARKERS)


def _parse_slugs_from_url(url: str) -> tuple[str, str]:
    """Извлекает game_slug и category_slug из URL вида https://playerok.com/telegram/nft?..."""
    path = url.split("playerok.com", 1)[-1].split("?")[0].strip("/")
    parts = [p for p in path.split("/") if p and p != "apps" and p != "games"]
    game_slug = parts[0] if len(parts) >= 1 else "telegram"
    cat_slug = parts[1] if len(parts) >= 2 else "nft"
    return game_slug, cat_slug


def _extract_from_json(data) -> list[dict]:
    """Рекурсивный поиск карточек товаров в JSON."""
    lots = []

    def walk(obj):
        if isinstance(obj, dict):
            slug = obj.get("slug")
            name = obj.get("name") or obj.get("title")
            price = obj.get("price")
            if price is None:
                price = obj.get("rawPrice")
            item_id = obj.get("id") or slug

            if slug and name and price is not None:
                try:
                    price_val = float(str(price).replace(" ", "").replace("₽", ""))
                    if price_val > 0:
                        lots.append({
                            "id": str(item_id),
                            "title": str(name).strip(),
                            "price": price_val,
                            "url": f"https://playerok.com/products/{slug}",
                        })
                        return
                except (TypeError, ValueError):
                    pass

            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for item in obj:
                walk(item)

    walk(data)
    return lots


def fetch_playerok_lots(debug: bool = False) -> tuple[list[dict], str | None, dict]:
    """Запрашивает ID категории и список лотов напрямую через GraphQL API Playerok."""
    proxy_url = CONFIG.get("proxy_url", "").strip()
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    game_slug, cat_slug = _parse_slugs_from_url(CONFIG["url"])

    diag = {
        "url": CONFIG["url"],
        "slugs": f"{game_slug} / {cat_slug}",
        "status": None,
        "game_gql_status": None,
        "game_gql_error": "",
        "category_id": None,
        "items_gql_status": None,
        "items_gql_error": "",
        "gql_count": 0,
    }

    try:
        session = cffi_requests.Session(impersonate="chrome124")
        # 1. Получаем cookies со страницы
        resp = session.get(
            CONFIG["url"],
            timeout=20,
            proxies=proxies,
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
                "Referer": "https://playerok.com/",
            },
        )
        diag["status"] = resp.status_code
        if resp.status_code != 200:
            return [], f"Playerok вернул статус {resp.status_code}", diag

        gql_headers = {
            "Accept": "*/*",
            "Content-Type": "application/json",
            "Origin": "https://playerok.com",
            "Referer": CONFIG["url"],
            "Accept-Language": "ru-RU,ru;q=0.9",
        }

        # 2. Получаем ID категории через GraphQL query Game
        game_resp = session.post(
            "https://playerok.com/graphql",
            json={
                "operationName": "Game",
                "query": GAME_QUERY,
                "variables": {"slug": game_slug},
            },
            timeout=20,
            proxies=proxies,
            headers=gql_headers,
        )
        diag["game_gql_status"] = game_resp.status_code
        category_id = None

        if game_resp.status_code == 200:
            game_data = game_resp.json()
            if "errors" in game_data:
                diag["game_gql_error"] = str(game_data["errors"])[:200]
            game_obj = (game_data.get("data") or {}).get("game") or {}
            categories = game_obj.get("categories") or []
            for cat in categories:
                if str(cat.get("slug", "")).lower() == cat_slug.lower():
                    category_id = str(cat["id"])
                    break
            if not category_id and categories:
                diag["game_gql_error"] = "Доступные категории: " + ", ".join(
                    str(c.get("slug")) for c in categories[:10]
                )
        else:
            diag["game_gql_error"] = game_resp.text[:200]

        diag["category_id"] = category_id

        # 3. Запрашиваем лоты категории через GraphQL query Items
        lots_gql = []
        if category_id:
            items_resp = session.post(
                "https://playerok.com/graphql",
                json={
                    "operationName": "Items",
                    "query": ITEMS_QUERY,
                    "variables": {
                        "pagination": {"first": 30},
                        "filter": {
                            "gameCategoryId": category_id,
                            "status": ["APPROVED"],
                        },
                        "sort": {
                            "field": "PRICE",
                            "direction": "ASC",
                        },
                    },
                },
                timeout=20,
                proxies=proxies,
                headers=gql_headers,
            )
            diag["items_gql_status"] = items_resp.status_code
            if items_resp.status_code == 200:
                items_data = items_resp.json()
                if "errors" in items_data:
                    diag["items_gql_error"] = str(items_data["errors"])[:200]
                lots_gql = _extract_from_json(items_data)
            else:
                diag["items_gql_error"] = items_resp.text[:200]

        diag["gql_count"] = len(lots_gql)
        unique_lots = {lot["id"]: lot for lot in lots_gql}.values()
        sorted_lots = sorted(unique_lots, key=lambda x: x["price"])
        return sorted_lots, None, diag

    except Exception as e:
        logging.error(f"Ошибка при парсинге Playerok: {e}")
        return [], f"Ошибка запроса: {e}", diag


async def check_and_notify(manual: bool = False) -> None:
    lots, error, _ = await asyncio.to_thread(fetch_playerok_lots, False)
    if error:
        logging.warning(error)
        if manual:
            await bot.send_message(ADMIN_ID, f"⚠️ {error}")
        return

    if not lots:
        if manual:
            await bot.send_message(
                ADMIN_ID,
                "Лоты не найдены. Отправьте /debug, чтобы посмотреть ответ GraphQL API.",
            )
        return

    found_new = 0
    for lot in lots:
        if lot["id"] in SEEN_LOTS:
            continue
        if is_junk(lot["title"], lot["price"]):
            continue

        SEEN_LOTS.add(lot["id"])
        found_new += 1

        badge = "✅ Похоже на настоящий NFT" if has_nft_marker(lot["title"]) else "🔎 Проверить вручную"
        msg = (
            f"🎁 <b>{lot['title']}</b>\n"
            f"💰 Цена: <b>{int(lot['price'])} ₽</b>\n"
            f"📌 Статус: {badge}\n"
            f"🔗 <a href='{lot['url']}'>Открыть на Playerok</a>"
        )
        await bot.send_message(
            ADMIN_ID,
            msg,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        await asyncio.sleep(0.5)

        if found_new >= 5 and not manual:
            break

    if manual and found_new == 0:
        await bot.send_message(
            ADMIN_ID,
            f"Найдено лотов: {len(lots)}, но новых подходящих под фильтр ({CONFIG['min_price']}–{CONFIG['max_price']} ₽) сейчас нет.",
        )


async def monitor_loop() -> None:
    while True:
        await check_and_notify(manual=False)
        await asyncio.sleep(CONFIG["check_interval"])


def is_admin(message: types.Message) -> bool:
    return bool(message.from_user and message.from_user.id == ADMIN_ID)


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    if not is_admin(message):
        return
    proxy_status = "подключён" if CONFIG.get("proxy_url") else "не задан"
    text = (
        "🤖 <b>Мониторинг NFT на Playerok запущен</b>\n\n"
        f"🔗 Раздел: <code>{CONFIG['url']}</code>\n"
        f"💰 Диапазон цен: <b>{CONFIG['min_price']} – {CONFIG['max_price']} ₽</b>\n"
        f"⏱ Интервал: <b>{CONFIG['check_interval']} сек</b>\n"
        f"🚫 Стоп-слов в базе: <b>{len(STOP_WORDS)}</b>\n"
        f"🌐 Прокси: <b>{proxy_status}</b>\n\n"
        "<b>Команды:</b>\n"
        "/check — проверить сейчас\n"
        "/debug — диагностика GraphQL API\n"
        "/setprice 200 1200 — изменить мин/макс цену\n"
        "/seturl ссылка — сменить страницу парсинга\n"
        "/setproxy http://user:pass@ip:port — задать прокси\n"
        "/delproxy — отключить прокси\n"
        "/addstop слово — добавить стоп-слово\n"
        "/delstop слово — удалить стоп-слово\n"
        "/stops — показать список стоп-слов"
    )
    await message.answer(text, parse_mode="HTML", disable_web_page_preview=True)


@dp.message(Command("check"))
async def cmd_check(message: types.Message):
    if not is_admin(message):
        return
    await message.answer("🔍 Проверяю Playerok...")
    await check_and_notify(manual=True)


@dp.message(Command("debug"))
async def cmd_debug(message: types.Message):
    if not is_admin(message):
        return
    await message.answer("🛠 Запрашиваю GraphQL API Playerok...")
    lots, error, diag = await asyncio.to_thread(fetch_playerok_lots, True)
    lines = [
        f"🔗 Slugs: <code>{diag['slugs']}</code>",
        f"📡 Страница HTTP: <b>{diag['status']}</b>",
        f"🎮 GraphQL Game: <b>{diag['game_gql_status']}</b>",
        f"🏷 Category ID: <code>{diag['category_id'] or 'не найден'}</code>",
        f"⚡ GraphQL Items: <b>{diag['items_gql_status']}</b>",
        f"🧩 Найдено лотов: <b>{diag['gql_count']}</b>",
    ]
    if diag["game_gql_error"]:
        lines.append(f"⚠️ Game ответ: <code>{diag['game_gql_error']}</code>")
    if diag["items_gql_error"]:
        lines.append(f"⚠️ Items ответ: <code>{diag['items_gql_error']}</code>")
    if error:
        lines.append(f"⚠️ Ошибка: <code>{error}</code>")
    if lots:
        lines.append("\n<b>Первые 3 найденных лота (до фильтра):</b>")
        for lot in lots[:3]:
            lines.append(f"• {int(lot['price'])} ₽ — {lot['title'][:60]}")
    await message.answer("\n".join(lines), parse_mode="HTML", disable_web_page_preview=True)


@dp.message(Command("setprice"))
async def cmd_setprice(message: types.Message):
    if not is_admin(message):
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        await message.answer("Формат: <code>/setprice 200 1500</code>", parse_mode="HTML")
        return
    min_p, max_p = int(parts[1]), int(parts[2])
    if min_p > max_p:
        await message.answer("Минимальная цена не может быть больше максимальной.")
        return
    CONFIG["min_price"] = min_p
    CONFIG["max_price"] = max_p
    save_state()
    await message.answer(f"✅ Новый диапазон: {min_p} – {max_p} ₽")


@dp.message(Command("seturl"))
async def cmd_seturl(message: types.Message):
    if not is_admin(message):
        return
    url = (message.text or "").replace("/seturl", "", 1).strip()
    if not url.startswith("http"):
        await message.answer("Формат: <code>/seturl https://playerok.com/telegram/nft?sort=price_ASC</code>", parse_mode="HTML")
        return
    CONFIG["url"] = url
    SEEN_LOTS.clear()
    save_state()
    await message.answer(f"✅ Новый URL сохранён:\n<code>{url}</code>", parse_mode="HTML", disable_web_page_preview=True)


@dp.message(Command("setproxy"))
async def cmd_setproxy(message: types.Message):
    if not is_admin(message):
        return
    proxy = (message.text or "").replace("/setproxy", "", 1).strip()
    if not proxy:
        await message.answer("Формат: <code>/setproxy http://user:pass@ip:port</code>", parse_mode="HTML")
        return
    CONFIG["proxy_url"] = proxy
    save_state()
    await message.answer("✅ Прокси сохранён.")


@dp.message(Command("delproxy"))
async def cmd_delproxy(message: types.Message):
    if not is_admin(message):
        return
    CONFIG["proxy_url"] = ""
    save_state()
    await message.answer("✅ Прокси отключён.")


@dp.message(Command("addstop"))
async def cmd_addstop(message: types.Message):
    if not is_admin(message):
        return
    word = (message.text or "").replace("/addstop", "", 1).strip().lower()
    if not word:
        await message.answer("Формат: <code>/addstop доплата</code>", parse_mode="HTML")
        return
    STOP_WORDS.add(word)
    save_state()
    await message.answer(f"🚫 Слово «{word}» добавлено в фильтр.")


@dp.message(Command("delstop"))
async def cmd_delstop(message: types.Message):
    if not is_admin(message):
        return
    word = (message.text or "").replace("/delstop", "", 1).strip().lower()
    if word not in STOP_WORDS:
        await message.answer(f"Слова «{word}» нет в списке.")
        return
    STOP_WORDS.remove(word)
    save_state()
    await message.answer(f"✅ Слово «{word}» удалено из фильтра.")


@dp.message(Command("stops"))
async def cmd_stops(message: types.Message):
    if not is_admin(message):
        return
    words_list = ", ".join(sorted(STOP_WORDS))
    await message.answer(f"🚫 <b>Стоп-слова ({len(STOP_WORDS)}):</b>\n{words_list}", parse_mode="HTML")


async def main() -> None:
    logging.info("Запуск бота мониторинга Playerok...")
    asyncio.create_task(monitor_loop())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
