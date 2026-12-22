"""Tests for campaign membership: snapshot, include/exclude/move, revert, cleanup, rules."""
import pytest

from app import membership
from app.config import settings
from app.database import BidChangeDatabase, MembershipDatabase, ProductDatabase
from tests.unit.test_bidding import API_KEY, MCP_TOKEN, call_tool, queue_one, snapshot

SMALL, BIG = ("c-small", "ag-small"), ("c-big", "ag-big")


@pytest.fixture
def world(test_db):
    """sku-1 biddable in small; sku-2 excluded in small; sku-3 biddable in both."""
    snapshot(
        [("ag-small", "sku-1", "biddable", 0.40),
         ("ag-small", "sku-2", "excluded", None),
         ("ag-small", "sku-3", "biddable", 0.30),
         ("ag-big", "sku-3", "biddable", 0.50)],
        ad_groups=(SMALL, BIG),
    )
    ProductDatabase.upsert_product("sku-1", "Witch Hazel", "c-small", "Small", "ag-small")
    ProductDatabase.upsert_product("sku-old", "Removed Oak", "c-big", "Big", "ag-big")


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(settings, "sync_api_key", API_KEY)
    return {"X-API-Key": API_KEY}


def apply(change_id, status="applied", bid=None):
    return BidChangeDatabase.record_result(change_id, status, bid)


@pytest.mark.unit
class TestSnapshot:
    def payload(self):
        return {
            "ad_groups": [{"campaign_id": "c1", "campaign_name": "Plugs", "campaign_status": "PAUSED",
                           "ad_group_id": "ag1", "ad_group_status": "ENABLED"}],
            "items": [{"ad_group_id": "ag1", "product_id": "SHOPIFY_US_1_2", "state": "biddable", "max_cpc": 0.2},
                      {"ad_group_id": "ag1", "product_id": "shopify_us_3_4", "state": "excluded"},
                      {"ad_group_id": "ag-unknown", "product_id": "x", "state": "biddable"}],
        }

    def test_requires_key(self, client, test_db, keyed):
        assert client.post("/api/membership/snapshot", json=self.payload()).status_code == 401

    def test_replaces_membership(self, client, world, keyed):
        r = client.post("/api/membership/snapshot", headers=keyed, json=self.payload())
        assert r.status_code == 200 and r.json()["items"] == 2
        assert {i["product_id"] for i in MembershipDatabase.items()} == {"shopify_us_1_2", "shopify_us_3_4"}
        assert MembershipDatabase.get_ad_group("ag-small") is None
        assert MembershipDatabase.ad_groups()[0]["campaign_status"] == "PAUSED"

    def test_empty_snapshot_refused(self, client, world, keyed):
        r = client.post("/api/membership/snapshot", headers=keyed, json={"ad_groups": [], "items": []})
        assert r.status_code == 400
        assert len(MembershipDatabase.items()) == 4


@pytest.mark.unit
class TestIncludeExclude:
    def test_include_absent(self, world):
        r = membership.queue_include("c-big", None, "SKU-1", 0.35, "belongs in big")
        c = r["change"]
        assert (c["action"], c["ad_group_id"], c["product_id"], c["new_max_cpc"]) == ("include", "ag-big", "sku-1", 0.35)
        assert c["prior_state"] == {"node": "absent", "bid": None}

    def test_include_excluded(self, world):
        c = membership.queue_include("c-small", "ag-small", "sku-2", 0.25, "back")["change"]
        assert c["prior_state"]["node"] == "excluded"

    def test_include_already_at_bid(self, world):
        assert "Already included" in membership.queue_include("c-small", None, "sku-1", 0.40, "x")["error"]

    @pytest.mark.parametrize("bid,fragment", [(0.001, "minimum"), (9, "maximum"), ("x", "number")])
    def test_include_bid_limits(self, world, bid, fragment):
        assert fragment in membership.queue_include("c-big", None, "sku-1", bid, "x")["error"]

    def test_include_wrong_ad_group(self, world):
        assert "Unknown ad group" in membership.queue_include("c-big", "ag-small", "sku-1", 0.3, "x")["error"]

    def test_multiple_ad_groups_need_explicit(self, test_db):
        snapshot([], ad_groups=(("c1", "ag1"), ("c1", "ag2")))
        assert "several ad groups" in membership.queue_include("c1", None, "sku-1", 0.3, "x")["error"]

    def test_exclude_biddable_and_absent(self, world):
        c = membership.queue_exclude("c-small", None, "sku-1", "wrong campaign")["change"]
        assert c["prior_state"] == {"node": "biddable", "bid": 0.40} and c["new_max_cpc"] is None
        assert membership.queue_exclude("c-big", None, "sku-new", "carve out")["change"]["prior_state"]["node"] == "absent"

    def test_exclude_already_excluded(self, world):
        assert "Already excluded" in membership.queue_exclude("c-small", None, "sku-2", "x")["error"]

    def test_apply_updates_membership(self, world):
        inc = membership.queue_include("c-big", None, "sku-1", 0.35, "x")["change"]
        exc = membership.queue_exclude("c-small", None, "sku-1", "x")["change"]
        apply(inc["id"])
        apply(exc["id"])
        assert MembershipDatabase.get_item("ag-big", "sku-1")["state"] == "biddable"
        assert MembershipDatabase.get_item("ag-big", "sku-1")["max_cpc"] == 0.35
        assert MembershipDatabase.get_item("ag-small", "sku-1")["state"] == "excluded"


