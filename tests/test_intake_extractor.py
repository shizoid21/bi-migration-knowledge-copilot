from __future__ import annotations
import json
import pytest
from unittest.mock import patch
from tools.intake.extractor import (
    DraftValidationError,
    ExtractionError,
    extract_draft,
    is_candidate,
    next_case_id,
)


@pytest.fixture(autouse=True)
def _acknowledge_test_loopback(monkeypatch):
    monkeypatch.setenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", "1")


def test_is_candidate_passes_pix_message():
    text = (
        "В PIX BI нельзя использовать IF внутри AGGR — "
        "условие молча теряется в SQL. "
        "Обходной путь: предрасчёт флага в наборе данных."
    )
    assert is_candidate(text) is True


def test_is_candidate_rejects_short():
    assert is_candidate("Привет!") is False


def test_is_candidate_rejects_offtopic():
    text = "Хорошая погода сегодня в Москве, как настроение у всех коллег?"
    assert is_candidate(text) is False


def _mock_ollama(response_json):
    return {
        "model": "qwen3:14b",
        "done": True,
        "response": json.dumps(response_json),
        "total_duration": 1,
    }


def test_extract_draft_returns_none_on_null():
    with patch(
        "tools.intake.extractor.post_json_bounded",
        return_value=_mock_ollama(None),
    ):
        assert extract_draft({"text": "Текст"}) is None


def test_extract_draft_returns_none_on_empty_title():
    payload = {
        "title": "", "problem": "P", "solution": "S", "example": "",
        "qv_analog": "", "version_notes": "", "confidence": "likely", "risks": "",
    }
    with patch(
        "tools.intake.extractor.post_json_bounded",
        return_value=_mock_ollama(payload),
    ):
        with pytest.raises(DraftValidationError):
            extract_draft({"text": "Текст"})


@pytest.mark.parametrize(
    "mutate",
    [
        lambda item: {**item, "extra": "not allowed"},
        lambda item: {key: value for key, value in item.items() if key != "risks"},
        lambda item: {**item, "confidence": "certain"},
        lambda item: {**item, "solution": ["not", "text"]},
        lambda item: {**item, "title": "unsafe\x1b[31m"},
        lambda item: {**item, "title": "x" * 81},
    ],
)
def test_extract_draft_rejects_nonconforming_closed_schema(mutate):
    payload = {
        "title": "Кейс",
        "problem": "Проблема",
        "solution": "Решение",
        "example": "",
        "qv_analog": "",
        "version_notes": "",
        "confidence": "likely",
        "risks": "",
    }
    with patch(
        "tools.intake.extractor.post_json_bounded",
        return_value=_mock_ollama(mutate(payload)),
    ):
        with pytest.raises(DraftValidationError):
            extract_draft({"text": "Текст"})


def test_extract_draft_rejects_invalid_json_and_bounds_generation(monkeypatch):
    with patch(
        "tools.intake.extractor.post_json_bounded",
        return_value={"done": True, "response": "not-json"},
    ) as post:
        with pytest.raises(ExtractionError):
            extract_draft({"text": "Текст"})
    assert post.call_args.kwargs["json_payload"]["options"]["num_predict"] == 2048
    assert post.call_args.kwargs["max_response_bytes"] == 256 * 1024


@pytest.mark.parametrize(
    "envelope",
    [
        {"response": "null"},
        {"done": False, "response": "null"},
        {"done": 1, "response": "null"},
        {"done": "true", "response": "null"},
        {"done": True, "response": {}},
    ],
)
def test_extract_draft_rejects_incomplete_or_malformed_generate_envelope(envelope):
    with patch(
        "tools.intake.extractor.post_json_bounded",
        return_value=envelope,
    ):
        with pytest.raises(ExtractionError) as error:
            extract_draft({"text": "private intake text"})

    assert "private intake text" not in str(error.value)
    assert error.value.__cause__ is None


