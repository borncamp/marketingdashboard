"""
Endpoints the Google Ads script uses to fetch queued max CPC changes and
report what it applied. Queueing happens through the MCP connector.
"""
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.auth import verify_credentials, verify_sync_access
from app.bidding import limits
from app.database import BidChangeDatabase

router = APIRouter(prefix="/api/bid-changes", tags=["bid-changes"])


@router.get("/pending")
async def get_pending_changes(_auth: str = Depends(verify_sync_access)):
    """Pending changes for the script to apply, plus the limits it must re-check."""
    return {"changes": BidChangeDatabase.pending(), "limits": limits()}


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
