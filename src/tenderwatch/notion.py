"""Синхронізація знайдених тендерів у базу Notion «🏗 Тендери PL».

Що робить `sync()`:
- нові ВІДКРИТІ тендери (relevant + review) створює як рядки з Рішення = «Новий»; review позначає «Перевірити»;
- для вже створених нами рядків оновлює ЛИШЕ фактичні поля (дедлайн, вартість, лоти), коли тендер змінився;
- ніколи не чіпає «Рішення», «Google Calendar», «Партнери» та рядки, створені не цим скриптом.

Дедуплікація — за полем «ID» (ocds-…, pz-…, ted-…, bk-…), тим самим, що використовують інші
наповнювачі цієї бази (запланові завдання Claude), тож один тендер не з'явиться двічі.

Потрібні змінні оточення: NOTION_TOKEN (internal integration, якій надано доступ до бази) і,
за бажання, NOTION_DATA_SOURCE_ID (за замовчуванням — «🏗 Тендери PL»).
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable

import httpx

from .config import Settings
from .db import jdump, jload, kv_get, kv_set
from .util import now_iso, trunc

log = logging.getLogger("tenderwatch.notion")

API = "https://api.notion.com/v1"
NOTION_VERSION = "2025-09-03"
MAX_CREATE_PER_RUN = 40          # перший прогін не повинен з'їсти весь ліміт часу; решта — наступного разу
PAUSE = 0.4                      # Notion: ~3 запити/с

PROVINCES = {
    "dolnośląskie", "kujawsko-pomorskie", "lubelskie", "lubuskie", "łódzkie", "małopolskie", "mazowieckie",
    "opolskie", "podkarpackie", "podlaskie", "pomorskie", "śląskie", "świętokrzyskie", "warmińsko-mazurskie",
    "wielkopolskie", "zachodniopomorskie",
}
SOURCE_LABEL = {"ezam": "e-Zamówienia", "pz": "Platforma Zakupowa", "ted": "TED", "bk": "Baza konkurencyjności"}
CATEGORY_TYPE = {
    "modular_shelter": "Модульне",
    "shelter": "Укриття для людей",
    "dual_use": "Подвійного призначення",
    "military": "Укриття для людей",
    "infrastructure": "Інфраструктура OLiOC",
}


class NotionError(Exception):
    pass


class Client:
    def __init__(self, token: str, request: Callable | None = None):
        self.token = token
        self._request = request  # у тестах підміняється: (method, path, json) -> dict

    def call(self, method: str, path: str, body: dict | None = None) -> dict:
        if self._request:
            return self._request(method, path, body)
        headers = {"Authorization": f"Bearer {self.token}", "Notion-Version": NOTION_VERSION,
                   "Content-Type": "application/json"}
        for attempt in range(4):
            r = httpx.request(method, API + path, headers=headers, json=body, timeout=30)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(float(r.headers.get("Retry-After", 2 * (attempt + 1))))
                continue
            if r.status_code >= 400:
                raise NotionError(f"{method} {path}: HTTP {r.status_code}: {r.text[:300]}")
            time.sleep(PAUSE)
            return r.json()
        raise NotionError(f"{method} {path}: повторні 429/5xx")


def notion_ids(conn, pk: int) -> list[str]:
    """ID у форматі бази Notion (ocds-…, pz-…, ted-…, bk-…) з ключів тендера."""
    out = []
    for r in conn.execute("SELECT key FROM tender_keys WHERE tender_pk=? ORDER BY key", (pk,)):
        src, _, val = r["key"].partition(":")
        if not val:
            continue
        if src == "ezam":
            out.append(val)
        elif src in ("pz", "ted", "bk"):
            out.append(f"{src}-{val}")
    # ocds-… першим: саме його використовують інші наповнювачі як основний ID
    return sorted(dict.fromkeys(out), key=lambda x: (not x.startswith("ocds-"), x))


def existing_ids(client: Client, ds_id: str) -> set[str]:
    ids: set[str] = set()
    body: dict = {"page_size": 100}
    while True:
        res = client.call("POST", f"/data_sources/{ds_id}/query", body)
        for page in res.get("results", []):
            prop = page.get("properties", {}).get("ID", {})
            txt = "".join(t.get("plain_text", "") for t in prop.get("rich_text", []))
            if txt.strip():
                ids.add(txt.strip())
        if not res.get("has_more"):
            return ids
        body = {"page_size": 100, "start_cursor": res["next_cursor"]}


def _text(s: str) -> dict:
    return {"rich_text": [{"text": {"content": trunc(s, 1900)}}] if s else []}


def _date(iso_str: str | None) -> dict:
    return {"date": {"start": iso_str} if iso_str else None}


def _description(conn, t) -> str:
    desc = t["description"] or ""
    if not desc:
        return ""
    try:
        from . import translate
        return translate.lookup(conn, desc) or desc
    except Exception:  # noqa: BLE001 — переклад необов'язковий
        return desc


def fact_props(t) -> dict:
    """Фактичні поля, які можна безпечно оновлювати (не чіпають рішень користувача)."""
    p: dict = {"Дедлайн": _date(t["deadline"])}
    if t["value_amount"] and (t["value_currency"] or "PLN").upper() == "PLN":
        p["Вартість PLN"] = {"number": float(t["value_amount"])}
    if t["lots"]:
        p["Лотів"] = {"number": int(t["lots"])}
    return p


def page_props(conn, t, nid: str) -> dict:
    sources = jload(t["sources"], [])
    url = t["url"] or next(iter(jload(t["links"], {}).values()), "")
    p = {
        "Назва": {"title": [{"text": {"content": trunc(t["title"], 1900)}}]},
        "Рішення": {"status": {"name": "Новий"}},
        "ID": _text(nid),
        "Замовник": _text(t["buyer"] or ""),
        "Місто": _text(t["city"] or ""),
        "Номер": _text(t["reference"] or ""),
        "CPV": _text(t["cpv_main"] or ""),
        "Опис": _text(_description(conn, t)),
        "Опубліковано": _date((t["published_at"] or "")[:10] or None),
        "Перевірити": {"checkbox": t["relevance"] != "relevant"},
        "Тип": {"select": {"name": CATEGORY_TYPE.get(t["category"], "Укриття для людей")}},
        **fact_props(t),
    }
    if url:
        p["Посилання"] = {"url": url}
    if t["contact_email"]:
        p["Email замовника"] = {"email": t["contact_email"]}
    if (t["province"] or "") in PROVINCES:
        p["Воєводство"] = {"select": {"name": t["province"]}}
    if sources:
        p["Джерело"] = {"select": {"name": SOURCE_LABEL.get(sources[0], "Інше")}}
    return p


def sync(conn, settings: Settings, client: Client | None = None, limit: int = MAX_CREATE_PER_RUN) -> dict:
    if not settings.notion_token:
        return {"enabled": False}
    client = client or Client(settings.notion_token)
    ds = settings.notion_data_source_id
    known = existing_ids(client, ds)
    now = now_iso()
    created = linked = updated = errors = 0

    rows = conn.execute(
        """SELECT * FROM tenders WHERE relevance IN ('relevant','review') AND lifecycle='open'
           AND user_status!='skip' AND (deadline IS NULL OR deadline > ?)
           ORDER BY relevance='relevant' DESC, deadline""",
        (now,),
    ).fetchall()
    for t in rows:
        key = f"notion:{t['pk']}"
        state = jload(kv_get(conn, key), {}) or {}
        if state.get("page"):
            # наш рядок: оновлюємо факти, якщо тендер змінився після останньої синхронізації
            if (t["last_changed"] or "") > state.get("at", ""):
                try:
                    client.call("PATCH", f"/pages/{state['page']}", {"properties": fact_props(t)})
                    updated += 1
                except NotionError as e:
                    log.warning("notion update pk=%s: %s", t["pk"], e)
                    errors += 1
                    continue
                kv_set(conn, key, jdump({"page": state["page"], "at": now}))
            continue
        if state.get("external"):
            continue
        ids = notion_ids(conn, t["pk"])
        if not ids:
            continue
        if any(i in known for i in ids):
            # уже є в Notion (додав інший наповнювач) — не дублюємо й далі не чіпаємо
            kv_set(conn, key, jdump({"external": True}))
            linked += 1
            continue
        if created >= limit:
            continue
        try:
            res = client.call("POST", "/pages", {"parent": {"type": "data_source_id", "data_source_id": ds},
                                                 "properties": page_props(conn, t, ids[0])})
        except NotionError as e:
            log.warning("notion create pk=%s: %s", t["pk"], e)
            errors += 1
            if errors >= 5:
                break
            continue
        known.update(ids)
        kv_set(conn, key, jdump({"page": res.get("id", ""), "at": now}))
        created += 1
    return {"enabled": True, "created": created, "already_in_notion": linked, "updated": updated,
            "errors": errors, "candidates": len(rows), "limit_reached": created >= limit}
