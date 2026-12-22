#!/usr/bin/env python3
"""
Structural quality scan of tool-generated test cases in an ADO test plan.

Retrieves every test case under a parent suite (one requirement suite per story),
fetches their steps, and runs the framework's OWN deterministic quality contract
(core.services.test_validator.TestCaseValidator) at scale — producing a
"first-pass clean" rate on production data (no human labeling, no LLM).

Usage:
  python scripts/scan_ado_suite_quality.py --project <project-id> --plan <plan-id> --parent-suite <suite-id>
"""
import argparse
import csv
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from collections import Counter

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from _shared import load_project_config
from infrastructure.ado.http_client import ADOHttpClient
from core.services.test_validator import TestCaseValidator

OUTPUT_DIR = PROJECT_ROOT / "output"
_HTML_TOKENS = ['<DIV>', '</DIV>', '<P>', '</P>', '&lt;DIV&gt;', '&lt;/DIV&gt;',
                '&lt;P&gt;', '&lt;/P&gt;', '<BR/>', '<BR>', '&nbsp;']


@dataclass
class ValidationConfigAdapter:
    """Adapts a ProjectConfig to the validator's IValidationConfig protocol."""
    forbidden_words: list
    prereq_pattern: str
    close_pattern: str


def _strip_html(raw: str) -> str:
    for t in _HTML_TOKENS:
        raw = raw.replace(t, '')
    return re.sub(r'<[^>]+>', '', raw).strip()


def parse_steps_xml(steps_xml: str):
    if not steps_xml:
        return []
    try:
        root = ET.fromstring(steps_xml)
    except ET.ParseError:
        return []
    steps = []
    for step in root.findall('.//step'):
        params = step.findall('parameterizedString')
        action = _strip_html(params[0].text or "") if len(params) >= 1 else ""
        expected = _strip_html(params[1].text or "") if len(params) >= 2 else ""
        steps.append({"action": action, "expected": expected})
    return steps


def _classify(error: str) -> str:
    e = error.lower()
    if "forbidden" in e:
        return "forbidden_language"
    if "prerequisite" in e or "missing prereq" in e:
        return "missing_prereq"
    if "close step" in e:
        return "close_step"
    if "expected" in e:
        return "expected_result"
    if "title" in e:
        return "title_format"
    if "ac1" in e or "id" in e:
        return "id_format"
    if "accessibility" in e:
        return "accessibility"
    if "object" in e:
        return "object_interaction"
    return "other"


