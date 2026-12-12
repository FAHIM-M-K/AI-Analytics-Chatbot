"""Verify browser login, SQL-backed results, history, follow-ups and access."""
import argparse
import asyncio
import json
import os
from pathlib import Path
from uuid import uuid4

from dotenv import dotenv_values
from playwright.async_api import Error as PlaywrightError, async_playwright, expect

from deployment.stack import BASE_URL, RELEASE_ENV

QUESTIONS = {
    "finance": (
        "Can I see the overages by account? Include the number of sends over the limit "
        "and the amounts we billed and collected, in cents."
    ),
    "product": "How many new accounts activated in the sandbox? Show the eligible and activated counts by plan.",
    "payments": (
        "For each invoice that was unpaid at month-end, show the original balance, what we recovered, "
        "what is still outstanding, and the latest payment outcome. Use cents for the amounts."
    ),
}
WINDOW = "Use October 2026 through November 9 inclusive UTC."
REPORTS = {"finance": "overages", "product": "activation", "payments": "recovery"}
EXPECTED_COLUMNS = {
    "finance": {"account_id", "excess_units", "billed_cents", "collected_cents"},
    "product": {"plan_name", "eligible", "activated"},
    "payments": {"invoice_id", "original_cents", "recovered_cents", "remaining_cents", "latest_outcome"},
}


async def sign_in(page, origin, username, password):
    async with page.expect_response(lambda response: response.url == origin + "/v1/auth/config") as config_response:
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


async def run_investigation(page, question, button="Run investigation"):
    await page.locator("#question").fill(question)
    async with page.expect_response(
        lambda response: response.request.method == "POST"
        and response.url.split("?")[0].endswith("/v1/investigations")
    ) as response:
        await page.get_by_role("button", name=button, exact=True).click()
    created = await response.value
    assert created.status == 202, await created.text()
    return (await created.json())["status_url"]


async def wait_for_answer(page, origin, path, token):
    headers = {"Authorization": "Bearer " + token}
    for _ in range(120):
        response = await page.request.get(origin + path, headers=headers, max_retries=2)
        assert response.ok, await response.text()
        job = await response.json()
        if job["state"] not in ("running", "queued"):
            assert job["state"] == "succeeded" and job["answer"]["status"] == "answered", job
            return job["answer"]
        await asyncio.sleep(0.5)
    raise AssertionError("Investigation did not complete before the smoke deadline")


async def smoke(browser, origin, password, mode):
    result_paths = {}
    for role, question in QUESTIONS.items():
        page = await browser.new_page()
        try:
            token = await sign_in(page, origin, role, password)
            headers = {"Authorization": "Bearer " + token}
            report = REPORTS[role]
            window = "Use October 2026 through November 1 inclusive UTC." if role == "payments" else WINDOW
            path = await run_investigation(page, question + " " + window)
            answer = await wait_for_answer(page, origin, path, token)
            assert answer["report"] == report
            assert answer["rows"] and answer["evidence_ids"] and answer["sql"]
            assert set(answer["rows"][0]) == EXPECTED_COLUMNS[role]
            expected = await page.request.get(origin + "/v1/reports/" + report, params=answer["dates"], headers=headers)
            assert expected.ok, await expected.text()
            columns = sorted(EXPECTED_COLUMNS[role])
            def normalized(items):
                return sorted((tuple(row[name] for name in columns) for row in items), key=str)
            assert normalized(answer["rows"]) == normalized((await expected.json())["rows"])
            await expect(page.get_by_role("heading", name="Results")).to_be_visible(timeout=15000)
            await page.get_by_text("Calculation and evidence", exact=True).click()
            await expect(page.get_by_text(answer["evidence_ids"][0], exact=True)).to_be_visible()
            await page.reload()
            await expect(page.get_by_role("heading", name="Results")).to_be_visible(timeout=15000)
            if role == "product":
                denied = await page.request.get(origin + result_paths["finance"], headers=headers)
                assert denied.status == 404
                denied = await page.request.get(
                    origin + "/v1/reports/recovery",
                    params={"start":"2026-10-01T00:00:00Z","close":"2026-11-01T00:00:00Z","cutoff":"2026-11-10T00:00:00Z"},
                    headers=headers,
                )
                assert denied.status == 403
            if role == "payments":
                refreshed = await page.request.post(
                    origin + "/v1/investigations",
                    headers={**headers, "Idempotency-Key": str(uuid4())},
                    data={"question": "Refresh with a later cutoff", "parent_id": path.rsplit("/", 1)[1],
                          "refresh_cutoff":"2026-12-01T00:00:00Z"},
                )
                assert refreshed.status == 202, await refreshed.text()
                later = await wait_for_answer(page, origin, (await refreshed.json())["status_url"], token)
                assert sum(row["recovered_cents"] for row in later["rows"]) > sum(row["recovered_cents"] for row in answer["rows"])
            if role == "finance" and mode == "controlled":
                follow = await run_investigation(page, "Show the same accounts again.", "Run follow-up")
                await wait_for_answer(page, origin, follow, token)
                await page.get_by_role("button", name="New Chat").click()
                await run_investigation(page, "Clarify this overage question.")
                await expect(page.get_by_text("Which month should I use?")).to_be_visible(timeout=15000)
                await page.locator("#question").fill("Use October 2026.")
                await page.get_by_role("button", name="Send clarification").click()
                await expect(page.get_by_role("heading", name="Results")).to_be_visible(timeout=15000)
            result_paths[role] = path
            print(f"{role}: answered with evidence; saved result reopened")
        finally:
            await page.context.close()


async def main(args):
    settings = dotenv_values(RELEASE_ENV)
    password = os.getenv("RELEASE_DEMO_PASSWORD") or settings["RELEASE_DEMO_PASSWORD"]
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel=os.getenv("BROWSER_CHANNEL") or None)
        try:
            if args.tokens:
                tokens = {}
                for role in QUESTIONS:
                    page = await browser.new_page()
                    tokens[role] = await sign_in(page, args.origin, role, password)
                    await page.context.close()
                args.tokens.write_text(json.dumps(tokens), encoding="utf-8")
                print("Saved short-lived benchmark tokens")
            else:
                await smoke(browser, args.origin, password, args.mode)
        finally:
            await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", default=BASE_URL)
    parser.add_argument("--mode", choices=("controlled", "live"), default="controlled")
    parser.add_argument("--tokens", type=Path, help="Write short-lived tokens to a private local path")
    try:
        asyncio.run(main(parser.parse_args()))
    except PlaywrightError as error:
        # Playwright's call log can include the Authorization header.
        raise SystemExit(str(error).splitlines()[0]) from None
