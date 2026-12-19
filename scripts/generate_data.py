"""Sales and Spending Analytics demo data. No connections or side effects during generation."""

from collections import defaultdict
from datetime import date, timedelta
from random import Random

REGIONS = ("East", "Central", "West")
MONTHS = [date(2025 + i // 12, i % 12 + 1, 1) for i in range(23)]
LAST = MONTHS[-1]
CUTOFF = date(2026, 12, 6)  # exclusive
PRODUCTS = [
    (1, "DOC", "Document Capture", "Capture", "workspace_month", 4000),
    (2, "REV", "Contract Review", "Review", "workspace_month", 3000),
    (3, "DOC-IMP", "Capture implementation", "Capture", "project", 12000),
    (4, "REV-IMP", "Review implementation", "Review", "project", 8000),
]
CATEGORIES = ("Hosting", "Consulting", "Marketing", "Software")
UNITS = dict(zip(CATEGORIES, ("block", "hour", "campaign", "seat")))
DEPARTMENTS = ("Engineering", "Delivery", "Marketing", "Finance")


def shift(month, count=1):
    years, index = divmod(month.month - 1 + count, 12)
    return date(month.year + years, index + 1, 1)


def generate(profile="demo", seed=42):
    if profile not in ("fixture", "demo"):
        raise ValueError("Unknown seed profile")
    fixture = profile == "fixture"
    rng = Random(seed)
    rows = defaultdict(list)

    def add(table, *fields):
        key = len(rows[table]) + 1
        rows[table].append((key, *fields))
        return key

    add_staff_and_products(add, rows)
    add_customers(add, fixture)
    usage = add_sales(add, rows, rng, fixture)
    add_vendor_spend(add, rows, rng, fixture, usage)
    add_financial_plans(add, fixture)
    return rows


def add_staff_and_products(add, rows):
    staff = [
        ("Denise Hart", "Finance", "Finance director"),
        ("Leo Kim", "Engineering", "Department lead"),
        ("Salim Park", "Procurement", "Buyer"),
        ("Priya Rao", "Sales", "Regional manager"),
    ]
    first = "Iman Maya Grace Karim Riya Amir Eric Sia Nora James Evan Lucas Jade Keith".split()
    for i in range(28):
        team = "Sales" if i < 12 else DEPARTMENTS[i % 4]
        staff.append(
            (
                first[i % 14] + (" Chen" if i < 14 else " Peters"),
                team,
                "Account executive" if team == "Sales" else "Analyst",
            )
        )
    for i, (name, team, title) in enumerate(staff):
        region = REGIONS[(i - 4) % 3] if i >= 4 and team == "Sales" else "National"
        manager = 4 if i >= 4 and team == "Sales" else None
        add("employees", name, team, title, region, manager, date(2023, 1, 1), None)
    for product in PRODUCTS:
        rows["products"].append((*product, date(2023, 1, 1), None))


def add_customers(add, fixture):
    roots = "Elm Birch Harbor Northstar Crest Summit Aspen Oakstone Beacon Meridian".split()
    sectors = [("Bank", "Banking"), ("Mutual", "Insurance"), ("Advisory", "Services")]
    names = ["Elm Bank", "Birch Mutual"]
    names += [
        f"{root} {area} {suffix}"
        for area in ("Valley", "Coast", "Heights")
        for root in roots
        for suffix, _ in sectors
    ]
    for i, name in enumerate(names[: 2 if fixture else 90]):
        zone = 2 if i == 1 else 0 if i == 0 else (i // 3) % 3
        industry = next(ind for suffix, ind in sectors if name.endswith(suffix))
        add(
            "customers",
            name,
            None,
            industry,
            "Enterprise" if i % 4 == 0 else "Midmarket",
            ("NY", "IL", "CA")[zone],
            REGIONS[zone],
            5 + zone + 3 * ((i // 2) % 4),
            date(2024, 1, 1),
        )


def add_sales(add, rows, rng, fixture):
    usage = defaultdict(int)

    def deal(customer, start, product, units, outcome="won", kind="new", prior=None):
        account = rows["customers"][customer - 1]
        region, owner = account[6:8]
        signed = start - timedelta(days=8 if fixture else rng.randint(3, 25))
        opened = signed - timedelta(days=rng.randint(55, 95))
        source = (
            "Account team" if prior else rng.choice(["Referral", "Webinar", "Outbound"])
        )
        lost = outcome == "lost"
        opp = add(
            "opportunities",
            customer,
            account[1] + " " + PRODUCTS[product - 1][2],
            kind,
            source,
            "Digital operations" if source == "Webinar" else None,
            opened,
            "Axis Systems" if lost else None,
            rng.choice(["Price", "Budget deferred", "Security review"])
            if lost
            else None,
        )
        price = PRODUCTS[product - 1][-1]
        discount = 0 if fixture else rng.choice([0, 0, 5, 10, 15])
        agreed = price * (100 - discount) // 100
        project = not fixture and kind == "new" and rng.random() < 0.45
        total = agreed * units * 12 + (PRODUCTS[product + 1][-1] if project else 0)

        def event(day, stage, expected, value, probability, reason=None):
            add("opportunity_history", opp, day, owner, region, stage, expected, value, probability, reason)

        event(opened, "qualified", signed - timedelta(days=15), price * units * 12, 25)
        proposal_reason = rng.choice(
            ["Buyer requested technical validation", "Procurement review", "Scope confirmed"]
        )
        event(opened + timedelta(days=25), "proposal", signed, total, 65, proposal_reason)
        if not fixture and opp % 3 == 0:
            event(opened + timedelta(days=40), "negotiation", signed, total, 80, "Commercial terms under review")
        if outcome == "open":
            return
        event(signed, outcome, signed, total, 0 if lost else 100, "Declined" if lost else "Signed")
        if lost:
            return
        cid = add(
            "contracts", f"CS-{opp:04}", opp,
            signed, start, shift(start, 12), prior,
            30, False, 30,
        )
        line = add(
            "contract_lines", cid, product, units, 12,
            price, agreed, "Negotiated" if discount else None, None,
        )
        def post_revenue(line_id, month, posted, amount, memo):
            add("revenue_entries", line_id, month, month, posted, amount, None, memo)

        for offset in range(12):
            month = shift(start, offset)
            if month > LAST:
                break
            usage[month, product] += units
            post_revenue(line, month, shift(month) + timedelta(days=1), units * agreed, "Workspace service")
        if project:
            fee = PRODUCTS[product + 1][-1]
            accepted = start + timedelta(days=20)
            project_line = add("contract_lines", cid, product + 2, 1, 1, fee, fee, None, accepted)
            post_revenue(project_line, start, accepted, fee, "Implementation accepted")
        return cid

    if fixture:
        deal(1, date(2026, 1, 1), 1, 3)
        deal(2, LAST, 1, 1)
        return usage

    for i in range(90):
        customer = i + 1
        month = shift(MONTHS[0], rng.randint(-4, 8))
        product = rng.choice([1, 2])
        units = rng.randint(2, 5) if i % 4 == 0 else 1
        future = shift(LAST, 2)
        if i % 5 == 4:
            deal(customer, month, product, units, "lost")
            deal(customer, future, product, units, "open")
            continue

        original = deal(customer, month, product, units)
        if i % 2 == 0:
            outcome = "lost" if i % 6 == 0 else "won"
            deal(customer, shift(month, 5), 3 - product, 1, outcome, "expansion", original)
        outcome = "lost" if i % 7 == 0 else "won"
        deal(customer, shift(month, 12), product, units, outcome, "renewal", original)
        if i % 2:
            deal(customer, future, 3 - product, 1, "open", "expansion", original)
    return usage


def reporting_months(fixture):
    return enumerate(MONTHS[-2:], len(MONTHS) - 2) if fixture else enumerate(MONTHS)


def add_vendor_spend(add, rows, rng, fixture, usage):
    for i in range(1 if fixture else 24):
        name = ("Lake", "Pine", "Ridge", "Atlas", "Blue", "Silver")[i // 4]
        add(
            "vendors",
            name + " " + ("Compute", "Partners", "Media", "Office")[i % 4],
            CATEGORIES[i % 4], 3, 30, date(2024, 1, 1), None,
        )

    def bill(
        vendor,
        number,
        month,
        parts,
        status="validated",
        credit=None,
        exception=False,
        *,
        service_month=None,
    ):
        # Each part carries its own department, product, measured quantity and price.
        issued = shift(month)
        total = sum(q * p for _, _, q, p in parts)
        approved = status == "validated"
        approver = 2 if exception else 1
        category = rows["vendors"][vendor - 1][2]
        invoice = add(
            "vendor_invoices", vendor, number,
            issued, issued + timedelta(days=1), issued + timedelta(days=30),
            total, status, 3,
            approver if approved else None,
            rows["employees"][approver - 1][3] if approved else None,
            issued + timedelta(days=2) if approved else None,
            "Additional usage disputed" if status == "held" else None,
            credit,
        )
        if approved:
            unit = UNITS[category]
            for department, product, qty, price in parts:
                add(
                    "expense_entries", invoice, 1,
                    department, product, category, category + " services",
                    qty, unit, price, qty * price,
                    "metered" if product else "shared",
                    service_month or month, month, issued + timedelta(days=2),
                )
        return invoice

    for index, month in reporting_months(fixture):
        blocks = (50 if index == 21 else 110) if fixture else usage[month, 1] * 3 + 10
        bill(
            1,
            f"LC-{month.month}" if fixture else f"LC-{month:%Y%m}",
            month,
            [("Engineering", 1, blocks, 100), ("Sales", None, 10, 100)],
        )
        if month == LAST:
            bill(1, "LC-11B", month, [("Engineering", 1, 10, 100)], "held")
        if not fixture:
            review_blocks, extra_blocks = divmod(usage[month, 2] * 3, 5)
            for vendor in range(2, 25):
                if (
                    vendor % 4 != 1
                    and rng.random() < 0.24
                    and not (vendor == 2 and month == LAST)
                ):
                    continue
                cat = (vendor - 1) % 4
                product = (
                    (1 + (vendor // 4) % 2 if cat == 1 else 2) if cat < 2 else None
                )
                if cat == 0:
                    # Review workloads are split among its five suppliers.
                    supplier = vendor // 4 - 1
                    qty = review_blocks + (supplier < extra_blocks) + 3 + supplier
                    price = 75 + 5 * supplier + (15 if index >= 17 else 0)
                elif cat == 1:
                    qty, price = rng.randint(25, 120), 150
                elif cat == 2:
                    qty, price = 1, rng.randint(3, 14) * 1000
                else:
                    qty, price = rng.randint(20, 75), 45
                over_limit = vendor == 2 and month == LAST
                if over_limit:
                    qty = 90
                number = f"V{vendor}-{month:%Y%m}"
                inv = bill(
                    vendor,
                    number,
                    month,
                    [(DEPARTMENTS[cat], product, qty, price)],
                    exception=over_limit,
                    service_month=shift(month, -1) if over_limit else None,
                )
                if vendor == 5 and index % 4 == 2:
                    bill(
                        vendor,
                        number + "-CR",
                        month,
                        [("Engineering", 2, -2, price)],
                        credit=inv,
                    )


def add_financial_plans(add, fixture):
    def financial_plan(
        month, kind, amount, *, region=None, product=None, department=None, category=None,
        version=1, approved=None, memo=None,
    ):
        add(
            "financial_plans", month, kind, region, product, department, category,
            amount, version, approved or shift(month, -2), 1, memo,
        )

    for index, month in reporting_months(fixture):
        for cat, dept in enumerate((*DEPARTMENTS, "Sales")):
            budget = 8000 if fixture else (45000, 65000, 35000, 13000, 1500)[cat]
            financial_plan(month, "budget", budget, department=dept, category=CATEGORIES[cat % 4])
        for region in REGIONS[: 1 if fixture else 3]:
            for product in range(1, 2 if fixture else 5):
                for kind, amount in (("bookings", 50000), ("revenue", 15000)):
                    target = amount if fixture else (amount * (1 + index // 6) if product <= 2 else 12000)
                    financial_plan(month, kind, target, region=region, product=product)
    financial_plan(
        LAST, "budget", 10000 if fixture else 60000, department="Engineering",
        category="Hosting", version=2, approved=date(2026, 10, 15),
        memo="Production capacity increase",
    )
