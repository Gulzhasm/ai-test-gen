#!/usr/bin/env python3
"""
Generate a standalone Page Object Model (POM) Playwright project from a UI inventory.

Pipeline: load config + inventory.json -> bucket elements -> deterministic page
objects -> scaffold project + fixtures -> LLM specs (grounded to the page-object
API) -> optionally run `npx playwright test`.

Prereq: run scripts/extract_ui_inventory.py first to produce inventory.json.

Usage:
  python scripts/generate_ui_automation.py --project gap-trader
  python scripts/generate_ui_automation.py --project gap-trader --run --base-url http://localhost:3001
  python scripts/generate_ui_automation.py --project gap-trader --test-cases my_cases.json
"""
import json
import os
import sys
from pathlib import Path

from _shared import create_base_parser, load_project_config

from core.config.environment import EnvironmentConfig
from infrastructure.export.pom.pom_generator import PomGenerator
from infrastructure.export.pom.playwright_runner import PlaywrightRunner

PROJECT_ROOT = Path(__file__).parent.parent


def _resolve(path: str) -> str:
    p = Path(path)
    return str(p if p.is_absolute() else PROJECT_ROOT / p)


# Built-in demo test cases (used when --test-cases is not supplied) so the project
# generates + runs out of the box against the gap-forecaster app.
DEMO_TEST_CASES = [
    {
        "id": "AC1",
        "title": "Scanner / Run pre-market scan",
        "steps": [
            {"action": "Click the Scan button", "expected": "The results table with a Ticker column is visible"},
        ],
    },
    {
        "id": "AC5",
        "title": "Navigation / View the trade journal",
        "steps": [
            {"action": "Open the Journal tab", "expected": "The Trade journal heading is visible"},
        ],
    },
    {
        "id": "AC10",
        "title": "Navigation / View performance stats",
        "steps": [
            {"action": "Open the Stats tab", "expected": "The Win rate stat is visible"},
        ],
    },
]


def main():
    parser = create_base_parser("Generate a POM Playwright project from a UI inventory.")
    parser.add_argument("--test-cases", default=None, help="Path to a JSON array of test cases")
    parser.add_argument("--story-id", default="DEMO", help="Story id for the generated spec file")
    parser.add_argument("--feature", default="Gap Forecaster UI", help="Feature name for the spec")
    parser.add_argument("--run", action="store_true", help="Run npx playwright test after generating")
    parser.add_argument("--base-url", default=None, help="Base URL when running specs")
    args = parser.parse_args()

    config = load_project_config(args.project)
    app = config.application
    ui = app.ui_extraction
    if not ui or not ui.pom_project_path:
        print(f"Error: project '{args.project}' has no application.ui_extraction.pom.project_path configured.")
        sys.exit(1)

    inventory_path = _resolve(ui.inventory_path)
    if not os.path.exists(inventory_path):
        print(f"Error: inventory not found at {inventory_path}. Run scripts/extract_ui_inventory.py first.")
        sys.exit(1)

    # Resolve API-mock body files to absolute paths.
    api_mocks = [{"url_glob": m["url_glob"], "body_file": _resolve(m["body_file"])} for m in ui.api_mocks]
    tab_names = [s.get("name") for s in ui.page_states if s.get("name")]

    provider_type = getattr(config, "llm_provider", None) or os.getenv("LLM_PROVIDER", "openai")
    api_key = EnvironmentConfig.get_llm_api_key(provider_type)

    gen = PomGenerator(
        project_path=ui.pom_project_path,
        app_name=app.name,
        inventory_path=inventory_path,
        tab_names=tab_names,
        api_mocks=api_mocks,
        provider_type=provider_type,
        model=getattr(config, "llm_model", None),
        api_key=api_key,
    )

    print(f"Generating POM project for '{app.name}' at {ui.pom_project_path}")
    gen.ensure_project()

    if args.test_cases:
        with open(_resolve(args.test_cases), "r", encoding="utf-8") as f:
            test_cases = json.load(f)
    else:
        test_cases = DEMO_TEST_CASES
        print("  Using built-in demo test cases (pass --test-cases to override).")

    gen.generate_spec(test_cases, story_id=args.story_id, feature_name=args.feature)

    if args.run or ui.pom_run_after_generate:
        print("\nRunning Playwright in the generated project...")
        runner = PlaywrightRunner(ui.pom_project_path)
        summary = runner.run(base_url=args.base_url or app.base_url)
        print(f"\nResult: passed={summary['passed']} failed={summary['failed']} "
              f"total={summary['total']} (exit {summary['returncode']})")
        if not summary["ok"]:
            if summary.get("stderr_tail"):
                print("stderr:\n" + summary["stderr_tail"])
            sys.exit(1)


if __name__ == "__main__":
    main()
