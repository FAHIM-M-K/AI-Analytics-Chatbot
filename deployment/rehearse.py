"""Rehearse worker recovery or verify image rollback and the live release."""
import argparse
import asyncio
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID

from dotenv import dotenv_values
from playwright.async_api import Error as PlaywrightError, async_playwright

from deployment.stack import BASE_URL, COMPOSE, RELEASE_COMPOSE, RELEASE_ENV, database, wait_for_gateway
from deployment.smoke import QUESTIONS, WINDOW, run_investigation, sign_in, wait_for_answer


async def compose(*args, delay):
    await asyncio.to_thread(subprocess.run, COMPOSE + list(args), check=True,
                            env={**os.environ, "MODEL_DELAY_SECONDS": str(delay)})


async def main():
    await compose("up", "-d", "--wait", "--no-build", "--scale", "worker=1", "model-stub", "worker", delay=8)
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel=os.getenv("BROWSER_CHANNEL") or None)
            try:
                page = await browser.new_page()
                password = dotenv_values(RELEASE_ENV)["RELEASE_DEMO_PASSWORD"]
                token = await sign_in(page, BASE_URL, "finance", password)
                path = await run_investigation(page, QUESTIONS["finance"] + " " + WINDOW)
                headers = {"Authorization": "Bearer " + token}
                for _ in range(60):
                    response = await page.request.get(BASE_URL + path, headers=headers)
                    assert response.ok, await response.text()
                    state = (await response.json())["state"]
                    if state == "running":
                        break
                    assert state == "queued", state
                    await asyncio.sleep(0.25)
                else:
                    raise AssertionError("Worker did not claim the investigation")
                await compose("kill", "-s", "SIGKILL", "worker", delay=8)
                await compose("up", "-d", "--wait", "--no-build", "worker", delay=0.75)
                await wait_for_answer(page, BASE_URL, path, token)
                job = UUID(path.rsplit("/", 1)[1])
                observed = database(f"""
                    SELECT attempts, count(e.number) FILTER (WHERE e.stage='succeeded')
                    FROM app.investigation i JOIN app.investigation_event e ON e.investigation_id=i.id
                    WHERE i.id='{job}' GROUP BY attempts;
                """)
                assert observed == "2|1", observed
                print("Worker lease recovered. Two claims produced one published result.")
            finally:
                await browser.close()
    finally:
        await compose("up", "-d", "--wait", "--no-build", "model-stub", "worker", delay=0.75)


def verify_release(previous_images, *, rollback_only=False):
    notes = Path(".local/sprint8-load/release-checks.txt")
    notes.parent.mkdir(parents=True, exist_ok=True)

    def record(message):
        with notes.open("a", encoding="utf-8") as log:
            print(message, file=log)
        print(message, flush=True)

    inspect = ["docker", "image", "inspect", "--format", "{{.Id}}"]
    candidate = os.getenv("FINLYTICS_IMAGE", "finlytics:local")
    current_id = subprocess.check_output(inspect + [candidate], text=True).strip()
    previous_id = None
    for image in previous_images:
        result = subprocess.run(inspect + [image], capture_output=True, text=True, check=False)
        if result.returncode == 0 and result.stdout.strip() != current_id:
            previous_id = result.stdout.strip()
            break
    if previous_id is None:
        record("PENDING: no distinct previous image matched the provided references")
        return 1

    up = ["up", "-d", "--wait", "--no-build"]
    rollback_ok = False
    try:
        subprocess.run(["docker", "image", "tag", previous_id, "finlytics:rollback-check"], check=True)
        subprocess.run(COMPOSE + up + ["--no-deps", "model-stub"], check=True)
        subprocess.run(COMPOSE + up + ["--no-deps", "api", "worker"], check=True,
                       env={**os.environ, "FINLYTICS_IMAGE": "finlytics:rollback-check"})
        wait_for_gateway()
        subprocess.run([sys.executable, "-m", "deployment.smoke"], check=True)
        rollback_ok = True
        record("PASS: previous image served all three departments against the current database")
    except (subprocess.CalledProcessError, ValueError, RuntimeError) as error:
        record(f"PENDING: rollback rehearsal failed ({type(error).__name__})")
    finally:
        subprocess.run(RELEASE_COMPOSE + up + ["--remove-orphans"], check=True)
        wait_for_gateway()
    if not rollback_only:
        subprocess.run([sys.executable, "-m", "deployment.smoke", "--mode", "live"], check=True)
        record("PASS: candidate image served all three departments using live Groq")
    return 0 if rollback_ok else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous-image", nargs="+", help="One or more references to a previous local image")
    parser.add_argument("--rollback-only", action="store_true", help="Restore the live candidate without repeating the Groq smoke test")
    args = parser.parse_args()
    if args.rollback_only and not args.previous_image:
        parser.error("--rollback-only requires --previous-image")
    try:
        if args.previous_image:
            raise SystemExit(verify_release(args.previous_image, rollback_only=args.rollback_only))
        else:
            asyncio.run(main())
    except PlaywrightError as error:
        raise SystemExit(str(error).splitlines()[0]) from None
