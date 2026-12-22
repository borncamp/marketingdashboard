"""Tests for max CPC change queueing, the script endpoints, and the MCP connector."""
import json

import pytest

from app import bidding
from app.config import settings
from app.database import BidChangeDatabase, MembershipDatabase, ProductDatabase

API_KEY = "test-sync-key"
MCP_TOKEN = "test-mcp-token"
MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": "2025-06-18",
}


def snapshot(items, ad_groups=(("c1", "ag1"),)):
    """Store a membership snapshot. items: (ad_group_id, product_id, state, max_cpc)."""
    MembershipDatabase.replace_snapshot(
        [{"campaign_id": c, "campaign_name": f"camp-{c}", "campaign_status": "ENABLED",
          "ad_group_id": ag, "ad_group_status": "ENABLED"} for c, ag in ad_groups],
        [{"ad_group_id": ag, "product_id": pid, "state": st, "max_cpc": bid} for ag, pid, st, bid in items],
    )


@pytest.fixture
def product(test_db):
    ProductDatabase.upsert_product("sku-1", "72 Cell Tray", "c1", "Shopping", "ag1", max_cpc=0.50)
    snapshot([("ag1", "sku-1", "biddable", 0.50)])
    return ProductDatabase.get_product("sku-1", "c1")


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(settings, "sync_api_key", API_KEY)
    return {"X-API-Key": API_KEY}


def queue_one(new_max_cpc, product_id="sku-1", campaign_id="c1"):
    return bidding.queue_changes(
        [{"product_id": product_id, "campaign_id": campaign_id, "new_max_cpc": new_max_cpc, "reason": "test"}]
    )


@pytest.mark.unit
class TestValidation:
    @pytest.mark.parametrize("bid,fragment", [
        (0.001, "minimum"),  # rounds to $0.00
        (2.50, "maximum"),
        (0.50, "Already"),
    ])
    def test_rejections(self, product, bid, fragment):
        result = queue_one(bid)
        assert result["accepted"] == []
        assert fragment in result["rejected"][0]["error"]

    def test_no_percent_cap_by_default(self, product):
        assert "max_change_pct" not in bidding.limits()
        assert queue_one(1.50)["rejected"] == []   # +200%
        assert queue_one(0.06)["rejected"] == []   # -88%

    @pytest.mark.parametrize("bid", [0.80, 0.20])  # +60%, -60%
    def test_percent_cap_when_configured(self, product, monkeypatch, bid):
        monkeypatch.setattr(settings, "bid_max_change_pct", 50.0)
        assert bidding.limits()["max_change_pct"] == 50.0
        assert "exceeds" in queue_one(bid)["rejected"][0]["error"]

    def test_accepts_within_limits(self, product):
        result = queue_one(0.70)  # +40%
        assert result["rejected"] == []
        change = result["accepted"][0]
        assert change["old_max_cpc"] == 0.50
        assert change["new_max_cpc"] == 0.70
        assert change["ad_group_id"] == "ag1"
        assert change["status"] == "pending"

    def test_not_in_ad_group(self, product):
        assert "not currently in" in queue_one(0.55, product_id="nope")["rejected"][0]["error"]

    def test_unknown_campaign(self, product):
        assert "Unknown campaign" in queue_one(0.55, campaign_id="c9")["rejected"][0]["error"]

    def test_past_stats_do_not_count_as_membership(self, product):
        # Stats exist (shopping_products) but the ad group has no product group for it
        ProductDatabase.upsert_product("sku-old", "Removed Tree", "c1", "Shopping", "ag1", max_cpc=0.30)
        assert "not currently in" in queue_one(0.40, product_id="sku-old")["rejected"][0]["error"]

    def test_excluded_product_rejected(self, test_db):
        snapshot([("ag1", "sku-x", "excluded", None)])
        assert "excluded" in queue_one(0.40, product_id="sku-x")["rejected"][0]["error"]

    def test_requires_snapshot(self, test_db):
        assert "not been synced" in queue_one(0.40)["rejected"][0]["error"]

    def test_product_id_case_insensitive(self, product):
        assert queue_one(0.60, product_id="SKU-1")["rejected"] == []

    @pytest.mark.parametrize("current", [None, 0.0])
    def test_first_bid_for_product_without_bid(self, test_db, current, monkeypatch):
        monkeypatch.setattr(settings, "bid_max_change_pct", 50.0)  # cap doesn't apply without a current bid
        snapshot([("ag1", "sku-2", "biddable", current)])
        result = queue_one(0.06, product_id="sku-2")
        assert result["rejected"] == []
        assert result["accepted"][0]["new_max_cpc"] == 0.06

    def test_first_bid_still_bounded(self, test_db):
        snapshot([("ag1", "sku-2", "biddable", None)])
        assert "maximum" in queue_one(6.00, product_id="sku-2")["rejected"][0]["error"]

    def test_non_numeric(self, product):
        assert "number" in queue_one("lots")["rejected"][0]["error"]

    def test_no_batch_limit_by_default(self, test_db):
        snapshot([("ag1", f"p{i}", "biddable", 0.30) for i in range(150)])
        changes = [{"product_id": f"p{i}", "campaign_id": "c1", "new_max_cpc": 0.06} for i in range(150)]
        result = bidding.queue_changes(changes)
        assert len(result["accepted"]) == 150 and result["rejected"] == []

    def test_batch_limit_when_configured(self, product, monkeypatch):
        monkeypatch.setattr(settings, "bid_max_batch", 2)
        changes = [{"product_id": "sku-1", "campaign_id": "c1", "new_max_cpc": 0.55}] * 3
        result = bidding.queue_changes(changes)
        assert result["accepted"] == []
        assert "At most 2" in result["rejected"][0]["error"]

    def test_new_change_supersedes_pending(self, product):
        first = queue_one(0.55)["accepted"][0]
        second = queue_one(0.60)["accepted"][0]
        assert BidChangeDatabase.get(first["id"])["status"] == "cancelled"
        assert [c["id"] for c in BidChangeDatabase.pending()] == [second["id"]]


