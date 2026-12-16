"""Representative matching (services/ai/representative_matching.py + services/representative_service.py).

Runs on the deterministic heuristic path: conftest blanks ANTHROPIC_API_KEY, so
`claude_client.is_available()` is False. Weights under test: territory 0.4 (region 0.2), product
category 0.3, language 0.15 (0.075 when the lead states none), workload 0.15 x (1 - workload/20).

The orchestrator's no-match routing (Unassigned Queue activity + manager notification) is covered
end to end in test_orchestrator.py; this file covers the scoring and the assignment decision.
"""
import json

import pytest

from app.models.ai_decision import AIDecisionLog
from app.models.representative import Representative
from app.services.ai.representative_matching import (
    MAX_WORKLOAD_FOR_SCORE,
    _score_candidate,
    recommend_representative,
)
from app.services.representative_service import (
    MATCH_CONFIDENCE_THRESHOLD,
    assign_representative,
    load_representative_csv,
)


def rep(code="R1", **kw) -> Representative:
    fields = dict(name=code, territory="Doha", region="", product_category="Paper Products",
                  language="English", workload=0, active=True)
    fields.update(kw)
    return Representative(representative_code=code, **fields)


def add(db, *reps):
    db.add_all(reps)
    db.commit()
    return reps


# --- scoring ----------------------------------------------------------------------------------


def test_perfect_match_with_no_workload_scores_one():
    assert _score_candidate(rep(), "Doha", "Paper", "English") == 1.0


def test_territory_product_and_language_each_contribute_their_weight():
    base = rep(territory="Elsewhere", product_category="Other", language="Arabic", workload=20)
    assert _score_candidate(base, "Doha", "Paper", "English") == 0.0
    assert _score_candidate(rep(territory="Doha", product_category="Other", language="Arabic", workload=20),
                            "Doha", "Paper", "English") == 0.4
    assert _score_candidate(rep(territory="Elsewhere", product_category="Paper Products", language="Arabic",
                                workload=20), "Doha", "Paper", "English") == 0.3
    assert _score_candidate(rep(territory="Elsewhere", product_category="Other", language="English",
                                workload=20), "Doha", "Paper", "English") == 0.15


def test_matching_is_case_insensitive_and_product_is_a_substring_match():
    r = rep(territory="DOHA", product_category="Paper Products", workload=20)
    assert _score_candidate(r, "doha", "paper", "") == pytest.approx(0.4 + 0.3 + 0.075)


def test_region_match_earns_half_the_territory_weight():
    r = rep(territory="Al Rayyan", region="Doha", product_category="Other", language="Arabic", workload=20)
    assert _score_candidate(r, "Doha", "Paper", "English") == pytest.approx(0.2)


def test_language_mismatch_scores_nothing_but_unstated_language_earns_half_credit():
    r = rep(language="Arabic", workload=20, territory="Elsewhere", product_category="Other")
    assert _score_candidate(r, "Doha", "Paper", "English") == 0.0
    assert _score_candidate(r, "Doha", "Paper", "") == 0.075


@pytest.mark.parametrize(
    "workload, expected",
    [(0, 0.15), (10, 0.075), (MAX_WORKLOAD_FOR_SCORE, 0.0), (MAX_WORKLOAD_FOR_SCORE * 3, 0.0)],
)
def test_workload_penalty_scales_linearly_and_never_goes_negative(workload, expected):
    r = rep(territory="Elsewhere", product_category="Other", language="Arabic", workload=workload)
    assert _score_candidate(r, "Doha", "Paper", "English") == pytest.approx(expected)


def test_blank_lead_fields_never_match_a_blank_rep_field():
    r = rep(territory="", region="", product_category="", language="Arabic", workload=20)
    assert _score_candidate(r, "", "", "English") == 0.0


# --- ranking ----------------------------------------------------------------------------------


def test_territory_and_product_match_outranks_a_partial_match(db):
    add(db,
        rep("FULL", territory="Doha", product_category="Paper Products"),
        rep("TERR", territory="Doha", product_category="Cement"),
        rep("NONE", territory="Dubai", product_category="Cement"))
    codes = [c["representative_code"] for c in recommend_representative(db, "Doha", "Paper", "English")["candidates"]]
    assert codes == ["FULL", "TERR", "NONE"]


def test_lower_workload_wins_between_otherwise_identical_reps(db):
    add(db, rep("BUSY", workload=15), rep("FREE", workload=2), rep("MID", workload=8))
    codes = [c["representative_code"] for c in recommend_representative(db, "Doha", "Paper", "English")["candidates"]]
    assert codes == ["FREE", "MID", "BUSY"]


def test_language_preference_breaks_a_tie_between_equal_reps(db):
    add(db, rep("EN", language="English"), rep("AR", language="Arabic"))
    top = recommend_representative(db, "Doha", "Paper", "Arabic")["candidates"][0]
    assert top["representative_code"] == "AR"


