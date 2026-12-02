#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# Генератор YML/XML-фида для Flowwow из категории "Онлайн-витрина" Posiflora
# Цена: +37%, остаток: 1 шт., фото и описание из Posiflora

from collections import Counter
import logging
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from urllib.parse import urljoin, urlsplit
from xml.dom import minidom

import requests

REQUEST_PAUSE = 0.05
MAX_RETRIES = 5
HTTP_TIMEOUT = 60
MAX_PAGES = 1000

# Наценка для Flowwow (+37%) и фиксированный остаток
PRICE_MULTIPLIER = 1.37
FIXED_QTY = 1

# Округление цены (1 = до рубля, 10 = до десятков, например 4350)
PRICE_ROUND_STEP = 10

OUTPUT_FILE = os.environ.get("FLOWWOW_FEED_PATH", "flowwow_feed.xml").strip()
SHOP_NAME = "Лакма Цветы"
SHOP_URL = "https://lakmaflowers.ru"
CATEGORY_ID = "1"
CATEGORY_NAME = "Онлайн витрина"

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

# Статусы букетов в Posiflora, которые НЕ должны попадать на витрину
EXCLUDED_STATUSES = {
    "sold", "written_off", "deleted", "archived",
    "canceled", "cancelled", "disassembled",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
LOG = logging.getLogger("flowwow_feed")


class ApiError(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def safe_float(value, default=0.0):
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", ".").replace(" ", "")
    try:
        return float(text) if text else default
    except ValueError:
        return default


def normalize_url(url, base_url):
    if not url:
        return ""
    url = str(url).strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http://") or url.startswith("https://"):
        return url
    return urljoin(base_url.rstrip("/") + "/", url)


def build_included_index(included):
    return {
        (item.get("type"), str(item.get("id"))): item
        for item in (included or [])
        if isinstance(item, dict)
    }


def resolve_ref(ref, included_index):
    if not ref or not isinstance(ref, dict):
        return None
    return included_index.get((ref.get("type"), str(ref.get("id"))))


def pick_price(attributes):
    if not attributes:
        return 0.0
    for key in (
        "saleAmount", "trueSaleAmount", "amount", "price", "salePrice",
        "retailPrice", "sellingPrice", "totalAmount", "value", "basePrice",
    ):
        val = attributes.get(key)
        if isinstance(val, dict):
            val = val.get("amount") or val.get("value")
        val = safe_float(val)
        if val > 0:
            return val
    return 0.0


def extract_price(row, attrs, idx):
    p = pick_price(attrs)
    if p > 0:
        return p
    prices_data = row.get("relationships", {}).get("prices", {}).get("data")
    if not prices_data:
        return 0.0
    ref_item = prices_data[0] if isinstance(prices_data, list) and prices_data else prices_data
    ref_obj = resolve_ref(ref_item, idx)
    if ref_obj:
        return pick_price(ref_obj.get("attributes"))
    return 0.0


def extract_images(row, included_index, base_url):
    urls = []
    seen = set()

    for rel_name in ("logo", "photos", "bouquetPhotos", "images", "image", "picture", "photo", "files", "file"):
        refs = row.get("relationships", {}).get(rel_name, {}).get("data")
        if not refs:
            continue
        refs = [refs] if isinstance(refs, dict) else (refs if isinstance(refs, list) else [])
        for ref in refs:
            inc = resolve_ref(ref, included_index)
            if not inc:
                continue
            attrs = inc.get("attributes") or {}
            for k in ("file", "fileShop", "fileMedium", "url", "originalUrl", "fullUrl", "link", "src", "path", "fileUrl"):
                val = attrs.get(k)
                if val:
                    full = normalize_url(val, base_url)
                    if full and full not in seen:
                        seen.add(full)
                        urls.append(full)
                    break

    if not urls:
        attrs = row.get("attributes") or {}
        for k in ("logo", "image", "photo", "file", "fileShop", "fileMedium", "imageUrl", "photoUrl"):
            val = attrs.get(k)
            if isinstance(val, str) and val.strip():
                full = normalize_url(val, base_url)
                if full and full not in seen:
                    seen.add(full)
                    urls.append(full)

    return urls


def apply_markup(price):
    marked = price * PRICE_MULTIPLIER
    if PRICE_ROUND_STEP > 1:
        return int(round(marked / PRICE_ROUND_STEP) * PRICE_ROUND_STEP)
    return int(round(marked))


class PosifloraClient:
    def __init__(self, base_url, api_key):
        parts = urlsplit(base_url)
        if (
            parts.scheme != "https"
            or parts.hostname != "lakmaflowers.posiflora.com"
            or parts.path.rstrip("/") != "/api/v1"
        ):
            raise ApiError("POSIFLORA_URL должен быть https://lakmaflowers.posiflora.com/api/v1")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.session = requests.Session()

    def request(self, method, path, params=None):
        url = path if path.startswith("http") else self.base_url + path
        headers = {
            "Accept": "application/vnd.api+json",
            "X-Api-Key": self.api_key,
            "User-Agent": BROWSER_UA,
        }
        for attempt in range(1, MAX_RETRIES + 1):
            time.sleep(REQUEST_PAUSE)
            try:
                resp = self.session.request(
                    method, url, params=params, headers=headers, timeout=HTTP_TIMEOUT
                )
            except requests.RequestException as exc:
                if attempt >= MAX_RETRIES:
                    raise ApiError(f"Posiflora: ошибка сети {exc}")
                time.sleep(2 * attempt)
                continue

            if resp.status_code in (429, 502, 503, 504):
                if attempt >= MAX_RETRIES:
                    raise ApiError(
                        f"Posiflora: HTTP {resp.status_code} при {method} {path}: {resp.text[:300]}",
                        status_code=resp.status_code,
                    )
                time.sleep(2 * attempt)
                continue

            if resp.status_code != 200:
                raise ApiError(
                    f"Posiflora: HTTP {resp.status_code} при {method} {path}: {resp.text[:300]}",
                    status_code=resp.status_code,
                )
            return resp.json() if resp.content else {}
        return {}

    def paginate(self, path, params):
        rows, included, page = [], [], 1
        while page <= MAX_PAGES:
            p = dict(params)
            p["page[number]"] = page
            body = self.request("GET", path, params=p)
            data = body.get("data", [])
            if isinstance(data, dict):
                data = [data]
            if not data:
                break
            rows.extend(data)
            included.extend(body.get("included", []))
            if len(data) < p.get("page[size]", 100):
                break
            page += 1
        return rows, included


def is_on_showcase(attrs):
    status = str(attrs.get("status") or "").strip().lower()
    if status in EXCLUDED_STATUSES:
        return False

    qty = safe_float(attrs.get("qty"), 0.0)
    if qty <= 0:
        return False

    # В Posiflora букет на витрине имеет заполненный onWindowAt, флаг public или активный витринный статус
    if attrs.get("onWindowAt") or attrs.get("public"):
        return True

    if status in ("demonstration", "demonstrated", "showcase", "window", "on_window", "active", "ready", "new", "available"):
        return True

    return False


def fetch_bouquets_safe(pf):
    for inc in ("logo", None):
        params = {"page[size]": 100}
        if inc:
            params["include"] = inc
        try:
            rows, included = pf.paginate("/bouquets", params)
            LOG.info(f"Posiflora: /bouquets загружен успешно (include={inc}, всего записей: {len(rows)})")
            return rows, included
        except ApiError as exc:
            if exc.status_code == 422:
                LOG.warning(f"Posiflora: include={inc} не подошёл (HTTP 422), пробуем следующий вариант...")
                continue
            raise
    raise ApiError("Не удалось загрузить /bouquets из Posiflora")


def fetch_showcase_bouquets(pf, base_url):
    rows, included = fetch_bouquets_safe(pf)
    idx = build_included_index(included)

    # Диагностика по статусам для контроля выборки
    status_stats = Counter()
    for r in rows:
        a = r.get("attributes") or {}
        st = str(a.get("status") or "none").lower()
        has_qty = safe_float(a.get("qty"), 0.0) > 0
        has_win = bool(a.get("onWindowAt"))
        status_stats[(st, f"qty>0:{has_qty}", f"win:{has_win}")] += 1
    LOG.info(f"Сводка по /bouquets (топ-10 групп): {status_stats.most_common(10)}")

    items = []
    for r in rows:
        attrs = r.get("attributes") or {}
        if not is_on_showcase(attrs):
            continue

        bouquet_id = str(r.get("id") or "").strip()
        raw_title = str(attrs.get("title") or attrs.get("name") or "").strip()
        doc_no = str(attrs.get("docNo") or attrs.get("number") or "").strip()
        title = raw_title or (f"Букет {doc_no}" if doc_no else "")
        if not bouquet_id or not title:
            continue

        base_price = extract_price(r, attrs, idx)
        if base_price <= 0:
            LOG.warning(f"Пропуск «{title}» (ID {bouquet_id}): нулевая цена")
            continue

        images = extract_images(r, idx, base_url)
        if not images:
            LOG.warning(f"Пропуск «{title}» (ID {bouquet_id}): нет фото (обязательно для Flowwow)")
            continue

        description = str(attrs.get("description") or attrs.get("comment") or "").strip()
        if not description:
            description = f"Свежий авторский букет «{title}» с онлайн-витрины {SHOP_NAME}."

        items.append({
            "id": bouquet_id,
            "name": title,
            "base_price": base_price,
            "price": apply_markup(base_price),
            "images": images,
            "description": re.sub(r"\s+", " ", description).strip(),
            "qty": FIXED_QTY,
        })

    LOG.info(f"Posiflora: отобрано букетов с онлайн-витрины — {len(items)} шт.")
    return items


def build_yml_xml(items):
    yml = ET.Element("yml_catalog", {"date": datetime.now().strftime("%Y-%m-%d %H:%M")})
    shop = ET.SubElement(yml, "shop")

    ET.SubElement(shop, "name").text = SHOP_NAME
    ET.SubElement(shop, "company").text = SHOP_NAME
    ET.SubElement(shop, "url").text = SHOP_URL

    currencies = ET.SubElement(shop, "currencies")
    ET.SubElement(currencies, "currency", {"id": "RUB", "rate": "1"})

    categories = ET.SubElement(shop, "categories")
    ET.SubElement(categories, "category", {"id": CATEGORY_ID}).text = CATEGORY_NAME

    offers = ET.SubElement(shop, "offers")
    for item in items:
        offer = ET.SubElement(offers, "offer", {"id": item["id"], "available": "true"})
        ET.SubElement(offer, "name").text = item["name"]
        ET.SubElement(offer, "price").text = str(item["price"])
        ET.SubElement(offer, "currencyId").text = "RUB"
        ET.SubElement(offer, "categoryId").text = CATEGORY_ID
        for img_url in item["images"]:
            ET.SubElement(offer, "picture").text = img_url
        ET.SubElement(offer, "description").text = item["description"]
        ET.SubElement(offer, "qty").text = str(item["qty"])

    rough = ET.tostring(yml, encoding="utf-8")
    parsed = minidom.parseString(rough)
    return parsed.toprettyxml(indent="  ", encoding="utf-8")


def main():
    api_key = os.environ.get("POSIFLORA_API_KEY", "").strip()
    base_url = os.environ.get("POSIFLORA_URL", "").strip()
    if not api_key or not base_url:
        sys.exit("Ошибка: не заданы POSIFLORA_API_KEY или POSIFLORA_URL")

    pf = PosifloraClient(base_url, api_key)
    items = fetch_showcase_bouquets(pf, base_url)
    xml_bytes = build_yml_xml(items)

    with open(OUTPUT_FILE, "wb") as f:
        f.write(xml_bytes)

    LOG.info(f"Готово! Фид сохранён в {OUTPUT_FILE} ({len(items)} позиций, наценка +37%, остаток {FIXED_QTY}).")


if __name__ == "__main__":
    main()