@pytest.mark.unit
class TestScriptEndpoints:
    def test_pending_requires_auth(self, client, product, monkeypatch):
        monkeypatch.setattr(settings, "sync_api_key", API_KEY)
        assert client.get("/api/bid-changes/pending").status_code == 401
        assert client.get("/api/bid-changes/pending", headers={"X-API-Key": "wrong"}).status_code == 401

    def test_pending_returns_changes_and_limits(self, client, product, keyed):
        queue_one(0.60)
        body = client.get("/api/bid-changes/pending", headers=keyed).json()
        assert len(body["changes"]) == 1
        assert body["limits"]["max_bid"] == settings.bid_max
        assert "max_batch" not in body["limits"]

    def test_results_applied_updates_product_bid(self, client, product, keyed):
        change = queue_one(0.60)["accepted"][0]
        r = client.post("/api/bid-changes/results", headers=keyed,
                        json={"results": [{"id": change["id"], "status": "applied", "applied_max_cpc": 0.60}]})
        assert r.status_code == 200 and r.json()["recorded"] == 1
        assert BidChangeDatabase.get(change["id"])["status"] == "applied"
        assert BidChangeDatabase.get(change["id"])["applied_at"] is not None
        assert ProductDatabase.get_product("sku-1", "c1")["max_cpc"] == 0.60

    def test_results_conflict_keeps_bid(self, client, product, keyed):
        change = queue_one(0.60)["accepted"][0]
        client.post("/api/bid-changes/results", headers=keyed,
                    json={"results": [{"id": change["id"], "status": "conflict", "error": "edited in UI"}]})
        assert BidChangeDatabase.get(change["id"])["status"] == "conflict"
        assert ProductDatabase.get_product("sku-1", "c1")["max_cpc"] == 0.50

    def test_results_ignore_non_pending(self, client, product, keyed):
        change = queue_one(0.60)["accepted"][0]
        BidChangeDatabase.cancel(change["id"])
        r = client.post("/api/bid-changes/results", headers=keyed,
                        json={"results": [{"id": change["id"], "status": "applied"}]})
        assert r.json()["ignored"] == [change["id"]]
        assert BidChangeDatabase.get(change["id"])["status"] == "cancelled"

    def test_results_reject_invalid_status(self, client, product, keyed):
        change = queue_one(0.60)["accepted"][0]
        r = client.post("/api/bid-changes/results", headers=keyed,
                        json={"results": [{"id": change["id"], "status": "pending"}]})
        assert r.status_code == 422

    def test_history_requires_basic_auth(self, client, product, auth_headers, keyed):
        assert client.get("/api/bid-changes", headers=keyed).status_code == 401
        assert client.get("/api/bid-changes", headers=auth_headers).status_code == 200


