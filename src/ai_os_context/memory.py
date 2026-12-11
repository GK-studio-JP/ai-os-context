from __future__ import annotations

import json
import logging
import math
import os
import urllib.error
import urllib.request
from typing import Any

from .oss_embedding import DIMENSIONS, MODEL_ID, embedding_for


class MemoryUnavailable(RuntimeError):
    """Raised when the Global Memory projection cannot be queried."""


class MemorySelectionStale(ValueError):
    """The selected search result changed before it could be adopted."""


def _config() -> tuple[str, str]:
    url = (
        os.getenv("AIOS_MEMORY_SUPABASE_URL")
        or os.getenv("SUPABASE_URL")
        or ""
    ).rstrip("/")
    key = (
        os.getenv("AIOS_MEMORY_SUPABASE_KEY")
        or os.getenv("SUPABASE_SECRET_KEY")
        or ""
    )
    if not url or not key:
        raise MemoryUnavailable(
            "AIOS Memory search is not configured; set "
            "AIOS_MEMORY_SUPABASE_URL and AIOS_MEMORY_SUPABASE_KEY"
        )
    return url, key


def _clean_list(value: Any) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise TypeError("memory filter values must be arrays")
    out = [str(item).strip() for item in value if str(item).strip()]
    return out or None


def _embedding_for(query: str) -> list[float] | None:
    try:
        return embedding_for(query, query=True)
    except Exception:
        # Explicitly report lexical-only retrieval; never substitute a paid
        # provider or compare vectors from another embedding space.
        logging.getLogger(__name__).warning("Local OSS embedding unavailable; lexical retrieval only")
        return None


def _valid_embedding(vector: Any) -> bool:
    return (isinstance(vector, list) and len(vector) == DIMENSIONS
            and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                    and math.isfinite(v) for v in vector) and any(vector))


def search_global_memory(
    query: str,
    *,
    limit: int = 8,
    types: list[str] | None = None,
    tools: list[str] | None = None,
    repositories: list[str] | None = None,
    environments: list[str] | None = None,
    query_embedding: list[float] | None = None,
    query_embedding_model: str | None = None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    query = str(query or "").strip()
    if not query and query_embedding is None:
        raise ValueError("query is required when query_embedding is absent")

    limit = max(1, min(int(limit), 50))
    url, key = _config()

    # Legacy/foreign caller vectors cannot be reused. Recompute from the
    # actual query when possible; vector-only callers must identify the model.
    if query_embedding_model != MODEL_ID or not _valid_embedding(query_embedding):
        query_embedding = None
    if query_embedding is None and query:
        query_embedding = _embedding_for(query)
    if query_embedding is not None and not _valid_embedding(query_embedding):
        query_embedding = None
    if not query and query_embedding is None:
        raise ValueError("vector-only search requires a valid canonical OSS model embedding")

    payload: dict[str, Any] = {
        "p_query": query,
        "p_scope": "global",
        "p_limit": limit,
        "p_types": _clean_list(types),
        "p_tools": _clean_list(tools),
        "p_repositories": _clean_list(repositories),
        "p_environments": _clean_list(environments),
        "p_query_embedding": query_embedding,
    }

    req = urllib.request.Request(
        url + "/rest/v1/rpc/aios_memory_search",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "apikey": key,
            **({"Authorization": f"Bearer {key}"} if not key.startswith("sb_secret_") else {}),
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        raise MemoryUnavailable(
            f"AIOS Memory search returned HTTP {exc.code}: {detail}"
        ) from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise MemoryUnavailable(f"AIOS Memory search unavailable: {exc}") from exc

    results = json.loads(raw)
    if not isinstance(results, list):
        raise MemoryUnavailable("AIOS Memory search returned an invalid response")

    hybrid = query_embedding is not None and any(
        isinstance(row, dict) and row.get("vector_score") is not None for row in results
    )
    return {
        "schema": "ai-os-memory-search:v1",
        "scope": "global",
        "available": True,
        "query": query,
        "mode": "hybrid" if hybrid else "lexical",
        "embedding_model": MODEL_ID if hybrid else None,
        "count": len(results),
        "results": results,
    }


def record_memory_selection(
    selections: list[dict[str, str]], *, timeout: float = 8.0,
) -> dict[str, Any]:
    """Refresh only explicitly adopted results. Search never calls this writer."""
    if not isinstance(selections, list) or not 1 <= len(selections) <= 50:
        raise ValueError("selections must contain between 1 and 50 results")
    chosen = []
    seen = set()
    for item in selections:
        if not isinstance(item, dict) or any(
            not isinstance(item.get(key), str) or not item[key].strip()
            for key in ("chunk_id", "source_commit")
        ):
            raise ValueError("each selection requires chunk_id and source_commit strings")
        identity = (item["chunk_id"], item["source_commit"])
        if identity not in seen:
            seen.add(identity)
            chosen.append(dict(zip(("chunk_id", "source_commit"), identity)))
    url, key = _config()
    req = urllib.request.Request(
        url + "/rest/v1/rpc/aios_memory_mark_selected",
        data=json.dumps({"p_selections": chosen, "p_scope": "global"}).encode("utf-8"),
        headers={
            "apikey": key,
            **({"Authorization": f"Bearer {key}"} if not key.startswith("sb_secret_") else {}),
            "Content-Type": "application/json", "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            results = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 409):
            raise MemorySelectionStale("selection rejected; search again before adopting") from exc
        raise MemoryUnavailable(f"Memory selection returned HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise MemoryUnavailable("Memory selection could not be confirmed") from exc
    if (not isinstance(results, list) or len(results) != len(chosen)
            or any(not isinstance(row, dict) or not row.get("last_selected_at") for row in results)
            or {row.get("chunk_id") for row in results} != {row["chunk_id"] for row in chosen}):
        raise MemoryUnavailable("Memory selection returned an invalid acknowledgement")
    return {"schema": "ai-os-memory-selection:v1", "count": len(results), "results": results}
