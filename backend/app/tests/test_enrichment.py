"""Lead enrichment (services/ai/enrichment.py) — keyword classification, scoring and governance logging.

Everything runs on the deterministic heuristic path: conftest blanks ANTHROPIC_API_KEY, so
`claude_client.is_available()` is False. Territory is not inferred by this service (the orchestrator
copies it from the matched representative), so it is deliberately not asserted here.
"""
import json

import pytest

from app.models.ai_decision import AIDecisionLog
from app.services.ai import enrichment
from app.services.ai.enrichment import _classify_product, enrich_lead


@pytest.mark.parametrize(
    "product, industry, category",
    [
        ("Tissue Paper", "FMCG / Hygiene", "Paper Products"),
        ("Cement", "Construction", "Building Materials"),
        ("Steel Rebar", "Construction", "Building Materials"),
        ("SaaS subscription", "Technology", "Software"),
        ("Office Chair", "Furniture", "Office Furniture"),
        ("Basmati Rice", "Food & Beverage", "Consumables"),
        ("Cleaning Detergent", "Industrial", "Chemicals"),
    ],
)
def test_product_keywords_map_to_industry_and_category(product, industry, category):
    got_industry, got_category, unit_value = _classify_product(product)
    assert (got_industry, got_category) == (industry, category)
    assert unit_value > 0


def test_classification_is_case_insensitive():
    assert _classify_product("CEMENT")[1] == "Building Materials"


@pytest.mark.parametrize("product", ["Unobtainium", "", None])
def test_unknown_or_missing_product_uses_defaults(product):
    assert _classify_product(product) == (
        enrichment.DEFAULT_INDUSTRY,
        enrichment.DEFAULT_CATEGORY,
        enrichment.DEFAULT_UNIT_VALUE,
    )


def test_known_lead_scores_exactly(db):
    out = enrich_lead(db, {"product": "Cement", "quantity": 100}, log=False)
    assert out["deal_size_estimate"] == 35000  # 350 x 100
    assert out["buying_probability"] == 80.0  # 40 + 1.0 completeness x 40
    assert out["lead_score"] == 78.0  # 80 x 0.6 + 30 (deal-size bonus cap)
    assert out["risk_score"] == 22.0
    assert out["priority"] == "Critical"
    assert out["customer_type"] == "New"
    assert out["confidence"] == 1.0


def test_missing_quantity_counts_as_one_unit(db):
    out = enrich_lead(db, {"product": "Cement"}, log=False)
    assert out["deal_size_estimate"] == 350


def test_existing_customer_raises_probability_and_score(db):
    fields = {"product": "Cement", "quantity": 1}
    new = enrich_lead(db, fields, is_existing_customer=False, log=False)
    existing = enrich_lead(db, fields, is_existing_customer=True, log=False)
    assert existing["customer_type"] == "Existing"
    assert existing["buying_probability"] == new["buying_probability"] + 15
    assert existing["lead_score"] > new["lead_score"]


def test_missing_fields_lower_confidence_but_not_below_floor(db):
    some = enrich_lead(db, {"product": "Cement", "missing_fields": ["phone", "email"]}, log=False)
    assert some["confidence"] == 0.7  # 1.0 - 2 x 0.15
    many = enrich_lead(db, {"product": "Cement", "missing_fields": list("abcdefgh")}, log=False)
    assert many["confidence"] == 0.2


@pytest.mark.parametrize(
    "fields, existing",
    [
        ({"product": "Cement", "quantity": 100000}, True),
        ({"product": "Cement", "quantity": 100000, "missing_fields": list("abcdefgh")}, False),
        ({"product": "x", "quantity": 1, "missing_fields": list("abcdefgh")}, False),
        ({}, False),
    ],
)
def test_scores_stay_in_range(db, fields, existing):
    out = enrich_lead(db, fields, is_existing_customer=existing, log=False)
    assert 0 <= out["lead_score"] <= 100
    assert 0 <= out["buying_probability"] <= 100
    assert out["risk_score"] >= 5
    assert out["priority"] in {"Critical", "High", "Medium", "Low"}


def test_weak_lead_is_low_priority(db):
    out = enrich_lead(db, {"product": "x", "quantity": 1, "missing_fields": list("abcdefgh")}, log=False)
    assert out["priority"] == "Low"


def test_overrides_replace_heuristics_but_score_is_still_derived(db):
    out = enrich_lead(
        db,
        {"product": "Cement", "quantity": 100},
        overrides={"deal_size_estimate": 1000, "industry": "Oil & Gas", "product_category": "Fuel", "buying_probability": 90},
        log=False,
    )
    assert out["deal_size_estimate"] == 1000
    assert out["industry"] == "Oil & Gas"
    assert out["product_category"] == "Fuel"
    assert out["buying_probability"] == 90.0
    assert out["lead_score"] == round(90 * 0.6 + 10, 1)


def test_decision_is_logged_with_confidence_and_model(db):
    out = enrich_lead(db, {"product": "Cement", "quantity": 100}, lead_id="L-1")
    row = db.query(AIDecisionLog).one()
    assert row.skill == "enrichment"
    assert row.lead_id == "L-1"
    assert row.model_version == "heuristic-fallback"
    assert row.used_llm is False
    assert row.confidence == out["confidence"]
    assert json.loads(row.output_json)["lead_score"] == out["lead_score"]


def test_log_false_writes_nothing(db):
    enrich_lead(db, {"product": "Cement"}, log=False)
    assert db.query(AIDecisionLog).count() == 0


def test_llm_failure_falls_back_to_heuristic(db, monkeypatch):
    monkeypatch.setattr(enrichment.claude_client, "is_available", lambda: True)

    def boom(*a, **k):
        raise RuntimeError("api down")

    monkeypatch.setattr(enrichment.claude_client, "complete_json", boom)
    out = enrich_lead(db, {"product": "Cement", "quantity": 100})
    assert out["deal_size_estimate"] == 35000
    row = db.query(AIDecisionLog).one()
    assert row.used_llm is False
    assert row.model_version == "heuristic-fallback"


def test_allow_llm_false_skips_the_model(db, monkeypatch):
    monkeypatch.setattr(enrichment.claude_client, "is_available", lambda: True)
    monkeypatch.setattr(
        enrichment.claude_client, "complete_json", lambda *a, **k: pytest.fail("LLM must not be called")
    )
    out = enrich_lead(db, {"product": "Cement"}, allow_llm=False, log=False)
    assert out["industry"] == "Construction"
