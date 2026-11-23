from __future__ import annotations

"""Deterministic in-process vectors for local document evidence retrieval."""

import hashlib
import math
from typing import NamedTuple

LOCAL_DETERMINISTIC_HASH_MODEL = (
    "local-deterministic-hash-v1"  # 768-dim offline deterministic hashed vector space
)

# Default model identifiers
DEFAULT_EMBEDDING_MODEL = LOCAL_DETERMINISTIC_HASH_MODEL
DEFAULT_LOCAL_MODEL = LOCAL_DETERMINISTIC_HASH_MODEL
DEFAULT_EMBEDDING_DIM = 768


class EmbeddingResult(NamedTuple):
    """Encapsulates embedding vector with verified provenance metadata."""

    vector: list[float]
    model_name: str
    dimension: int
    provider: str
    is_fallback: bool = False


class EmbeddingProviderError(RuntimeError):
    """Raised when an external embedding provider fails and silent fallback is disallowed."""

    pass


def generate_deterministic_embedding(text: str, dim: int = DEFAULT_EMBEDDING_DIM) -> list[float]:
    """
    Generates a deterministic, normalized vector for offline testing, CI,
    and local testing where external cloud credentials are not provided.
    Always tagged under LOCAL_DETERMINISTIC_HASH_MODEL.
    """
    vec = [0.0] * dim
    clean_text = text.lower().strip()
    words = clean_text.split()

    if not words:
        vec[0] = 1.0
        return vec

    for word in words:
        # Hash each token into the vector dimensions
        h = int(hashlib.sha256(word.encode("utf-8")).hexdigest(), 16)
        slot = h % dim
        weight = 1.0 + (h % 100) / 100.0
        vec[slot] += weight

    # L2-normalize
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0.0:
        vec = [round(v / norm, 6) for v in vec]
    else:
        vec[0] = 1.0
    return vec


def get_embedding_with_metadata(
    text: str,
    model_name: str = DEFAULT_EMBEDDING_MODEL,
    dim: int = DEFAULT_EMBEDDING_DIM,
    allow_external: bool = False,
    allow_silent_fallback: bool = False,
) -> EmbeddingResult:
    """
    Computes embedding vector with full model provenance.
    Guarantees that local hash vectors are never deceptively tagged as dense model vectors.
    """
    if allow_external:
        raise EmbeddingProviderError(
            "AI and external embedding providers are disabled by application policy."
        )

    vec = generate_deterministic_embedding(text, dim=dim)
    return EmbeddingResult(
        vector=vec,
        model_name=LOCAL_DETERMINISTIC_HASH_MODEL,
        dimension=dim,
        provider="local",
        is_fallback=False,
    )


def get_embedding(
    text: str,
    model_name: str = DEFAULT_EMBEDDING_MODEL,
    dim: int = DEFAULT_EMBEDDING_DIM,
    allow_external: bool = False,
) -> list[float]:
    """
    Backwards-compatible convenience wrapper returning raw vector list.
    Delegates to the deterministic embedding implementation.
    """
    result = get_embedding_with_metadata(
        text=text,
        model_name=model_name,
        dim=dim,
        allow_external=allow_external,
        allow_silent_fallback=False,
    )
    return result.vector
