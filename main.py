from __future__ import annotations

import argparse
import csv
import os
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests


WB_ORDERS_URL = "https://statistics-api.wildberries.ru/api/v1/supplier/orders"
TELEGRAM_SEND_MESSAGE_URL = "https://api.telegram.org/bot{token}/sendMessage"
CSV_HEADERS = ["order_date", "article", "product_name", "status", "price"]
MOSCOW_TZ = ZoneInfo("Europe/Moscow")

# WB Statistics API rate-limits aggressively (HTTP 429, ~1 request/minute per
# seller). A morning cron makes one request per day and never hits it, but a
# manual re-run might, so we retry transient errors with a small backoff.
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 4


@dataclass(frozen=True)
class Config:
    wb_token: str
    telegram_bot_token: str | None
    telegram_chat_id: str | None
    output_dir: Path


def load_dotenv_file(path: Path = Path(".env")) -> None:
    if not path.exists():
        return

    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def load_config() -> Config:
    load_dotenv_file()

    wb_token = os.getenv("WB_TOKEN")
    if not wb_token:
        raise RuntimeError("WB_TOKEN is required")

    return Config(
        wb_token=wb_token,
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID"),
        output_dir=Path(os.getenv("OUTPUT_DIR", "data")),
    )


def yesterday_moscow() -> datetime.date:
    return (datetime.now(MOSCOW_TZ).date() - timedelta(days=1))


def request_with_retry(method: str, url: str, **kwargs: Any) -> requests.Response:
    for attempt in range(1, MAX_ATTEMPTS + 1):
        response = requests.request(method, url, **kwargs)
        if response.status_code in RETRYABLE_STATUS and attempt < MAX_ATTEMPTS:
            retry_after = response.headers.get("Retry-After")
            delay = (
                float(retry_after)
                if retry_after and retry_after.isdigit()
                else min(60.0, 5.0 * 2 ** (attempt - 1))
            )
            print(f"WB/Telegram returned {response.status_code}, retrying in {delay:.0f}s...")
            time.sleep(delay)
            continue

        response.raise_for_status()
        return response

    raise RuntimeError("unreachable: retry loop exited without returning")


def fetch_orders_for_day(token: str, day: datetime.date) -> list[dict[str, Any]]:
    response = request_with_retry(
        "GET",
        WB_ORDERS_URL,
        headers={"Authorization": token},
        params={"dateFrom": day.isoformat(), "flag": 1},
        timeout=30,
    )

    data = response.json()
    if not isinstance(data, list):
        raise RuntimeError(f"Unexpected WB response format: {type(data).__name__}")

    return data


def format_date(value: str | None) -> str:
    if not value:
        return ""

    raw = value.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(raw).strftime("%d-%m-%Y")
    except ValueError:
        return value[:10]


def format_price(value: Any) -> str:
    if value is None or value == "":
        return "0,00"

    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value).replace(".", ",")

    return f"{number:.2f}".replace(".", ",")


def extract_product_name(order: dict[str, Any]) -> str:
    # In the Statistics Orders endpoint WB may not return a full product name.
    # Prefer explicit fields if present, otherwise use subject as a readable fallback.
    return (
        order.get("productName")
        or order.get("name")
        or order.get("product_name")
        or order.get("subject")
        or ""
    )


def extract_status(order: dict[str, Any]) -> str:
    if order.get("status"):
        return str(order["status"])
    return "cancelled" if order.get("isCancel") else "ordered"


def extract_price(order: dict[str, Any]) -> Any:
    for key in ("finishedPrice", "priceWithDisc", "totalPrice"):
        if order.get(key) not in (None, ""):
            return order[key]
    return 0


def normalize_order(order: dict[str, Any]) -> dict[str, str]:
    return {
        "order_date": format_date(order.get("date")),
        "article": str(order.get("supplierArticle") or ""),
        "product_name": str(extract_product_name(order)),
        "status": extract_status(order),
        "price": format_price(extract_price(order)),
    }


def save_orders_csv(rows: list[dict[str, str]], output_dir: Path, day: datetime.date) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"orders_{day.isoformat()}.csv"

    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=CSV_HEADERS, delimiter=";")
        writer.writeheader()
        writer.writerows(rows)

    return path


def plural_orders(count: int) -> str:
    # Russian plural: 1 заказ, 2-4 заказа, 5+ заказов (with 11-14 exception).
    tail_two = count % 100
    tail_one = count % 10
    if 11 <= tail_two <= 14:
        return "заказов"
    if tail_one == 1:
        return "заказ"
    if 2 <= tail_one <= 4:
        return "заказа"
    return "заказов"


def build_top_articles_message(rows: list[dict[str, str]], day: datetime.date) -> str:
    counter = Counter(row["article"] for row in rows if row["article"])
    date_text = day.strftime("%d-%m-%Y")

    if not counter:
        return f"📦 Заказы Wildberries за {date_text}\n\nЗаказов не найдено."

    total = len(rows)
    lines = [
        f"📦 Заказы Wildberries за {date_text}",
        "",
        f"Всего заказов: {total}",
        "Топ-3 артикула по количеству заказов:",
    ]

    for index, (article, count) in enumerate(counter.most_common(3), start=1):
        lines.append(f"{index}. {article} — {count} {plural_orders(count)}")

    return "\n".join(lines)


def send_telegram_message(bot_token: str, chat_id: str, text: str) -> None:
    request_with_retry(
        "POST",
        TELEGRAM_SEND_MESSAGE_URL.format(token=bot_token),
        data={"chat_id": chat_id, "text": text},
        timeout=30,
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export WB orders and notify Telegram.")
    parser.add_argument(
        "--date",
        help="Orders date in YYYY-MM-DD format. Defaults to yesterday in Moscow timezone.",
    )
    parser.add_argument(
        "--skip-telegram",
        action="store_true",
        help="Export CSV only, without sending Telegram message.",
    )
    return parser.parse_args()


def use_utf8_console() -> None:
    # Windows consoles often default to cp1251; printing Cyrillic/emoji would
    # raise UnicodeEncodeError. Telegram itself is always UTF-8 — this only
    # makes the local stdout/stderr output safe on any platform.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main() -> None:
    use_utf8_console()
    args = parse_args()
    config = load_config()

    day = (
        datetime.strptime(args.date, "%Y-%m-%d").date()
        if args.date
        else yesterday_moscow()
    )

    raw_orders = fetch_orders_for_day(config.wb_token, day)
    rows = [normalize_order(order) for order in raw_orders]
    csv_path = save_orders_csv(rows, config.output_dir, day)
    message = build_top_articles_message(rows, day)

    print(f"Saved {len(rows)} orders to {csv_path}")
    print()
    print(message)

    if args.skip_telegram:
        return

    if not config.telegram_bot_token or not config.telegram_chat_id:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required unless --skip-telegram is used"
        )

    send_telegram_message(config.telegram_bot_token, config.telegram_chat_id, message)
    print("\nTelegram message sent.")


if __name__ == "__main__":
    main()
