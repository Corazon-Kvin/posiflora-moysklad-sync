#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# Скрипт 1: ЖИВАЯ ВИТРИНА (sync_showcase.py)
# С поддержкой многостраничной загрузки (до 1000 букетов)
# и умным поиском папки в МоемСкладе

import base64
import io
import logging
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

# --- ИЗМЕНЕНИЕ ИМЕНИ ПАПКИ ---
TARGET_FOLDER_NAME = "Онлайн витрина"
# -----------------------------

ALLOWED_POSIFLORA_HOSTS = {"api.posiflora.com", "lakmaflowers.posiflora.com"}

BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
LOG = logging.getLogger("sync_showcase")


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


def build_included_index(included):
    return {(item.get("type"), str(item.get("id"))): item for item in (included or []) if isinstance(item, dict)}


def resolve_ref(ref, included_index):
    if not ref or not isinstance(ref, dict):
        return None
    return included_index.get((ref.get("type"), str(ref.get("id"))))


def pick_price(attributes):
    if not attributes:
        return 0.0
    for key in (
        "price", "salePrice", "retailPrice", "sellingPrice", "value",
        "amount", "totalAmount", "maxPrice", "minPrice", "basePrice", "regularPrice",
    ):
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
                    raise ApiError(f"{self.label}: ошибка сети {url}: {exc}")
                time.sleep(2 * attempt)
                continue
            if resp.status_code in (429, 502, 503, 504):
                if attempt >= MAX_RETRIES:
                    raise ApiError(f"{self.label}: HTTP {resp.status_code} {url}")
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


class MoySkladClient(HttpClient):
    def __init__(self, base_url, token):
        super().__init__(base_url, "МойСклад")
        self.token = token

    def build_headers(self):
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json;charset=utf-8",
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip",
        }

    def list_entities(self, path, extra_params=None):
        offset, limit = 0, 100
        out = []
        while True:
            params = {"limit": limit, "offset": offset}
            if extra_params:
                params.update(extra_params)
            body = self.request("GET", path, params=params)
            if isinstance(body, list):
                return body
            batch = body.get("rows", [])
            out.extend(batch)
            if len(batch) < limit:
                break
            offset += limit
        return out


