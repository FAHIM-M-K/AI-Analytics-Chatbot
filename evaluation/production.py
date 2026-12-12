"""Run the application workflow with live Groq or replay recorded model actions."""

import argparse
import asyncio
import json
import sys
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from dotenv import dotenv_values
from sqlalchemy import create_engine, make_url

from evaluation.scoring import answer_matches, expected_rows
from finlytics.workflow import Action, choose_action, investigation_graph

CASES = Path(__file__).with_name("cases.json")
MODEL = "openai/gpt-oss-120b"
EMPLOYEE = {"finance": "finance", "payments": "payments-a", "product": "product"}


async def evaluate(case, reader, owner, dsn, issuer, recorded_actions):
    employee = EMPLOYEE[case["role"]]
    job = {
        "id": uuid4(),
        "issuer": issuer,
        "subject": str(uuid5(NAMESPACE_URL, f"{issuer}/{employee}")),
        "question": case["question"],
        "department": case["role"],
    }
    actions = []
    recorded = iter(recorded_actions or ())

    async def planner(messages):
        if recorded_actions is None:
            action = await choose_action(messages, MODEL)
        else:
            value = next(recorded, None)
            if value is None:
                raise ValueError("Replay ran out of recorded model actions")
            action = Action.model_validate(value)
        actions.append(action.model_dump(mode="json"))
        return action

    reference = expected_rows(owner, case)
    try:
        state = await investigation_graph(reader, dsn, job, None, planner).ainvoke({})
        answer = state["answer"]
        correct = answer_matches(answer, case, reference)
        evidence_checks = {}
        if "expected_evidence_ids" in case:
            expected_ids = set(case["expected_evidence_ids"])
            context = state["context"]
            ranked_ids = context.get("ranked_ids")
            evidence_checks = {
                "retrieved_in_top_five": None if ranked_ids is None else bool(expected_ids.intersection(ranked_ids[:5])),
                "included_in_prompt": any(record["evidence_id"] in expected_ids for record in context["evidence"]),
                "cited_in_answer": bool(expected_ids.intersection(answer.get("evidence_ids", []))),
            }
    except ValueError as error:
        return {
            "id": case["id"],
            "correct": False,
            "actions": actions,
            "error": str(error),
        }
    return {
        "id": case["id"],
        "correct": correct,
        "actions": actions,
        "status": answer["status"],
        **({"evidence_checks": evidence_checks} if evidence_checks else {}),
        "expected": reference,
        "actual": answer.get("rows"),
        "dates": answer.get("dates"),
    }


async def run(cases, replay, output):
    settings = dotenv_values(".local/api.env")
    url = make_url(settings["REPORT_DATABASE_URL"])
    if url.host not in {"localhost", "127.0.0.1", "::1"} or url.database != "finlytics":
        raise ValueError("Evaluation requires the local finlytics development database")
    owner_url = url.set(
        username="finlytics", password=dotenv_values(".env")["POSTGRES_PASSWORD"]
    )
    reader = create_engine(url)
    owner = create_engine(owner_url)
    dsn = url.set(drivername="postgresql").render_as_string(hide_password=False)
    results = []
    try:
        for case in cases:
            actions = replay[case["id"]] if replay is not None else None
            result = await evaluate(
                case, reader, owner, dsn, settings["OIDC_ISSUER"], actions
            )
            results.append(result)
            if output:
                checkpoint = {
                    "mode": "replay" if replay is not None else "live",
                    "results": results,
                }
                temp = output.with_suffix(output.suffix + ".tmp")
                temp.write_text(
                    json.dumps(checkpoint, indent=2, default=str), encoding="utf-8"
                )
                temp.replace(output)
            print(json.dumps(result, default=str), flush=True)
    finally:
        reader.dispose()
        owner.dispose()
    correct = sum(result["correct"] for result in results)
    print(f"{correct}/{len(results)} selected cases passed", file=sys.stderr)
    return 0 if correct == len(results) else 1


def main():
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    by_id = {case["id"]: case for case in cases}
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument(
        "--case",
        action="append",
        choices=by_id,
        metavar="ID",
        help="Run this case. Repeat for multiple cases.",
    )
    selection.add_argument("--all", action="store_true", help="Run the full suite.")
    parser.add_argument(
        "--replay", type=Path, help="Replay saved actions without calling Groq."
    )
    parser.add_argument(
        "--output", type=Path, help="Save results incrementally to a new JSON file."
    )
    args = parser.parse_args()
    selected = (
        cases if args.all else [by_id[case_id] for case_id in dict.fromkeys(args.case)]
    )
    replay = None
    if args.replay:
        saved = json.loads(args.replay.read_text(encoding="utf-8"))
        replay = {
            row["id"]: row["actions"] for row in saved["results"] if row.get("actions")
        }
        missing = [case["id"] for case in selected if case["id"] not in replay]
        if missing:
            parser.error(f"Missing recorded actions for {', '.join(missing)}")
    if args.output and args.output.exists():
        parser.error("Output already exists. Choose a new path to preserve that run.")
    with asyncio.Runner(
        loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None
    ) as runner:
        return runner.run(run(selected, replay, args.output))


if __name__ == "__main__":
    sys.exit(main())
