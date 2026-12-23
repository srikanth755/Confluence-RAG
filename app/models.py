"""Local BGE embedder (BAAI/bge-m3) and reranker (BAAI/bge-reranker-v2-m3).

Models are loaded lazily, once per process. EMBEDDING_PROVIDER=bedrock falls back to Titan.
"""
import logging
import threading
from functools import lru_cache

from app.config import settings
from app.observability import trace

log = logging.getLogger(__name__)
_load_lock = threading.Lock()
# The HuggingFace fast tokenizer inside FlagReranker is not thread-safe: two requests scoring at once raise
# "RuntimeError: Already borrowed", which rerank() would swallow and answer in vector order. The model is CPU-bound
# and already uses every core, so running one scoring call at a time costs no throughput.
_rerank_lock = threading.Lock()


def _device():
    d = settings().model_device.lower()
    if d != 'auto':
        return d
    import torch
    return 'cuda' if torch.cuda.is_available() else 'cpu'


def _kwargs():
    """Options shared by both models. cache_dir is only passed when set.
        {'cache_dir': '/mnt/models', 'use_fp16': True, 'devices': ['cuda']}
    """
    s = settings()
    device = _device()
    kw = {'use_fp16': bool(s.model_use_fp16) and device != 'cpu', 'devices': [device]}
    if s.model_cache_dir:
        kw['cache_dir'] = s.model_cache_dir
    return kw


@lru_cache(maxsize=1)
def _embedder():
    with _load_lock:
        from FlagEmbedding import BGEM3FlagModel
        name = settings().bge_embedding_model
        log.info('Loading embedder %s', name)
        return BGEM3FlagModel(name, **_kwargs())


@lru_cache(maxsize=1)
def _reranker():
    with _load_lock:
        from FlagEmbedding import FlagReranker
        name = settings().bge_reranker_model
        log.info('Loading reranker %s', name)
        return FlagReranker(name, **_kwargs())


def embedding_model_name():
    """Model name to record in Postgres alongside the vectors."""
    s = settings()
    if s.embedding_provider == 'bge':
        return s.bge_embedding_model
    raise ValueError(f"Unknown embedding provider {s.embedding_provider}")


def embed_batch(texts):
    """Embed a list of texts; returns a list of vectors (lists of floats)."""
    texts = list(texts)
    if not texts:
        return []
    s = settings()
    out = _embedder().encode(texts, batch_size=s.bge_embedding_batch_size,
                             max_length=s.bge_embedding_max_length)['dense_vecs']
    return [v.tolist() for v in out]


@trace("embed")
def embed(text):
    return embed_batch([text])[0]


@trace("rerank")
def rerank(query, hits, top_n=None):
    """Re-order search hits by cross-encoder relevance.

    Adds hit['rerank_score'] (0-1) and returns hits sorted by it, best first. Falls back to the
    original vector order if the reranker is disabled or fails, so retrieval never breaks.
    """
    s = settings()
    top_n = top_n or s.reranker_top_n
    if not s.reranker_enabled or len(hits) < 2:
        return hits[:top_n]
    try:
        pairs = [[query, h['metadata'].get('text', '')] for h in hits]
        with _rerank_lock:
            scores = _reranker().compute_score(pairs, normalize=True, max_length=1024)
        if not isinstance(scores, list):
            scores = [scores]
        for h, sc in zip(hits, scores):
            h['rerank_score'] = float(sc)
        ranked = sorted(hits, key=lambda h: h['rerank_score'], reverse=True)
        return [h for h in ranked if h['rerank_score'] >= s.reranker_min_score][:top_n]
    except Exception:
        log.exception('Reranker failed; using vector order')
        return hits[:top_n]


def warmup():
    """Load models now so the first user request doesn't pay the load cost."""
    s = settings()
    if s.embedding_provider == 'bge':
        embed_batch(['warmup'])
    if s.reranker_enabled:
        _reranker()
