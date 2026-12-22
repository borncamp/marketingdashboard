"""
Campaign membership audit: compare each Shopify product's shipping tag with
the campaigns Google Ads currently has it in, and suggest fixes.

Read-only: it returns suggestions for the user to approve and never queues
anything itself.
"""
from collections import defaultdict
from typing import Dict, List

from app import membership
from app.database import MembershipDatabase


def audit(catalog: List[dict]) -> dict:
    rules_cfg = membership.get_rules()
    rules: Dict[str, str] = rules_cfg["rules"]
    default_bids: Dict[str, float] = rules_cfg["default_bids"]
    prefix = rules_cfg["item_id_prefix"].lower()

    ad_groups = MembershipDatabase.ad_groups()
    campaign_name = {ag["campaign_id"]: ag["campaign_name"] for ag in ad_groups}
    ad_groups_of = defaultdict(list)
    for ag in ad_groups:
        ad_groups_of[ag["campaign_id"]].append(ag["ad_group_id"])

    by_item = defaultdict(list)  # item id -> membership rows
    for row in MembershipDatabase.items():
        by_item[row["product_id"]].append(row)

    findings = defaultdict(list)
    suggestions: List[dict] = []

    def label(campaign_id):
        return campaign_name.get(campaign_id, campaign_id)

    def single_ad_group(campaign_id):
        groups = ad_groups_of.get(campaign_id, [])
        return groups[0] if len(groups) == 1 else None

    seen_items = set()
    for product in catalog:
        tags = {t.lower() for t in product["tags"]}
        shipping_tags = sorted(tags & set(rules))
        targets = sorted({rules[t] for t in shipping_tags})
        for variant in product["variants"]:
            item_id = f"{prefix}{product['product_id']}_{variant['variant_id']}".lower()
            seen_items.add(item_id)
            rows = by_item.get(item_id, [])
            biddable = [r for r in rows if r["state"] == "biddable"]
            biddable_campaigns = sorted({r["campaign_id"] for r in biddable})
            entry = {
                "product_id": item_id,
                "title": product["title"] + ("" if variant["title"] in ("Default Title", None) else
                                             f" - {variant['title']}"),
                "shopify_status": product["status"],
                "shipping_tags": shipping_tags,
                "in_campaigns": [label(c) for c in biddable_campaigns],
            }

            if product["status"] != "ACTIVE":
                if biddable:
                    findings["advertised_while_inactive"].append(entry)
                    for r in biddable:
                        suggestions.append({
                            "tool": "exclude_product",
                            "args": {"campaign_id": r["campaign_id"], "ad_group_id": r["ad_group_id"],
                                     "product_id": item_id,
                                     "reason": f"Product is {product['status'].lower()} in Shopify"},
                            "summary": f"Exclude {entry['title']} from {label(r['campaign_id'])} "
                                       f"({product['status'].lower()} in Shopify)",
                        })
                continue

            if not shipping_tags:
                findings["untagged"].append(entry)
                continue
            if len(targets) > 1:
                entry["target_campaigns"] = [label(c) for c in targets]
                findings["conflicting_tags"].append(entry)
                continue

            target = targets[0]
            entry["target_campaign"] = label(target)
            others = [r for r in biddable if r["campaign_id"] != target]
            in_target = any(r["campaign_id"] == target for r in biddable)

            if not biddable:
                findings["missing_from_all_campaigns"].append(entry)
                ag = single_ad_group(target)
                bid = default_bids.get(target)
                suggestions.append({
                    "tool": "include_product",
                    "args": {"campaign_id": target, "ad_group_id": ag, "product_id": item_id,
                             "max_cpc": bid, "reason": f"Active, tagged {shipping_tags[0]}, not advertised"},
                    "summary": f"Include {entry['title']} in {label(target)}"
                               + (f" at ${bid:.2f}" if bid is not None else " (choose a bid)"),
                    **({} if bid is not None else {"needs": "max_cpc"}),
                    **({} if ag else {"needs_ad_group": True}),
                })
                continue

            if len(biddable_campaigns) > 1:
                findings["in_multiple_campaigns"].append(entry)
            if not in_target:
                findings["wrong_campaign"].append(entry)

            if in_target:
                for r in others:
                    suggestions.append({
                        "tool": "exclude_product",
                        "args": {"campaign_id": r["campaign_id"], "ad_group_id": r["ad_group_id"],
                                 "product_id": item_id,
                                 "reason": f"Tagged {shipping_tags[0]}; belongs in {label(target)}"},
                        "summary": f"Exclude {entry['title']} from {label(r['campaign_id'])} "
                                   f"(already in {label(target)})",
                    })
            elif others:
                first, rest = others[0], others[1:]
                bid = first.get("max_cpc") if first.get("max_cpc") is not None else default_bids.get(target)
                suggestions.append({
                    "tool": "move_product",
                    "args": {"product_id": item_id, "from_campaign": first["campaign_id"], "to_campaign": target,
                             "max_cpc": bid,
                             "reason": f"Tagged {shipping_tags[0]}; belongs in {label(target)}"},
                    "summary": f"Move {entry['title']} from {label(first['campaign_id'])} to {label(target)}"
                               + (f" at ${bid:.2f}" if bid is not None else " (choose a bid)"),
                    **({} if bid is not None else {"needs": "max_cpc"}),
                })
                for r in rest:
                    suggestions.append({
                        "tool": "exclude_product",
                        "args": {"campaign_id": r["campaign_id"], "ad_group_id": r["ad_group_id"],
                                 "product_id": item_id,
                                 "reason": f"Tagged {shipping_tags[0]}; belongs in {label(target)}"},
                        "summary": f"Exclude {entry['title']} from {label(r['campaign_id'])}",
                    })

    for item_id, rows in sorted(by_item.items()):
        if item_id in seen_items:
            continue
        biddable = [r for r in rows if r["state"] == "biddable"]
        if biddable:
            findings["advertised_but_unknown_to_shopify"].append({
                "product_id": item_id,
                "in_campaigns": sorted({label(r["campaign_id"]) for r in biddable}),
            })

    ruled = set(rules.values())
    unruled = sorted({label(ag["campaign_id"]) for ag in ad_groups
                      if ag["campaign_id"] not in ruled and ag.get("campaign_status") != "REMOVED"})

    return {
        "membership_as_of": MembershipDatabase.snapshot_at(),
        "rules": {tag: label(c) for tag, c in rules.items()},
        "campaigns_without_rules": unruled,
        "summary": {k: len(v) for k, v in findings.items()},
        "findings": dict(findings),
        "suggestions": suggestions,
        "note": "Nothing has been changed. Present the suggestions, get explicit approval, then call the tools.",
    }
