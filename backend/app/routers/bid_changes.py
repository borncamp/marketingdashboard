"""
Endpoints the Google Ads script uses to fetch queued max CPC changes and
report what it applied. Queueing happens through the MCP connector.
"""
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.auth import verify_credentials, verify_sync_access
from app.bidding import limits
from app.database import BidChangeDatabase, MembershipDatabase

router = APIRouter(prefix="/api/bid-changes", tags=["bid-changes"])
membership_router = APIRouter(prefix="/api/membership", tags=["membership"])


@router.get("/pending")
async def get_pending_changes(all_actions: bool = False, _auth: str = Depends(verify_sync_access)):
    """
    Pending changes for the script to apply (includes first, then bids, excludes,
    removals), plus the limits it must re-check.

    Membership changes are only sent to scripts that ask for them with
    all_actions=true; older copies of the script only understand bid changes.
    """
    changes = BidChangeDatabase.pending()
    if not all_actions:
        changes = [c for c in changes if c["action"] == "set_bid"]
    return {"changes": changes, "limits": limits()}


class BidChangeResult(BaseModel):
    id: int
    status: Literal["applied", "failed", "conflict"]
    applied_max_cpc: Optional[float] = None
    error: Optional[str] = Field(None, max_length=1000)


class BidChangeResults(BaseModel):
    results: List[BidChangeResult]


@router.post("/results")
async def post_results(body: BidChangeResults, _auth: str = Depends(verify_sync_access)):
    """Record the outcome of each change the script attempted."""
    recorded, ignored = 0, []
    for r in body.results:
        row = BidChangeDatabase.record_result(r.id, r.status, r.applied_max_cpc, r.error)
        if row:
            recorded += 1
        else:
            ignored.append(r.id)
    return {"success": True, "recorded": recorded, "ignored": ignored}


@router.get("")
async def list_changes(
    status: Optional[str] = None,
    limit: int = 50,
    username: str = Depends(verify_credentials),
):
    """Change history for the dashboard."""
    if limit < 1 or limit > 500:
        raise HTTPException(status_code=400, detail="limit must be 1-500")
    return {"changes": BidChangeDatabase.list(status, limit)}


class SnapshotAdGroup(BaseModel):
    campaign_id: str
    campaign_name: Optional[str] = None
    campaign_status: Optional[str] = None
    ad_group_id: str
    ad_group_name: Optional[str] = None
    ad_group_status: Optional[str] = None


class SnapshotItem(BaseModel):
    ad_group_id: str
    product_id: str = Field(min_length=1)
    state: Literal["biddable", "excluded"]
    max_cpc: Optional[float] = Field(None, ge=0)


class MembershipSnapshot(BaseModel):
    ad_groups: List[SnapshotAdGroup]
    items: List[SnapshotItem]


@membership_router.post("/snapshot")
async def post_snapshot(body: MembershipSnapshot, _auth: str = Depends(verify_sync_access)):
    """
    Replace the stored campaign membership with what the Google Ads script sees now:
    every Shopping ad group and the item-ID product groups in it.
    """
    if not body.ad_groups:
        # Refuse to wipe membership because of an empty or broken report
        raise HTTPException(status_code=400, detail="Snapshot has no ad groups; refusing to replace membership.")
    result = MembershipDatabase.replace_snapshot(
        [a.model_dump() for a in body.ad_groups], [i.model_dump() for i in body.items]
    )
    return {"success": True, **result}
