#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# Скрипт 2: ИНВЕНТАРЬ И ОСТАТКИ (sync_inventory.py)
# Поддержка всех подкатегорий "Декор" (включая Полиграфию), СЕРТИФИКАТОВ, НОВОГО ГОДА, УСЛУГ и УПАКОВКИ

import base64
import io
import logging
import math
import os
import re
import sys
import time
from urllib.parse import urljoin, urlsplit

import requests
from PIL import Image

REQUEST_PAUSE = 0.05
MAX_RETRIES = 5
HTTP_TIMEOUT = 60
IMAGE_TIMEOUT = 10
MAX_PAGES = 1000
IMAGE_MAX_SIDE = 1200
IMAGE_JPEG_QUALITY = 85

# Фиксированные остатки для рецептов и услуг
FIXED_RECIPE_QTY = 50.0
FIXED_SERVICE_QTY = 50.0

ALLOWED_POSIFLORA_HOSTS = {"api.posiflora.com", "lakmaflowers.posiflora.com"}

BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"

# Точное соответствие названий категорий из Posiflora -> внутренний ключ
EXACT_PF_CATEGORIES = {
    "новый год": "new_year",
    "подарочный сертификат": "certificate",
    "сертификаты": "certificate",
    "авторские букеты": "author",
    "вазы": "vase",
    "игрушки": "toy",
    "подарочные коробки": "gift_box",
    "подсвечники": "candlestick",
    "полиграфия": "polygraphy",
    "свечи": "candle",
    "цветы": "flower",
    "шары": "balloon",
    "услуги": "services",
    "упаковка": "packaging",
}

# Целевые папки в МоемСкладе: (точное имя папки, часть пути родительской папки)
MS_TARGET_FOLDERS = {
    "new_year": ("Новый год", "каталог"),
    "certificate": ("Подарочный сертификат", "каталог"),
    "author": ("Авторские букеты", "каталог"),
    "vase": ("Вазы", "декор"),
    "toy": ("Игрушки", "декор"),
    "gift_box": ("Подарочные коробки", "декор"),
    "candlestick": ("Подсвечники", "декор"),
    "polygraphy": ("Полиграфия", "декор"),
    "candle": ("Свечи", "декор"),
    "flower": ("Цветы", "каталог"),
    "balloon": ("Шары", "каталог"),
    "services": ("Услуги", "каталог"),
    "packaging": ("Упаковка", "каталог"),
}

# Ключевые слова для резервного определения категории (если в Posiflora категория не совпала точно)
MS_FOLDER_KEYWORDS = {
    "new_year": ["новый год", "новогод", "елка", "ель", "рождеств"],
    "certificate": ["подарочный сертификат", "сертификаты", "сертификат"],
    "author": ["авторские букеты", "рецепты"],
    "vase": ["вазы", "ваза"],
    "toy": ["игрушки", "игрушк", "медведь", "заяц"],
    "gift_box": ["подарочные коробки", "подарочная коробка", "коробка"],
    "candlestick": ["подсвечники", "подсвечник"],
    "polygraphy": ["полиграфия", "открытка", "открытки", "конверт", "конверты", "бирка", "карточка"],
    "candle": ["свечи", "свеч", "цифра", "фонтан"],
    "flower": ["цветы", "срезка", "зелень", "роза", "хризантема", "питоспорум", "гвоздика", "антирринум", "диантус", "эвкалипт", "гипсофила", "рускус", "амариллис"],
    "balloon": ["шары", "шар", "сфера", "баблс", "фольга", "бабл"],
    "services": ["услуги", "услуга", "доставка", "оформление"],
    "packaging": ["упаковка", "упаковк"],
}

# В черный список добавлены фейковые/лишние позиции
BLACKLIST = ["1 сентября 0101", "хризантемой чико", "сырье", "эклер", "тарталет", "кофе", "сырник", "чиабатта", "багет", "булочк", "круассан", "сосиска", "кремибон", "макарон", "десерт", "напиток"]

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
LOG = logging.getLogger("sync_inventory")


class ApiError(Exception):
    pass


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


def normalize_name(name):
    return re.sub(r"\s+", " ", str(name or "").lower().replace("ё", "е")).strip()


def is_blacklisted(name):
    low = normalize_name(name)
    return any(kw in low for kw in BLACKLIST)


def build_included_index(included):
    return {(item.get("type"), str(item.get("id"))): item for item in (included or []) if isinstance(item, dict)}


