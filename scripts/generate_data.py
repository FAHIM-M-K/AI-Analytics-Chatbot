"""Write a deterministic psql import script for a fresh Finlytics database."""

import argparse
import calendar
import csv
import random
import sys
from datetime import date, datetime, time, timedelta, timezone


DEFAULT_SEED = 42
DEFAULT_ACCOUNTS = 30

COLUMNS = {
    "account": "account_id,signed_up_at,received_at",
    "subscription_term": "account_id,effective_month,plan_name,included_sends,base_cents,excess_unit_cents,agreed_at,received_at",
    "daily_usage": "account_id,usage_day,environment,accepted_sends,first_send_at,received_at",
    "invoice": "invoice_id,account_id,issued_at,issue_month,due_on,received_at",
    "invoice_line": "invoice_id,kind,service_month,quantity,unit_cents,received_at",
    "payment_attempt": "attempt_id,invoice_id,outcome_at,outcome,decline_reason,attempted_cents,received_at",
}


def at(day, hour=0):
    return datetime.combine(day, time(hour), tzinfo=timezone.utc)


def customer_history(number, rng):
    rows = {table: [] for table in COLUMNS}
    account = f"customer-{number:04d}"
    start_month = rng.randint(7, 10)
    first_month = date(2026, start_month, 1)
    signup = at(first_month) - timedelta(days=rng.randint(1, 7))
    rows["account"].append((account, signup, signup + timedelta(minutes=1)))
    tested = first_month + timedelta(days=rng.randrange(28))
    live = tested + timedelta(days=rng.choice([0, 1, 2, 5, 7, 10, 180]))
    volume = rng.choice([20, 60, 180])
    upgrade = rng.choice([True, False])
    previous_excess = 0
    previous_price = 0
    previous_month = None

    for month in range(start_month, 12):
        cycle = date(2026, month, 1)
        upgraded = upgrade and month > start_month
        plan, allowance, base, price = (
            ("growth", 3000, 12000, 6) if upgraded else ("standard", 1000, 6000, 10)
        )
        if month == start_month or (upgraded and month == start_month + 1):
            agreed = signup if month == start_month else at(cycle) - timedelta(hours=12)
            rows["subscription_term"].append(
                (account, cycle, plan, allowance, base, price, agreed, agreed + timedelta(minutes=1))
            )

        invoice = f"{account}-{month:02d}"
        issued = at(cycle, 8)
        received = issued + timedelta(minutes=2)
        due = cycle + timedelta(days=14)
        rows["invoice"].append((invoice, account, issued, cycle, due, received))
        rows["invoice_line"].append((invoice, "base", cycle, 1, base, received))
        total = base
        if previous_excess:
            rows["invoice_line"].append(
                (invoice, "overage", previous_month, previous_excess, previous_price, received)
            )
            total += previous_excess * previous_price

        for attempt, delay in enumerate((0, 3, 18), start=1):
            outcome_at = at(due + timedelta(days=delay), 9)
            if outcome_at >= at(date(2026, 12, 1)):
                break
            success = rng.random() < (0.75 if attempt == 1 else 0.5)
            rows["payment_attempt"].append((
                f"{invoice}-{attempt}", invoice, outcome_at,
                "succeeded" if success else "failed", None if success else "insufficient_funds",
                total, outcome_at + timedelta(minutes=1),
            ))
            if success:
                break

        used = 0
        for day_number in range(1, calendar.monthrange(2026, month)[1] + 1):
            day = cycle.replace(day=day_number)
            counts = {}
            if tested <= day <= tested + timedelta(days=2):
                counts["sandbox"] = rng.randint(1, 15)
            if day >= live:
                counts["production"] = rng.randint(volume // 2, volume * 2)
            for environment, units in counts.items():
                first = at(day, 9 if environment == "sandbox" else 12)
                rows["daily_usage"].append(
                    (account, day, environment, units, first, at(day + timedelta(days=1), 1))
                )
                used += units
        previous_month, previous_excess, previous_price = cycle, max(used - allowance, 0), price
    return rows


def row_batches(seed=DEFAULT_SEED, accounts=DEFAULT_ACCOUNTS):
    rng = random.Random(seed)
    for number in range(1, accounts + 1):
        for table, rows in customer_history(number, rng).items():
            if rows:
                yield table, rows


def generate(seed, accounts, stream):
    writer = csv.writer(stream, lineterminator="\n")
    print(r"\set ON_ERROR_STOP on", "BEGIN;", sep="\n", file=stream)
    for table, rows in row_batches(seed, accounts):
        print(f"COPY ingestion.{table} ({COLUMNS[table]}) FROM STDIN WITH (FORMAT csv);", file=stream)
        writer.writerows(rows)
        print(r"\.", file=stream)
    print("COMMIT;", file=stream)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--accounts", type=int, default=DEFAULT_ACCOUNTS)
    args = parser.parse_args()
    if args.accounts <= 0:
        parser.error("--accounts must be positive")
    generate(args.seed, args.accounts, sys.stdout)
