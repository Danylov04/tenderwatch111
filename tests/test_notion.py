from tenderwatch import notion, store
from tenderwatch.classify import classify
from tenderwatch.sources.ezam import to_notice as ezam_notice

from .conftest import make_item


class FakeNotion:
    def __init__(self, existing=()):
        self.existing = list(existing)
        self.calls = []

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        if path.endswith("/query"):
            return {"results": [{"properties": {"ID": {"rich_text": [{"plain_text": i}]}}} for i in self.existing],
                    "has_more": False}
        if method == "POST" and path == "/pages":
            return {"id": f"page-{len(self.calls)}"}
        return {}

    def created(self):
        return [b for m, p, b in self.calls if m == "POST" and p == "/pages"]

    def patched(self):
        return [(p, b) for m, p, b in self.calls if m == "PATCH"]


def _add(conn, rules, title, **kw):
    n = ezam_notice(make_item(title, **kw), "title:schron")
    return store.ingest(conn, n, classify(n, rules), persist_noise=True), n


def test_creates_new_open_tender_once(conn, rules, settings):
    settings.notion_token = "secret"
    res, n = _add(conn, rules, "Budowa schronu w szkole", cpvCode="45216129-4 (Schrony)")
    fake = FakeNotion()
    out = notion.sync(conn, settings, notion.Client("x", fake))
    assert out["created"] == 1
    props = fake.created()[0]["properties"]
    ocds = n.keys[0].split(":", 1)[1]
    assert props["ID"]["rich_text"][0]["text"]["content"] == ocds
    assert props["Рішення"] == {"status": {"name": "Новий"}}
    assert props["Воєводство"] == {"select": {"name": "mazowieckie"}}
    assert props["Джерело"] == {"select": {"name": "e-Zamówienia"}}
    assert fake.created()[0]["parent"]["data_source_id"] == settings.notion_data_source_id
    # повторний запуск без змін — нічого не створює й не оновлює
    fake2 = FakeNotion()
    out2 = notion.sync(conn, settings, notion.Client("x", fake2))
    assert out2["created"] == 0 and fake2.created() == [] and fake2.patched() == []


def test_skips_rows_added_by_other_fillers(conn, rules, settings):
    settings.notion_token = "secret"
    _, n = _add(conn, rules, "Budowa schronu w szkole", cpvCode="45216129-4 (Schrony)")
    fake = FakeNotion(existing=[n.keys[0].split(":", 1)[1]])
    out = notion.sync(conn, settings, notion.Client("x", fake))
    assert out["created"] == 0 and out["already_in_notion"] == 1 and fake.created() == []


def test_updates_only_facts_when_tender_changes(conn, rules, settings):
    settings.notion_token = "secret"
    res, _ = _add(conn, rules, "Budowa schronu w szkole", cpvCode="45216129-4 (Schrony)")
    notion.sync(conn, settings, notion.Client("x", FakeNotion()))
    conn.execute("UPDATE tenders SET deadline='2099-01-01T10:00:00Z', last_changed='2099-01-01T00:00:00Z' WHERE pk=?",
                 (res.tender_pk,))
    fake = FakeNotion()
    out = notion.sync(conn, settings, notion.Client("x", fake))
    assert out["updated"] == 1
    (_, body), = fake.patched()
    assert body["properties"]["Дедлайн"] == {"date": {"start": "2099-01-01T10:00:00Z"}}
    assert "Рішення" not in body["properties"]


def test_disabled_without_token(conn, settings):
    settings.notion_token = ""
    assert notion.sync(conn, settings) == {"enabled": False}
