"""Retrieval and query endpoints (/query, /api/search)."""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from src.api.deps import EngineState, get_engine, get_optional_current_user
from src.api.routes.common import require_demo_or_401
from src.api.schemas import QueryRequest, QueryResponse
from src.db.models import User
from src.db.session import get_db
from src.ingestion.loader import get_tenant_visible_units
from src.pipeline import search_single
from src.retrieval.temporal import parse_iso_datetime

router = APIRouter()


@router.post("/query", response_model=QueryResponse, tags=["Retrieval"])
@router.post("/api/search", response_model=QueryResponse, include_in_schema=False)
def search_query(
    req: QueryRequest,
    engine: EngineState = Depends(get_engine),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_current_user),
):
    require_demo_or_401(current_user, "/query")
    if not req.query or not req.query.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty and must be a string")

    if len(req.query) > 2000:
        raise HTTPException(
            status_code=400, detail="Query exceeds maximum allowed length of 2000 characters"
        )

    try:
        parse_iso_datetime(req.as_of)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid as_of timestamp: {str(e)}") from e

    if req.mode not in ("hybrid", "bm25"):
        raise HTTPException(
            status_code=400, detail=f"Invalid mode '{req.mode}': must be one of ['bm25', 'hybrid']"
        )

    if not (1 <= req.top_k <= 50):
        raise HTTPException(
            status_code=400,
            detail=f"Invalid top_k '{req.top_k}': must be an integer between 1 and 50",
        )

    tenant_id = current_user.tenant_id if current_user is not None else "default"
    visible_units = get_tenant_visible_units(req.as_of, db=db, tenant_id=tenant_id)

    res = search_single(
        query=req.query,
        as_of=req.as_of,
        mode=req.mode,
        top_k=req.top_k,
        generate_answer=True,
        retriever=engine.retriever,
        generator=engine.generator,
        rerank=req.rerank,
        visible_units=visible_units,
    )

    formatted_results = []
    for r in res["results"]:
        formatted_results.append(
            {
                "unit_id": r["id"],
                "id": r["id"],
                "channel": r.get("record", ""),
                "record": r.get("record", ""),
                "sender": r.get("speaker", ""),
                "speaker": r.get("speaker", ""),
                "time": r["time"],
                "text": r["text"],
                "score": round(float(r["score"]), 4),
            }
        )

    return QueryResponse(
        query=res["query"],
        as_of=res["as_of"],
        mode=req.mode,
        answer=res["answer"],
        results=formatted_results,
        sources=res.get("sources", []),
        count=len(formatted_results),
        status="success",
    )


@router.get("/query", response_model=QueryResponse, tags=["Retrieval"])
@router.get("/api/search", response_model=QueryResponse, include_in_schema=False)
def search_query_get(
    q: str = Query(..., min_length=1, max_length=2000),
    as_of: str = Query("2026-09-18T18:00:00-07:00"),
    mode: str = Query("hybrid"),
    top_k: int = Query(10, ge=1, le=50),
    rerank: bool = Query(False, description="Enable heavy cross-encoder reranking"),
    engine: EngineState = Depends(get_engine),
    db: Session = Depends(get_db),
    current_user: Optional[User] = Depends(get_optional_current_user),
):
    req = QueryRequest(query=q, as_of=as_of, mode=mode, top_k=top_k, rerank=rerank)
    return search_query(req, engine, db, current_user)