def download_image(url, base_url):
    full_url = f"https:{url}" if url.startswith("//") else (url if url.startswith("http") else urljoin(base_url.rstrip("/") + "/", url))
    h = {"User-Agent": BROWSER_UA, "Accept": "image/*"}
    resp = requests.get(full_url, headers=h, timeout=IMAGE_TIMEOUT)
    if resp.status_code != 200:
        raise Exception("HTTP " + str(resp.status_code))
    img = Image.open(io.BytesIO(resp.content)).convert("RGB")
    img.thumbnail((IMAGE_MAX_SIDE, IMAGE_MAX_SIDE), getattr(Image, "Resampling", Image).LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=IMAGE_JPEG_QUALITY, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def fetch_live_bouquets(pf, store_id):
    res = []
    try:
        rows, inc = pf.paginate("/bouquets", {"include": "logo,images", "page[size]": 100}, MAX_PAGES)
        idx = build_included_index(inc)
        for r in rows:
            attrs = r.get("attributes", {})
            status = str(attrs.get("status", "")).lower()
            if status != "demonstrated":
                continue
            name = str(attrs.get("title") or attrs.get("name") or "").strip()
            if not name:
                name = f"Букет {str(r.get('id'))[-4:]}"
            price = extract_safe_price(r, attrs, idx)
            res.append({
                "id": str(r.get("id")),
                "name": name,
                "price_kopecks": int(round(price * 100)),
                "image_url": logo_from_included(r, idx),
                "qty": 1.0,
            })
    except Exception as e:
        raise ApiError(f"Не удалось получить букеты Posiflora: {e}") from e
    if not res:
        raise ApiError("Нет активных букетов; обработка остановлена для проверки")
    LOG.info(f"Posiflora: В итоге отобрано {len(res)} АКТИВНЫХ букетов для витрины.")
    return res


def main():
    keys = ["POSIFLORA_API_KEY", "POSIFLORA_URL", "MOYSKLAD_TOKEN", "MOYSKLAD_URL", "TARGET_STORE_ID", "ORG_ID"]
    config = {k: os.environ.get(k, "").strip() for k in keys}
    if not all(config.values()):
        sys.exit("Ошибка: не заданы переменные")
    dry_run = env_bool("DRY_RUN")

    try:
        ms = MoySkladClient(config["MOYSKLAD_URL"], config["MOYSKLAD_TOKEN"])
        pf = PosifloraClient(config["POSIFLORA_URL"], config["POSIFLORA_API_KEY"])

        folders = ms.list_entities("/entity/productfolder")
        target_meta = next((f.get("meta") for f in folders if normalize_name(f.get("name")) == normalize_name(TARGET_FOLDER_NAME)), None)
        if not target_meta:
            sys.exit(f"Папка {TARGET_FOLDER_NAME} не найдена в МоемСкладе!")

        price_types = ms.list_entities("/context/companysettings/pricetype")
        price_meta = next((pt["meta"] for pt in price_types if pt.get("name", "").lower() == "цена продажи"), price_types[0]["meta"])

        ms_products = ms.list_entities("/entity/product", {"includeArchived": "false"})
        ms_index = {str(p.get("externalCode")): p for p in ms_products}

        showcase_items = fetch_live_bouquets(pf, config["TARGET_STORE_ID"])
        stats = {"created": 0, "updated": 0, "archived_sold": 0, "entered": 0, "losses": 0, "img_ok": 0, "img_err": 0}

        for b in showcase_items:
            existing = ms_index.get(b["id"])
            if existing:
                payload = {}
                if existing.get("name") != b["name"]:
                    payload["name"] = b["name"][:255]
                desc = existing.get("description", "")
                if "[DEL_" in desc:
                    payload["description"] = re.sub(r"\[DEL_\d+\]\n?", "", desc)
                if target_meta["href"] != existing.get("productFolder", {}).get("meta", {}).get("href", ""):
                    payload["productFolder"] = {"meta": target_meta}
                prices = existing.get("salePrices", [])
                curr_price = prices[0].get("value", 0) if (prices and isinstance(prices, list)) else 0
                if curr_price != b["price_kopecks"] and b["price_kopecks"] > 0:
                    payload["salePrices"] = [{"value": b["price_kopecks"], "priceType": {"meta": price_meta}}]
                if payload and not dry_run:
                    ms.request("PUT", f"/entity/product/{existing['id']}", json_body=payload)
                    stats["updated"] += 1
                prod_id, has_image = existing["id"], existing.get("images", {}).get("meta", {}).get("size", 0) > 0
            else:
                payload = {
                    "name": b["name"][:255],
                    "externalCode": b["id"],
                    "productFolder": {"meta": target_meta},
                    "salePrices": [{"value": b["price_kopecks"], "priceType": {"meta": price_meta}}],
                }
                if not dry_run:
                    created = ms.request("POST", "/entity/product", json_body=payload)
                    prod_id = created["id"]
                    ms_index[b["id"]] = created
                    stats["created"] += 1
                has_image = False

            if not has_image and b["image_url"] and not dry_run:
                try:
                    img_data = download_image(b["image_url"], config["POSIFLORA_URL"])
                    ms.request("POST", f"/entity/product/{prod_id}/images", json_body={"filename": f"{b['id']}.jpg", "content": img_data})
                    stats["img_ok"] += 1
                except Exception:
                    stats["img_err"] += 1

        stock_resp = ms.request("GET", "/report/stock/bystore/current", params={"filter": f"storeId={config['TARGET_STORE_ID']}"})
        stock_dict = {s.get("assortmentId"): safe_float(s.get("stock")) for s in (stock_resp if isinstance(stock_resp, list) else stock_resp.get("rows", []))}

        enters = []
        losses = []

        for b in showcase_items:
            ms_item = ms_index.get(b["id"])
            if ms_item and stock_dict.get(ms_item["id"], 0.0) < 1.0:
                enters.append({"assortment": {"meta": ms_item["meta"]}, "quantity": 1.0, "price": 0})

        valid_ids = {b["id"] for b in showcase_items}
        current_ts = int(time.time())

        for code, p in ms_index.items():
            if p.get("productFolder", {}).get("meta", {}).get("href") == target_meta["href"] and code not in valid_ids and not p.get("archived"):
                desc = p.get("description", "")
                match = re.search(r"\[DEL_(\d+)\]", desc)

                if not match:
                    new_desc = f"[DEL_{current_ts}]\n{desc}"[:4000]
                    payload = {"description": new_desc}
                    if not p.get("name", "").startswith("[ПРОДАНО]"):
                        payload["name"] = f"[ПРОДАНО] {p.get('name', '')}"[:255]

                    if not dry_run:
                        ms.request("PUT", f"/entity/product/{p['id']}", json_body=payload)

                    curr_qty = stock_dict.get(p["id"], 0.0)
                    if curr_qty > 0:
                        losses.append({"assortment": {"meta": p["meta"]}, "quantity": curr_qty, "price": 0})
                else:
                    mark_ts = int(match.group(1))
                    if current_ts - mark_ts > 3600 and env_bool("ENABLE_SHOWCASE_ARCHIVE"):
                        if not dry_run:
                            ms.request("PUT", f"/entity/product/{p['id']}", json_body={"archived": True})
                        stats["archived_sold"] += 1

        if enters or losses:
            org = {"href": f"{config['MOYSKLAD_URL']}/entity/organization/{config['ORG_ID']}", "type": "organization", "mediaType": "application/json"}
            store = {"href": f"{config['MOYSKLAD_URL']}/entity/store/{config['TARGET_STORE_ID']}", "type": "store", "mediaType": "application/json"}

            if enters and not dry_run:
                ms.request("POST", "/entity/enter", json_body={"organization": {"meta": org}, "store": {"meta": store}, "applicable": True, "positions": enters})
                stats["entered"] = len(enters)

            if losses and not dry_run:
                ms.request("POST", "/entity/loss", json_body={"organization": {"meta": org}, "store": {"meta": store}, "applicable": True, "positions": losses})
                stats["losses"] = len(losses)

        LOG.info(f"Итоги витрины: {stats}")
    except Exception as e:
        LOG.error(f"Критическая ошибка витрины: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