def resolve_ref(ref, included_index):
    if not ref or not isinstance(ref, dict):
        return None
    return included_index.get((ref.get("type"), str(ref.get("id"))))


def pick_price(attributes):
    if not attributes:
        return 0.0
    for key in ("price", "salePrice", "retailPrice", "sellingPrice", "value", "amount", "totalAmount", "maxPrice", "minPrice", "basePrice", "regularPrice"):
        val = attributes.get(key)
        if isinstance(val, dict):
            val = val.get("amount") or val.get("value")
        val = safe_float(val)
        if val > 0:
            return val
    return 0.0


def extract_safe_price(row, attrs, idx):
    p = pick_price(attrs)
    if p > 0:
        return p
    prices_data = row.get("relationships", {}).get("prices", {}).get("data")
    if not prices_data:
        return 0.0
    ref_item = prices_data[0] if isinstance(prices_data, list) and len(prices_data) > 0 else prices_data
    ref_obj = resolve_ref(ref_item, idx)
    if ref_obj:
        return pick_price(ref_obj.get("attributes"))
    return 0.0


def logo_from_included(row, included_index):
    for rel_name in ("images", "logo", "image", "picture", "photo", "files", "file"):
        refs = row.get("relationships", {}).get(rel_name, {}).get("data")
        if not refs:
            continue
        refs = [refs] if isinstance(refs, dict) else (refs if isinstance(refs, list) else [])
        for ref in refs:
            inc = resolve_ref(ref, included_index)
            if inc:
                attrs = inc.get("attributes") or {}
                for k in ("file", "fileMedium", "fileShop", "url", "originalUrl", "fullUrl", "link", "src", "path", "fileUrl", "fileSmall"):
                    val = attrs.get(k)
                    if val:
                        return str(val).strip()
    return ""


def env_bool(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "y")


class HttpClient:
    def __init__(self, base_url, label):
        self.base_url = base_url.rstrip("/")
        self.label = label
        self.session = requests.Session()

    def build_headers(self):
        return {}

    def request(self, method, path, params=None, json_body=None, expected=(200, 201)):
        url = path if path.startswith("http") else self.base_url + path
        attempt = 0
        while True:
            attempt += 1
            time.sleep(REQUEST_PAUSE)
            try:
                resp = self.session.request(
                    method, url, params=params, json=json_body,
                    headers=self.build_headers(), timeout=HTTP_TIMEOUT, allow_redirects=False
                )
            except requests.RequestException as exc:
                if attempt >= MAX_RETRIES:
                    raise ApiError(f"{self.label}: ошибка {exc}")
                time.sleep(2 * attempt)
                continue
            if resp.status_code in (429, 502, 503, 504):
                if attempt >= MAX_RETRIES:
                    raise ApiError(f"{self.label}: HTTP {resp.status_code} при {method} {path}")
                time.sleep(2 * attempt)
                continue
            if resp.status_code not in expected:
                snippet = (resp.text or "").strip().replace("\n", " ")[:200]
                raise ApiError(f"{self.label}: HTTP {resp.status_code} при {method} {path}: {snippet}")
            return resp.json() if resp.content else {}


class PosifloraClient(HttpClient):
    def __init__(self, base_url, api_key):
        parts = urlsplit(base_url)
        if (
            parts.scheme != "https"
            or parts.hostname not in ALLOWED_POSIFLORA_HOSTS
            or parts.path.rstrip("/") != "/api/v1"
            or parts.query
            or parts.fragment
            or parts.username
            or parts.password
        ):
            raise ApiError("POSIFLORA_URL должен быть https://api.posiflora.com/api/v1")
        super().__init__(base_url, "Posiflora")
        self.api_key = api_key

    def build_headers(self):
        return {
            "Accept": "application/vnd.api+json",
            "X-Api-Key": self.api_key,
            "User-Agent": BROWSER_UA,
        }

    def paginate(self, path, params, max_pages):
        rows, included, page = [], [], 1
        while page <= max_pages:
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
        if page > max_pages:
            raise ApiError(f"Posiflora: превышен лимит страниц {path}")
        return rows, included

    def get_first_store_id(self):
        resp = self.request("GET", "/stores")
        stores = resp.get("data")
        if not isinstance(stores, list) or not stores or not stores[0].get("id"):
            raise ApiError("Posiflora: не удалось определить склад")
        return str(stores[0]["id"])

    def get_inventory_qty(self, item_id, store_id):
        body = self.request("GET", f"/inventory-items/{item_id}/stats-by-store/{store_id}")
        data = body.get("data") or {}
        val = (data.get("attributes") or {}).get("qty")
        if val is None:
            val = data.get("qty")
        if val is None or isinstance(val, bool):
            raise ApiError(f"Posiflora: неизвестен остаток товара {item_id}; синхронизация остановлена")
        try:
            result = float(str(val).strip().replace(",", ".").replace(" ", ""))
        except ValueError:
            raise ApiError(f"Posiflora: неверный остаток товара {item_id}")
        if not math.isfinite(result):
            raise ApiError("Остаток не является числом")
        return max(result, 0.0)


