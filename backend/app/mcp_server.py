"""
MCP connector so Claude (claude.ai custom connector) can read Shopping product
performance, queue max CPC changes, and manage which campaign each product is in.

Served at /api/mcp/<MCP_CONNECTOR_TOKEN>/mcp. The token in the path is the
only credential, so treat the URL as a secret. When MCP_CONNECTOR_TOKEN is
unset, every /api/mcp/* request gets a 404.

Queued changes are applied by the Google Ads script on its next hourly run.
"""
import contextlib
import secrets
from typing import Dict, List, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app import bidding, catalog_audit, membership
from app.config import settings
from app.database import BidChangeDatabase, MembershipDatabase, ProductDatabase, get_db_connection
from app.shopify_catalog import ShopifyCatalogError, fetch_shopify_catalog

MCP_PREFIX = "/api/mcp/"

CONFIRM = ("Before calling, list the exact changes (product, campaign, bid, reason) and get the user's "
           "explicit confirmation.")

INSTRUCTIONS = f"""\
Tools for the owner's Google Shopping campaigns (Manual CPC): review product
performance, change per-product max CPC bids, and manage which campaign each
product is in.

- {CONFIRM} This applies to set_max_cpc, include_product, exclude_product,
  move_product, revert_bid_change, set_campaign_rules and resolve_bid_changes.
- Changes are queued and go live on the next hourly Google Ads script run, not
  immediately. Say so.
- Membership (which ad group a product is in) comes from the latest Google Ads
  snapshot (membership_as_of). Past stats in a campaign do not mean the product
  is still in it.
- Each product should be in exactly one campaign, chosen by its Shopify shipping
  tag (see get_campaign_rules). Use audit_campaign_membership to find problems;
  it only suggests changes.
- Bids must stay within get_bid_limits. Data can be stale out of season: check
  latest_data_date before reading much into "no clicks".
"""

STAT_FIELDS = ("spend", "clicks", "impressions", "conversions", "conversion_value", "avg_cpc", "roas")


def _stats(product_id: str, campaign_id: str, days: int) -> dict:
    metrics = {m["name"]: m["value"]
               for m in ProductDatabase.get_aggregated_metrics(product_id, campaign_id, days)}
    spend = metrics.get("spend", 0) or 0
    clicks = metrics.get("clicks", 0) or 0
    value = metrics.get("conversion_value", 0) or 0
    return {
        "spend": round(spend, 2),
        "clicks": int(clicks),
        "impressions": int(metrics.get("impressions", 0) or 0),
        "conversions": round(metrics.get("conversions", 0) or 0, 2),
        "conversion_value": round(value, 2),
        "avg_cpc": round(spend / clicks, 2) if clicks else None,
        "roas": round(value / spend, 2) if spend else None,
    }


def _titles() -> dict:
    with get_db_connection() as conn:
        return {r["product_id"].lower(): r["product_title"]
                for r in conn.execute("SELECT product_id, product_title FROM shopping_products")}


def _latest_data_date() -> Optional[str]:
    with get_db_connection() as conn:
        row = conn.execute("SELECT MAX(date) FROM product_metrics").fetchone()
        return row[0] if row else None


class BidChangeInput(BaseModel):
    product_id: str = Field(description="Product item ID, as returned by list_products")
    campaign_id: str = Field(description="Campaign ID, as returned by list_products")
    new_max_cpc: float = Field(description="New max CPC in USD, e.g. 0.45")
    reason: str = Field(description="Short reason, kept in the change log")


