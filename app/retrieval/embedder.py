from __future__ import annotations
import os
import numpy as np

from app.httpx_transport import post_json_bounded
from app.llm.ollama_client import (
    normalize_ollama_base,
    require_private_model_recipient,
)

EMBED_MODEL = os.environ.get("EMBED_MODEL", "nomic-embed-text")
EMBED_DIM = 768
_TIMEOUT = float(os.environ.get("EMBED_TIMEOUT_SECONDS", "3"))
_MAX_EMBED_RESPONSE_BYTES = 64 * 1024


def embed(
    text: str,
    ollama_url: str = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434"),
) -> bytes | None:
    """Send ``text`` to the configured Ollama endpoint for embedding.

    The environment default is loopback. An ``OLLAMA_URL`` override therefore
    also changes the recipient of query text used by hybrid retrieval.
    """
    try:
        base_url = normalize_ollama_base(ollama_url)
        payload = {"model": EMBED_MODEL, "prompt": text}
        require_private_model_recipient(base_url)
        envelope = post_json_bounded(
            base_url + "/api/embeddings",
            json_payload=payload,
            timeout=_TIMEOUT,
            max_response_bytes=_MAX_EMBED_RESPONSE_BYTES,
        )
        vec = np.array(envelope["embedding"], dtype=np.float32)
        return vec.tobytes()
    except Exception:
        return None


def cosine_sim(a: bytes | None, b: bytes | None) -> float:
    """Cosine similarity between two float32 byte blobs. Returns 0.0 for invalid input."""
    if not a or not b:
        return 0.0
    va = np.frombuffer(a, dtype=np.float32)
    vb = np.frombuffer(b, dtype=np.float32)
    if va.shape != vb.shape or va.size == 0:
        return 0.0
    mag = np.linalg.norm(va) * np.linalg.norm(vb)
    if mag == 0:
        return 0.0
    return float(np.dot(va, vb) / mag)
