"""Dense semantic retrieval component using lightweight ONNX embeddings via FastEmbed
persisted in a disk-backed vector store (FAISS) behind a repository interface.

Features:
- FastEmbed ONNX runtime with CPU acceleration
- Persistent FAISS disk index behind VectorStoreRepository interface
- Cosine similarity via L2-normalized dot products
- Batch embedding and pre-warming
"""

from collections import OrderedDict
import hashlib
import logging
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from src.core.config import (
    is_offline_mode,
    resolve_embeddings_cache_dir,
    resolve_fastembed_cache_dir,
)
from src.domain.records import Unit
from src.retrieval.vector_store import VectorStoreRepository, FaissVectorStore

logger = logging.getLogger(__name__)

TextEmbedding: Any
try:
    from fastembed import TextEmbedding as _TextEmbedding

    TextEmbedding = _TextEmbedding
    HAS_FASTEMBED = True
except ImportError:
    TextEmbedding = None
    HAS_FASTEMBED = False

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
CACHE_DIR = Path(resolve_embeddings_cache_dir())


class DenseRetriever:
    def __init__(
        self,
        model_name: str = "BAAI/bge-small-en-v1.5",
        cache_dir: Optional[Path] = None,
        vector_store: Optional[VectorStoreRepository] = None,
    ):
        self.model_name = model_name
        self.cache_dir = (
            Path(cache_dir) if cache_dir is not None else Path(resolve_embeddings_cache_dir())
        )
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        except (OSError, PermissionError):
            pass

        sanitized_name = re.sub(r"[^a-zA-Z0-9_-]", "_", model_name)
        self.cache_file = self.cache_dir / f"{sanitized_name}.npz"

        # Disk-backed FAISS vector store behind repository interface
        self.vector_store = vector_store or FaissVectorStore(
            dimension=384,
            storage_dir=self.cache_dir,
            index_name=f"{sanitized_name}_faiss",
        )

        self._lock = threading.RLock()
        self.embedding_cache: Dict[str, np.ndarray] = {}
        self._query_cache: OrderedDict[str, np.ndarray] = OrderedDict()
        self._max_query_cache = 512
        self._matrix_hashes: List[str] = []
        self._matrix: Optional[np.ndarray] = None
        self._hash_to_idx: Dict[str, int] = {}

        self._load_disk_cache()

        self.fastembed_cache_dir = resolve_fastembed_cache_dir()
        offline = is_offline_mode()

        self.model: Any = None
        if HAS_FASTEMBED and TextEmbedding is not None:
            try:
                self.model = TextEmbedding(
                    model_name=model_name,
                    cache_dir=self.fastembed_cache_dir,
                    local_files_only=offline,
                )
            except Exception as e:
                self.model = None
                logger.warning(
                    "Could not initialize TextEmbedding (%s); falling back to cached embeddings.", e
                )

    def _text_hash(self, text: str, tenant_id: str = "default") -> str:
        if tenant_id == "default":
            return hashlib.sha256(text.encode("utf-8")).hexdigest()
        return hashlib.sha256(f"{tenant_id}\0{text}".encode("utf-8")).hexdigest()

    def _build_matrix(self):
        with self._lock:
            if not self.embedding_cache:
                self._matrix = None
                self._hash_to_idx = {}
                return
            self._matrix_hashes = list(self.embedding_cache.keys())
            self._hash_to_idx = {h: i for i, h in enumerate(self._matrix_hashes)}
            vecs = [self.embedding_cache[h] for h in self._matrix_hashes]
            self._matrix = np.ascontiguousarray(np.array(vecs, dtype=np.float32))

    def _load_disk_cache(self):
        # 1. First check if vector_store has items
        if self.vector_store.count() > 0:
            for h in self.vector_store.get_all_hashes():
                vec = self.vector_store.get(h)
                if vec is not None:
                    self.embedding_cache[h] = vec
            self._build_matrix()
            logger.info(
                "Loaded %d embeddings from persistent vector store", self.vector_store.count()
            )
            return

        # 2. Check legacy cache file
        if self.cache_file.exists():
            try:
                data = np.load(self.cache_file, allow_pickle=False)
                hashes = [str(h) for h in data["hashes"]]
                vectors = data["vectors"].astype(np.float32)
                for h, vec in zip(hashes, vectors):
                    self.embedding_cache[h] = vec
                self._build_matrix()
                # Populate and persist in vector store
                self.vector_store.add(hashes, vectors)
                self.vector_store.save()
                logger.info(
                    "Loaded %d cached embeddings from %s into vector store",
                    len(hashes),
                    self.cache_file.name,
                )
            except Exception as e:
                logger.warning("Failed to load disk cache (%s); rebuilding.", e)

    def _save_disk_cache(self):
        with self._lock:
            try:
                hashes = list(self.embedding_cache.keys())
                vectors = np.array(list(self.embedding_cache.values()), dtype=np.float32)
                if hashes:
                    self.vector_store.add(hashes, vectors)
                    self.vector_store.save()
                np.savez_compressed(self.cache_file, hashes=np.array(hashes), vectors=vectors)
            except Exception as e:
                logger.warning("Failed to save disk cache: %s", e)
            finally:
                # Always rebuild the in-memory search matrix even if disk persistence failed
                self._build_matrix()

    def is_available(self) -> bool:
        """Returns True if the dense retriever has an active model or cached vectors."""
        with self._lock:
            return (
                self.model is not None
                or bool(self.embedding_cache)
                or self.vector_store.count() > 0
            )

    def _embed_query(self, query: str) -> Optional[np.ndarray]:
        """Embed a search query using a bounded in-memory LRU cache without polluting the document store."""
        h = self._text_hash(query)
        with self._lock:
            cached = self._query_cache.get(h)
            if cached is not None:
                self._query_cache.move_to_end(h)
                return cached
            doc_cached = self.embedding_cache.get(h)
            if doc_cached is None:
                doc_cached = self.vector_store.get(h)
            if doc_cached is not None:
                self._query_cache[h] = doc_cached
                while len(self._query_cache) > self._max_query_cache:
                    self._query_cache.popitem(last=False)
                return doc_cached
            if self.model is None:
                return None
            emb = list(self.model.embed([query]))[0]
            norm = np.linalg.norm(emb)
            normed = np.asarray(emb / norm if norm > 0 else emb, dtype=np.float32)
            self._query_cache[h] = normed
            while len(self._query_cache) > self._max_query_cache:
                self._query_cache.popitem(last=False)
            return normed

    def _get_embedding(self, text: str, tenant_id: str = "default") -> Optional[np.ndarray]:
        h = self._text_hash(text, tenant_id=tenant_id)
        with self._lock:
            if h not in self.embedding_cache:
                vec = self.vector_store.get(h)
                if vec is not None:
                    self.embedding_cache[h] = vec
                    return vec
                if self.model is not None:
                    emb = list(self.model.embed([text]))[0]
                    norm = np.linalg.norm(emb)
                    normed = emb / norm if norm > 0 else emb
                    self.embedding_cache[h] = normed
                    self.vector_store.add([h], np.array([normed], dtype=np.float32))
                    self.vector_store.save()
                else:
                    return None
            return self.embedding_cache[h]

    def warm_cache(self, units: List[Unit]):
        """Pre-embed units in batches and persist to disk cache and vector store."""
        with self._lock:
            uncached_texts = []
            uncached_hashes = []
            for u in units:
                h = self._text_hash(u.text, tenant_id=getattr(u, "tenant_id", "default"))
                if h not in self.embedding_cache and not self.vector_store.contains(h):
                    uncached_texts.append(u.text)
                    uncached_hashes.append(h)
                elif h not in self.embedding_cache:
                    vec = self.vector_store.get(h)
                    if vec is not None:
                        self.embedding_cache[h] = vec

            if not uncached_texts or self.model is None:
                if self.embedding_cache and self._matrix is None:
                    self._build_matrix()
                return

            # Deduplicate while preserving mapping
            unique_map = {}
            for h, txt in zip(uncached_hashes, uncached_texts):
                if h not in unique_map:
                    unique_map[h] = txt

            unique_hashes = list(unique_map.keys())
            unique_texts = [unique_map[h] for h in unique_hashes]

            logger.info("Embedding %d new texts with %s", len(unique_texts), self.model_name)
            embeddings = list(self.model.embed(unique_texts, batch_size=64))
            for h, emb in zip(unique_hashes, embeddings):
                norm = np.linalg.norm(emb)
                normed = emb / norm if norm > 0 else emb
                self.embedding_cache[h] = normed

            self._save_disk_cache()
            logger.info("Cached %d embeddings in FAISS vector store", len(unique_texts))

    def search(self, query: str, units: List[Unit], top_k: int = 20) -> List[Tuple[Unit, float]]:
        """Rank visible units by cosine similarity against the query."""
        if not units:
            return []

        with self._lock:
            self.warm_cache(units)
            q_emb = self._embed_query(query)

            if q_emb is None or not np.any(q_emb):
                return []

            # Use FAISS / matrix vector store scoring
            if self._matrix is not None and self._hash_to_idx:
                row_indices = []
                valid_units = []
                for u in units:
                    h = self._text_hash(u.text, tenant_id=getattr(u, "tenant_id", "default"))
                    idx = self._hash_to_idx.get(h)
                    if idx is not None:
                        row_indices.append(idx)
                        valid_units.append(u)

                if not row_indices:
                    return []

                sub_matrix = self._matrix[row_indices]
                scores = np.dot(sub_matrix, q_emb)
                top_n = min(top_k, len(scores))
                ranked_indices = np.argsort(-scores)[:top_n]
                return [(valid_units[idx], float(scores[idx])) for idx in ranked_indices]

            # Fallback if matrix not yet initialized
            doc_embs = []
            valid_units = []
            for u in units:
                t_id = getattr(u, "tenant_id", "default")
                h = self._text_hash(u.text, tenant_id=t_id)
                emb = self.embedding_cache.get(h) or self.vector_store.get(h)
                if emb is not None and np.any(emb):
                    doc_embs.append(emb)
                    valid_units.append(u)
                elif self.model is not None:
                    emb = self._get_embedding(u.text, tenant_id=t_id)
                    if emb is not None and np.any(emb):
                        doc_embs.append(emb)
                        valid_units.append(u)

            if not doc_embs:
                return []

            doc_embs_arr = np.array(doc_embs)
            scores = np.dot(doc_embs_arr, q_emb)

            ranked_indices = np.argsort(-scores)[:top_k]
            return [(valid_units[idx], float(scores[idx])) for idx in ranked_indices]
