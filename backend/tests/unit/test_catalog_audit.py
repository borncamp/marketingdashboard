"""Tests for audit_campaign_membership against a fake Shopify catalog."""
import pytest

from app import catalog_audit, membership
from app.config import settings
from app.shopify_catalog import ShopifyCatalogError
from tests.unit.test_bidding import MCP_TOKEN, call_tool, snapshot


def product(pid, tags, status="ACTIVE", variants=("1",), title=None):
    return {"product_id": pid, "title": title or f"Product {pid}", "status": status, "tags": list(tags),
            "variants": [{"variant_id": v, "title": "Default Title"} for v in variants]}


def item(pid, vid="1"):
    return f"shopify_us_{pid}_{vid}"


CATALOG = [
    product("10", ["small_tree"]),                 # correct: only in small
    product("11", ["big_tree"]),                   # wrong: in small -> move to big
    product("12", ["small_shrub"]),                # in both -> exclude from big
    product("13", ["xl_tree", "Native"]),          # missing everywhere -> include in big at default bid
    product("14", ["plug"], status="DRAFT"),       # drafted but advertised -> exclude
    product("15", ["Native"]),                     # untagged
    product("16", ["small_tree", "big_tree"]),     # conflicting tags
    product("17", ["plug"], status="ARCHIVED"),    # archived, not advertised -> nothing
    product("18", ["big_shrub"], variants=("1", "2")),  # variant 2 missing from small
]


@pytest.fixture
def world(test_db):
    snapshot(
        [("ag-small", item("10"), "biddable", 0.30),
         ("ag-small", item("11"), "biddable", 0.25),
         ("ag-small", item("12"), "biddable", 0.20),
         ("ag-big", item("12"), "biddable", 0.60),
         ("ag-plug", item("14"), "biddable", 0.10),
         ("ag-small", item("18", "1"), "biddable", 0.30),
         ("ag-big", "shopify_us_99_1", "biddable", 0.40),   # not in Shopify
         ("ag-big", item("11"), "excluded", None)],
        ad_groups=(("c-small", "ag-small"), ("c-big", "ag-big"), ("c-plug", "ag-plug"), ("c-old", "ag-old")),
    )
    assert "saved" in membership.set_rules(
        {"small_tree": "c-small", "small_shrub": "c-small", "big_shrub": "c-small",
         "big_tree": "c-big", "xl_tree": "c-big", "plug": "c-plug"},
        {"c-big": 0.35},
    )


def ids(findings, key):
    return sorted(e["product_id"] for e in findings.get(key, []))


@pytest.mark.unit
class TestAudit:
    def test_findings(self, world):
        r = catalog_audit.audit(CATALOG)
        f = r["findings"]
        assert ids(f, "wrong_campaign") == [item("11")]
        assert ids(f, "in_multiple_campaigns") == [item("12")]
        assert ids(f, "missing_from_all_campaigns") == [item("13"), item("18", "2")]
        assert ids(f, "advertised_while_inactive") == [item("14")]
        assert ids(f, "untagged") == [item("15")]
        assert ids(f, "conflicting_tags") == [item("16")]
        assert ids(f, "advertised_but_unknown_to_shopify") == ["shopify_us_99_1"]
        assert item("10") not in str(f)
        assert item("17") not in str(f)
        assert r["campaigns_without_rules"] == ["camp-c-old"]
        assert r["membership_as_of"]

    def test_suggestions(self, world):
        s = {(x["tool"], x["args"]["product_id"]): x for x in catalog_audit.audit(CATALOG)["suggestions"]}
        move = s[("move_product", item("11"))]["args"]
        assert (move["from_campaign"], move["to_campaign"], move["max_cpc"]) == ("c-small", "c-big", 0.25)
        assert s[("exclude_product", item("12"))]["args"]["campaign_id"] == "c-big"
        include = s[("include_product", item("13"))]["args"]
        assert (include["campaign_id"], include["ad_group_id"], include["max_cpc"]) == ("c-big", "ag-big", 0.35)
        assert s[("exclude_product", item("14"))]["args"]["campaign_id"] == "c-plug"
        no_default = s[("include_product", item("18", "2"))]
        assert no_default["args"]["max_cpc"] is None and no_default["needs"] == "max_cpc"
        assert not any(k[1] in (item("15"), item("16"), "shopify_us_99_1") for k in s)

    def test_suggestions_are_valid_tool_calls(self, world):
        """Running the suggested move actually queues it (the audit itself queues nothing)."""
        from app.database import BidChangeDatabase
        suggestions = catalog_audit.audit(CATALOG)["suggestions"]
        assert BidChangeDatabase.pending() == []
        move = next(x for x in suggestions if x["tool"] == "move_product")["args"]
        assert "changes" in membership.queue_move(**move)