@pytest.mark.parametrize(
    "inner_json",
    [
        (
            '{"title":"first","title":"second","problem":"p",'
            '"solution":"s","example":"","qv_analog":"",'
            '"version_notes":"","confidence":"likely","risks":""}'
        ),
        (
            '{"title":"t","problem":"p","solution":"s","example":"",'
            '"qv_analog":"","version_notes":"","confidence":"likely",'
            '"risks":NaN}'
        ),
    ],
)
def test_extract_draft_rejects_ambiguous_inner_json_without_leaking_it(inner_json):
    envelope = {"done": True, "response": inner_json}
    with patch(
        "tools.intake.extractor.post_json_bounded",
        return_value=envelope,
    ):
        with pytest.raises(ExtractionError) as error:
            extract_draft({"text": "private intake text"})

    assert str(error.value) == "model response is not valid JSON"
    assert "first" not in str(error.value)
    assert error.value.__cause__ is None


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
def test_extract_draft_rejects_invalid_origin_before_transport(endpoint):
    with patch("tools.intake.extractor.post_json_bounded") as post:
        with pytest.raises(ExtractionError) as error:
            extract_draft({"text": "private intake text"}, ollama_url=endpoint)

    post.assert_not_called()
    assert str(error.value) == "invalid Ollama endpoint configuration"
    assert error.value.__cause__ is None
    assert endpoint not in str(error.value)


def test_extract_draft_returns_dict_on_valid_response():
    payload = {
        "title": "IF внутри AGGR запрещён",
        "problem": "SUM(AGGR(IF(...),dim)) выдаёт ошибку",
        "solution": "IF нельзя помещать ВНУТРЬ AGGR",
        "example": "SUM(IF(AGGR(COUNT(ID), Ключ)=1,1,0))",
        "qv_analog": "",
        "version_notes": "",
        "confidence": "confirmed",
        "risks": "Молчаливая потеря условия в SQL",
    }
    with patch(
        "tools.intake.extractor.post_json_bounded",
        return_value=_mock_ollama(payload),
    ):
        result = extract_draft({"text": "Текст"})
    assert result is not None
    assert result["title"] == "IF внутри AGGR запрещён"
    assert result["confidence"] == "confirmed"


def test_extract_draft_requires_loopback_ack_before_private_send(monkeypatch):
    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    with patch("tools.intake.extractor.post_json_bounded") as post:
        with pytest.raises(ExtractionError, match="recipient is not approved"):
            extract_draft({"text": "private intake text"})
    post.assert_not_called()


def test_extract_draft_rejects_remote_plaintext_even_with_ack():
    with patch("tools.intake.extractor.post_json_bounded") as post:
        with pytest.raises(ExtractionError, match="recipient is not approved"):
            extract_draft(
                {"text": "private intake text"},
                ollama_url="http://model.internal:11434",
            )
    post.assert_not_called()


def test_extract_draft_allows_https_without_loopback_ack(monkeypatch):
    monkeypatch.delenv("KB_ACKNOWLEDGE_UNAUTHENTICATED_LOCAL_MODEL", raising=False)
    with patch(
        "tools.intake.extractor.post_json_bounded",
        return_value=_mock_ollama(None),
    ) as post:
        assert extract_draft(
            {"text": "private intake text"},
            ollama_url="https://model.internal:11434",
        ) is None
    post.assert_called_once()


@pytest.mark.parametrize(
    "error_type",
    [
        "BoundedHTTPResponseTooLarge",
        "BoundedHTTPResponseInvalid",
    ],
)
def test_extract_draft_maps_bounded_response_failures_without_details(error_type):
    import app.httpx_transport as transport

    error = getattr(transport, error_type)()
    with patch(
        "tools.intake.extractor.post_json_bounded",
        side_effect=error,
    ):
        with pytest.raises(ExtractionError) as caught:
            extract_draft({"text": "private intake text"})
    assert "private intake text" not in str(caught.value)


def test_next_case_id_with_existing(in_memory_db):
    in_memory_db.execute("INSERT INTO cases (id, title) VALUES ('PIX-TG-0042', 'Test')")
    in_memory_db.commit()
    assert next_case_id(in_memory_db) == "PIX-TG-0043"


def test_next_case_id_empty_db(in_memory_db):
    assert next_case_id(in_memory_db) == "PIX-TG-0001"


def test_next_case_id_ignores_non_tg_ids(in_memory_db):
    in_memory_db.execute("INSERT INTO cases (id, title) VALUES ('PIX-DOC-001', 'Doc')")
    in_memory_db.commit()
    assert next_case_id(in_memory_db) == "PIX-TG-0001"
