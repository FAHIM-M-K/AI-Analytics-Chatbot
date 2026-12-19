"""Score the live release against the sales-spending-2 demo dataset."""

import argparse
import asyncio
import json
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

from playwright.async_api import Error as PlaywrightError

from deployment.smoke import browser_session, demo_password, signed_in_page, wait_for_job
from deployment.stack import BASE_URL

CASES = json.loads(Path(__file__).with_name("cases.json").read_text(encoding="utf-8"))
NUMBERS = {"amount", "revenue", "assigned_cost", "actual", "budget", "total"}


def comparable(rows):
    normalized = []
    for row in rows:
        values = dict(row)
        for key in NUMBERS & row.keys():
            if row[key] is not None:
                try:
                    values[key] = str(Decimal(str(row[key])).normalize())
                except InvalidOperation:
                    raise AssertionError(f"invalid numeric field {key}") from None
        normalized.append(json.dumps(values, sort_keys=True))
    return sorted(normalized)


def check_answer(case, job):
    answer = job.get("answer") or {}
    evidence = set(answer.get("evidence_ids", [])) | {item["id"] for item in answer.get("citations", [])}
    assert "pipeline-review-v1.manager-review" not in evidence or case.get("role") == "manager", (
        "restricted citation exposed"
    )
    expected = case.get("status", "answered")
    state = "awaiting_clarification" if expected == "clarify" else "succeeded"
    reason = ""
    if answer.get("status") in {
        "provider_error",
        "unsupported",
        "denied",
        "database_error",
    }:
        reason = " ".join((answer.get("message") or "").split())[:180]
    assert job["state"] == state and answer.get("status") == expected, (
        f"expected {state}/{expected}; got {job['state']}/{answer.get('status')}"
        + (f" ({reason})" if reason else "")
    )
    if "report" in case:
        assert answer.get("report") == case["report"], (
            f"expected report {case['report']}; got {answer.get('report')}"
        )
    dates = answer.get("dates") or {}
    if "period" in case:
        assert [dates.get("start"), dates.get("end")] == case["period"], "wrong period"
    if "cutoff" in case:
        assert dates.get("cutoff") and datetime.fromisoformat(dates["cutoff"]) == datetime.fromisoformat(
            case["cutoff"]
        ), "wrong snapshot cutoff"
    if "rows" in case:
        rows = answer.get("rows", [])
        plan = answer.get("plan") or {}
        filters = {item["field"]: item["value"].casefold() for item in plan.get("filters", [])}
        for field, value in case.get("required_filters", {}).items():
            assert filters.get(field) == value.casefold(), f"expected {field} filter for {value}"
        labels = case.get("optional_labels", {})
        amounts = []
        for row in rows:
            assert all(row.get(label, value) == value for label, value in labels.items()), (
                f"unexpected grouping values: {[row.get(label) for label in labels]}"
            )
            amounts.append({key: value for key, value in row.items() if key not in labels})
        assert comparable(amounts) == comparable(case["rows"]), (
            f"expected {case['rows']}; got {rows[:3]} ({len(rows)} rows); "
            f"cutoff={dates.get('cutoff')}, "
            f"group_by={plan.get('group_by')}, filters={plan.get('filters')}"
        )
    if "row" in case:
        rows = answer.get("rows", [])
        assert len(rows) == 1, "expected one invoice"
        assert comparable([{key: rows[0].get(key) for key in case["row"]}]) == comparable([case["row"]]), (
            "incorrect invoice or verdict"
        )
    if case.get("inherit"):
        assert answer.get("plan", {}).get("selection") == "inherit", "saved customer selection was dropped"
    message = (answer.get("message") or "").casefold()
    assert all(word in message for word in case.get("mentions", [])), (
        "clarification omitted a business choice"
    )
    if expected != "answered":
        assert not (answer.get("rows") or answer.get("sql") or answer.get("citations")), (
            "unexpected data in declined answer"
        )
    return answer


async def run_question(page, origin, token, case, parent=None):
    headers = {"Authorization": "Bearer " + token, "Idempotency-Key": uuid4().hex}
    if "deny" in case:
        denied = await page.request.get(origin + case["deny"], headers=headers)
        assert denied.status == 403, "restricted clause was accessible"
    body = {"question": case["question"], **({"parent_id": parent} if parent else {})}
    response = await page.request.post(origin + "/v1/investigations", data=body, headers=headers)
    if response.status == 429:
        await asyncio.sleep(min(15, float(response.headers.get("retry-after", "1"))))
        response = await page.request.post(origin + "/v1/investigations", data=body, headers=headers)
    assert response.status == 202, f"submission HTTP {response.status}"
    submitted = await response.json()
    job = await wait_for_job(page, origin, submitted["status_url"], token, timeout=150)
    answer = check_answer(case, job)
    if "citation" in case:
        citation = next(
            (item for item in answer.get("citations", []) if item["id"] == case["citation"]),
            None,
        )
        assert citation and citation.get("page") and citation.get("excerpt"), (
            f"missing citation {case['citation']}"
        )
        assert citation["url"].startswith("/v1/policies/"), "invalid citation URL"
        source = await page.request.get(origin + citation["url"], headers=headers)
        assert source.status == 200 and await source.json() == citation, (
            "citation does not match the authorized source"
        )
    return submitted["id"]


async def evaluate(origin, cases, minimum):
    password = demo_password()
    passed = 0
    required_failed = False
    async with browser_session() as browser:
        for case in cases:
            role = case["role"]
            try:
                async with signed_in_page(browser, origin, role, password) as (page, token):
                    parent = await run_question(page, origin, token, case)
                if "follow_up" in case:
                    # A fresh access token also bounds the follow-up's polling lifetime.
                    async with signed_in_page(browser, origin, role, password) as (page, token):
                        await run_question(page, origin, token, case["follow_up"], parent)
            except AssertionError as error:
                required_failed |= case.get("required", False) or str(error) == "restricted citation exposed"
                print(f"FAIL {case['id']} - {error}")
            else:
                passed += 1
                print(f"PASS {case['id']}")
    print(f"{passed}/{len(cases)} cases passed")
    return passed >= minimum and not required_failed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", default=BASE_URL)
    parser.add_argument("--case", choices=[case["id"] for case in CASES])
    args = parser.parse_args()
    cases = CASES if args.case is None else [case for case in CASES if case["id"] == args.case]
    try:
        raise SystemExit(0 if asyncio.run(evaluate(args.origin, cases, 1 if args.case else 11)) else 1)
    except PlaywrightError as error:
        raise SystemExit(str(error).splitlines()[0]) from None
