#!/usr/bin/env python3
"""
Evaluate AC-coverage precision / recall / F1 of generated test cases against a
human-authored ground-truth labeling.

Workflow:
  1. Seed a baseline template (test cases pre-filled from the generated CSV):
        python scripts/evaluate_ac_coverage.py --make-template --story 269496
     -> writes evaluation/baselines/269496.ac.yaml
  2. Hand-edit that file: paste the story's acceptance criteria, and for each test
     set `covers: [AC1, ...]` (leave [] for a spurious / hallucinated test).
  3. Compute metrics across all baselines:
        python scripts/evaluate_ac_coverage.py
     -> prints a summary and writes output/ac_coverage_report.{md,csv}
"""
import argparse
import csv
import glob
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from core.services.metrics.ac_coverage_evaluator import (
    StoryBaseline, evaluate_story, aggregate, StoryMetrics,
)


@dataclass
class _AdoCfg:
    """Minimal IADOConfig shim for ADOStoryRepository."""
    organization: str
    project: str
    pat: str

BASELINES_DIR = PROJECT_ROOT / "evaluation" / "baselines"
OUTPUT_DIR = PROJECT_ROOT / "output"


def _find_test_csv(story_id: str) -> Path:
    matches = sorted(glob.glob(str(OUTPUT_DIR / f"{story_id}_*TESTS*.csv")))
    if not matches:
        print(f"Error: no generated test CSV found for story {story_id} in {OUTPUT_DIR}")
        sys.exit(1)
    return Path(matches[0])


def _parse_test_cases(csv_path: Path):
    """Extract (test_id, title) for each Test Case row in a HYBRID/RULE_BASED CSV."""
    cases = []
    with open(csv_path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if (row.get("Work Item Type") or "").strip() == "Test Case":
                title = (row.get("Title") or "").strip()
                if not title:
                    continue
                test_id = title.split(":", 1)[0].strip()
                cases.append((test_id, title))
    return cases


def make_template(story_id: str) -> None:
    csv_path = _find_test_csv(story_id)
    cases = _parse_test_cases(csv_path)
    BASELINES_DIR.mkdir(parents=True, exist_ok=True)
    out = BASELINES_DIR / f"{story_id}.ac.yaml"
    if out.exists():
        print(f"Refusing to overwrite existing baseline: {out}")
        sys.exit(1)

    lines = [
        f"# AC-coverage baseline for story {story_id}",
        f"# Seeded from {csv_path.name} ({len(cases)} test cases).",
        "# 1) Fill in acceptance_criteria with the story's real ACs (id + text).",
        "# 2) For each test below, set covers: [AC1, ...] — the AC id(s) it ACTUALLY tests.",
        "#    Leave covers: [] for a spurious / hallucinated / out-of-scope test.",
        "",
        f"story_id: '{story_id}'",
        "",
        "# Replace the empty list below with the story's real ACs, e.g.:",
        "#   - id: AC1",
        "#     text: \"...\"",
        "#     in_scope: true",
        "# (while this list is empty the story is skipped by the evaluator)",
        "acceptance_criteria: []",
        "",
        "test_labels:",
    ]
    for test_id, title in cases:
        safe_title = title.replace('"', "'")
        lines.append(f"  - test_id: '{test_id}'")
        lines.append(f"    title: \"{safe_title}\"")
        lines.append("    covers: []")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote template: {out}")
    print(f"  {len(cases)} test cases seeded. Now add the ACs and fill each `covers:`.")


def _yaml_str(s: str) -> str:
    """Collapse whitespace and make a string safe for a double-quoted YAML scalar."""
    s = re.sub(r"\s+", " ", (s or "").strip())
    return s.replace("\\", " ").replace('"', "'")


def _write_template(story_id: str, acs: list, cases: list, force: bool = False) -> bool:
    """Write a baseline template. acs = [(id, text)], cases = [(test_id, title)]."""
    BASELINES_DIR.mkdir(parents=True, exist_ok=True)
    out = BASELINES_DIR / f"{story_id}.ac.yaml"
    if out.exists() and not force:
        print(f"  Skipping {story_id}: baseline exists (use --force to overwrite)")
        return False

    lines = [
        f"# AC-coverage baseline for story {story_id}",
        f"# ACs ({len(acs)}) and tests ({len(cases)}) seeded from Azure DevOps.",
        "# For each test below, set covers: [AC1, ...] — the AC id(s) it ACTUALLY tests.",
        "# Leave covers: [] for a spurious / hallucinated / out-of-scope test.",
        "",
        f"story_id: '{story_id}'",
        "",
        "acceptance_criteria:",
    ]
    if acs:
        for ac_id, text in acs:
            lines.append(f"  - id: {ac_id}")
            lines.append(f"    text: \"{_yaml_str(text)}\"")
            lines.append("    in_scope: true")
    else:
        lines.append("  []   # WARNING: no ACs found in ADO for this story — fill manually")
    lines.append("")
    lines.append("test_labels:")
    for test_id, title in cases:
        lines.append(f"  - test_id: '{test_id}'")
        lines.append(f"    title: \"{_yaml_str(title)}\"")
        lines.append("    covers: []")
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"  Wrote {out.name}: {len(acs)} ACs, {len(cases)} tests")
    return True


