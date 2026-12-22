"""
Campaign membership changes: include, exclude and move products between
Shopping campaigns, plus revert for every change type.

Changes go into the same bid_changes queue as bids and are applied by the
Google Ads script on its next run. A move is an include plus an exclude
sharing a group_id; the script applies the include first and skips the
exclude if the include did not apply, so the product is never dark.
"""
import json
import uuid
from typing import Dict, List, Optional

from app import bidding
from app.database import BidChangeDatabase, MembershipDatabase, SettingsDatabase

RULES_KEY = "campaign_rules"


def _prior(item: Optional[dict]) -> dict:
    if item is None:
        return {"node": "absent", "bid": None}
    if item["state"] == "excluded":
        return {"node": "excluded", "bid": None}
    return {"node": "biddable", "bid": item.get("max_cpc")}


def _resolve_ad_group(campaign_id: str, ad_group_id: Optional[str]) -> tuple:
    """Returns (ad_group, error)."""
    if not MembershipDatabase.snapshot_at():
        return None, ("Campaign membership has not been synced yet. Run the updated Google Ads "
                      "script once so it reports which products are in which ad group.")
    if ad_group_id:
        ag = MembershipDatabase.get_ad_group(str(ad_group_id))
        if not ag or ag["campaign_id"] != str(campaign_id):
            return None, "Unknown ad group for this campaign. Use list_campaigns to find valid IDs."
        return ag, None
    ad_groups = MembershipDatabase.ad_groups(str(campaign_id))
    if not ad_groups:
        return None, "Unknown campaign. Use list_campaigns to find valid IDs."
    if len(ad_groups) > 1:
        return None, "This campaign has several ad groups; pass ad_group_id."
    return ad_groups[0], None


def _norm(product_id: str) -> str:
    return str(product_id or "").strip().lower()


def queue_include(campaign_id: str, ad_group_id: Optional[str], product_id: str, max_cpc: float,
                  reason: Optional[str], source: str = "claude", reverts_id: Optional[int] = None,
                  group_id: Optional[str] = None) -> dict:
    """Queue an item-ID product group with a bid (or un-exclude the item). Returns {change} or {error}."""
    product_id = _norm(product_id)
    if not product_id:
        return {"error": "product_id is required."}
    ag, error = _resolve_ad_group(campaign_id, ad_group_id)
    if error:
        return {"error": error}
    try:
        max_cpc = round(float(max_cpc), 2)
    except (TypeError, ValueError):
        return {"error": "max_cpc must be a number."}
    error = bidding.bid_limit_error(max_cpc)
    if error:
        return {"error": error}
    item = MembershipDatabase.get_item(ag["ad_group_id"], product_id)
    if item and item["state"] == "biddable" and item.get("max_cpc") is not None \
            and round(item["max_cpc"], 2) == max_cpc:
        return {"error": f"Already included at ${max_cpc:.2f}."}
    change = BidChangeDatabase.create(
        campaign_id=ag["campaign_id"], ad_group_id=ag["ad_group_id"], product_id=product_id,
        old_max_cpc=item.get("max_cpc") if item else None, new_max_cpc=max_cpc, reason=reason,
        source=source, reverts_id=reverts_id, action="include", prior_state=_prior(item), group_id=group_id,
    )
    return {"change": change}


def queue_exclude(campaign_id: str, ad_group_id: Optional[str], product_id: str, reason: Optional[str],
                  source: str = "claude", reverts_id: Optional[int] = None,
                  group_id: Optional[str] = None) -> dict:
    """Queue excluding an item in an ad group's product group tree. Returns {change} or {error}."""
    product_id = _norm(product_id)
    if not product_id:
        return {"error": "product_id is required."}
    ag, error = _resolve_ad_group(campaign_id, ad_group_id)
    if error:
        return {"error": error}
    item = MembershipDatabase.get_item(ag["ad_group_id"], product_id)
    if item and item["state"] == "excluded":
        return {"error": "Already excluded in this ad group."}
    change = BidChangeDatabase.create(
        campaign_id=ag["campaign_id"], ad_group_id=ag["ad_group_id"], product_id=product_id,
        old_max_cpc=item.get("max_cpc") if item else None, new_max_cpc=None, reason=reason,
        source=source, reverts_id=reverts_id, action="exclude", prior_state=_prior(item), group_id=group_id,
    )
    return {"change": change}


