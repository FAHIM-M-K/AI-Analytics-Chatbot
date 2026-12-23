"""Verify browser login, SQL-backed results, history, follow-ups and access."""

import argparse
import asyncio
import os
from contextlib import asynccontextmanager
from time import monotonic
from uuid import uuid4

from dotenv import dotenv_values
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright, expect

from deployment.stack import BASE_URL, RELEASE_ENV, run_compose, wait_for_gateway

QUESTIONS = {
    "finance": "What was total earned revenue in November 2026?",
    "engineering": "What was total posted Engineering vendor spend in November 2026?",
}
REPORTS = {"finance": "earned_revenue", "engineering": "posted_spend"}


async def sign_in(page, origin, username, password):
    async with page.expect_response(
        lambda response: response.url == origin + "/v1/auth/config"
    ) as config_response:
        home = await page.goto(origin)
        assert home is not None and home.ok, f"Gateway home returned {home.status if home else 'no response'}"
    config = await config_response.value
    assert config.ok, f"Gateway auth configuration returned HTTP {config.status}"
    await page.get_by_role("button", name="Sign in", exact=True).click()
    await page.locator("#username").fill(username)
    await page.locator("#password").fill(password)
    async with page.expect_response(lambda r: r.url.endswith("/protocol/openid-connect/token")) as response:
        await page.locator("#kc-login").click()
    token_reply = await response.value
    assert token_reply.ok, f"Keycloak token exchange returned {token_reply.status}"
    await expect(page.get_by_role("button", name="Sign out")).to_be_visible()
    return (await token_reply.json())["access_token"]


@asynccontextmanager
async def signed_in_page(browser, origin, username, password):
    page = await browser.new_page()
    try:
        yield page, await sign_in(page, origin, username, password)
    finally:
        await page.context.close()


async def run_investigation(page, question, button="Run investigation"):
    await page.locator("#question").fill(question)
    async with page.expect_response(
        lambda response: (
            response.request.method == "POST" and response.url.split("?")[0].endswith("/v1/investigations")
        )
    ) as response:
        await page.get_by_role("button", name=button, exact=True).click()
    created = await response.value
    assert created.status == 202, await created.text()
    return (await created.json())["status_url"]


async def wait_for_job(page, origin, path, token, *, timeout=60):
    headers = {"Authorization": "Bearer " + token}
    clock = asyncio.get_running_loop().time
    deadline = clock() + timeout
    while clock() < deadline:
        response = await page.request.get(origin + path, headers=headers, max_retries=2)
        assert response.ok, await response.text()
        job = await response.json()
        if job["state"] not in ("running", "queued"):
            return job
        await asyncio.sleep(0.5)
    raise AssertionError(f"Investigation did not complete within {timeout} seconds")


async def wait_for_answer(page, origin, path, token):
    job = await wait_for_job(page, origin, path, token, timeout=150)
    assert job["state"] == "succeeded" and job["answer"]["status"] == "answered", job
    return job["answer"]


async def concurrent_reports(page, origin, token):
    """Exercise queue admission and duplicate delivery without using the model."""
    question = "Show Engineering hosting budget variance for November 2026."
    keys = [uuid4().hex for _ in range(3)]

    async def submit(key):
        response = await page.request.post(
            origin + "/v1/investigations", data={"question": question},
            headers={"Authorization": "Bearer " + token, "Idempotency-Key": key},
        )
        assert response.status == 202, f"Concurrent submission HTTP {response.status}"
        return (await response.json())["status_url"]

    started = monotonic()
    paths = await asyncio.gather(*(submit(key) for key in [*keys, keys[0]]))
    assert paths[0] == paths[-1] and len(set(paths)) == 3, "Incorrect idempotency handling"
    accepted = monotonic() - started
    answers = await asyncio.gather(*(wait_for_answer(page, origin, path, token) for path in paths[:3]))
    for answer in answers:
        assert answer["report"] == "budget_variance"
        assert answer["rows"] and answer["rows"] == answers[0]["rows"]
        assert "vendor-spend-close-v1.budgets" in answer["evidence_ids"]
    print(f"4 concurrent submissions accepted in {accepted:.2f}s, including 1 duplicate. "
          f"3 matching reports completed in {monotonic() - started:.2f}s total.")