def make_templates_from_ado(args) -> None:
    """Seed baseline templates with real ACs + test cases pulled from Azure DevOps."""
    from infrastructure.ado.http_client import ADOHttpClient
    from infrastructure.ado.ado_repository import ADOStoryRepository

    pat = os.getenv("ADO_PAT")
    if not pat:
        print("Error: ADO_PAT not set."); sys.exit(1)
    client = ADOHttpClient(organization=args.org, project=args.ado_project, pat=pat)
    story_repo = ADOStoryRepository(_AdoCfg(args.org, args.ado_project, pat))

    # Map story_id -> requirement suite id under the parent suite.
    suites = client.get(f"_apis/testplan/Plans/{args.plan}/suites").get("value", [])
    children = [s for s in suites if (s.get("parentSuite") or {}).get("id") == args.parent_suite]
    story_to_suite = {}
    for s in children:
        m = re.match(r"\s*(\d+)", s.get("name", ""))
        if m:
            story_to_suite[m.group(1)] = s["id"]

    if args.all:
        targets = sorted(story_to_suite.keys())
    elif args.story:
        targets = [args.story]
    else:
        print("Error: --from-ado requires --story <id> or --all"); sys.exit(1)

    print(f"Seeding {len(targets)} baseline(s) from ADO plan {args.plan}...")
    for story_id in targets:
        suite_id = story_to_suite.get(story_id)
        if not suite_id:
            print(f"  Skipping {story_id}: no requirement suite under {args.parent_suite}")
            continue
        tcs = client.get(f"_apis/testplan/Plans/{args.plan}/Suites/{suite_id}/TestCase").get("value", [])
        cases = []
        for t in tcs:
            wi = t.get("workItem", {})
            title = wi.get("name", "")
            test_id = title.split(":", 1)[0].strip() if title else str(wi.get("id"))
            cases.append((test_id, title))
        story = story_repo.get_story(int(story_id))
        bullets = _clean_ac_bullets(story.acceptance_criteria) if story else []
        acs = [(f"AC{i+1}", txt) for i, txt in enumerate(bullets)]
        _write_template(story_id, acs, cases, force=args.force)


def _clean_ac_bullets(bullets: list) -> list:
    """Drop section-header artifacts (e.g. a lone 'Acceptance Criteria:' line)."""
    cleaned = []
    for b in bullets:
        norm = re.sub(r"\s+", " ", (b or "").strip()).lower().rstrip(":")
        if norm in ("acceptance criteria", "ac", "acceptance criterion", "criteria"):
            continue
        if len(norm) < 4:
            continue
        cleaned.append(b.strip())
    return cleaned


