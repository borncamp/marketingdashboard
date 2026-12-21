"""
MCP connector so Claude (claude.ai custom connector) can read Shopping product
performance and queue max CPC changes.

Served at /api/mcp/<MCP_CONNECTOR_TOKEN>/mcp. The token in the path is the
only credential, so treat the URL as a secret. When MCP_CONNECTOR_TOKEN is
unset, every /api/mcp/* request gets a 404.

Queued changes are applied by the Google Ads script on its next hourly run.
"""
import contextlib
import secrets
from typing import List, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app import bidding
from app.config import settings
from app.database import BidChangeDatabase, ProductDatabase, get_db_connection

MCP_PREFIX = "/api/mcp/"

INSTRUCTIONS = """\
Tools for the owner's Google Shopping campaigns (Manual CPC). Use them to review
product performance and change per-product max CPC bids.

- Before calling set_max_cpc, list the exact changes (product, current bid, new
  bid, reason) and get the user's explicit confirmation.
- Changes are queued and go live on the next hourly Google Ads script run, not
  immediately. Say so.
- Bids must stay within the min/max in get_bid_limits. Products with no
  current bid on record can be given a first bid.
- Data can be stale out of season: check latest_data_date before drawing
  conclusions from "no clicks".
"""


def _summarize(product: dict) -> dict:
    metrics = {m["name"]: m["value"] for m in product.get("metrics", [])}
    spend = metrics.get("spend", 0) or 0
    clicks = metrics.get("clicks", 0) or 0
    value = metrics.get("conversion_value", 0) or 0
    return {
        "product_id": product["product_id"],
        "title": product["product_title"],
        "campaign_id": product["campaign_id"],
        "campaign_name": product.get("campaign_name"),
        "max_cpc": product.get("max_cpc"),
        "max_cpc_as_of": product.get("max_cpc_updated_at"),
        "spend": round(spend, 2),
        "clicks": int(clicks),
        "impressions": int(metrics.get("impressions", 0) or 0),
        "conversions": round(metrics.get("conversions", 0) or 0, 2),
        "conversion_value": round(value, 2),
        "avg_cpc": round(spend / clicks, 2) if clicks else None,
        "roas": round(value / spend, 2) if spend else None,
    }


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
        """List Shopping campaigns that have products, with product counts."""
        with get_db_connection() as conn:
            rows = conn.execute("""
                SELECT campaign_id, campaign_name, COUNT(*) AS products,
                       SUM(max_cpc IS NOT NULL) AS products_with_known_bid
                FROM shopping_products GROUP BY campaign_id, campaign_name ORDER BY campaign_name
            """).fetchall()
        return {"campaigns": [dict(r) for r in rows], "latest_data_date": _latest_data_date()}

    @server.tool()
    def list_products(
        campaign_id: Optional[str] = None,
        days: int = 7,
        sort_by: str = "spend",
        limit: int = 50,
    ) -> dict:
        """
        Product performance over the last `days` days with each product's current max CPC.
        sort_by: spend, clicks, conversions, conversion_value, roas, max_cpc or title.
        """
        days = max(1, min(days, 365))
        products = [_summarize(p) for p in ProductDatabase.get_all_products(days=days)]
        if campaign_id:
            products = [p for p in products if p["campaign_id"] == campaign_id]
        if sort_by == "title":
            products.sort(key=lambda p: p["title"] or "")
        elif sort_by in ("spend", "clicks", "conversions", "conversion_value", "roas", "max_cpc"):
            products.sort(key=lambda p: p[sort_by] if p[sort_by] is not None else -1, reverse=True)
        total = len(products)
        return {
            "days": days,
            "latest_data_date": _latest_data_date(),
            "total_products": total,
            "products": products[: max(1, min(limit, 500))],
        }

    @server.tool()
    def get_product_history(product_id: str, campaign_id: str, days: int = 30) -> dict:
        """Daily spend, clicks, conversions, conversion value and CPC for one product."""
        product = ProductDatabase.get_product(product_id, campaign_id)
        if not product:
            return {"error": "Unknown product/campaign."}
        days = max(1, min(days, 365))
        series = {
            name: ProductDatabase.get_product_time_series(product_id, campaign_id, name, days)["data_points"]
            for name in ("spend", "clicks", "conversions", "conversion_value", "cpc")
        }
        by_date: dict = {}
        for name, points in series.items():
            for p in points:
                by_date.setdefault(p["date"], {"date": p["date"]})[name] = p["value"]
        return {
            "product_id": product_id,
            "title": product["product_title"],
            "max_cpc": product.get("max_cpc"),
            "daily": sorted(by_date.values(), key=lambda d: d["date"]),
        }

    @server.tool()
    def get_bid_limits() -> dict:
        """The limits every max CPC change must satisfy."""
        return bidding.limits()

    @server.tool()
    def set_max_cpc(changes: List[BidChangeInput]) -> dict:
        """
        Queue max CPC changes. Only call after the user has confirmed the exact changes.
        They go live on the next hourly Google Ads script run. Each change is
        validated against the bid limits; rejected ones are returned with a reason.
        A new change for a product replaces any still-pending one.
        """
        result = bidding.queue_changes([c.model_dump() for c in changes])
        result["note"] = "Queued changes apply on the next Google Ads script run (hourly)."
        return result

    @server.tool()
    def list_bid_changes(status: Optional[str] = None, limit: int = 20) -> dict:
        """Recent bid changes. status: pending, applied, failed, conflict or cancelled."""
        return {"changes": BidChangeDatabase.list(status, max(1, min(limit, 200)))}

    @server.tool()
    def cancel_bid_change(change_id: int) -> dict:
        """Cancel a change that has not been applied yet."""
        if BidChangeDatabase.cancel(change_id):
            return {"cancelled": change_id}
        return {"error": "Not found or no longer pending."}

    @server.tool()
    def revert_bid_change(change_id: int) -> dict:
        """Queue a change that puts an applied change's product back to its previous bid."""
        change = BidChangeDatabase.get(change_id)
        if not change or change["status"] != "applied":
            return {"error": "Only applied changes can be reverted."}
        if change["old_max_cpc"] is None:
            return {"error": "Previous bid unknown."}
        result = bidding.queue_changes(
            [{
                "product_id": change["product_id"],
                "campaign_id": change["campaign_id"],
                "new_max_cpc": change["old_max_cpc"],
                "reason": f"Revert change #{change_id}",
                "reverts_id": change_id,
            }],
            source="revert",
        )
        result["note"] = "Queued changes apply on the next Google Ads script run (hourly)."
        return result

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