def build_server() -> MCPServer:
    server = MCPServer("marketing-dashboard", instructions=INSTRUCTIONS)

    @server.tool()
    def list_campaigns() -> dict:
        """
        Shopping campaigns and ad groups as of the latest Google Ads snapshot, with how many
        products are biddable or excluded in each, and which shipping tags map to them.
        """
        rules = membership.get_rules()["rules"]
        tags_of: dict = {}
        for tag, campaign_id in rules.items():
            tags_of.setdefault(campaign_id, []).append(tag)
        counts: dict = {}
        for item in MembershipDatabase.items():
            c = counts.setdefault(item["ad_group_id"], {"biddable": 0, "excluded": 0})
            c[item["state"]] += 1
        campaigns: dict = {}
        for ag in MembershipDatabase.ad_groups():
            camp = campaigns.setdefault(ag["campaign_id"], {
                "campaign_id": ag["campaign_id"], "campaign_name": ag["campaign_name"],
                "campaign_status": ag["campaign_status"], "shipping_tags": sorted(tags_of.get(ag["campaign_id"], [])),
                "ad_groups": [],
            })
            camp["ad_groups"].append({
                "ad_group_id": ag["ad_group_id"], "ad_group_name": ag["ad_group_name"],
                "ad_group_status": ag["ad_group_status"],
                **counts.get(ag["ad_group_id"], {"biddable": 0, "excluded": 0}),
            })
        return {
            "membership_as_of": MembershipDatabase.snapshot_at(),
            "latest_data_date": _latest_data_date(),
            "campaigns": list(campaigns.values()),
        }

    @server.tool()
    def list_products(
        campaign_id: Optional[str] = None,
        days: int = 7,
        sort_by: str = "spend",
        limit: int = 50,
        include_excluded: bool = True,
        include_not_member: bool = False,
    ) -> dict:
        """
        Products currently in each campaign (a product group exists in its ad group, biddable or
        excluded), with stats over the last `days` days and the current max CPC.
        Excluded products show state "excluded". Products that only have past stats in a campaign
        are not listed unless include_not_member is true (returned separately as not_in_campaign).
        sort_by: spend, clicks, conversions, conversion_value, roas, max_cpc or title.
        """
        days = max(1, min(days, 365))
        titles = _titles()
        products = []
        for item in MembershipDatabase.items(campaign_id=campaign_id):
            if item["state"] == "excluded" and not include_excluded:
                continue
            products.append({
                "product_id": item["product_id"],
                "title": titles.get(item["product_id"]),
                "campaign_id": item["campaign_id"],
                "campaign_name": item["campaign_name"],
                "ad_group_id": item["ad_group_id"],
                "state": item["state"],
                "max_cpc": item["max_cpc"] if item["state"] == "biddable" else None,
                **_stats(item["product_id"], item["campaign_id"], days),
            })
        if sort_by == "title":
            products.sort(key=lambda p: p["title"] or p["product_id"])
        elif sort_by in ("spend", "clicks", "conversions", "conversion_value", "roas", "max_cpc"):
            products.sort(key=lambda p: p[sort_by] if p[sort_by] is not None else -1, reverse=True)
        result = {
            "days": days,
            "membership_as_of": MembershipDatabase.snapshot_at(),
            "latest_data_date": _latest_data_date(),
            "total_products": len(products),
            "products": products[: max(1, min(limit, 1000))],
        }
        if not result["membership_as_of"]:
            result["note"] = ("Membership not synced yet: run the updated Google Ads script once. "
                              "Use include_not_member=true to see products with past stats.")
        if include_not_member:
            members = {(i["campaign_id"], i["product_id"]) for i in MembershipDatabase.items()}
            stale = []
            for p in ProductDatabase.get_all_products(days=days):
                key = (p["campaign_id"], p["product_id"].lower())
                if key in members or (campaign_id and p["campaign_id"] != campaign_id):
                    continue
                stale.append({"product_id": p["product_id"], "title": p["product_title"],
                              "campaign_id": p["campaign_id"], "campaign_name": p["campaign_name"],
                              **_stats(p["product_id"], p["campaign_id"], days)})
            result["not_in_campaign"] = stale
        return result

    @server.tool()
    def get_product_history(product_id: str, campaign_id: str, days: int = 30) -> dict:
        """
        Daily spend, clicks, conversions, conversion value and CPC for one product in one campaign,
        including campaigns it is no longer in.
        """
        product = ProductDatabase.get_product(product_id, campaign_id)
        if not product:
            return {"error": "No stats for this product in this campaign."}
        days = max(1, min(days, 365))
        series = {
            name: ProductDatabase.get_product_time_series(product_id, campaign_id, name, days)["data_points"]
            for name in ("spend", "clicks", "conversions", "conversion_value", "cpc")
        }
        by_date: dict = {}
        for name, points in series.items():
            for p in points:
                by_date.setdefault(p["date"], {"date": p["date"]})[name] = p["value"]
        current = [{"campaign_id": i["campaign_id"], "campaign_name": i["campaign_name"], "state": i["state"],
                    "max_cpc": i["max_cpc"]} for i in MembershipDatabase.items(product_id=product_id)]
        return {
            "product_id": product_id,
            "title": product["product_title"],
            "currently_in": current,
            "daily": sorted(by_date.values(), key=lambda d: d["date"]),
        }

    @server.tool()
    def get_bid_limits() -> dict:
        """The limits every max CPC (including include/move bids) must satisfy."""
        return bidding.limits()

    @server.tool(description=(
        "Queue max CPC changes for products currently biddable in the campaign. " + CONFIRM +
        " They go live on the next hourly Google Ads script run. Each change is validated against the "
        "bid limits and current membership; rejected ones come back with a reason. A new change for a "
        "product replaces any still-pending one."
    ))
    def set_max_cpc(changes: List[BidChangeInput]) -> dict:
        result = bidding.queue_changes([c.model_dump() for c in changes])
        result["note"] = "Queued changes apply on the next Google Ads script run (hourly)."
        return result

    @server.tool(description=(
        "Queue including a product in an ad group with a max CPC: creates an item-ID product group, "
        "or re-includes an excluded one. " + CONFIRM + " Applies on the next hourly script run."
    ))
    def include_product(campaign_id: str, ad_group_id: Optional[str], product_id: str, max_cpc: float,
                        reason: str) -> dict:
        result = membership.queue_include(campaign_id, ad_group_id, product_id, max_cpc, reason)
        if "change" in result:
            result["note"] = "Queued; applies on the next Google Ads script run (hourly)."
        return result

    @server.tool(description=(
        "Queue excluding a product in an ad group's product group tree, so it stops showing from that "
        "campaign. " + CONFIRM + " Applies on the next hourly script run."
    ))
    def exclude_product(campaign_id: str, ad_group_id: Optional[str], product_id: str, reason: str) -> dict:
        result = membership.queue_exclude(campaign_id, ad_group_id, product_id, reason)
        if "change" in result:
            result["note"] = "Queued; applies on the next Google Ads script run (hourly)."
        return result

    @server.tool(description=(
        "Queue moving a product from one campaign to another as one linked change: include in "
        "to_campaign at max_cpc, then exclude from from_campaign. The include is applied first and the "
        "exclude is skipped if it fails, so the product is never dark. Reverting either half reverts "
        "both. " + CONFIRM + " Applies on the next hourly script run."
    ))
    def move_product(product_id: str, from_campaign: str, to_campaign: str, max_cpc: float, reason: str) -> dict:
        result = membership.queue_move(product_id, from_campaign, to_campaign, max_cpc, reason)
        if "changes" in result:
            result["note"] = "Queued; applies on the next Google Ads script run (hourly)."
        return result

    @server.tool()
    def list_bid_changes(status: Optional[str] = None, action: Optional[str] = None,
                         include_resolved: bool = False, limit: int = 20) -> dict:
        """
        Recent bid and membership changes, newest first.
        status: pending, applied, failed, conflict or cancelled.
        action: set_bid, include, exclude or remove_node.
        Failed changes marked resolved or superseded are hidden unless include_resolved is true.
        """
        return {"changes": BidChangeDatabase.list(status, max(1, min(limit, 200)), action, include_resolved)}

    @server.tool()
    def cancel_bid_change(change_id: int) -> dict:
        """Cancel a change that has not been applied yet (and the rest of its move, if linked)."""
        ids = BidChangeDatabase.cancel(change_id)
        if ids:
            return {"cancelled": ids}
        return {"error": "Not found or no longer pending."}

    @server.tool(description=(
        "Queue changes that put an applied change's product back to its previous state: the previous "
        "bid, inclusion or exclusion. For a move, both halves are reverted together. " + CONFIRM
    ))
    def revert_bid_change(change_id: int) -> dict:
        result = membership.revert_change(change_id)
        if "changes" in result:
            result["note"] = "Queued; applies on the next Google Ads script run (hourly)."
        return result

    @server.tool(description=(
        "Mark failed or conflict changes as resolved or superseded so they stop showing as problems "
        "(they stay in history). With no change_ids, applies to every unresolved change matching status "
        "and older_than_days. resolution: resolved or superseded. " + CONFIRM
    ))
    def resolve_bid_changes(change_ids: Optional[List[int]] = None, status: str = "failed",
                            older_than_days: Optional[int] = None, resolution: str = "resolved",
                            note: Optional[str] = None) -> dict:
        if resolution not in BidChangeDatabase.RESOLUTIONS:
            return {"error": "resolution must be resolved or superseded."}
        if status not in ("failed", "conflict"):
            return {"error": "Only failed or conflict changes can be resolved."}
        ids = BidChangeDatabase.resolve(change_ids, [status], older_than_days, resolution, note)
        return {"resolved": ids, "resolution": resolution}

    @server.tool()
    def get_campaign_rules() -> dict:
        """Which Shopify shipping tag maps to which campaign, and default bids used for includes."""
        data = membership.get_rules()
        names = {ag["campaign_id"]: ag["campaign_name"] for ag in MembershipDatabase.ad_groups()}
        return {**data, "campaign_names": {c: names.get(c) for c in
                                           set(data["rules"].values()) | set(data["default_bids"])}}

    @server.tool(description=(
        "Replace the shipping tag -> campaign rules, e.g. {\"small_tree\": \"<campaign_id>\"}, and "
        "optional default bids per campaign_id for includes. Campaign IDs must exist in the latest "
        "snapshot. Use this when campaigns change for a new season. " + CONFIRM
    ))
    def set_campaign_rules(rules: Dict[str, str], default_bids: Optional[Dict[str, float]] = None) -> dict:
        return membership.set_rules(rules, default_bids)

    @server.tool()
    async def audit_campaign_membership() -> dict:
        """
        Check every Shopify product's shipping tag against the campaigns Google Ads currently has it
        in. Reports products in more than one campaign, in the wrong campaign, missing from every
        campaign, or advertised while drafted/archived, plus untagged and conflicting ones.
        Returns suggested move/include/exclude calls. It never changes anything: present the
        suggestions and get explicit approval before calling those tools.
        """
        if not MembershipDatabase.snapshot_at():
            return {"error": "Membership not synced yet: run the updated Google Ads script once."}
        if not membership.get_rules()["rules"]:
            return {"error": "No shipping tag rules set yet. Propose rules and use set_campaign_rules."}
        try:
            catalog = await fetch_shopify_catalog()
        except ShopifyCatalogError as e:
            return {"error": str(e)}
        return catalog_audit.audit(catalog)

    return server