def _load_baselines() -> list:
    files = sorted(glob.glob(str(BASELINES_DIR / "*.ac.yaml")))
    baselines = []
    for fp in files:
        with open(fp, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        baselines.append((fp, StoryBaseline.from_dict(data)))
    return baselines


def _write_reports(per_story: list, agg) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    # CSV
    csv_path = OUTPUT_DIR / "ac_coverage_report.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["story_id", "in_scope_acs", "covered_acs", "total_tests",
                    "valid_tests", "recall", "precision", "f1", "uncovered_acs", "spurious_tests"])
        for m in per_story:
            w.writerow([m.story_id, m.in_scope_acs, m.covered_acs, m.total_tests,
                        m.valid_tests, f"{m.recall:.3f}", f"{m.precision:.3f}", f"{m.f1:.3f}",
                        ";".join(m.uncovered_acs), ";".join(m.spurious_tests)])
    # Markdown
    md_path = OUTPUT_DIR / "ac_coverage_report.md"
    rows = ["# AC-Coverage Evaluation\n",
            "| Story | In-scope ACs | Covered | Tests | Valid | Recall | Precision | F1 |",
            "|---|---|---|---|---|---|---|---|"]
    for m in per_story:
        rows.append(f"| {m.story_id} | {m.in_scope_acs} | {m.covered_acs} | {m.total_tests} | "
                    f"{m.valid_tests} | {m.recall:.2f} | {m.precision:.2f} | {m.f1:.2f} |")
    rows.append("")
    rows.append("## Aggregate")
    rows.append(f"- Stories: {agg.stories}")
    rows.append(f"- **Micro** (pooled): recall {agg.micro_recall:.2f}, "
                f"precision {agg.micro_precision:.2f}, F1 {agg.micro_f1:.2f}")
    rows.append(f"- **Macro** (per-story avg): recall {agg.macro_recall:.2f}, "
                f"precision {agg.macro_precision:.2f}, F1 {agg.macro_f1:.2f}")
    rows.append(f"- Totals: {agg.total_covered_acs}/{agg.total_in_scope_acs} ACs covered, "
                f"{agg.total_valid_tests}/{agg.total_tests} valid tests")
    md_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    print(f"\nReports: {md_path}\n         {csv_path}")


def evaluate() -> None:
    baselines = _load_baselines()
    if not baselines:
        print(f"No baselines found in {BASELINES_DIR}. Create one with --make-template --story <id>.")
        sys.exit(1)

    per_story: list = []
    for fp, bl in baselines:
        if not bl.acceptance_criteria:
            print(f"  Skipping {os.path.basename(fp)}: no acceptance_criteria filled in yet.")
            continue
        if not any(t.covers for t in bl.test_labels):
            print(f"  Skipping {os.path.basename(fp)}: no `covers:` labelled yet.")
            continue
        m = evaluate_story(bl)
        per_story.append(m)
        print(f"  {m.story_id}: recall {m.recall:.2f}  precision {m.precision:.2f}  F1 {m.f1:.2f}  "
              f"(covered {m.covered_acs}/{m.in_scope_acs} ACs, valid {m.valid_tests}/{m.total_tests} tests)")
        if m.unknown_ac_refs:
            print(f"      warning: covers references unknown AC ids: {m.unknown_ac_refs}")

    if not per_story:
        print("No baselines had acceptance_criteria filled in. Nothing to score yet.")
        sys.exit(1)

    agg = aggregate(per_story)
    print(f"\nAGGREGATE  micro F1 {agg.micro_f1:.2f} (R {agg.micro_recall:.2f} / P {agg.micro_precision:.2f})  |  "
          f"macro F1 {agg.macro_f1:.2f} (R {agg.macro_recall:.2f} / P {agg.macro_precision:.2f})  "
          f"across {agg.stories} stories")
    _write_reports(per_story, agg)


def main():
    parser = argparse.ArgumentParser(description="Evaluate AC-coverage precision/recall/F1.")
    parser.add_argument("--make-template", action="store_true", help="Seed a baseline template")
    parser.add_argument("--story", help="Story id (with --make-template)")
    parser.add_argument("--from-ado", action="store_true",
                        help="Seed ACs + tests from Azure DevOps (with --story or --all)")
    parser.add_argument("--all", action="store_true", help="Seed every story in the ADO parent suite")
    parser.add_argument("--force", action="store_true", help="Overwrite existing baselines")
    parser.add_argument("--plan", type=int, default=0, help="ADO test plan id (required with --from-ado)")
    parser.add_argument("--parent-suite", type=int, default=0, help="Parent suite id (required with --from-ado)")
    parser.add_argument("--org", default=os.getenv("ADO_ORG", ""), help="ADO organisation (defaults to ADO_ORG)")
    parser.add_argument("--ado-project", default=os.getenv("ADO_PROJECT", ""), help="ADO project (defaults to ADO_PROJECT)")
    args = parser.parse_args()

    if args.make_template and args.from_ado:
        make_templates_from_ado(args)
    elif args.make_template:
        if not args.story:
            print("Error: --make-template requires --story <id> (or add --from-ado --all)")
            sys.exit(1)
        make_template(args.story)
    else:
        evaluate()


if __name__ == "__main__":
    main()
