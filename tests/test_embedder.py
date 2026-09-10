from unittest.mock import patch, MagicMock
import pytest


@pytest.fixture(autouse=True)
def _acknowledge_test_loopback(monkeypatch):
    monkeypatch.setenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", "1")


def _make_blob(dims: int = 768) -> bytes:
    """Create a unit float32 blob for testing."""
    import numpy as np
    v = np.ones(dims, dtype=np.float32)
    v /= np.linalg.norm(v)
    return v.tobytes()


def test_embed_returns_bytes_on_success(monkeypatch):
    fake_vec = [0.1] * 768
    with patch(
        "app.retrieval.embedder.post_json_bounded",
        return_value={"embedding": fake_vec},
    ) as post:
        from app.retrieval.embedder import embed
        result = embed("test text", ollama_url="HTTP://LOCALHOST:11434/")

    assert isinstance(result, bytes)
    assert len(result) == 768 * 4  # 768 float32
    assert post.call_args.args[0] == "http://localhost:11434/api/embeddings"
    assert post.call_args.kwargs["json_payload"]["prompt"] == "test text"
    assert post.call_args.kwargs["max_response_bytes"] == 64 * 1024


@pytest.mark.parametrize(
    "endpoint",
    [
        "file:///private/model.sock",
        "http://model.invalid/private",
        "http://model.invalid?route=wrong",
        "http://model.invalid#fragment",
        "http://model.invalid:wrong",
        " http://model.invalid",
        "http://model.invalid/\n",
        "https://operator:" + "not-a-real-value" + "@model.invalid",
    ],
)
def test_embed_rejects_invalid_origin_before_transport(endpoint):
    from app.retrieval.embedder import embed

    with patch("app.retrieval.embedder.post_json_bounded") as post:
        assert embed("private query text", ollama_url=endpoint) is None

    post.assert_not_called()


def test_embed_returns_none_on_timeout():
    import httpx
    with patch(
        "app.retrieval.embedder.post_json_bounded",
        side_effect=httpx.TimeoutException("timeout"),
    ):
        from app.retrieval.embedder import embed
        result = embed("test text")
    assert result is None


def test_embed_returns_none_on_http_error():
    import httpx
    with patch(
        "app.retrieval.embedder.post_json_bounded",
        side_effect=httpx.HTTPStatusError(
            "error", request=MagicMock(), response=MagicMock()
        ),
    ):
        from app.retrieval.embedder import embed
        result = embed("test text")
    assert result is None


def test_embed_requires_explicit_ack_for_plaintext_loopback(monkeypatch):
    from app.retrieval.embedder import embed

    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    with patch("app.retrieval.embedder.post_json_bounded") as post:
        assert embed("private query") is None
    post.assert_not_called()


def test_embed_rejects_remote_plaintext_even_when_acknowledged():
    from app.retrieval.embedder import embed

    with patch("app.retrieval.embedder.post_json_bounded") as post:
        assert embed("private query", "http://model.internal:11434") is None
    post.assert_not_called()


def test_embed_allows_https_without_loopback_ack(monkeypatch):
    from app.retrieval.embedder import embed

    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    with patch(
        "app.retrieval.embedder.post_json_bounded",
        return_value={"embedding": [0.1] * 768},
    ) as post:
        result = embed("private query", "https://model.internal:11434")
    assert isinstance(result, bytes)
    post.assert_called_once()


def test_cosine_sim_identical_vectors():
    from app.retrieval.embedder import cosine_sim
    blob = _make_blob()
    result = cosine_sim(blob, blob)
    assert abs(result - 1.0) < 1e-5


def test_cosine_sim_returns_zero_for_none():
    from app.retrieval.embedder import cosine_sim
    assert cosine_sim(None, _make_blob()) == 0.0
    assert cosine_sim(_make_blob(), None) == 0.0
    assert cosine_sim(None, None) == 0.0


def test_cosine_sim_returns_zero_for_empty_bytes():
    from app.retrieval.embedder import cosine_sim
    assert cosine_sim(b"", _make_blob()) == 0.0


def test_cosine_sim_orthogonal_vectors():
    import numpy as np
    from app.retrieval.embedder import cosine_sim
    a = np.zeros(768, dtype=np.float32)
    b = np.zeros(768, dtype=np.float32)
    a[0] = 1.0
    b[1] = 1.0
    result = cosine_sim(a.tobytes(), b.tobytes())
    assert abs(result) < 1e-5