class MoySkladClient(HttpClient):
    def __init__(self, base_url, token):
        super().__init__(base_url, "МойСклад")
        self.token = token

    def build_headers(self):
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json;charset=utf-8",
            "Content-Type": "application/json",
        }

    def list_entities(self, path, extra_params=None):
        offset, limit, out = 0, 100, []
        while True:
            params = {"limit": limit, "offset": offset}
            if extra_params:
                params.update(extra_params)
            body = self.request("GET", path, params=params)
            batch = body.get("rows", []) if isinstance(body, dict) else body
            out.extend(batch)
            if len(batch) < limit:
                break
            offset += limit
        return out


def download_image(url, base_url):
    full_url = f"https:{url}" if url.startswith("//") else (url if url.startswith("http") else urljoin(base_url.rstrip("/") + "/", url))
    resp = requests.get(full_url, headers={"User-Agent": BROWSER_UA, "Accept": "image/*"}, timeout=IMAGE_TIMEOUT)
    if resp.status_code != 200:
        raise Exception("HTTP " + str(resp.status_code))
    img = Image.open(io.BytesIO(resp.content)).convert("RGB")
    img.thumbnail((IMAGE_MAX_SIDE, IMAGE_MAX_SIDE), getattr(Image, "Resampling", Image).LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=IMAGE_JPEG_QUALITY, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def match_category(name, cat_title):
    norm_cat = normalize_name(cat_title)
    if norm_cat in EXACT_PF_CATEGORIES:
        return EXACT_PF_CATEGORIES[norm_cat]
    if norm_cat:
        for cat_key, keywords in MS_FOLDER_KEYWORDS.items():
            if any(kw in norm_cat for kw in keywords):
                return cat_key
    text_to_check = normalize_name(f"{name} {cat_title}")
    for cat_key, keywords in MS_FOLDER_KEYWORDS.items():
        if any(kw in text_to_check for kw in keywords):
            return cat_key
    return None


def resolve_ms_folders(ms, dry_run):
    folders = ms.list_entities("/entity/productfolder")
    catalog_meta = next(
        (
            f.get("meta") for f in folders
            if normalize_name(f.get("name")) == "каталог"
            and "цветы лакма" in normalize_name(f.get("pathName"))
        ),
        None
    )
    if not catalog_meta:
        catalog_meta = next(
            (f.get("meta") for f in folders if normalize_name(f.get("name")) == "каталог"),
            None
        )

    decor_meta = next(
        (
            f.get("meta") for f in folders
            if normalize_name(f.get("name")) == "декор"
            and "каталог" in normalize_name(f.get("pathName"))
        ),
        None
    )

    folder_meta = {}
    for cat_key, (target_name, parent_hint) in MS_TARGET_FOLDERS.items():
        norm_target = normalize_name(target_name)
        matches = [f for f in folders if normalize_name(f.get("name")) == norm_target]

        chosen = next(
            (f for f in matches if parent_hint in normalize_name(f.get("pathName"))),
            None
        )

        if chosen:
            folder_meta[cat_key] = chosen.get("meta")
        elif parent_hint == "декор" and decor_meta:
            if not dry_run:
                created = ms.request(
                    "POST",
                    "/entity/productfolder",
                    json_body={"name": target_name, "productFolder": {"meta": decor_meta}}
                )
                folder_meta[cat_key] = created.get("meta")
                LOG.info(f"МойСклад: автоматически создана подпапка «Декор / {target_name}».")
            else:
                LOG.info(f"[DRY_RUN] Создалась бы подпапка «Декор / {target_name}».")
        elif parent_hint == "каталог" and catalog_meta:
            if not dry_run:
                created = ms.request(
                    "POST",
                    "/entity/productfolder",
                    json_body={"name": target_name, "productFolder": {"meta": catalog_meta}}
                )
                folder_meta[cat_key] = created.get("meta")
                LOG.info(f"МойСклад: автоматически создана папка «Каталог / {target_name}».")
            else:
                LOG.info(f"[DRY_RUN] Создалась бы папка «Каталог / {target_name}».")
        elif matches:
            folder_meta[cat_key] = matches[0].get("meta")
        else:
            LOG.warning(f"МойСклад: папка «{target_name}» не найдена!")

    return folder_meta


def fetch_inventory_from_pf(pf, store_id):
    rows, included = pf.paginate("/inventory-items", {"include": "category,logo,images,prices", "page[size]": 100}, MAX_PAGES)
    idx, res = build_included_index(included), []
    for r in rows:
        attrs = r.get("attributes", {})
        name = str(attrs.get("title") or attrs.get("name") or "").strip()
        if not name or is_blacklisted(name):
            continue
        cat_ref = resolve_ref(r.get("relationships", {}).get("category", {}).get("data"), idx)
        cat_title = str(cat_ref.get("attributes", {}).get("title", "")) if cat_ref else ""
        if is_blacklisted(cat_title):
            continue
        mapped_cat = match_category(name, cat_title)
        if not mapped_cat:
            continue

        item_id = str(r.get("id"))
        if mapped_cat == "services":
            qty = FIXED_SERVICE_QTY
        else:
            qty = pf.get_inventory_qty(item_id, store_id)

        res.append({
            "id": item_id,
            "name": name,
            "price_kopecks": int(round(extract_safe_price(r, attrs, idx) * 100)),
            "image_url": logo_from_included(r, idx),
            "category": mapped_cat,
            "qty": qty,
        })
    return res


def fetch_recipes_from_pf(pf, store_id):
    rows, included = pf.paginate("/specifications", {"include": "category,logo,images,prices", "page[size]": 100}, MAX_PAGES)
    idx, res = build_included_index(included), []
    for r in rows:
        attrs = r.get("attributes", {})
        name = str(attrs.get("title") or attrs.get("name") or "").strip()
        if not name or is_blacklisted(name):
            continue
        cat_ref = resolve_ref(r.get("relationships", {}).get("category", {}).get("data"), idx)
        cat_title = str(cat_ref.get("attributes", {}).get("title", "")) if cat_ref else ""
        res.append({
            "id": str(r.get("id")),
            "name": name,
            "price_kopecks": int(round(extract_safe_price(r, attrs, idx) * 100)),
            "image_url": logo_from_included(r, idx),
            "category": match_category(name, cat_title) or "author",
            "qty": FIXED_RECIPE_QTY,
        })
    LOG.info(f"Posiflora: Получено рецептов - {len(res)} шт. (Остаток у всех зафиксирован на уровне {FIXED_RECIPE_QTY})")
    return res


def main():
    keys = ["POSIFLORA_API_KEY", "POSIFLORA_URL", "MOYSKLAD_TOKEN", "MOYSKLAD_URL", "TARGET_STORE_ID", "ORG_ID"]
    config = {k: os.environ.get(k, "").strip() for k in keys}
    if not all(config.values()):
        sys.exit("Ошибка конфигурации")
    dry_run = env_bool("DRY_RUN")
    if dry_run:
        LOG.warning("ВНИМАНИЕ: включён режим DRY_RUN — реальная запись и загрузка фото пропущены!")

    try:
        ms = MoySkladClient(config["MOYSKLAD_URL"], config["MOYSKLAD_TOKEN"])
        pf = PosifloraClient(config["POSIFLORA_URL"], config["POSIFLORA_API_KEY"])
        pf_store_id = pf.get_first_store_id()

        folder_meta = resolve_ms_folders(ms, dry_run)

        price_types = ms.list_entities("/context/companysettings/pricetype")
        price_meta = next((pt["meta"] for pt in price_types if pt.get("name", "").lower() == "цена продажи"), price_types[0]["meta"])

        ms_products = ms.list_entities("/entity/product", {"includeArchived": "false"})

        ms_index_by_code = {str(p.get("externalCode")): p for p in ms_products if p.get("externalCode")}
        ms_index_by_name = {normalize_name(p.get("name")): p for p in ms_products}

        pf_all = fetch_inventory_from_pf(pf, pf_store_id) + fetch_recipes_from_pf(pf, pf_store_id)
        stats = {"created": 0, "updated": 0, "img_ok": 0, "img_err": 0, "img_no_url": 0}

        for b in pf_all:
            target_folder = folder_meta.get(b["category"])
            if not target_folder:
                continue

            existing = ms_index_by_code.get(b["id"])
            if not existing:
                existing = ms_index_by_name.get(normalize_name(b["name"]))

            if existing:
                payload = {}
                if str(existing.get("externalCode")) != str(b["id"]):
                    payload["externalCode"] = b["id"]
                if existing.get("name") != b["name"]:
                    payload["name"] = b["name"][:255]
                if target_folder["href"] != existing.get("productFolder", {}).get("meta", {}).get("href", ""):
                    payload["productFolder"] = {"meta": target_folder}

                prices = existing.get("salePrices", [])
                curr_price = prices[0].get("value", 0) if (prices and isinstance(prices, list)) else 0
                if curr_price != b["price_kopecks"] and b["price_kopecks"] > 0:
                    payload["salePrices"] = [{"value": b["price_kopecks"], "priceType": {"meta": price_meta}}]

                if payload and not dry_run:
                    ms.request("PUT", f"/entity/product/{existing['id']}", json_body=payload)
                    stats["updated"] += 1

                prod_id, has_image = existing["id"], existing.get("images", {}).get("meta", {}).get("size", 0) > 0
                ms_index_by_code[b["id"]] = existing
            else:
                payload = {
                    "name": b["name"][:255],
                    "externalCode": b["id"],
                    "productFolder": {"meta": target_folder},
                    "salePrices": [{"value": b["price_kopecks"], "priceType": {"meta": price_meta}}],
                }
                if not dry_run:
                    created = ms.request("POST", "/entity/product", json_body=payload)
                    prod_id = created["id"]
                    ms_index_by_code[b["id"]] = created
                    stats["created"] += 1
                has_image = False

            if not has_image and not dry_run:
                if not b["image_url"]:
                    stats["img_no_url"] += 1
                else:
                    try:
                        img_data = download_image(b["image_url"], config["POSIFLORA_URL"])
                        ms.request("POST", f"/entity/product/{prod_id}/images", json_body={"filename": f"{b['id']}.jpg", "content": img_data})
                        stats["img_ok"] += 1
                    except Exception as img_exc:
                        stats["img_err"] += 1
                        LOG.warning(f"Ошибка фото для «{b['name']}» ({b['image_url']}): {img_exc}")

        stock_resp = ms.request("GET", "/report/stock/bystore/current", params={"filter": f"storeId={config['TARGET_STORE_ID']}"})
        stock_dict = {s.get("assortmentId"): safe_float(s.get("stock")) for s in (stock_resp if isinstance(stock_resp, list) else stock_resp.get("rows", []))}

        enters, losses = [], []
        for pf_item in pf_all:
            ms_item = ms_index_by_code.get(pf_item["id"])
            if not ms_item:
                continue
            target_qty, curr_qty = pf_item["qty"], stock_dict.get(ms_item["id"], 0.0)
            diff = round(target_qty - curr_qty, 3)
            if diff > 0:
                enters.append({"assortment": {"meta": ms_item["meta"]}, "quantity": diff, "price": 0})
            elif diff < 0 and curr_qty > 0:
                losses.append({"assortment": {"meta": ms_item["meta"]}, "quantity": min(abs(diff), curr_qty), "price": 0})

        org = {"href": f"{config['MOYSKLAD_URL']}/entity/organization/{config['ORG_ID']}", "type": "organization", "mediaType": "application/json"}
        store = {"href": f"{config['MOYSKLAD_URL']}/entity/store/{config['TARGET_STORE_ID']}", "type": "store", "mediaType": "application/json"}

        def post_docs(endpoint, positions):
            for i in range(0, len(positions), 100):
                if not dry_run:
                    ms.request("POST", endpoint, json_body={"organization": {"meta": org}, "store": {"meta": store}, "applicable": True, "positions": positions[i:i + 100]})

        if enters:
            post_docs("/entity/enter", enters)
        if losses:
            post_docs("/entity/loss", losses)

        LOG.info(f"Итоги инвентаря: {stats} Оприходовано/Списано строк: {len(enters)}/{len(losses)}")
    except Exception as e:
        LOG.error(f"Критическая ошибка: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
