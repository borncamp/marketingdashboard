"""
Max CPC change validation and queueing.

Changes are queued in bid_changes and applied by the Google Ads script on its
next run. Every change must pass these limits, both here and again in the
script before it writes to Google Ads.
"""
from typing import List, Optional

from app.config import settings
from app.database import BidChangeDatabase, ProductDatabase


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


def validate_change(product: Optional[dict], new_max_cpc: float) -> Optional[str]:
    """Return a reason the change is not allowed, or None if it is."""
    if product is None:
        return "Unknown product/campaign. Use list_products to find valid IDs."
    if not product.get("ad_group_id"):
        return "No ad group known for this product yet; wait for the next Google Ads sync."
    current = product.get("max_cpc")
    if current is not None and current <= 0:
        current = None  # no bid set yet (e.g. a new product)
    if new_max_cpc is None or new_max_cpc != new_max_cpc:  # None or NaN
        return "new_max_cpc is required."
    if new_max_cpc < settings.bid_min:
        return f"Below the minimum bid of ${settings.bid_min:.2f}."
    if new_max_cpc > settings.bid_max:
        return f"Above the maximum bid of ${settings.bid_max:.2f}."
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
        product_id = str(change.get("product_id", "")).strip()
        campaign_id = str(change.get("campaign_id", "")).strip()
        try:
            new_max_cpc = round(float(change.get("new_max_cpc")), 2)
        except (TypeError, ValueError):
            rejected.append({"change": change, "error": "new_max_cpc must be a number."})
            continue

        product = ProductDatabase.get_product(product_id, campaign_id)
        error = validate_change(product, new_max_cpc)
        if error:
            rejected.append({"change": change, "error": error})
            continue

        row = BidChangeDatabase.create(
            campaign_id=campaign_id,
            ad_group_id=product["ad_group_id"],
            product_id=product_id,
            old_max_cpc=product["max_cpc"],
            new_max_cpc=new_max_cpc,
            reason=change.get("reason"),
            source=source,
            reverts_id=change.get("reverts_id"),
        )
        accepted.append({**row, "product_title": product.get("product_title")})

    return {"accepted": accepted, "rejected": rejected}