@pytest.mark.unit
class TestMove:
    def test_move_queues_linked_pair(self, world):
        r = membership.queue_move("sku-1", "c-small", "c-big", 0.45, "ships in 48in box")
        inc, exc = r["changes"]
        assert inc["action"] == "include" and inc["ad_group_id"] == "ag-big" and inc["new_max_cpc"] == 0.45
        assert exc["action"] == "exclude" and exc["ad_group_id"] == "ag-small"
        assert inc["group_id"] == exc["group_id"] == r["group_id"]

    def test_pending_order_includes_first(self, world):
        bid = queue_one(0.55, product_id="sku-3", campaign_id="c-big")["accepted"][0]
        exc = membership.queue_exclude("c-small", None, "sku-3", "dupe")["change"]
        inc = membership.queue_include("c-big", None, "sku-9", 0.3, "new")["change"]
        assert [c["id"] for c in BidChangeDatabase.pending()] == [inc["id"], bid["id"], exc["id"]]

    @pytest.mark.parametrize("args,fragment", [
        (("sku-2", "c-small", "c-big"), "not currently biddable"),
        (("sku-3", "c-small", "c-big"), "already biddable"),
        (("sku-1", "c-small", "c-small"), "must differ"),
        (("sku-1", "c-small", "c-nope"), "to_campaign"),
    ])
    def test_move_rejections(self, world, args, fragment):
        assert fragment in membership.queue_move(*args, 0.3, "x")["error"]

    def test_cancel_one_half_cancels_both(self, world):
        inc, exc = membership.queue_move("sku-1", "c-small", "c-big", 0.45, "x")["changes"]
        assert sorted(BidChangeDatabase.cancel(exc["id"])) == sorted([inc["id"], exc["id"]])
        assert BidChangeDatabase.pending() == []

    def test_new_change_superseding_half_cancels_group(self, world):
        inc, exc = membership.queue_move("sku-1", "c-small", "c-big", 0.45, "x")["changes"]
        queue_one(0.50, product_id="sku-1", campaign_id="c-small")  # supersedes the pending exclude
        assert BidChangeDatabase.get(inc["id"])["status"] == "cancelled"
        assert BidChangeDatabase.get(exc["id"])["status"] == "cancelled"


@pytest.mark.unit
class TestRevert:
    def test_revert_include_from_absent_removes_node(self, world):
        inc = membership.queue_include("c-big", None, "sku-1", 0.35, "x")["change"]
        apply(inc["id"])
        r = membership.revert_change(inc["id"])
        assert r["changes"][0]["action"] == "remove_node"
        apply(r["changes"][0]["id"])
        assert MembershipDatabase.get_item("ag-big", "sku-1") is None

    def test_revert_exclude_reincludes_at_old_bid(self, world):
        exc = membership.queue_exclude("c-small", None, "sku-1", "x")["change"]
        apply(exc["id"])
        c = membership.revert_change(exc["id"])["changes"][0]
        assert (c["action"], c["new_max_cpc"], c["source"], c["reverts_id"]) == ("include", 0.40, "revert", exc["id"])

    def test_revert_include_from_excluded_excludes(self, world):
        inc = membership.queue_include("c-small", None, "sku-2", 0.25, "x")["change"]
        apply(inc["id"])
        assert membership.revert_change(inc["id"])["changes"][0]["action"] == "exclude"

    def test_revert_move_reverts_both_linked(self, world):
        moved = membership.queue_move("sku-1", "c-small", "c-big", 0.45, "x")
        for c in moved["changes"]:
            apply(c["id"])
        r = membership.revert_change(moved["changes"][1]["id"])
        actions = {(c["action"], c["ad_group_id"]) for c in r["changes"]}
        assert actions == {("include", "ag-small"), ("remove_node", "ag-big")}
        assert len({c["group_id"] for c in r["changes"]}) == 1 and r["group_id"]
        assert [c["action"] for c in BidChangeDatabase.pending()] == ["include", "remove_node"]

    def test_revert_partial_move_refused(self, world):
        inc, exc = membership.queue_move("sku-1", "c-small", "c-big", 0.45, "x")["changes"]
        apply(inc["id"])
        apply(exc["id"], status="failed")
        assert "Only applied" in membership.revert_change(inc["id"])["error"]


