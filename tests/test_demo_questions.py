"""Golden end-to-end checks for every portfolio demo button."""
from __future__ import annotations

import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def demo_client(tmp_path, monkeypatch):
    from tools.build_sample_db import build_database
    import app.db as db_module

    db_path = tmp_path / "demo.db"
    build_database(output=db_path)
    monkeypatch.setattr(db_module, "DB_PATH", db_path)

    import app.main as main_module

    importlib.reload(main_module)
    with TestClient(main_module.app) as client:
        yield client


@pytest.mark.parametrize(
    ("question", "expected_primary", "answer_term"),
    [
        ("Как переносить семантику QlikView Set Analysis?", "DEMO-CASE-001", "selections"),
        ("Когда условную агрегацию лучше вынести в витрину?", "DEMO-CASE-002", "filter-complete"),
        ("Как отсортировать месяцы на графике PIX BI?", "DEMO-CASE-003", "year_month_sort"),
        ("Как проверить JOIN fan-out и grain витрины?", "DEMO-CASE-005", "multiplicity"),
        ("Как сделать инкрементальную загрузку с checkpoint?", "DEMO-CASE-008", "watermark"),
        ("Как подготовить модель данных без циклических связей?", "DEMO-CASE-006", "bridge"),
        ("Как безопасно выпустить изменение BI-метрики?", "DEMO-RCP-002", "acceptance package"),
    ],
)
def test_demo_question_returns_domain_specific_primary(
    demo_client, question, expected_primary, answer_term
):
    response = demo_client.post("/api/ask", json={"question": question})

    assert response.status_code == 200
    payload = response.json()
    assert payload["sources"][0]["id"] == expected_primary
    assert answer_term in payload["answer"].casefold()
    assert payload["sources"][0]["source_category"] == "synthetic_demo"
    assert payload["sources"][0]["synthetic"] is True


def test_demo_kb_layers_question_reads_inventory_not_keyword_search(demo_client):
    response = demo_client.post(
        "/api/ask", json={"question": "Какие слои есть в локальной KB?"}
    )

    assert response.status_code == 200
    payload = response.json()
    assert {source["source_type"] for source in payload["sources"]} == {
        "synthetic_case",
        "synthetic_recipe",
        "project_guidance",
    }
    assert all(source["synthetic"] for source in payload["sources"])


@pytest.mark.parametrize(
    "question",
    [
        "Какой источник BI использовать: direct query или материализованную витрину?",
        "Какие источники данных использовать для BI-дашборда?",
        "Какие источники нужны для инкрементальной загрузки?",
    ],
)
def test_data_source_design_questions_are_not_hijacked_by_inventory_intent(
    demo_client, question
):
    payload = demo_client.post("/api/ask", json={"question": question}).json()

    assert payload["intent"] != "sources"
    assert payload["sources"]


def test_unknown_dashboard_lineage_abstains_instead_of_guessing(demo_client):
    payload = demo_client.post(
        "/api/ask",
        json={"question": "Какие источники использованы при построении BI-дашборда?"},
    ).json()

    assert payload["intent"] == "lineage"
    assert payload["sources"] == []
    assert payload["confidence"] == "unverified"
    assert "воздерж" in payload["retrieval_rationale"].casefold()


def test_direct_query_tradeoff_retrieves_the_matching_case(demo_client):
    payload = demo_client.post(
        "/api/ask",
        json={
            "question": (
                "Какой источник BI использовать: direct query или "
                "материализованную витрину?"
            )
        },
    ).json()

    assert payload["sources"][0]["id"] == "DEMO-CASE-004"


def test_conditional_aggregation_requires_filter_complete_grain(demo_client):
    payload = demo_client.post(
        "/api/ask",
        json={"question": "Когда условную агрегацию лучше вынести в витрину?"},
    ).json()

    answer = payload["answer"].casefold()
    assert "filter-complete" in answer
    assert "runtime-фильтр" in answer
    assert "иначе" in answer


def test_release_recipe_does_not_invent_a_clickhouse_dependency(demo_client):
    payload = demo_client.post(
        "/api/ask",
        json={"question": "Как безопасно выпустить изменение BI-метрики?"},
    ).json()

    visible_guidance = " ".join([payload["answer"], *payload["qa_checklist"]])
    assert "ClickHouse" not in visible_guidance
    assert "source of truth" in visible_guidance


def test_unrelated_question_fails_closed(demo_client):
    payload = demo_client.post(
        "/api/ask", json={"question": "Как испечь яблочный пирог?"}
    ).json()

    assert payload["sources"] == []
    assert payload["confidence"] == "unverified"


