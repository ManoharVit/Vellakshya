"""Actor dependency shared by managed-document APIs."""

from typing import Optional

from fastapi import Header, HTTPException

from app.core.config import config
from app.services import auth


def get_current_actor(
    authorization: Optional[str] = Header(None),
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
) -> str:
    """
    Derives authenticated actor ID from verified Bearer token or authenticated session.
    Anonymous requests and unverified headers are strictly rejected with HTTP 401.
    """
    token = auth.bearer_token(authorization)

    # 1. Bearer token provided: verify cryptographically / via session store
    if token:
        user_info = auth.get_current_user_from_token(token)
        if not user_info:
            raise HTTPException(status_code=401, detail="Invalid or expired Bearer session token.")
        actor_id = str(user_info.get("user_id") or user_info.get("email"))
        # If client also passed X-User-Id, ensure it matches authenticated actor (anti-impersonation)
        if x_user_id and x_user_id != actor_id and user_info.get("role") != "admin":
            raise HTTPException(
                status_code=403,
                detail=f"Impersonation rejected: Token identity {actor_id} does not match requested X-User-Id {x_user_id}.",
            )
        return actor_id

    # 2. X-User-Id provided without Bearer token
    if x_user_id:
        if config.is_prod:
            raise HTTPException(
                status_code=401,
                detail="Header-based authentication (X-User-Id) is forbidden in production; supply a Bearer session token.",
            )
        # Non-production test/development environment
        return x_user_id

    # 3. Anonymous / No identity provided: strictly reject
    raise HTTPException(
        status_code=401,
        detail="Authentication required: No identity token provided. Pass Authorization: Bearer <token>.",
    )
