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
PROXY_URL = os.getenv("PROXY_URL", "").strip()

if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")
if not ADMIN_ID:
    raise RuntimeError("Не задана переменная окружения ADMIN_ID")

STATE_FILE = Path("state.json")

DEFAULT_CONFIG = {
    "url": "https://playerok.com/apps/telegram/nft",
    "min_price": int(os.getenv("MIN_PRICE", "150")),
    "max_price": int(os.getenv("MAX_PRICE", "1500")),
    "check_interval": int(os.getenv("CHECK_INTERVAL", "60")),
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
    "vintage", "plush", "коллекцион", "улучшен", "мишка", "пепе"
]

CONFIG = dict(DEFAULT_CONFIG)
STOP_WORDS = set(DEFAULT_STOP_WORDS)
SEEN_LOTS: set[str] = set()


def load_state() -> None:
    if not STATE_FILE.exists():
        return
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        CONFIG.update(data.get("config", {}))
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


def fetch_playerok_lots() -> tuple[list[dict], str | None]:
    """Загружает страницу Playerok и извлекает лоты из __NEXT_DATA__."""
    proxies = {"http": PROXY_URL, "https": PROXY_URL} if PROXY_URL else None
    try:
        resp = cffi_requests.get(
            CONFIG["url"],
            impersonate="chrome124",
            timeout=20,
            proxies=proxies,
            headers={
                "Accept-Language": "ru-RU,ru;q=0.9",
                "Referer": "https://playerok.com/",
            },
        )
        if resp.status_code != 200:
            return [], f"Playerok вернул статус {resp.status_code}"

        soup = BeautifulSoup(resp.text, "html.parser")
        next_data_tag = soup.find("script", id="__NEXT_DATA__")
        if not next_data_tag or not next_data_tag.string:
            return [], "Не найден блок __NEXT_DATA__ (возможно, сработала защита Cloudflare — нужен PROXY_URL)."

        data = json.loads(next_data_tag.string)
        lots = []

        def extract_items(obj):
            if isinstance(obj, dict):
                if "id" in obj and "name" in obj and "price" in obj and "slug" in obj:
                    try:
                        price_val = float(obj["price"])
                    except (TypeError, ValueError):
                        return
                    lots.append({
                        "id": str(obj["id"]),
                        "title": str(obj["name"]).strip(),
                        "price": price_val,
                        "url": f"https://playerok.com/products/{obj['slug']}",
                    })
                else:
                    for v in obj.values():
                        extract_items(v)
            elif isinstance(obj, list):
                for item in obj:
                    extract_items(item)

        extract_items(data)

        unique_lots = {lot["id"]: lot for lot in lots}.values()
        sorted_lots = sorted(unique_lots, key=lambda x: x["price"])
        return sorted_lots, None

    except Exception as e:
        logging.error(f"Ошибка при парсинге Playerok: {e}")
        return [], f"Ошибка запроса: {e}"


async def check_and_notify(manual: bool = False) -> None:
    lots, error = await asyncio.to_thread(fetch_playerok_lots)
    if error:
        logging.warning(error)
        if manual:
            await bot.send_message(ADMIN_ID, f"⚠️ {error}")
        return

    if not lots:
        if manual:
            await bot.send_message(ADMIN_ID, "Лоты на странице не найдены.")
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
        await bot.send_message(ADMIN_ID, "Новых подходящих NFT-подарков сейчас нет.")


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
    proxy_status = "подключён" if PROXY_URL else "не задан"
    text = (
        "🤖 <b>Мониторинг NFT на Playerok запущен</b>\n\n"
        f"💰 Диапазон цен: <b>{CONFIG['min_price']} – {CONFIG['max_price']} ₽</b>\n"
        f"⏱ Интервал: <b>{CONFIG['check_interval']} сек</b>\n"
        f"🚫 Стоп-слов в базе: <b>{len(STOP_WORDS)}</b>\n"
        f"🌐 Прокси: <b>{proxy_status}</b>\n\n"
        "<b>Команды:</b>\n"
        "/check — проверить сейчас\n"
        "/setprice 200 1200 — изменить мин/макс цену\n"
        "/addstop слово — добавить слово в чёрный список\n"
        "/delstop слово — удалить слово из чёрного списка\n"
        "/stops — показать список стоп-слов"
    )
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("check"))
async def cmd_check(message: types.Message):
    if not is_admin(message):
        return
    await message.answer("🔍 Проверяю Playerok...")
    await check_and_notify(manual=True)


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