@pytest.mark.parametrize(
    "question",
    [
        "Как выбрать модель автомобиля?",
        "Как отсортировать месяцы беременности?",
        "Почему не работает join в JavaScript?",
        "Как сверить данные?",
        "Как работать с BI?",
        "Как обновлять витрину?",
        "How to release my mobile app?",
        "How to add a checkpoint to my video game?",
        "How to set a high-water mark in a swimming pool?",
        "What is acceptance in psychology?",
        "How to section an orange?",
        "Как выбрать данную модель автомобиля?",
        "Как подготовить модель машинного обучения на данных?",
        "Как построить модель прогноза погоды по данным?",
        "Как отсортировать периоды беременности по данным?",
        "Почему циклическая модель экономики не работает?",
    ],
)
def test_ambiguous_or_out_of_domain_overlap_abstains(demo_client, question):
    payload = demo_client.post("/api/ask", json={"question": question}).json()

    assert payload["sources"] == []
    assert payload["confidence"] == "unverified"


@pytest.mark.parametrize(
    "question",
    [
        "Покажи официальный мануал PIX BI по RLS",
        "Есть ли в документации PIX BI sort-by-column?",
    ],
)
def test_official_documentation_request_is_not_substituted_with_demo_cases(
    demo_client, question
):
    payload = demo_client.post("/api/ask", json={"question": question}).json()

    assert payload["sources"] == []
    assert payload["confidence"] == "unverified"
    assert "нет документации PIX BI" in payload["answer"]
    assert "не подменяю" in payload["answer"]


@pytest.mark.parametrize(
    "question",
    [
        "Покажи официальную документацию QlikView по Set Analysis",
        "Покажи мануал QlikView по Set Analysis",
    ],
)
def test_qlikview_documentation_request_is_not_mislabeled_as_pix_docs(
    demo_client, question
):
    payload = demo_client.post("/api/ask", json={"question": question}).json()

    assert payload["sources"] == []
    assert "нет документации QlikView" in payload["answer"]
    assert "нет документации PIX BI" not in payload["answer"]


def test_version_scope_is_exact_and_version_agnostic_records_remain_eligible(demo_client):
    question = "PIX BI exact version scope fictional releases"

    scoped = demo_client.post(
        "/api/search", json={"question": question, "max_hits": 10}
    ).json()
    assert "DEMO-DOC-002" in {hit["id"] for hit in scoped["hits"]}

    # Exercise the retriever through /api/ask because SearchRequest deliberately
    # has no version field.
    current = demo_client.post(
        "/api/ask", json={"question": question, "version": "demo-1.0"}
    ).json()
    different = demo_client.post(
        "/api/ask", json={"question": question, "version": "demo-1.01"}
    ).json()
    fixed = demo_client.post(
        "/api/ask", json={"question": question, "version": "demo-1.1"}
    ).json()

    assert any(source["id"] == "DEMO-DOC-002" for source in current["sources"])
    assert any("не использовать как сведения о PIX BI" in note for note in current["version_notes"])
    assert different["sources"] == []
    assert fixed["sources"] == []


def test_dataset_analysis_is_not_misclassified_as_set_analysis():
    from app.query_router import QueryRouter

    plan = QueryRouter().route("dataset analysis")
    assert plan["entity_label"] != "Set Analysis"
    assert plan["intent"] != "translation"


def test_search_exposes_summary_and_related_contract(demo_client):
    payload = demo_client.post(
        "/api/search",
        json={"question": "Как проверить JOIN fan-out и grain витрины?"},
    ).json()

    assert payload["hits"]
    assert payload["hits"][0]["context_summary"]
    assert isinstance(payload["hits"][0]["related"], list)


def test_case_detail_decodes_version_array(demo_client):
    payload = demo_client.get("/api/kb/case/DEMO-DOC-002").json()

    assert payload["affects_versions"] == ["demo-1.0"]


def test_explicit_bi_query_can_reach_new_topic_outside_router_dictionary(demo_client):
    from app.db import get_connection
    from tools.migrate_json_to_db import insert_case

    conn = get_connection()
    try:
        insert_case(conn, {
            "id": "DEMO-EXT-001",
            "title": "Кеш виджета PIX BI",
            "problem": "Кеш виджета устарел.",
            "solution": "Очистить кеш виджета и проверить обновление.",
            "source_type": "synthetic_case",
            "source_category": "synthetic_demo",
            "ref": "sample://DEMO-EXT-001",
            "extra": {
                "synthetic": True,
                "evidence_level": "illustrative",
                "review_status": "synthetic_tested",
            },
        })
        conn.commit()
    finally:
        conn.close()

    payload = demo_client.post(
        "/api/ask", json={"question": "Как очистить кеш виджета PIX BI?"}
    ).json()

    assert payload["sources"][0]["id"] == "DEMO-EXT-001"


@pytest.mark.parametrize(
    "question",
    [
        "Как настроить алерты PIX BI?",
        "Как подключить LDAP PIX BI?",
        "Как включить SSO PIX BI?",
        "Как работает foo bar PIX BI?",
    ],
)
def test_platform_name_alone_cannot_satisfy_unknown_topic_coverage(
    demo_client, question
):
    payload = demo_client.post("/api/ask", json={"question": question}).json()

    assert payload["sources"] == []
    assert payload["confidence"] == "unverified"