def main():
    ap = argparse.ArgumentParser(description="Structural quality scan of an ADO test plan.")
    ap.add_argument("--project", default="example-desktop-drawing", help="Project config id (for validation rules)")
    ap.add_argument("--plan", type=int, required=True, help="ADO test plan id")
    ap.add_argument("--parent-suite", type=int, required=True, help="Parent suite id holding the requirement suites")
    ap.add_argument("--org", default=os.getenv("ADO_ORG", ""), help="ADO organisation (defaults to ADO_ORG)")
    ap.add_argument("--ado-project", default=os.getenv("ADO_PROJECT", ""), help="ADO project (defaults to ADO_PROJECT)")
    args = ap.parse_args()

    config = load_project_config(args.project)
    import os
    pat = os.getenv("ADO_PAT")
    if not pat:
        print("Error: ADO_PAT not set."); sys.exit(1)
    client = ADOHttpClient(organization=args.org, project=args.ado_project, pat=pat)

    # Build the validator from the project's real rules.
    fw = config.rules.forbidden_words if getattr(config, "rules", None) else []
    validator = TestCaseValidator(
        config=ValidationConfigAdapter(forbidden_words=fw, prereq_pattern="Pre-req:", close_pattern="Close"),
        prereq_pattern="Pre-req:", close_pattern="Close",
    )

    # 1. Find requirement suites under the parent suite.
    suites = client.get(f"_apis/testplan/Plans/{args.plan}/suites").get("value", [])
    children = [s for s in suites if (s.get("parentSuite") or {}).get("id") == args.parent_suite]
    print(f"Requirement suites under {args.parent_suite}: {len(children)}")

    # 2. Collect (story_id, suite_name, [test_case ids+titles]).
    story_cases = []   # list of dicts: {story_id, suite, cases:[(ado_id, title)]}
    all_ids = []
    for s in children:
        sid = s["id"]; name = s.get("name", "")
        m = re.match(r"\s*(\d+)", name)
        story_id = m.group(1) if m else str(sid)
        tcs = client.get(f"_apis/testplan/Plans/{args.plan}/Suites/{sid}/TestCase").get("value", [])
        cases = [(t["workItem"]["id"], t["workItem"].get("name", "")) for t in tcs]
        story_cases.append({"story_id": story_id, "suite": name, "cases": cases})
        all_ids.extend(c[0] for c in cases)

    print(f"Total test cases: {len(all_ids)} across {len(story_cases)} stories. Fetching steps...")

    # 3. Batch-fetch steps for all test cases (200 ids per batch).
    steps_by_id = {}
    fields = ["System.Title", "System.State", "Microsoft.VSTS.TCM.Steps"]
    for i in range(0, len(all_ids), 200):
        batch = all_ids[i:i + 200]
        resp = client.post("_apis/wit/workitemsbatch", {"ids": batch, "fields": fields})
        for wi in resp.get("value", []):
            f = wi.get("fields", {})
            steps_by_id[wi["id"]] = {
                "title": f.get("System.Title", ""),
                "state": f.get("System.State", ""),
                "steps": parse_steps_xml(f.get("Microsoft.VSTS.TCM.Steps", "")),
            }
        print(f"  fetched {min(i + 200, len(all_ids))}/{len(all_ids)}")

    # 4. Validate each test case with the framework's deterministic contract.
    total = clean = total_steps = 0
    issue_counter = Counter()
    per_story = []
    flagged = []
    for sc in story_cases:
        s_total = s_clean = 0
        for ado_id, suite_title in sc["cases"]:
            wi = steps_by_id.get(ado_id)
            if not wi:
                continue
            title = wi["title"] or suite_title
            tc_id = title.split(":", 1)[0].strip()
            tc = {"id": tc_id, "title": title, "steps": wi["steps"]}
            total_steps += len(wi["steps"])
            # index 0 only for the AC1 test (so id-format rule applies sensibly)
            idx = 0 if tc_id.endswith("-AC1") else 1
            result = validator.validate_single(tc, index=idx)
            total += 1; s_total += 1
            if result.is_valid:
                clean += 1; s_clean += 1
            else:
                for err in result.errors:
                    issue_counter[_classify(err)] += 1
                flagged.append({"tc_id": ado_id, "title": title[:90], "errors": result.errors})
        per_story.append({"story_id": sc["story_id"], "suite": sc["suite"],
                          "total": s_total, "clean": s_clean,
                          "rate": (s_clean / s_total) if s_total else 0.0})

    rate = (clean / total) if total else 0.0

    # Content-quality rate: ignore the prereq/close *presence* convention (a
    # suite-level pattern, not a per-test defect) and count only genuine content
    # issues (forbidden language / expected-result / title).
    CONTENT = {"forbidden_language", "expected_result", "title_format", "id_format", "accessibility", "object_interaction"}
    STRUCT = {"missing_prereq", "close_step"}
    content_bad = struct_only = 0
    for f in flagged:
        cats = {_classify(e) for e in f["errors"]}
        if cats & CONTENT:
            content_bad += 1
        elif cats <= STRUCT:
            struct_only += 1
    content_clean = total - content_bad
    content_rate = (content_clean / total) if total else 0.0

    print(f"\nCorpus: {total} test cases, {total_steps} steps "
          f"({total_steps/total:.1f} steps/test, {total/len(story_cases):.1f} tests/story)")
    print(f"=== FIRST-PASS STRUCTURAL QUALITY (n={total}, deterministic contract) ===")
    print(f"A) Strict full-contract clean: {clean}/{total} = {rate*100:.1f}%")
    print(f"B) Content-clean (ignore prereq/close convention): {content_clean}/{total} = {content_rate*100:.1f}%")
    print(f"   flagged only for prereq/close: {struct_only}  |  flagged for content issue: {content_bad}")
    print("Issue breakdown (by error count):")
    for cat, n in issue_counter.most_common():
        print(f"  {cat:20} {n}")

    # 5. Reports
    OUTPUT_DIR.mkdir(exist_ok=True)
    (OUTPUT_DIR / "ado_quality_scan.json").write_text(json.dumps({
        "plan": args.plan, "parent_suite": args.parent_suite, "project": args.project,
        "total": total, "total_steps": total_steps, "stories": len(story_cases),
        "clean": clean, "first_pass_rate": rate,
        "content_clean": content_clean, "content_clean_rate": content_rate,
        "flagged_struct_only": struct_only, "flagged_content": content_bad,
        "issue_breakdown": dict(issue_counter),
        "per_story": per_story, "flagged": flagged,
    }, indent=2), encoding="utf-8")

    (OUTPUT_DIR / "ado_quality_scan_summary.md").write_text(
        f"# Production Quality Scan — Plan {args.plan} / Suite {args.parent_suite}\n\n"
        f"Tool-generated test cases scanned with the framework's deterministic validator "
        f"(`TestCaseValidator`), project `{args.project}`.\n\n"
        f"- **Corpus:** {total} test cases across {len(story_cases)} user stories (requirement suites)\n"
        f"- **Strict full-contract clean:** {clean}/{total} = **{rate*100:.1f}%** (all rules, incl. per-test prereq/close)\n"
        f"- **Content-clean:** {content_clean}/{total} = **{content_rate*100:.1f}%** "
        f"(ignoring the prereq/close suite convention)\n"
        f"- Flagged only for prereq/close convention: {struct_only}; flagged for a content issue: {content_bad}\n\n"
        f"## Issue breakdown (by error count)\n\n"
        + "\n".join(f"- {cat}: {n}" for cat, n in issue_counter.most_common()) + "\n",
        encoding="utf-8")

    with open(OUTPUT_DIR / "ado_quality_scan.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["story_id", "suite", "total", "clean", "first_pass_rate"])
        for p in per_story:
            w.writerow([p["story_id"], p["suite"], p["total"], p["clean"], f"{p['rate']:.3f}"])

    print(f"\nReports: {OUTPUT_DIR/'ado_quality_scan.json'}\n         {OUTPUT_DIR/'ado_quality_scan.csv'}")


if __name__ == "__main__":
    main()