def _queue_remove_node(campaign_id: str, ad_group_id: str, product_id: str, reason: str, prior: dict,
                       reverts_id: Optional[int], group_id: Optional[str]) -> dict:
    change = BidChangeDatabase.create(
        campaign_id=campaign_id, ad_group_id=ad_group_id, product_id=product_id,
        old_max_cpc=prior.get("bid"), new_max_cpc=None, reason=reason, source="revert",
        reverts_id=reverts_id, action="remove_node", prior_state=prior, group_id=group_id,
    )
    return {"change": change}


def queue_move(product_id: str, from_campaign: str, to_campaign: str, max_cpc: float, reason: Optional[str],
               from_ad_group_id: Optional[str] = None, to_ad_group_id: Optional[str] = None) -> dict:
    """Queue include(to) + exclude(from) as one linked change. Returns {changes, group_id} or {error}."""
    product_id = _norm(product_id)
    if str(from_campaign) == str(to_campaign):
        return {"error": "from_campaign and to_campaign must differ."}
    src, error = _resolve_ad_group(from_campaign, from_ad_group_id)
    if error:
        return {"error": f"from_campaign: {error}"}
    dst, error = _resolve_ad_group(to_campaign, to_ad_group_id)
    if error:
        return {"error": f"to_campaign: {error}"}
    src_item = MembershipDatabase.get_item(src["ad_group_id"], product_id)
    if not src_item or src_item["state"] != "biddable":
        return {"error": "Product is not currently biddable in from_campaign, so there is nothing to move."}
    dst_item = MembershipDatabase.get_item(dst["ad_group_id"], product_id)
    if dst_item and dst_item["state"] == "biddable":
        return {"error": "Product is already biddable in to_campaign; use exclude_product on from_campaign."}

    group_id = uuid.uuid4().hex
    include = queue_include(dst["campaign_id"], dst["ad_group_id"], product_id, max_cpc, reason,
                            group_id=group_id)
    if "error" in include:
        return {"error": include["error"]}
    exclude = queue_exclude(src["campaign_id"], src["ad_group_id"], product_id, reason, group_id=group_id)
    if "error" in exclude:
        BidChangeDatabase.cancel(include["change"]["id"])
        return {"error": exclude["error"]}
    return {"group_id": group_id, "changes": [include["change"], exclude["change"]]}


def _restore(change: dict, reverts_id: int, group_id: Optional[str]) -> dict:
    """Queue whatever puts this change's target back into its prior state."""
    prior = change.get("prior_state") or {}
    if isinstance(prior, str):
        prior = json.loads(prior)
    reason = f"Revert change #{change['id']}"
    node = prior.get("node")
    if change["action"] == "set_bid" or (node == "biddable" and change["action"] == "include"):
        bid = change.get("old_max_cpc") if change["action"] == "set_bid" else prior.get("bid")
        if bid is None:
            return {"error": f"#{change['id']}: previous bid unknown."}
        result = bidding.queue_changes(
            [{"product_id": change["product_id"], "campaign_id": change["campaign_id"], "new_max_cpc": bid,
              "reason": reason, "reverts_id": reverts_id, "group_id": group_id}],
            source="revert",
        )
        if result["rejected"]:
            return {"error": f"#{change['id']}: {result['rejected'][0]['error']}"}
        return {"change": result["accepted"][0]}
    if node == "absent":
        return _queue_remove_node(change["campaign_id"], change["ad_group_id"], change["product_id"], reason,
                                  {"node": "biddable" if change["action"] == "include" else "excluded",
                                   "bid": change.get("new_max_cpc")},
                                  reverts_id, group_id)
    if node == "excluded":
        return queue_exclude(change["campaign_id"], change["ad_group_id"], change["product_id"], reason,
                             source="revert", reverts_id=reverts_id, group_id=group_id)
    if node == "biddable":
        if prior.get("bid") is None:
            return {"error": f"#{change['id']}: previous bid unknown."}
        return queue_include(change["campaign_id"], change["ad_group_id"], change["product_id"], prior["bid"],
                             reason, source="revert", reverts_id=reverts_id, group_id=group_id)
    return {"error": f"#{change['id']}: previous state unknown."}


