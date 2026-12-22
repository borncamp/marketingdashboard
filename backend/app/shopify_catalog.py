"""
Read the Shopify product catalog (status, tags, variants) through the Admin
GraphQL API, using the credentials saved in the dashboard settings.

Requires the read_products scope on the Shopify app's access token.
"""
from typing import List

import httpx

from app.database import SettingsDatabase

API_VERSION = "2024-10"
PAGE_SIZE = 100

QUERY = """
query Catalog($first: Int!, $after: String) {
  products(first: $first, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      legacyResourceId
      title
      status
      tags
      variants(first: 100) { nodes { legacyResourceId title } }
    }
  }
}
"""


class ShopifyCatalogError(Exception):
    pass


async def fetch_shopify_catalog() -> List[dict]:
    """
    Returns [{product_id, title, status ("ACTIVE"/"DRAFT"/"ARCHIVED"), tags: [..], variants: [{variant_id, title}]}].
    """
    shop = SettingsDatabase.get_setting("shopify_shop_name")
    token = SettingsDatabase.get_setting("shopify_access_token")
    if not shop or not token:
        raise ShopifyCatalogError("Shopify credentials are not configured in the dashboard settings.")

    url = f"https://{shop}.myshopify.com/admin/api/{API_VERSION}/graphql.json"
    headers = {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}
    products: List[dict] = []
    after = None
    async with httpx.AsyncClient(timeout=30.0) as client:
        while True:
            response = await client.post(url, headers=headers,
                                         json={"query": QUERY, "variables": {"first": PAGE_SIZE, "after": after}})
            if response.status_code in (401, 403):
                raise ShopifyCatalogError(
                    "Shopify refused the product read. Add the read_products scope to the dashboard's "
                    "Shopify app, reinstall it, and re-save the token if it changed."
                )
            if response.status_code != 200:
                raise ShopifyCatalogError(f"Shopify API error {response.status_code}: {response.text[:300]}")
            body = response.json()
            if body.get("errors"):
                message = "; ".join(e.get("message", str(e)) for e in body["errors"])
                if "access denied" in message.lower() or "read_products" in message:
                    raise ShopifyCatalogError(
                        "Shopify refused the product read. Add the read_products scope to the dashboard's "
                        "Shopify app, reinstall it, and re-save the token if it changed."
                    )
                raise ShopifyCatalogError(f"Shopify GraphQL error: {message[:300]}")
            page = body["data"]["products"]
            for node in page["nodes"]:
                products.append({
                    "product_id": str(node["legacyResourceId"]),
                    "title": node["title"],
                    "status": node["status"],
                    "tags": [t.strip() for t in node.get("tags") or [] if t.strip()],
                    "variants": [{"variant_id": str(v["legacyResourceId"]), "title": v["title"]}
                                 for v in node["variants"]["nodes"]],
                })
            if not page["pageInfo"]["hasNextPage"]:
                break
            after = page["pageInfo"]["endCursor"]
    return products
