#!/usr/bin/env python3
"""
Extract a UI element inventory from a running web app (selector grounding).

One-time producer: crawls the live app with Playwright, mocks the backend at the
network layer for deterministic data, and writes inventory.json. The Playwright
script generator later consumes that JSON to ground selectors in real elements.

Prerequisites:
  pip install playwright && playwright install chromium
  # and the target app running, e.g. for gap-trader:
  cd /path/to/gap-trading-forecaster/web && pnpm install && pnpm dev   # serves :3000

Usage:
  python scripts/extract_ui_inventory.py --project gap-trader
  python scripts/extract_ui_inventory.py --project gap-trader --base-url http://localhost:3000 --headed
"""
import os
import sys
from pathlib import Path

from _shared import create_base_parser, load_project_config

from core.interfaces.element_extractor import PageState, NavStep, ApiMock
from infrastructure.ui.playwright_extractor import PlaywrightExtractor

PROJECT_ROOT = Path(__file__).parent.parent


def _resolve(path: str) -> str:
    """Resolve a config-relative path against the project root."""
    p = Path(path)
    return str(p if p.is_absolute() else PROJECT_ROOT / p)


def _build_page_states(raw_states) -> list:
    states = []
    for s in raw_states:
        steps = [
            NavStep(
                kind=step.get("kind", "goto"),
                target=step.get("target", ""),
                role=step.get("role", ""),
                name=step.get("name", ""),
            )
            for step in s.get("steps", [])
        ]
        states.append(PageState(
            name=s.get("name", "page"),
            steps=steps,
            ready_selector=s.get("ready_selector"),
        ))
    return states


def _build_api_mocks(raw_mocks) -> list:
    mocks = []
    for m in raw_mocks:
        body_file = _resolve(m["body_file"])
        if not os.path.exists(body_file):
            print(f"Error: mock body file not found: {body_file}")
            sys.exit(1)
        mocks.append(ApiMock(
            url_glob=m["url_glob"],
            body_file=body_file,
            status=m.get("status", 200),
        ))
    return mocks


def main():
    parser = create_base_parser("Extract a UI element inventory from a running web app.")
    parser.add_argument("--base-url", default=None, help="Override the app base URL")
    parser.add_argument("--output", default=None, help="Override inventory.json output path")
    parser.add_argument("--headed", action="store_true", help="Run a visible browser (debug)")
    args = parser.parse_args()

    config = load_project_config(args.project)
    app = config.application
    ui = app.ui_extraction

    if not ui or not ui.page_states:
        print(f"Error: project '{args.project}' has no application.ui_extraction.page_states configured.")
        sys.exit(1)

    base_url = args.base_url or app.base_url
    if not base_url:
        print("Error: no base_url. Set application.base_url in the config or pass --base-url.")
        sys.exit(1)

    output_path = _resolve(args.output or ui.inventory_path or "output/inventory.json")
    page_states = _build_page_states(ui.page_states)
    api_mocks = _build_api_mocks(ui.api_mocks)

    print(f"Extracting UI inventory for '{app.name}' at {base_url}")
    print(f"  page states: {[s.name for s in page_states]}")
    print(f"  api mocks:   {[m.url_glob for m in api_mocks]}")

    extractor = PlaywrightExtractor(headless=not args.headed)
    try:
        inventory = extractor.extract(base_url, page_states, api_mocks)
    except RuntimeError as e:
        print(f"\nError: {e}")
        sys.exit(1)
    except Exception as e:
        print(f"\nExtraction failed: {e}")
        print("Is the app running? Start it with `pnpm dev` (serves the configured base_url).")
        sys.exit(1)

    inventory.app_name = app.name

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    inventory.save(output_path)

    # Summary
    by_role = {}
    for e in inventory.elements:
        by_role[e.role] = by_role.get(e.role, 0) + 1
    print(f"\nCaptured {len(inventory.elements)} elements -> {output_path}")
    for role, n in sorted(by_role.items(), key=lambda kv: -kv[1]):
        print(f"  {role:14} {n}")


if __name__ == "__main__":
    main()