def _split(value: str) -> List[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


class MCPGate:
    """
    ASGI app for /api/mcp/<token>/...: checks the token, then hands the request
    to the MCP app with the prefix stripped. A fresh MCP app is built on every
    backend start because its session manager can only run once.
    """

    def __init__(self) -> None:
        self._app: Optional[ASGIApp] = None

    @contextlib.asynccontextmanager
    async def lifespan(self):
        server = build_server()
        app = server.streamable_http_app(
            streamable_http_path="/mcp",
            stateless_http=True,
            json_response=True,
            transport_security=TransportSecuritySettings(
                allowed_hosts=_split(settings.mcp_allowed_hosts) + ["testserver"],
                allowed_origins=_split(settings.mcp_allowed_origins),
            ),
        )
        async with server.session_manager.run():
            self._app = app
            try:
                yield
            finally:
                self._app = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        token = settings.mcp_connector_token
        rest = scope["path"][len(MCP_PREFIX):]
        given, _, sub_path = rest.partition("/")
        if (
            not token
            or self._app is None
            or not secrets.compare_digest(given.encode(), token.encode())
        ):
            await PlainTextResponse("Not Found", status_code=404)(scope, receive, send)
            return
        sub_path = "/" + sub_path
        inner = dict(scope, path=sub_path, raw_path=sub_path.encode())
        await self._app(inner, receive, send)


mcp_gate = MCPGate()


class MCPGateMiddleware:
    """Routes /api/mcp/* to the gate before FastAPI routing."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith(MCP_PREFIX):
            await mcp_gate(scope, receive, send)
            return
        await self.app(scope, receive, send)
