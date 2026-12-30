#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# Скрипт 3: НОЧНАЯ ОЧИСТКА (sync_cleanup.py)
# Задача: Удалять (архивировать) в МоемСкладе товары, которые были удалены в Posiflora.
# СТРОГОЕ ОГРАНИЧЕНИЕ: Скрипт проверяет и удаляет товары ТОЛЬКО внутри папки "Цветы лакма". Кофейный ассортимент игнорируется.
# Запуск: Раз в сутки ночью.

import logging
import os
import sys
import time
from urllib.parse import urlsplit

import requests

# -----------------------------------------------------------------------------
# КОНСТАНТЫ И НАСТРОЙКИ
# -----------------------------------------------------------------------------
REQUEST_PAUSE = 0.05
MAX_RETRIES = 5
HTTP_TIMEOUT = 60
MAX_PAGES = 1000

# Корневая папка, внутри которой разрешено удаление. Все, что вне ее - НЕ ТРОГАЕМ.
ROOT_FLOWER_FOLDER = "Цветы лакма"

ALLOWED_POSIFLORA_HOSTS = {"api.posiflora.com", "lakmaflowers.posiflora.com"}

BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
LOG = logging.getLogger("sync_cleanup")


class ApiError(Exception):
    pass


# -----------------------------------------------------------------------------
# API КЛИЕНТЫ
# -----------------------------------------------------------------------------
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


# -----------------------------------------------------------------------------
# ЛОГИКА
# -----------------------------------------------------------------------------
def get_all_posiflora_ids(pf):
    """Собирает ВСЕ активные ID из Posiflora (инвентарь + рецепты)."""
    active_ids = set()

    # 1. Забираем штучный инвентарь
    inv_rows, _ = pf.paginate("/inventory-items", {"page[size]": 100}, MAX_PAGES)
    for r in inv_rows:
        active_ids.add(str(r.get("id")))

    # 2. Забираем рецепты (Авторские букеты)
    rec_rows, _ = pf.paginate("/specifications", {"page[size]": 100}, MAX_PAGES)
    for r in rec_rows:
        active_ids.add(str(r.get("id")))

    if not inv_rows or not rec_rows:
        raise ApiError("Очистка отменена: один из списков Posiflora пуст")

    LOG.info(f"Posiflora: Всего найдено {len(active_ids)} активных позиций (инвентарь + рецепты).")
    return active_ids


def get_flower_folder_paths(ms):
    """
    Возвращает список href всех папок, которые вложены в "Цветы лакма",
    включая саму корневую папку "Цветы лакма".
    """
    folders = ms.list_entities("/entity/productfolder")

    root_folder = None
    for f in folders:
        if f.get("name") == ROOT_FLOWER_FOLDER:
            root_folder = f
            break

    if not root_folder:
        LOG.error(f"Не найдена корневая папка '{ROOT_FLOWER_FOLDER}' в МоемСкладе!")
        return set()

    root_path = root_folder.get("pathName", "")
    full_root_path = f"{root_path}/{ROOT_FLOWER_FOLDER}" if root_path else ROOT_FLOWER_FOLDER

    allowed_folder_hrefs = {root_folder.get("meta", {}).get("href")}

    for f in folders:
        path = f.get("pathName", "")
        if path == full_root_path or path.startswith(full_root_path + "/"):
            allowed_folder_hrefs.add(f.get("meta", {}).get("href"))

    return allowed_folder_hrefs


def main():
    keys = ["POSIFLORA_API_KEY", "POSIFLORA_URL", "MOYSKLAD_TOKEN", "MOYSKLAD_URL"]
    config = {k: os.environ.get(k, "").strip() for k in keys}

    missing = [k for k, v in config.items() if not v]
    if missing:
        sys.exit(f"Ошибка: не заданы переменные: {', '.join(missing)}")

    # Архивация заблокирована: список не включает букеты и неизвестно происхождение всех товаров.
    dry_run = True
    LOG.warning("Очистка работает только как отчет: архивация отключена")

    try:
        ms = MoySkladClient(config["MOYSKLAD_URL"], config["MOYSKLAD_TOKEN"])
        pf = PosifloraClient(config["POSIFLORA_URL"], config["POSIFLORA_API_KEY"])

        pf_active_ids = get_all_posiflora_ids(pf)

        allowed_folder_hrefs = get_flower_folder_paths(ms)
        if not allowed_folder_hrefs:
            sys.exit("Очистка отменена: не удалось определить целевые папки цветов.")

        ms_products = ms.list_entities("/entity/product", {"includeArchived": "false"})

        archived_count = 0
        skipped_coffee_count = 0

        for p in ms_products:
            ms_id = p.get("id")
            ext_code = str(p.get("externalCode", ""))
            folder_href = p.get("productFolder", {}).get("meta", {}).get("href")

            if folder_href not in allowed_folder_hrefs:
                skipped_coffee_count += 1
                continue

            if ext_code and ext_code not in pf_active_ids:
                if not dry_run:
                    ms.request("PUT", f"/entity/product/{ms_id}", json_body={"archived": True})
                archived_count += 1
                LOG.info(f"В архив отправлен: {p.get('name')} (отсутствует в Posiflora)")

        LOG.info(
            f"Очистка завершена. Отправлено в архив: {archived_count} шт. "
            f"Проигнорировано товаров вне цветочных папок (кофейня и др.): {skipped_coffee_count} шт."
        )

    except Exception as e:
        LOG.error(f"Критическая ошибка очистки: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
