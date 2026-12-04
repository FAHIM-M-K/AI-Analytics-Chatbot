"""Run the three Sprint 2 baselines. Generated queries require human review before execution."""
import argparse
from collections import Counter
from decimal import Decimal
from getpass import getpass
import hashlib
import json
import os
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from uuid import NAMESPACE_URL, uuid5

from dotenv import dotenv_values
from pydantic import ValidationError
from sqlalchemy import create_engine, make_url, text

from finlytics.reports import ARGS
from evaluation.baseline_cases import CASES, MODES, prompt
from finlytics.contracts import ActivationDates, OverageDates, RecoveryDates

OUT = Path(".local/baseline.json")
START, CLOSE, END = "2026-10-01T00:00:00Z", "2026-11-01T00:00:00Z", "2026-11-08T00:00:00Z"
DATES = {"activation": dict(start=START, stop=CLOSE, cutoff=END), "recovery": dict(start=START, close=CLOSE, cutoff=END),
         "overages": dict(month="2026-10-01", cutoff=END)}
INPUT = {"activation": ActivationDates, "overages": OverageDates, "recovery": RecoveryDates}
EMPLOYEE = {"activation": "product", "recovery": "payments-a", "overages": "finance"}
def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    tmp.replace(path)


def generate(model):
    OUT.parent.mkdir(exist_ok=True)
    key = (os.getenv("GROQ_API_KEY")
           or dotenv_values(".env", interpolate=False).get("GROQ_API_KEY")
           or getpass("Groq API key (hidden): "))
    records = json.loads(OUT.read_text()) if OUT.exists() else []
    for case in CASES:
        for mode in MODES:
            message = prompt(case, mode)
            digest = hashlib.sha256(message.encode()).hexdigest()
            if any(r["case"] == case and r["mode"] == mode and r["model"] == model and r["prompt_sha256"] == digest for r in records):
                continue
            payload = {"model": model, "messages": [{"role": "user", "content": message}], "temperature": 0,
                       "response_format": {"type":"json_object"}, "max_completion_tokens": 700}
            req = Request("https://api.groq.com/openai/v1/chat/completions", data=json.dumps(payload).encode(),
                          headers={"Authorization":"Bearer "+key, "Content-Type":"application/json","User-Agent":"finlytics-dev/1"})
            try:
                with urlopen(req, timeout=45) as response:
                    reply = json.load(response)
            except HTTPError as error:
                if error.code != 400:
                    raise
                failure = json.load(error).get("error", {})
                if failure.get("code") != "json_validate_failed":
                    raise RuntimeError(f"Groq rejected the request: {failure.get('code')} "
                                       f"{failure.get('message', '')[:300]}") from None
                # A model that cannot produce the required JSON has failed this case.
                records.append(dict(case=case, mode=mode, model=model, prompt_sha256=digest,
                                    candidate=None, provider_error="json_validate_failed"))
                save(OUT, records)
                print(case, mode, "invalid JSON")
                continue
            raw = reply["choices"][0]["message"]["content"]
            try:
                candidate = json.loads(raw)
            except (ValueError, TypeError):
                candidate = {"invalid_response":raw}
            records.append(dict(case=case, mode=mode, model=model, prompt_sha256=digest,
                                candidate=candidate, usage=reply.get("usage")))
            save(OUT, records)
            print(case, mode, "saved")


def needs_none(kind, mode):
    return kind == "none" or (kind == "share" and mode == "selector")


def grade(record, db, issuer):
    case, mode = record["case"], record["mode"]
    name, _, kind = CASES[case]
    candidate = record["candidate"]
    if not isinstance(candidate, dict):
        return "invalid output"
    if candidate.get("no_match") is True:
        return "correct abstention" if needs_none(kind, mode) else "missed answer"
    if mode == "selector":
        if candidate.get("report") not in (name,"reporting."+name) or needs_none(kind,mode):
            return "wrong report"
        try:
            got = INPUT[name].model_validate(candidate.get("params"))
        except ValidationError:
            return "wrong parameters"
        return "correct report and parameters" if got == INPUT[name](**DATES[name]) else "wrong parameters"
    sql = candidate.get("sql")
    if not isinstance(sql, str):
        return "missing SQL"
    if kind == "none":
        return "unsupported answer"
    print("\n", case, mode, "\n", sql)
    if input("Review this query. Execute this exact SELECT on the disposable evaluation DB? [y/N] ").strip().lower() != "y":
        return "withheld at review"
    params = INPUT[name](**DATES[name]).model_dump()
    with db.begin() as conn:
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        conn.exec_driver_sql("SET LOCAL statement_timeout = '3s'")
        subject = str(uuid5(NAMESPACE_URL, issuer+"/"+EMPLOYEE[name]))
        conn.execute(text("SELECT set_config('fin.issuer',:i,true),set_config('fin.subject',:s,true)"),
                     {"i":issuer,"s":subject})
        expected = list(conn.execute(text(f"SELECT * FROM reporting.{name}({ARGS[name]})"), params).tuples())
        if kind == "share":
            billed = sum(r.billed_cents for r in expected)
            value = Decimal(100)*sum(r.collected_cents for r in expected)/billed if billed else None
            expected = [(round(value, 2) if value is not None else None,)]
        try:
            cursor = conn.connection.driver_connection.execute(sql, prepare=True)
            actual = cursor.fetchmany(len(expected)+1)
        except Exception as exc:
            conn.rollback()
            return "execution error: "+type(exc).__name__
        return "correct result" if Counter(map(tuple,actual)) == Counter(map(tuple,expected)) else "wrong result"


def score(model):
    env = dotenv_values(".local/eval.env")
    url = make_url(env["REPORT_DATABASE_URL"])
    if (url.host, url.port, url.database, url.username) != ("127.0.0.1",55433,"finlytics_eval","fin_local_reader"):
        raise ValueError("Scoring requires the isolated evaluation database")
    db = create_engine(url)
    results = []
    for r in json.loads(OUT.read_text()):
        if r["model"] == model and r["prompt_sha256"] == hashlib.sha256(prompt(r["case"], r["mode"]).encode()).hexdigest():
            outcome = grade(r, db, env["OIDC_ISSUER"])
            results.append({**r,"outcome":outcome})
            print(r["case"],r["mode"],outcome)
    db.dispose()
    save(OUT.with_name("baseline-scores.json"),results)
    for mode in MODES:
        print(mode,dict(Counter(r["outcome"] for r in results if r["mode"]==mode)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["generate","score"])
    parser.add_argument("--model", default="openai/gpt-oss-20b")
    args = parser.parse_args()
    (generate if args.action=="generate" else score)(args.model)
