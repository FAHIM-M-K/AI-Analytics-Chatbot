"""Frozen Sprint 2 requests and prompts for reproducible comparisons."""
import json
from pathlib import Path

from finlytics.reports import CATALOG, SIGNATURES

EXAMPLES = {
    "activation": "To observe August sandbox entrants through September 7, use start September's preceding August 1, stop September 1 and cutoff September 8, all at midnight UTC.",
    "overages": "For August usage observed through September 7, use month August 1 and cutoff September 8 at midnight UTC.",
    "recovery": "For August invoices unpaid at close, observed through September 7, use August 1, September 1 and September 8 at midnight UTC."}
CASES = {
    "adoption": ("activation", "For October 2026 sandbox starts, give eligible and activated counts per plan as observed through November 7.", "rows"),
    "billing": ("overages", "For October 2026 service, list accounts with excess sends, billed cents and collected cents through November 7.", "rows"),
    "collections": ("recovery", "List my October 2026 invoices unpaid at October close and their recovery details through November 7.", "rows"),
    "collection_share": ("overages", "For October 2026 service through November 7, what percentage of total billed overage cents was collected across my accounts? Round to two decimals.", "share"),
    "unsupported": ("overages", "What was our October 2026 customer acquisition cost including marketing expenses?", "none")}
MODES = ("selector", "schema", "catalog")


def prompt(case, mode):
    name, question, _ = CASES[case]
    template = "selector_v1.txt" if mode == "selector" else "sql_v1.txt"
    instructions = (Path(__file__).with_name("prompts") / template).read_text().strip()
    context = SIGNATURES[name]
    if mode != "schema":
        context += "\n"+json.dumps(CATALOG["metrics"][name])+"\nReviewed example: "+EXAMPLES[name]
    return instructions+"\nAll times UTC. Permitted interface:\n"+context+"\nQuestion: "+question