@pytest.mark.unit
class TestMaxCpcSync:
    def payload(self, max_cpc=None):
        p = {"product_id": "sku-9", "product_title": "Tray", "campaign_id": "c1", "ad_group_id": "ag1", "metrics": []}
        if max_cpc is not None:
            p["max_cpc"] = max_cpc
        return {"products": [p]}

    def test_push_products_stores_and_keeps_bid(self, client, keyed):
        assert client.post("/api/sync/push-products", headers=keyed, json=self.payload(0.42)).status_code == 200
        assert ProductDatabase.get_product("sku-9", "c1")["max_cpc"] == 0.42
        # A push without a bid keeps the last known one
        client.post("/api/sync/push-products", headers=keyed, json=self.payload())
        assert ProductDatabase.get_product("sku-9", "c1")["max_cpc"] == 0.42


def rpc(client, method, params=None, token=MCP_TOKEN, rid=1):
    body = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        body["params"] = params
    return client.post(f"/api/mcp/{token}/mcp", json=body, headers=MCP_HEADERS)


def call_tool(client, name, arguments):
    r = rpc(client, "tools/call", {"name": name, "arguments": arguments})
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


@pytest.mark.unit
class TestMCPConnector:
    def test_disabled_without_token(self, client, monkeypatch):
        monkeypatch.setattr(settings, "mcp_connector_token", None)
        assert rpc(client, "tools/list").status_code == 404
        assert rpc(client, "tools/list", token="").status_code == 404

    def test_wrong_token(self, client, monkeypatch):
        monkeypatch.setattr(settings, "mcp_connector_token", MCP_TOKEN)
        assert rpc(client, "tools/list", token="guess").status_code == 404
        assert client.post("/api/mcp/", json={}).status_code == 404

    def test_tools_listed(self, client, monkeypatch):
        monkeypatch.setattr(settings, "mcp_connector_token", MCP_TOKEN)
        r = rpc(client, "tools/list")
        assert r.status_code == 200
        names = {t["name"] for t in r.json()["result"]["tools"]}
        assert {"list_products", "set_max_cpc", "revert_bid_change"} <= names

    def test_set_and_revert_via_tools(self, client, product, monkeypatch):
        monkeypatch.setattr(settings, "mcp_connector_token", MCP_TOKEN)

        products = call_tool(client, "list_products", {})
        assert products["products"][0]["max_cpc"] == 0.50

        result = call_tool(client, "set_max_cpc", {"changes": [
            {"product_id": "sku-1", "campaign_id": "c1", "new_max_cpc": 0.65, "reason": "converting well"},
            {"product_id": "sku-1", "campaign_id": "c1", "new_max_cpc": 5.00, "reason": "too high"},
        ]})
        assert len(result["accepted"]) == 1 and len(result["rejected"]) == 1
        change_id = result["accepted"][0]["id"]

        # Only applied changes can be reverted
        assert "error" in call_tool(client, "revert_bid_change", {"change_id": change_id})
        BidChangeDatabase.record_result(change_id, "applied", 0.65)

        revert = call_tool(client, "revert_bid_change", {"change_id": change_id})
        assert revert["changes"][0]["new_max_cpc"] == 0.50
        assert revert["changes"][0]["source"] == "revert"
        assert revert["changes"][0]["reverts_id"] == change_id

    def test_cancel_via_tool(self, client, product, monkeypatch):
        monkeypatch.setattr(settings, "mcp_connector_token", MCP_TOKEN)
        change_id = queue_one(0.60)["accepted"][0]["id"]
        assert call_tool(client, "cancel_bid_change", {"change_id": change_id}) == {"cancelled": [change_id]}
        assert "error" in call_tool(client, "cancel_bid_change", {"change_id": change_id})


@pytest.mark.unit
def test_one_cent_is_allowed(product):
    assert settings.bid_min == 0.01
    assert queue_one(0.01)["accepted"][0]["new_max_cpc"] == 0.01