@pytest.mark.unit
class TestAuditTool:
    def test_requires_rules_and_snapshot(self, client, test_db, monkeypatch):
        monkeypatch.setattr(settings, "mcp_connector_token", MCP_TOKEN)
        assert "not synced" in call_tool(client, "audit_campaign_membership", {})["error"]
        snapshot([], ad_groups=(("c1", "ag1"),))
        assert "No shipping tag rules" in call_tool(client, "audit_campaign_membership", {})["error"]

    def test_runs_with_catalog(self, client, world, monkeypatch):
        monkeypatch.setattr(settings, "mcp_connector_token", MCP_TOKEN)

        async def fake_catalog():
            return CATALOG
        monkeypatch.setattr("app.mcp_server.fetch_shopify_catalog", fake_catalog)
        r = call_tool(client, "audit_campaign_membership", {})
        assert r["summary"]["wrong_campaign"] == 1 and "Nothing has been changed" in r["note"]

    def test_shopify_scope_error_is_reported(self, client, world, monkeypatch):
        monkeypatch.setattr(settings, "mcp_connector_token", MCP_TOKEN)

        async def no_scope():
            raise ShopifyCatalogError("Shopify refused the product read. Add the read_products scope")
        monkeypatch.setattr("app.mcp_server.fetch_shopify_catalog", no_scope)
        assert "read_products" in call_tool(client, "audit_campaign_membership", {})["error"]


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, str(body)

    def json(self):
        return self._body


def _page(nodes, has_next, cursor=None):
    return {"data": {"products": {"pageInfo": {"hasNextPage": has_next, "endCursor": cursor}, "nodes": nodes}}}


@pytest.mark.unit
class TestShopifyCatalog:
    @pytest.fixture
    def creds(self, test_db):
        from app.database import SettingsDatabase
        SettingsDatabase.set_setting("shopify_shop_name", "shop")
        SettingsDatabase.set_setting("shopify_access_token", "tok")

    def mock_post(self, monkeypatch, responses):
        calls = []

        async def post(self, url, headers=None, json=None):
            calls.append(json["variables"]["after"])
            return responses.pop(0)
        monkeypatch.setattr("httpx.AsyncClient.post", post)
        return calls

    async def test_paginates_and_maps(self, creds, monkeypatch):
        from app.shopify_catalog import fetch_shopify_catalog
        node = lambda i: {"legacyResourceId": i, "title": f"T{i}", "status": "ACTIVE", "tags": ["small_tree "],
                          "variants": {"nodes": [{"legacyResourceId": f"{i}0", "title": "Default Title"}]}}
        calls = self.mock_post(monkeypatch, [_Resp(200, _page([node(1)], True, "c1")),
                                             _Resp(200, _page([node(2)], False))])
        catalog = await fetch_shopify_catalog()
        assert calls == [None, "c1"]
        assert catalog[1] == {"product_id": "2", "title": "T2", "status": "ACTIVE", "tags": ["small_tree"],
                              "variants": [{"variant_id": "20", "title": "Default Title"}]}

    async def test_scope_error(self, creds, monkeypatch):
        from app.shopify_catalog import fetch_shopify_catalog
        self.mock_post(monkeypatch, [_Resp(403, {"errors": "requires merchant approval for read_products"})])
        with pytest.raises(ShopifyCatalogError, match="read_products"):
            await fetch_shopify_catalog()

    async def test_missing_credentials(self, test_db):
        from app.shopify_catalog import fetch_shopify_catalog
        with pytest.raises(ShopifyCatalogError, match="not configured"):
            await fetch_shopify_catalog()
