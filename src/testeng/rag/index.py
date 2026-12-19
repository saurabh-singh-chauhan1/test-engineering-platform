"""Hybrid retrieval: BM25 over code-aware tokens + local dense embeddings, fused with reciprocal rank fusion.

Same design as the rest of the portfolio (RAG Benchmark Lab). Dense embeddings run locally with fastembed
(BAAI/bge-small-en-v1.5, ONNX, no API quota) and are cached on disk by chunk content hash. If the embedding model
cannot be loaded (offline, first run without the model), retrieval silently uses BM25 alone.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path

import numpy as np
from rank_bm25 import BM25Okapi

from .chunks import Chunk

log = logging.getLogger(__name__)
_WORD = re.compile(r"[A-Za-z][a-z]+|[A-Z]+(?![a-z])|\d+")
_EMBED_MODEL = "BAAI/bge-small-en-v1.5"


def tokenize(text: str) -> list[str]:
    """Identifiers split on snake_case, camelCase and dots; lower-cased; whole identifiers kept as well."""
    out: list[str] = []
    for ident in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text):
        low = ident.lower()
        if len(low) > 1:
            out.append(low)
        parts = [p.lower() for p in _WORD.findall(ident)]
        if len(parts) > 1:
            out.extend(p for p in parts if len(p) > 1)
    return out


class _EmbeddingCache:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.execute("CREATE TABLE IF NOT EXISTS emb (digest TEXT PRIMARY KEY, vec BLOB)")

    def get(self, digests: list[str]) -> dict[str, np.ndarray]:
        out = {}
        for i in range(0, len(digests), 500):
            part = digests[i:i + 500]
            q = f"SELECT digest, vec FROM emb WHERE digest IN ({','.join('?' * len(part))})"
            for d, v in self.db.execute(q, part):
                out[d] = np.frombuffer(v, dtype=np.float32)
        return out

    def put(self, items: dict[str, np.ndarray]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO emb VALUES (?, ?)",
                            [(d, v.astype(np.float32).tobytes()) for d, v in items.items()])
        self.db.commit()


class Embedder:
    """Lazy fastembed model; `None` vectors when unavailable."""

    _model = None
    _failed = False

    def __init__(self, cache_path: Path | None):
        self.cache = _EmbeddingCache(cache_path) if cache_path else None

    @classmethod
    def _load(cls):
        if cls._model is None and not cls._failed:
            try:
                from fastembed import TextEmbedding

                cls._model = TextEmbedding(_EMBED_MODEL)
            except Exception as e:  # offline, missing model, onnxruntime problem
                log.warning("Dense embeddings unavailable (%s); retrieval uses BM25 only.", e)
                cls._failed = True
        return cls._model

    def embed(self, texts: list[str], digests: list[str] | None = None) -> np.ndarray | None:
        model = self._load()
        if model is None:
            return None
        cached = self.cache.get(digests) if (self.cache and digests) else {}
        missing = [i for i, d in enumerate(digests or [None] * len(texts)) if d is None or d not in cached]
        fresh: dict[int, np.ndarray] = {}
        if missing:
            vecs = list(model.embed([texts[i][:2000] for i in missing]))
            fresh = {i: np.asarray(v, dtype=np.float32) for i, v in zip(missing, vecs, strict=True)}
            if self.cache and digests:
                self.cache.put({digests[i]: v for i, v in fresh.items()})
        rows = [fresh[i] if i in fresh else cached[digests[i]] for i in range(len(texts))]  # type: ignore[index]
        mat = np.vstack(rows) if rows else np.zeros((0, 384), dtype=np.float32)
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        return mat / np.where(norms == 0, 1, norms)


class HybridIndex:
    def __init__(self, chunks: list[Chunk], *, mode: str = "hybrid", cache_path: Path | None = None, k_rrf: int = 60):
        self.chunks = chunks
        self.mode = mode
        self.k_rrf = k_rrf
        self._bm25 = BM25Okapi([tokenize(f"{c.name} {c.text}") or ["_"] for c in chunks]) if chunks else None
        self._embedder = Embedder(cache_path) if mode == "hybrid" and chunks else None
        self._vectors = self._embedder.embed([f"{c.name}\n{c.text}" for c in chunks], [c.digest for c in chunks]) \
            if self._embedder else None

    @property
    def dense(self) -> bool:
        return self._vectors is not None

    def search(self, query: str, k: int = 5, *, kinds: set[str] | None = None, files: set[str] | None = None,
               exclude: set[str] | None = None) -> list[Chunk]:
        if not self.chunks or self._bm25 is None:
            return []
        allowed = [i for i, c in enumerate(self.chunks) if (kinds is None or c.kind in kinds)
                   and (files is None or c.file in files) and (exclude is None or c.id not in exclude)]
        if not allowed:
            return []
        scores = self._bm25.get_scores(tokenize(query) or ["_"])
        rankings = [sorted(allowed, key=lambda i: -scores[i])]
        if self._vectors is not None and self._embedder is not None:
            q = self._embedder.embed([query])
            if q is not None:
                sims = self._vectors @ q[0]
                rankings.append(sorted(allowed, key=lambda i: -sims[i]))
        fused: dict[int, float] = {}
        for ranking in rankings:
            for rank, i in enumerate(ranking):
                fused[i] = fused.get(i, 0.0) + 1.0 / (self.k_rrf + rank + 1)
        best = sorted(fused, key=lambda i: (-fused[i], i))
        return [self.chunks[i] for i in best[:k]]
