"""CLI utility to pre-build the FAISS + NPZ embedding index into EMBEDDINGS_CACHE_DIR."""

import argparse
from pathlib import Path

from src.core.config import DATA_DIR, resolve_embeddings_cache_dir
from src.ingestion.loader import _get_raw_records
from src.retrieval.dense import DenseRetriever


def build_index(
    data_dir: Path = DATA_DIR,
    cache_dir: Path | None = None,
    model_name: str = "BAAI/bge-small-en-v1.5",
) -> int:
    target_cache = (
        Path(cache_dir) if cache_dir is not None else Path(resolve_embeddings_cache_dir())
    )
    units, _, _ = _get_raw_records(data_dir, enriched=False)
    retriever = DenseRetriever(model_name=model_name, cache_dir=target_cache)
    retriever.warm_cache(units)
    return len(units)


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Chronexa dense embedding index.")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--cache-dir", type=Path, default=None)
    parser.add_argument("--model", default="BAAI/bge-small-en-v1.5")
    args = parser.parse_args()

    count = build_index(data_dir=args.data_dir, cache_dir=args.cache_dir, model_name=args.model)
    resolved = args.cache_dir or resolve_embeddings_cache_dir()
    print(f"Built dense index for {count} units in {resolved}")


if __name__ == "__main__":
    main()
