from app.query_router import QueryRouter


def test_router_classifies_translation_and_entity():
    plan = QueryRouter().route("Как перенести Set Analysis из QlikView?")

    assert plan["intent"] == "translation"
    assert plan["entity_label"] == "Set Analysis"
    assert plan["primary_order"][0] == "community_recipe"


def test_router_prefers_documentation_when_requested():
    plan = QueryRouter().route("Что сказано в документации про фильтр?")

    assert plan["intent"] == "definition"
    assert plan["prefer"] == "docs"
    assert plan["primary_order"][0] == "pixbi_documentation"


def test_router_exposes_retrieval_policy_without_personas():
    plan = QueryRouter().route("Почему JOIN создаёт дубли на витрине?")

    assert "experts" not in plan
    assert plan["boost_terms"]
    assert "BM25" in plan["rationale"]


def test_router_handles_source_meta_question():
    plan = QueryRouter().route("Какие источники знаний использовал ответ?")

    assert plan["intent"] == "sources"


def test_router_abstains_on_unknown_dashboard_lineage():
    plan = QueryRouter().route(
        "Какие источники использованы при построении BI-дашборда?"
    )

    assert plan["intent"] == "lineage"
    assert plan["abstain"] is True
    assert plan["domain_anchored"] is True
    assert plan["primary_order"] == []
