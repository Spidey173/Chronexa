# Chronexa Containerized Production Service
FROM python:3.11-slim

# Prevent Python from writing .pyc files, buffer stdout/stderr, and pin FastEmbed cache
# FASTEMBED_CACHE_PATH is natively read by fastembed.common.utils.define_cache_dir
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    FASTEMBED_CACHE_PATH=/opt/fastembed_cache \
    EMBEDDINGS_CACHE_DIR=/opt/chronexa_embeddings \
    CHRONEXA_OFFLINE=1

# Install runtime system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user, application directory, and model/embedding cache directories with proper ownership
RUN useradd -m -u 1000 -s /bin/bash chronexa && \
    mkdir -p /app /opt/fastembed_cache /opt/chronexa_embeddings && \
    chown -R chronexa:chronexa /app /opt/fastembed_cache /home/chronexa && \
    chown -R chronexa:chronexa /opt/chronexa_embeddings

WORKDIR /app

# Install Python dependencies (cached independently of application source changes)
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Switch to non-root user before pre-downloading ONNX models so files are owned by chronexa
USER chronexa

# Pre-download FastEmbed ONNX models into the explicit runtime cache path and verify offline load
RUN python -c "\
import os; \
cache_dir = os.environ['FASTEMBED_CACHE_PATH']; \
from fastembed import TextEmbedding; \
from fastembed.rerank.cross_encoder import TextCrossEncoder; \
TextEmbedding('BAAI/bge-small-en-v1.5', cache_dir=cache_dir); \
TextCrossEncoder('Xenova/ms-marco-MiniLM-L-6-v2', cache_dir=cache_dir); \
TextEmbedding('BAAI/bge-small-en-v1.5', cache_dir=cache_dir, local_files_only=True); \
TextCrossEncoder('Xenova/ms-marco-MiniLM-L-6-v2', cache_dir=cache_dir, local_files_only=True); \
print('FastEmbed ONNX models pre-downloaded and verified offline in', cache_dir)"

# Copy application source code and data assets with non-root ownership (last layer for build cache)
COPY --chown=chronexa:chronexa . .

# Pre-build dense FAISS/NPZ embedding index into EMBEDDINGS_CACHE_DIR as chronexa
RUN python -m src.retrieval.build_index

# Expose default HTTP port
EXPOSE 8000

# Health check
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Start production uvicorn server
CMD ["uvicorn", "src.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
