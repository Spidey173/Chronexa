# Chronexa Architecture & Benchmarks

## Retrieval & Grounding Pipeline

1. **Pre-Retrieval Temporal Gate (`src/retrieval/temporal.py`, `src/ingestion/loader.py`):**
   Filters all workspace units (`timestamp <= as_of` and not deleted at `as_of`) before any scoring occurs, preventing future knowledge leakage.
2. **Dual-Stream Hybrid Retrieval (`src/retrieval/hybrid.py`):**
   Combines sparse lexical BM25 (`src/retrieval/bm25.py`) and dense FastEmbed BGE embeddings backed by a disk-persisted FAISS index (`src/retrieval/vector_store.py`) via Reciprocal Rank Fusion ($k=60$), with optional cross-encoder reranking (`ms-marco-MiniLM-L-6-v2`).
3. **Grounded Answer Generation (`src/generation/generator.py`):**
   Wraps retrieved passages in XML boundaries to defend against prompt injection, strips stale superseded mentions, enforces word-count limits, and abstains when evidence is absent.

## Action Approval Workflow

1. **Dry-Run Parsing (`src/actions/parser.py`, `src/actions/schema.py`):**
   Translates natural-language commands into allowlisted JSON action proposals (`slack.send_message`, `gmail.send`, `calendar.create_event`, `calendar.update_event`, `reminder.create`, `memory.ask`, `app.open`, `clarify`, `confirm`).
2. **RBAC & Persistence (`src/api/routes.py`, `src/db/models.py`):**
   `POST /actions/propose` persists proposals (`status=proposed`) and writes to `audit_log`. Only `operator` or `admin` roles can call `POST /actions/{id}/approve`, which enqueues background execution (`src/actions/executor.py`).
3. **Integration Adapters (`src/actions/adapters.py`):**
   Defaults to `MockAdapter` (`INTEGRATION_MODE=mock`). `LiveAdapter` supports Slack (`chat.postMessage`), Gmail (`users.messages.send`), and Google Calendar (`events.insert`, `events.patch`).

## Synthetic Benchmark Results

Evaluated on synthetic workplace memory suites (1,316 corpus units, `n=36` dev / `n=100` unseen holdout):

| Metric | Dev Set (`n=36`) | Holdout (`n=100`) | Naive Dense Baseline |
| :--- | :---: | :---: | :---: |
| Top-10 Retrieval Accuracy | 94.4% | 86.8% | 68.2% |
| Recall@5 | 86.1% | 75.0% | 54.2% |
| Mean Reciprocal Rank (MRR) | 0.742 | 0.683 | 0.538 |
| Temporal Future Leakage | 0.0% | 0.0% | 18.4% |
| Action Schema Accuracy | 12 / 12 (100%) | 12 / 12 (100%) | N/A |

## Known limitations and production path

1. **Retrieval Storage & Point-in-Time Scaling:**
   Chronexa currently uses SQLite (or single-node Postgres) for relational metadata and rebuilds an in-memory `BM25Index` per query over the visible corpus slice (`timestamp <= as_of`). This keeps the benchmark self-contained and fast for ~1,300 units, but does not scale to millions of live workplace records. **Production path:** migrate to PostgreSQL with `pgvector` + `tsvector` GIN indexes (or Qdrant/OpenSearch) and push `timestamp <= as_of` and `deleted_at` filtering into indexed SQL `WHERE` clauses.
2. **Background Action Execution:**
   `POST /actions/{id}/approve` enqueues `execute_proposal_background` via FastAPI `BackgroundTasks`, which runs in-process and is not durable across server restarts, crashes, or serverless timeouts. **Production path:** publish approved proposal IDs to a durable task queue (Celery + Redis, Temporal, or AWS SQS + worker) while keeping the `ActionExecution.idempotency_key` unique constraint to make worker retries safe.
3. **Single-Tenant vs. Multi-Tenant Isolation:**
   The retrieval corpus (`data/`) is currently loaded as a single shared workspace dataset without tenant/workspace partitioning. **Production path:** add `tenant_id` / `workspace_id` columns across all corpus, proposal, and audit tables, enforce tenant scoping in every SQL query and vector search filter, and isolate per-tenant OAuth tokens in a secrets manager.
4. **Security & Concurrency Hardening:**
   - **Registration & RBAC:** `POST /auth/register` ignores client-supplied `role` values and always creates `viewer` accounts; role promotions are gated behind `PATCH /auth/users/{user_id}/role` (`admin`-only) with an `AuditLog` entry.
   - **Route Authorization:** `GET /actions/{id}` and `POST /actions/{id}/reject` require authentication and enforce owner-or-operator/admin checks; `/query`, `/api/search`, and `/api/action` require JWT Bearer auth by default (unauthenticated access is only allowed when `DEMO_MODE=true`, with a warning logged and a low-privilege demo viewer account).
   - **Atomic Approval:** `POST /actions/{id}/approve` uses an atomic conditional `UPDATE ... WHERE status='proposed'` (`rowcount == 1`) plus a centralized state machine (`src/actions/state_machine.py`) and `ActionExecution` idempotency keys so concurrent approvals return `409 Conflict` and never double-execute.

