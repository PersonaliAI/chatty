"""Hybrid Vector + BM25 Retrieval-Augmented Generation (RAG) Engine.

Combines:
  1. Deterministic sentence/paragraph-aware text chunking (`chunk_text`).
  2. Dense semantic embeddings via `plugins.ai_client.embed` (768-d pgvector HNSW).
  3. Sparse full-text lexical ranking (`tsvector` + `websearch_to_tsquery` / BM25-style fallback).
  4. Reciprocal Rank Fusion (`fuse_rrf`) both inside PostgreSQL (`match_source_chunks_hybrid`)
     and in pure Python for offline testability and graceful degradation.
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
from typing import Any, Optional

from app.core.clients import supabase
from app.core.db import run_db
from plugins import ai_client

logger = logging.getLogger("chatty.hybrid_rag")

DEFAULT_EMBED_MODEL = os.environ.get("KIN_EMBED_MODEL", "gemini-embedding-001")
EMBED_DIMENSIONS = int(os.environ.get("KIN_EMBED_DIMENSIONS", "768"))
DEFAULT_CHUNK_SIZE = 1200
DEFAULT_CHUNK_OVERLAP = 180
DEFAULT_RRF_K = 60

_SPLIT_PATTERNS = (
    r"\n\n+",             # Paragraph breaks
    r"\n",                # Line breaks
    r"(?<=[.!?])\s+",     # Sentence boundaries
    r"\s+",               # Word boundaries
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_LEXICAL_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "do", "for", "from",
    "how", "i", "in", "is", "it", "me", "my", "of", "on", "or", "our",
    "that", "the", "this", "to", "us", "was", "we", "what", "when",
    "where", "who", "why", "will", "with", "you", "your",
})


def chunk_text(
    text: str,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> list[str]:
    """Deterministically split text into overlapping chunks along natural boundaries.

    Prefers paragraph, line, sentence, and word boundaries inside the trailing
    35% of each window so semantic units stay intact while strictly bounding
    chunk size and guaranteeing monotonic forward progress.
    """
    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return []

    size = max(int(chunk_size), 1)
    eff_overlap = min(max(int(overlap), 0), max(size - 1, 0))

    if len(cleaned) <= size:
        return [cleaned]

    chunks: list[str] = []
    start = 0
    total_len = len(cleaned)

    while start < total_len:
        end = min(start + size, total_len)
        if end < total_len:
            search_from = start + int(size * 0.65)
            window = cleaned[search_from:end]
            best_break = -1
            for pattern in _SPLIT_PATTERNS:
                matches = list(re.finditer(pattern, window))
                if matches:
                    best_break = search_from + matches[-1].end()
                    break
            if best_break > start:
                end = best_break

        piece = cleaned[start:end].strip()
        if piece:
            chunks.append(piece)

        if end >= total_len:
            break

        next_start = max(end - eff_overlap, start + 1)
        # Snap overlap start forward to a clean word boundary when possible
        if next_start > start + 1 and next_start < end and not cleaned[next_start - 1].isspace():
            ws_pos = cleaned.find(" ", next_start, end)
            if ws_pos != -1 and ws_pos + 1 < end:
                next_start = ws_pos + 1
        start = next_start

    return chunks


def _hit_identity(hit: dict[str, Any]) -> str:
    """Return a stable deduplication identifier for a retrieved chunk."""
    if hit.get("id") is not None:
        return f"id:{hit['id']}"
    if hit.get("source_id") is not None and hit.get("chunk_index") is not None:
        return f"src:{hit['source_id']}:{hit['chunk_index']}"
    digest = hashlib.sha256((hit.get("content") or "").encode("utf-8")).hexdigest()[:16]
    return f"hash:{digest}"


def fuse_rrf(
    vector_hits: list[dict[str, Any]],
    lexical_hits: list[dict[str, Any]],
    k: int = DEFAULT_RRF_K,
    top_k: int = 8,
) -> list[dict[str, Any]]:
    """Fuse dense vector hits and sparse lexical hits via Reciprocal Rank Fusion.

    Formula:
        score(d) = sum_{r in rankings} 1 / (k + rank_r(d))
    where rank_r(d) is 1-indexed.
    """
    eff_k = max(int(k), 1)
    eff_top_k = max(int(top_k), 1)

    merged: dict[str, dict[str, Any]] = {}
    scores: dict[str, float] = {}
    vec_sims: dict[str, float] = {}
    lex_ranks: dict[str, float] = {}

    for rank, hit in enumerate(vector_hits or [], start=1):
        key = _hit_identity(hit)
        entry = merged.setdefault(key, dict(hit))
        entry.setdefault("metadata", {})
        scores[key] = scores.get(key, 0.0) + (1.0 / (eff_k + rank))
        sim = float(hit.get("vector_similarity", hit.get("similarity", 0.0)) or 0.0)
        vec_sims[key] = max(vec_sims.get(key, 0.0), sim)
        entry["vector_rank"] = rank

    for rank, hit in enumerate(lexical_hits or [], start=1):
        key = _hit_identity(hit)
        if key not in merged:
            merged[key] = dict(hit)
            merged[key].setdefault("metadata", {})
        else:
            # Fill any fields missing from the vector side without clobbering
            for field, val in hit.items():
                if field not in merged[key] or merged[key][field] is None:
                    merged[key][field] = val
        scores[key] = scores.get(key, 0.0) + (1.0 / (eff_k + rank))
        l_score = float(hit.get("lexical_rank", hit.get("bm25_score", 0.0)) or 0.0)
        lex_ranks[key] = max(lex_ranks.get(key, 0.0), l_score)
        merged[key]["lexical_position"] = rank

    ranked_keys = sorted(
        merged.keys(),
        key=lambda key: (
            -scores[key],
            -vec_sims.get(key, 0.0),
            -lex_ranks.get(key, 0.0),
            key,
        ),
    )

    results: list[dict[str, Any]] = []
    for key in ranked_keys[:eff_top_k]:
        item = dict(merged[key])
        item["rrf_score"] = round(scores[key], 8)
        item["vector_similarity"] = round(vec_sims.get(key, 0.0), 6)
        item["lexical_rank"] = round(lex_ranks.get(key, 0.0), 6)
        results.append(item)
    return results


def _fit_vector(vector: list[float], dimensions: int = EMBED_DIMENSIONS) -> list[float]:
    """Ensure embedding dimensionality matches pgvector `vector(768)`."""
    if len(vector) == dimensions:
        return [float(v) for v in vector]
    if len(vector) < dimensions:
        raise ValueError(f"Expected embedding >= {dimensions} dims, got {len(vector)}")
    truncated = [float(v) for v in vector[:dimensions]]
    norm = math.sqrt(sum(v * v for v in truncated))
    if norm > 0:
        return [v / norm for v in truncated]
    return truncated


async def _embed_texts(
    texts: list[str],
    *,
    is_query: bool,
    bot_id: Optional[str] = None,
) -> list[list[float]]:
    """Embed texts through `plugins.ai_client.embed`."""
    if not texts:
        return []
    model = ai_client.resolve_gemini_model(DEFAULT_EMBED_MODEL)
    extra_kwargs: dict[str, Any] = {
        "output_dimensionality": EMBED_DIMENSIONS,
    }
    if "gemini-embedding-2" not in DEFAULT_EMBED_MODEL:
        extra_kwargs["task_type"] = "RETRIEVAL_QUERY" if is_query else "RETRIEVAL_DOCUMENT"

    resp = await ai_client.embed(
        model=model,
        input=texts,
        bot_id=bot_id,
        call_type="hybrid_rag_query" if is_query else "hybrid_rag_index",
        **extra_kwargs,
    )
    data = getattr(resp, "data", None) or []
    vectors: list[list[float]] = []
    for item in data:
        raw = item.get("embedding") if isinstance(item, dict) else getattr(item, "embedding", None)
        if not raw:
            raise RuntimeError("Embedding provider returned empty vector")
        vectors.append(_fit_vector(list(raw)))
    if len(vectors) != len(texts):
        raise RuntimeError(f"Embedding count mismatch: expected {len(texts)}, got {len(vectors)}")
    return vectors


async def index_source_chunks(
    bot_id: str,
    source_id: str,
    text: str,
    metadata: Optional[dict[str, Any]] = None,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
    batch_size: int = 32,
) -> dict[str, Any]:
    """Chunk, embed via `plugins.ai_client.embed`, and upsert into `chatty_source_chunks`."""
    chunks = chunk_text(text, chunk_size=chunk_size, overlap=overlap)
    base_meta = dict(metadata or {})

    # Clear stale chunks for this (bot_id, source_id) before writing the refreshed set
    try:
        await run_db(
            lambda: supabase.table("chatty_source_chunks")
            .delete()
            .eq("bot_id", bot_id)
            .eq("source_id", source_id)
            .execute()
        )
    except Exception as exc:
        logger.warning("Could not prune prior source chunks for %s/%s: %s", bot_id, source_id, exc)

    if not chunks:
        return {
            "bot_id": bot_id,
            "source_id": source_id,
            "chunks_indexed": 0,
            "embedded_chunks": 0,
        }

    vectors: list[Optional[list[float]]] = [None] * len(chunks)
    embedded_count = 0
    for start in range(0, len(chunks), batch_size):
        batch = chunks[start : start + batch_size]
        try:
            batch_vecs = await _embed_texts(batch, is_query=False, bot_id=bot_id)
            for offset, vec in enumerate(batch_vecs):
                vectors[start + offset] = vec
                embedded_count += 1
        except Exception as exc:
            logger.warning(
                "Hybrid RAG batch embedding failed for bot=%s source=%s batch=%d (%s); "
                "storing chunks for lexical retrieval",
                bot_id,
                source_id,
                start,
                exc,
            )

    rows: list[dict[str, Any]] = []
    for idx, (chunk, vec) in enumerate(zip(chunks, vectors)):
        row: dict[str, Any] = {
            "bot_id": bot_id,
            "source_id": source_id,
            "chunk_index": idx,
            "content": chunk,
            "metadata": {**base_meta, "chunk_index": idx, "chunk_total": len(chunks)},
        }
        if vec is not None:
            row["embedding"] = vec
        rows.append(row)

    for start in range(0, len(rows), 50):
        slice_rows = rows[start : start + 50]
        await run_db(
            lambda batch=slice_rows: supabase.table("chatty_source_chunks")
            .upsert(batch, on_conflict="bot_id,source_id,chunk_index")
            .execute()
        )

    return {
        "bot_id": bot_id,
        "source_id": source_id,
        "chunks_indexed": len(rows),
        "embedded_chunks": embedded_count,
    }


def _tokenize_lexical(text: str) -> list[str]:
    return [
        tok
        for tok in _TOKEN_RE.findall((text or "").lower())
        if len(tok) >= 2 and tok not in _LEXICAL_STOPWORDS
    ]


def _score_bm25_docs(
    query: str,
    docs: list[dict[str, Any]],
    *,
    k1: float = 1.5,
    b: float = 0.75,
) -> list[dict[str, Any]]:
    """Bounded in-memory BM25 scorer used for graceful fallback when RPC is unavailable."""
    q_terms = _tokenize_lexical(query)
    if not q_terms or not docs:
        return []

    tokenized_docs: list[tuple[dict[str, Any], list[str]]] = []
    doc_freq: dict[str, int] = {}
    total_len = 0

    for doc in docs:
        meta = doc.get("metadata") or {}
        title = str(doc.get("name") or meta.get("name") or meta.get("title") or "")
        body = str(doc.get("content") or "")
        tokens = _tokenize_lexical(f"{title} {body}")
        tokenized_docs.append((doc, tokens))
        total_len += len(tokens)
        seen = set(tokens)
        for t in seen:
            doc_freq[t] = doc_freq.get(t, 0) + 1

    n_docs = len(tokenized_docs)
    avgdl = max(total_len / max(n_docs, 1), 1.0)

    scored: list[tuple[float, dict[str, Any]]] = []
    for doc, tokens in tokenized_docs:
        if not tokens:
            continue
        tf_map: dict[str, int] = {}
        for tok in tokens:
            tf_map[tok] = tf_map.get(tok, 0) + 1
        dl = len(tokens)
        score = 0.0
        for q_tok in set(q_terms):
            tf = tf_map.get(q_tok, 0)
            if tf <= 0:
                continue
            df = doc_freq.get(q_tok, 0)
            idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
            denom = tf + k1 * (1.0 - b + b * (dl / avgdl))
            score += idf * ((tf * (k1 + 1.0)) / denom)
        if score > 0.0:
            hit = dict(doc)
            hit["lexical_rank"] = round(score, 6)
            scored.append((score, hit))

    scored.sort(key=lambda pair: -pair[0])
    return [hit for _, hit in scored]


async def _fallback_lexical_search(
    bot_id: str,
    query: str,
    top_k: int,
    rrf_k: int,
    fallback_sources: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """Bounded lexical fallback if `match_source_chunks_hybrid` RPC is unmigrated."""
    candidates: list[dict[str, Any]] = []

    # 1. Try bounded read from chatty_source_chunks first
    try:
        res = await run_db(
            lambda: supabase.table("chatty_source_chunks")
            .select("id, bot_id, source_id, chunk_index, content, metadata")
            .eq("bot_id", bot_id)
            .limit(200)
            .execute()
        )
        if res and res.data:
            candidates = list(res.data)
    except Exception:
        candidates = []

    # 2. Fall back to caller-supplied trained sources or bounded chatty_sources fetch
    if not candidates:
        sources = list(fallback_sources) if fallback_sources is not None else []
        if not sources:
            try:
                src_res = await run_db(
                    lambda: supabase.table("chatty_sources")
                    .select("id, name, type, url, content")
                    .eq("bot_id", bot_id)
                    .eq("status", "trained")
                    .limit(100)
                    .execute()
                )
                if src_res and src_res.data:
                    sources = list(src_res.data)
            except Exception:
                sources = []

        for src in sources:
            src_chunks = chunk_text(str(src.get("content") or ""), chunk_size=DEFAULT_CHUNK_SIZE, overlap=DEFAULT_CHUNK_OVERLAP)
            for idx, chunk in enumerate(src_chunks[:25]):
                candidates.append({
                    "id": f"{src.get('id') or src.get('name') or 'src'}:{idx}",
                    "bot_id": bot_id,
                    "source_id": src.get("id"),
                    "chunk_index": idx,
                    "content": chunk,
                    "metadata": {
                        "name": src.get("name"),
                        "type": src.get("type") or "text",
                        "url": src.get("url"),
                    },
                })

    lexical_hits = _score_bm25_docs(query, candidates)
    return fuse_rrf([], lexical_hits, k=rrf_k, top_k=top_k)


async def search_hybrid(
    bot_id: str,
    query: str,
    top_k: int = 6,
    *,
    rrf_k: int = DEFAULT_RRF_K,
    fallback_sources: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """Execute Hybrid Vector + BM25 RRF search via `match_source_chunks_hybrid` RPC.

    Gracefully degrades to bounded lexical BM25 retrieval if the migration RPC
    or embedding provider is unavailable.
    """
    query_clean = (query or "").strip()
    if not bot_id or not query_clean:
        return []

    eff_top_k = max(int(top_k), 1)
    query_vec: Optional[list[float]] = None
    try:
        vecs = await _embed_texts([query_clean], is_query=True, bot_id=bot_id)
        if vecs:
            query_vec = vecs[0]
    except Exception as exc:
        logger.debug("Hybrid RAG query embedding unavailable (%s); using lexical path", exc)

    try:
        rpc_res = await run_db(
            lambda: supabase.rpc(
                "match_source_chunks_hybrid",
                {
                    "p_bot_id": bot_id,
                    "p_query_embedding": query_vec,
                    "p_query_text": query_clean,
                    "p_match_count": eff_top_k,
                    "p_rrf_k": rrf_k,
                },
            ).execute()
        )
        rows = getattr(rpc_res, "data", None) or []
        if rows:
            normalized: list[dict[str, Any]] = []
            for row in rows[:eff_top_k]:
                normalized.append({
                    "id": row.get("id"),
                    "bot_id": row.get("bot_id") or bot_id,
                    "source_id": row.get("source_id"),
                    "chunk_index": row.get("chunk_index", 0),
                    "content": row.get("content") or "",
                    "metadata": row.get("metadata") or {},
                    "vector_similarity": float(row.get("vector_similarity") or 0.0),
                    "lexical_rank": float(row.get("lexical_rank") or 0.0),
                    "rrf_score": float(row.get("rrf_score") or 0.0),
                })
            return normalized
    except Exception as exc:
        safe_bot_id = str(bot_id or "").replace("\r", "").replace("\n", "")[:64]
        logger.debug(
            "match_source_chunks_hybrid RPC unavailable for bot=%s (%s); using bounded lexical fallback",
            safe_bot_id,
            type(exc).__name__,
        )

    return await _fallback_lexical_search(
        bot_id,
        query_clean,
        top_k=eff_top_k,
        rrf_k=rrf_k,
        fallback_sources=fallback_sources,
    )


def format_hybrid_chunks(
    chunks: list[dict[str, Any]],
    *,
    max_chars: int = 12000,
) -> tuple[str, list[dict[str, Any]]]:
    """Format hybrid chunks into a prompt context block and citation references."""
    if not chunks:
        return "", []

    parts: list[str] = []
    refs: list[dict[str, Any]] = []
    seen_refs: set[str] = set()
    total = 0

    for chunk in chunks:
        content = (chunk.get("content") or "").strip()
        if not content:
            continue
        meta = chunk.get("metadata") or {}
        name = str(meta.get("name") or meta.get("title") or chunk.get("source_id") or "Knowledge Source").strip()
        stype = str(meta.get("type") or "text")
        url = meta.get("url")
        block = f"\nSource: {name}\nContent: {content}"
        if total + len(block) > max_chars:
            remaining = max_chars - total
            if remaining > 120:
                parts.append(block[:remaining])
            break
        parts.append(block)
        total += len(block)

        ref_key = f"{name.lower()}|{url or ''}"
        if ref_key not in seen_refs:
            seen_refs.add(ref_key)
            # Map RRF / vector similarity cleanly to a [0.0, 1.0] confidence score
            vec_sim = float(chunk.get("vector_similarity") or 0.0)
            rrf = float(chunk.get("rrf_score") or 0.0)
            conf = round(min(1.0, max(vec_sim, rrf * 30.0)), 2)
            refs.append({
                "name": name[:120],
                "title": name[:120],
                "type": stype,
                "url": url,
                "confidence": conf,
                "snippet": content[:300],
            })

    return "".join(parts), refs
