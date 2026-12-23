import pytest

from evaluation.run import CASES, check_answer, scores
from evaluation import retrieval
from finlytics.evidence.policy_document import DOCUMENTS


def test_rank_metrics_count_partial_coverage_and_misses():
    assert retrieval.score(["x", "a", "y", "b"], {"a", "b"}) == {
        "Hit@1": 0, "Recall@3": 0.5, "Precision@3": 1 / 3, "MRR": 0.5,
    }
    assert not any(retrieval.score([], {"a"}).values())
    assert retrieval.score(["a"], {"a"})["Precision@3"] == 1 / 3
    assert retrieval.score(["x", "y", "z", "a"], {"a"})["MRR"] == 0.25


def test_retrieval_baselines_use_component_ranks_without_padding():
    rows = [
        {"evidence_id": "b", "keyword_rank": 1, "vector_rank": 2},
        {"evidence_id": "a", "keyword_rank": 1, "vector_rank": 3},
        {"evidence_id": "c", "keyword_rank": None, "vector_rank": 1},
    ]
    assert retrieval.rankings(rows) == {
        "hybrid": ["b", "a", "c"], "keyword": ["a", "b"], "vector": ["c", "b", "a"],
    }


def test_retrieval_labels_cover_all_documents_and_clauses():
    assert set(retrieval.CASES) == set(DOCUMENTS)
    seen = set()
    for doc, cases in retrieval.CASES.items():
        assert {key for _, labels in cases for key in labels} == set(DOCUMENTS[doc].clauses.values())
        for question, labels in cases:
            assert question not in seen and labels and len(labels) == len(set(labels))
            seen.add(question)


def test_results_and_citations_are_scored_separately():
    results = [
        {"passed": False, "matched_reports": 1, "expected_reports": 2},
        {"passed": True, "matched_reports": 0, "expected_reports": 0, "policy_hit": True},
        {"passed": True, "matched_reports": 0, "expected_reports": 0},
    ]
    metrics = scores(results)
    assert metrics["Task success"]["percent"] == 66.7
    assert metrics["Report exact match"]["percent"] == 50
    assert metrics["Policy citation Hit@1"]["total"] == 1
    assert "Policy citation Hit@1" not in scores(results[:1])


def test_numerical_scoring_accepts_decimal_formatting_but_rejects_wrong_amount():
    case = next(case for case in CASES if case["id"] == "earned-revenue-close")
    start, end = case["period"]
    answer = {
        "status": "answered", "report": case["report"], "dates": {"start": start, "end": end},
        "rows": [{"amount": "292300.00"}],
    }
    job = {"state": "succeeded", "answer": answer}
    check_answer(case, job)
    answer["rows"][0]["amount"] = "292300.01"
    with pytest.raises(AssertionError, match="expected"):
        check_answer(case, job)
