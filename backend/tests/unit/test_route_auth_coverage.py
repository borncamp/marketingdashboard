"""
Guard against API endpoints being added without authentication.

Every route must require HTTP Basic auth unless it is explicitly listed in
PUBLIC_ROUTES below. If you add a new public endpoint on purpose, add it here.
"""
import pytest
from fastapi.routing import APIRoute
from app.main import app

# (method, path) pairs that are intentionally reachable without Basic auth.
PUBLIC_ROUTES = {
    ("GET", "/"),
    ("GET", "/health"),
    # Called by the Google Ads script; returns static config only.
    ("GET", "/api/script-config"),
}


def _uses_basic_auth(route: APIRoute) -> bool:
    from app.auth import verify_credentials, verify_sync_access

    def walk(dependant):
        for dep in dependant.dependencies:
            if dep.call in (verify_credentials, verify_sync_access) or walk(dep):
                return True
        return False

    return walk(route.dependant)


@pytest.mark.unit
def test_all_routes_require_auth_unless_allowlisted():
    unprotected = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in route.methods:
            if (method, route.path) in PUBLIC_ROUTES:
                continue
            if not _uses_basic_auth(route):
                unprotected.append(f"{method} {route.path}")

    assert not unprotected, (
        "These routes have no auth. Add Depends(verify_credentials) "
        "or allowlist them in PUBLIC_ROUTES:\n  " + "\n  ".join(sorted(unprotected))
    )
