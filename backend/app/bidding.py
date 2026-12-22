"""
Max CPC change validation and queueing.

Changes are queued in bid_changes and applied by the Google Ads script on its
next run. Every change must pass these limits, both here and again in the
script before it writes to Google Ads.
"""
from typing import List, Optional

from app.config import settings
from app.database import BidChangeDatabase, MembershipDatabase, ProductDatabase


def limits() -> dict:
    result = {
        "min_bid": settings.bid_min,
        "max_bid": settings.bid_max,
    }
    if settings.bid_max_batch is not None:
        result["max_batch"] = settings.bid_max_batch
    # Omitted (not null) when disabled: older copies of the Google Ads script
    # treat any present value as a cap.
    if settings.bid_max_change_pct is not None:
        result["max_change_pct"] = settings.bid_max_change_pct
    return result


def bid_limit_error(bid: Optional[float]) -> Optional[str]:
    """Return why a bid is outside the absolute limits, or None."""
    if bid is None or bid != bid:  # None or NaN
        return "A bid is required."
    if bid < settings.bid_min:
        return f"Below the minimum bid of ${settings.bid_min:.2f}."
    if bid > settings.bid_max:
        return f"Above the maximum bid of ${settings.bid_max:.2f}."
    return None


def find_membership(product_id: str, campaign_id: str) -> tuple:
    """
    Locate a product in a campaign as Google Ads currently has it.
    Returns (item or None, ad_group or None, error or None).
    """
    if not MembershipDatabase.snapshot_at():
        return None, None, ("Campaign membership has not been synced yet. Run the updated Google Ads "
                            "script once so it reports which products are in which ad group.")
    ad_groups = MembershipDatabase.ad_groups(campaign_id)
    if not ad_groups:
        return None, None, "Unknown campaign. Use list_campaigns to find valid IDs."
    for ag in ad_groups:
        item = MembershipDatabase.get_item(ag["ad_group_id"], product_id)
        if item:
            return item, ag, None
    return None, (ad_groups[0] if len(ad_groups) == 1 else None), None


def validate_change(item: Optional[dict], new_max_cpc: float) -> Optional[str]:
    """Return a reason a bid change is not allowed for this membership item, or None."""
    if item is None:
        return ("Product is not currently in this campaign's ad group (past stats don't count). "
                "Use include_product to add it.")
    if item["state"] != "biddable":
        return "Product is excluded in this ad group. Use include_product to re-include it with a bid."
    current = item.get("max_cpc")
    if current is not None and current <= 0:
        current = None  # no bid set yet (e.g. a new product)
    error = bid_limit_error(new_max_cpc)
    if error:
        return error
    if current is None:
        return None  # first bid for this product: only min/max apply
    max_pct = settings.bid_max_change_pct
    if max_pct is not None:
        change_pct = abs(new_max_cpc - current) / current * 100
        if change_pct > max_pct + 1e-9:
            return (
                f"Change of {change_pct:.0f}% from ${current:.2f} exceeds the {max_pct:.0f}% limit. "
                "Make it in smaller steps across runs."
            )
    if round(new_max_cpc, 2) == round(current, 2):
        return f"Already ${current:.2f}."
    return None


def queue_changes(changes: List[dict], source: str = "claude") -> dict:
    """
    Validate and queue changes of the form
    {product_id, campaign_id, new_max_cpc, reason?}. Returns accepted and rejected lists.
    """
    if settings.bid_max_batch is not None and len(changes) > settings.bid_max_batch:
        return {
            "accepted": [],
            "rejected": [{"change": None, "error": f"At most {settings.bid_max_batch} changes per request."}],
        }

    accepted, rejected = [], []
    for change in changes:
        product_id = str(change.get("product_id", "")).strip().lower()
        campaign_id = str(change.get("campaign_id", "")).strip()
        try:
            new_max_cpc = round(float(change.get("new_max_cpc")), 2)
        except (TypeError, ValueError):
            rejected.append({"change": change, "error": "new_max_cpc must be a number."})
            continue

        item, _ad_group, error = find_membership(product_id, campaign_id)
        error = error or validate_change(item, new_max_cpc)
        if error:
            rejected.append({"change": change, "error": error})
            continue

        row = BidChangeDatabase.create(
            campaign_id=campaign_id,
            ad_group_id=item["ad_group_id"],
            product_id=item["product_id"],
            old_max_cpc=item["max_cpc"],
            new_max_cpc=new_max_cpc,
            reason=change.get("reason"),
            source=source,
            reverts_id=change.get("reverts_id"),
            prior_state={"node": "biddable", "bid": item["max_cpc"]},
            group_id=change.get("group_id"),
        )
        product = ProductDatabase.get_product(product_id, campaign_id) or {}
        accepted.append({**row, "product_title": product.get("product_title")})

    return {"accepted": accepted, "rejected": rejected}
