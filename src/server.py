"""Chronexa Production FastAPI Server.

Serves endpoints:
- /health: System health and diagnostic status
- /query: Point-in-time temporal search and answer generation
- /actions/propose: Dry-run schema validation and proposal persistence
- /actions/{id}/approve: Operator approval & background execution decoupling
- /actions/{id}/reject: Proposal rejection
- /actions/{id}: Proposal details and execution status
"""

import argparse
import logging
import sys
from pathlib import Path

import uvicorn

_ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if _ROOT_DIR not in sys.path:
    sys.path.insert(0, _ROOT_DIR)

from src.core.config import settings  # noqa: E402

logger = logging.getLogger(__name__)


def run_server(host: str | None = None, port: int | None = None):
    h = host or settings.HOST
    p = port or settings.PORT
    logger.info("Chronexa Production FastAPI Server starting at http://%s:%s/", h, p)
    logger.info("OpenAPI Swagger documentation available at http://%s:%s/docs", h, p)
    uvicorn.run("src.api.app:app", host=h, port=p, reload=False)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="Chronexa Production API Server")
    parser.add_argument("--host", default=settings.HOST, help="Host to bind to")
    parser.add_argument("--port", type=int, default=settings.PORT, help="Port to bind to")
    args = parser.parse_args()
    run_server(host=args.host, port=args.port)