async def smoke(browser, origin, password, mode, restart_project=None):
    saved = {}
    for role, question in QUESTIONS.items():
        async with signed_in_page(browser, origin, role, password) as (page, token):
            headers = {"Authorization": "Bearer " + token}
            report = REPORTS[role]
            path = await run_investigation(page, question)
            answer = await wait_for_answer(page, origin, path, token)
            saved[role] = (path, answer)
            assert answer["report"] == report
            assert answer["rows"] and answer["evidence_ids"] and answer["sql"]
            assert set(answer["rows"][0]) == {"amount"}
            plan = {
                "kind": "query",
                "metric": report,
                "start": "2026-11-01",
                "end": "2026-12-01",
                "filters": [{"field": "department", "value": "Engineering"}] if role == "engineering" else [],
            }
            expected = await page.request.post(origin + "/v1/reports/query", data=plan, headers=headers)
            assert expected.ok, await expected.text()
            assert answer["rows"] == (await expected.json())["rows"]
            await expect(page.get_by_text("Results", exact=True)).to_be_visible(timeout=15000)
            await page.get_by_text("Calculation and evidence", exact=True).click()
            await expect(page.get_by_text(answer["evidence_ids"][0], exact=True)).to_be_visible()
            await page.reload()
            await expect(page.get_by_text("Results", exact=True)).to_be_visible(timeout=15000)
            if role == "engineering":
                for document_id, status in (
                    ("hosting-variance", 200),
                    ("pipeline-review", 403),
                ):
                    document = await page.request.get(origin + "/v1/policies/" + document_id, headers=headers)
                    assert document.status == status
                    if document.ok:
                        assert (await document.body()).startswith(b"%PDF")
                denied = await page.request.get(origin + saved["finance"][0], headers=headers)
                assert denied.status == 404
                denied = await page.request.post(
                    origin + "/v1/reports/query",
                    data={**plan, "metric": "earned_revenue", "filters": []},
                    headers=headers,
                )
                assert denied.status == 422
                if mode == "live":
                    policy = await run_investigation(
                        page,
                        "Under the Engineering hosting cost variance procedure, "
                        "when can we compare implied unit rates across months?",
                        "Run follow-up",
                    )
                    answer = await wait_for_answer(page, origin, policy, token)
                    assert "hosting-variance-v1.rate-and-usage" in answer["evidence_ids"]
                    source = page.locator("details").filter(
                        has=page.get_by_text("hosting-variance-v1.rate-and-usage", exact=True)
                    )
                    await source.locator("summary").click()
                    await source.get_by_role(
                        "button", name="hosting-variance-v1.rate-and-usage", exact=True
                    ).click()
                    await expect(source.get_by_role("status")).to_contain_text("Page 1")
            if role == "finance" and mode == "controlled":
                follow = await run_investigation(page, question, "Run follow-up")
                await wait_for_answer(page, origin, follow, token)
            print(f"{role}: answered with evidence; saved result reopened")
    if restart_project:
        run_compose(restart_project, "restart", "--no-deps", "api", "worker")
        await asyncio.to_thread(wait_for_gateway, origin)
        for role, (path, expected) in saved.items():
            async with signed_in_page(browser, origin, role, password) as (page, token):
                assert await wait_for_answer(page, origin, path, token) == expected, (
                    f"{role}: the original saved answer changed after restart"
                )
        print("API and worker restarted; both original saved answers reopened")
    async with signed_in_page(browser, origin, "finance", password) as (page, token):
        await concurrent_reports(page, origin, token)


@asynccontextmanager
async def browser_session():
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel=os.getenv("BROWSER_CHANNEL") or None)
        try:
            yield browser
        finally:
            await browser.close()


def demo_password():
    return os.getenv("RELEASE_DEMO_PASSWORD") or dotenv_values(RELEASE_ENV)["RELEASE_DEMO_PASSWORD"]


async def main(args):
    async with browser_session() as browser:
        await smoke(browser, args.origin, demo_password(), args.mode, args.restart_project)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Smoke verification requires assertions. Run Python without -O.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", default=BASE_URL)
    parser.add_argument("--mode", choices=("controlled", "live"), default="controlled")
    parser.add_argument(
        "--restart-project",
        help="Restart this Compose project's API and worker and recheck the same saved answers",
    )
    try:
        asyncio.run(main(parser.parse_args()))
    except PlaywrightError as error:
        # Playwright's call log can include the Authorization header.
        raise SystemExit(str(error).splitlines()[0]) from None