def revert_change(change_id: int) -> dict:
    """Revert an applied change; for a linked group (move), revert every member together."""
    change = BidChangeDatabase.get(change_id)
    if not change:
        return {"error": "Change not found."}
    members = BidChangeDatabase.get_group(change["group_id"]) if change.get("group_id") else [change]
    members = [m for m in members if m["status"] != "cancelled"]
    not_applied = [m["id"] for m in members if m["status"] != "applied"]
    if not_applied:
        return {"error": f"Only applied changes can be reverted (not applied: {not_applied})."}

    group_id = uuid.uuid4().hex if len(members) > 1 else None
    queued, errors = [], []
    for m in members:
        result = _restore(m, reverts_id=m["id"], group_id=group_id)
        if "error" in result:
            errors.append(result["error"])
        else:
            queued.append(result["change"])
    if errors and queued:
        # Don't leave half of a linked revert queued
        for c in queued:
            BidChangeDatabase.cancel(c["id"])
        return {"error": "; ".join(errors)}
    if errors:
        return {"error": "; ".join(errors)}
    return {"group_id": group_id, "changes": queued}


# ---------- Shipping tag -> campaign rules ----------

def get_rules() -> dict:
    raw = SettingsDatabase.get_setting(RULES_KEY)
    if not raw:
        return {"rules": {}, "default_bids": {}, "item_id_prefix": "shopify_us_"}
    data = json.loads(raw)
    data.setdefault("rules", {})
    data.setdefault("default_bids", {})
    data.setdefault("item_id_prefix", "shopify_us_")
    return data


def set_rules(rules: Dict[str, str], default_bids: Optional[Dict[str, float]] = None,
              item_id_prefix: Optional[str] = None) -> dict:
    """Validate and store tag -> campaign_id rules. Returns {saved} or {errors}."""
    known = {ag["campaign_id"] for ag in MembershipDatabase.ad_groups()}
    if not known:
        return {"errors": ["Campaign membership has not been synced yet; run the Google Ads script first."]}
    errors: List[str] = []
    clean_rules = {}
    for tag, campaign_id in (rules or {}).items():
        tag = str(tag).strip().lower()
        if not tag:
            errors.append("Empty tag.")
        elif str(campaign_id) not in known:
            errors.append(f"{tag}: unknown campaign {campaign_id}.")
        else:
            clean_rules[tag] = str(campaign_id)
    clean_bids = {}
    for campaign_id, bid in (default_bids or {}).items():
        if str(campaign_id) not in known:
            errors.append(f"default_bids: unknown campaign {campaign_id}.")
            continue
        try:
            bid = round(float(bid), 2)
        except (TypeError, ValueError):
            errors.append(f"default_bids[{campaign_id}] must be a number.")
            continue
        limit_error = bidding.bid_limit_error(bid)
        if limit_error:
            errors.append(f"default_bids[{campaign_id}]: {limit_error}")
        else:
            clean_bids[str(campaign_id)] = bid
    if errors:
        return {"errors": errors}
    current = get_rules()
    data = {
        "rules": clean_rules,
        "default_bids": clean_bids,
        "item_id_prefix": item_id_prefix or current["item_id_prefix"],
    }
    SettingsDatabase.set_setting(RULES_KEY, json.dumps(data))
    return {"saved": data}