def test_a_better_territory_fit_beats_a_lighter_workload(db):
    add(db, rep("LOCAL", territory="Doha", workload=18), rep("FAR", territory="Dubai", workload=0))
    top = recommend_representative(db, "Doha", "Paper", "English")["candidates"][0]
    assert top["representative_code"] == "LOCAL"


def test_only_the_top_three_active_reps_are_returned(db):
    add(db, *(rep(f"R{i}", workload=i) for i in range(5)), rep("OFF", active=False, workload=0))
    result = recommend_representative(db, "Doha", "Paper", "English")["candidates"]
    assert len(result) == 3
    assert "OFF" not in {c["representative_code"] for c in result}
    confidences = [c["confidence"] for c in result]
    assert confidences == sorted(confidences, reverse=True)


def test_no_reps_means_no_candidates(db):
    assert recommend_representative(db, "Doha", "Paper", "English") == {"candidates": []}


# --- the assign / unassigned decision ---------------------------------------------------------


def test_best_rep_is_assigned_and_their_workload_goes_up_by_one(db):
    (r,) = add(db, rep("R1", workload=3))
    out = assign_representative(db, "Doha", "Paper", "", lead_id="L-1")
    assert out["assigned"] is True
    assert out["representative"].id == r.id
    assert out["confidence"] >= MATCH_CONFIDENCE_THRESHOLD
    db.refresh(r)
    assert r.workload == 4


def test_repeated_assignment_keeps_workloads_balanced(db):
    a, b = add(db, rep("A", workload=0), rep("B", workload=1))
    for i in range(4):
        assert assign_representative(db, "Doha", "Paper", "English", f"L-{i}")["assigned"]
    db.refresh(a)
    db.refresh(b)
    assert (a.workload, b.workload) == (3, 2)


def test_below_threshold_confidence_is_unassigned_and_leaves_workload_alone(db):
    (r,) = add(db, rep("FAR", territory="Dubai", product_category="Cement", workload=20))
    out = assign_representative(db, "Doha", "Paper", "", lead_id="L-1")
    assert out == {"assigned": False, "representative": None, "confidence": 0.0}
    db.refresh(r)
    assert r.workload == 20


def test_a_territory_only_match_is_enough_to_assign(db):
    add(db, rep("T", territory="Doha", product_category="Cement", workload=20))
    assert assign_representative(db, "Doha", "Paper", "", "L-1")["assigned"] is True


def test_a_product_only_match_with_a_free_rep_is_enough_to_assign(db):
    add(db, rep("P", territory="Dubai", product_category="Paper Products", workload=0))
    assert assign_representative(db, "Doha", "Paper", "", "L-1")["assigned"] is True


def test_a_free_rep_who_matches_nothing_is_not_assigned(db):
    # 0.075 (no stated language) + 0.15 (idle) = 0.225, under the 0.35 threshold
    add(db, rep("IDLE", territory="Dubai", product_category="Cement", workload=0))
    assert assign_representative(db, "Doha", "Paper", "", "L-1")["assigned"] is False


def test_inactive_reps_are_never_assigned(db):
    add(db, rep("OFF", active=False))
    assert assign_representative(db, "Doha", "Paper", "", "L-1")["assigned"] is False


def test_empty_roster_is_unassigned(db):
    assert assign_representative(db, "Doha", "Paper", "", "L-1")["assigned"] is False


# --- governance -------------------------------------------------------------------------------


def test_every_recommendation_is_logged_with_the_heuristic_model_and_top_confidence(db):
    add(db, rep("R1"))
    result = recommend_representative(db, "Doha", "Paper", "English", lead_id="L-9")
    row = db.query(AIDecisionLog).filter_by(skill="representative_matching").one()
    assert row.lead_id == "L-9"
    assert row.model_version == "heuristic-fallback"
    assert row.used_llm is False
    assert row.confidence == result["candidates"][0]["confidence"]
    assert json.loads(row.output_json)["candidates"][0]["representative_code"] == "R1"


# --- roster CSV feeds the matcher -------------------------------------------------------------

CSV_HEADER = "RepresentativeID,RepresentativeName,Territory,Region,ProductCategory,Language,ManagerPhone,Workload,ActiveFlag\n"


def test_csv_roster_loads_and_is_matchable(db):
    mapping = load_representative_csv(
        db,
        CSV_HEADER
        + "R-1,Aisha,Doha,Qatar,Paper Products,Arabic,+97444001001,2,true\n"
        + "R-2,Bilal,Dubai,UAE,Cement,English,+97144001001,0,false\n",
        "roster.csv", "admin",
    )
    assert (mapping.row_count, mapping.valid_rows, mapping.invalid_rows) == (2, 2, 0)
    out = assign_representative(db, "Doha", "Paper", "Arabic", "L-1")
    assert out["assigned"] and out["representative"].name == "Aisha"


def test_csv_missing_required_columns_loads_nothing(db):
    mapping = load_representative_csv(db, "RepresentativeID,RepresentativeName\nR-1,Aisha\n", "bad.csv", "admin")
    assert mapping.valid_rows == 0
    assert "Missing required columns" in mapping.errors
    assert db.query(Representative).count() == 0