@pytest.mark.unit
class TestCleanup:
    def test_applied_change_supersedes_older_failures(self, world):
        old = queue_one(0.50, product_id="sku-1", campaign_id="c-small")["accepted"][0]
        apply(old["id"], status="failed")
        new = queue_one(0.55, product_id="sku-1", campaign_id="c-small")["accepted"][0]
        apply(new["id"])
        assert BidChangeDatabase.get(old["id"])["resolution"] == "superseded"
        assert old["id"] not in [c["id"] for c in BidChangeDatabase.list(include_resolved=False)]
        assert old["id"] in [c["id"] for c in BidChangeDatabase.list(include_resolved=True)]

    def test_membership_success_does_not_supersede_bid_failure(self, world):
        bid = queue_one(0.50, product_id="sku-1", campaign_id="c-small")["accepted"][0]
        apply(bid["id"], status="failed")
        exc = membership.queue_exclude("c-small", None, "sku-1", "x")["change"]
        apply(exc["id"])
        assert BidChangeDatabase.get(bid["id"])["resolution"] is None

    def test_resolve_tool(self, client, world, monkeypatch):
        monkeypatch.setattr(settings, "mcp_connector_token", MCP_TOKEN)
        a = queue_one(0.50, product_id="sku-1", campaign_id="c-small")["accepted"][0]
        apply(a["id"], status="failed")
        b = queue_one(0.45, product_id="sku-3", campaign_id="c-big")["accepted"][0]
        apply(b["id"], status="failed")
        r = call_tool(client, "resolve_bid_changes", {"change_ids": [a["id"]], "note": "removed product"})
        assert r["resolved"] == [a["id"]]
        listed = call_tool(client, "list_bid_changes", {"status": "failed"})["changes"]
        assert [c["id"] for c in listed] == [b["id"]]
        assert call_tool(client, "resolve_bid_changes", {"resolution": "superseded"})["resolved"] == [b["id"]]

    def test_resolve_only_failed_or_conflict(self, world):
        c = queue_one(0.50, product_id="sku-1", campaign_id="c-small")["accepted"][0]
        assert BidChangeDatabase.resolve([c["id"]], ["pending"], None, "resolved", None) == []


@pytest.mark.unit
class TestListProductsMembership:
    def test_only_current_members_with_state(self, client, world, monkeypatch):
        monkeypatch.setattr(settings, "mcp_connector_token", MCP_TOKEN)
        r = call_tool(client, "list_products", {"limit": 100})
        rows = {(p["product_id"], p["ad_group_id"]): p for p in r["products"]}
        assert ("sku-old", "ag-big") not in rows
        assert rows[("sku-2", "ag-small")]["state"] == "excluded"
        assert rows[("sku-2", "ag-small")]["max_cpc"] is None
        assert rows[("sku-1", "ag-small")]["title"] == "Witch Hazel"
        assert r["membership_as_of"]

    def test_not_member_listed_separately(self, client, world, monkeypatch):
        monkeypatch.setattr(settings, "mcp_connector_token", MCP_TOKEN)
        r = call_tool(client, "list_products", {"include_not_member": True})
        assert [p["product_id"] for p in r["not_in_campaign"]] == ["sku-old"]

    def test_move_via_tool(self, client, world, monkeypatch):
        monkeypatch.setattr(settings, "mcp_connector_token", MCP_TOKEN)
        r = call_tool(client, "move_product", {"product_id": "sku-1", "from_campaign": "c-small",
                                               "to_campaign": "c-big", "max_cpc": 0.45, "reason": "48in box"})
        assert len(r["changes"]) == 2 and "hourly" in r["note"]


@pytest.mark.unit
class TestRules:
    def test_set_and_get(self, world):
        r = membership.set_rules({"Small_Tree": "c-small", "big_tree": "c-big"}, {"c-big": 0.35})
        assert r["saved"]["rules"] == {"small_tree": "c-small", "big_tree": "c-big"}
        assert membership.get_rules()["default_bids"] == {"c-big": 0.35}

    def test_rejects_unknown_campaign_and_bad_bid(self, world):
        r = membership.set_rules({"plug": "c-nope"}, {"c-big": 9})
        assert len(r["errors"]) == 2
        assert membership.get_rules()["rules"] == {}


@pytest.mark.unit
def test_old_scripts_only_get_bid_changes(client, world, keyed):
    bid = queue_one(0.55, product_id="sku-3", campaign_id="c-big")["accepted"][0]
    inc = membership.queue_include("c-big", None, "sku-9", 0.3, "new")["change"]
    old = client.get("/api/bid-changes/pending", headers=keyed).json()["changes"]
    new = client.get("/api/bid-changes/pending?all_actions=true", headers=keyed).json()["changes"]
    assert [c["id"] for c in old] == [bid["id"]]
    assert [c["id"] for c in new] == [inc["id"], bid["id"]]
