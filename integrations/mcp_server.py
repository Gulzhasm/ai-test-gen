#!/usr/bin/env python3
"""
Test Generation MCP Server for GitHub Copilot.

Platform-agnostic server supporting multiple source and target platforms:
- Source platforms: ADO (Azure DevOps), Jira
- Target platforms: ADO, TestRail

Exposes the 3 main workflows as MCP tools:
1. generate_tests - Generate test cases and save to output folder
2. upload_tests - Generate + Upload to target platform test suite
3. check_story - Get story details from source platform

Additional tools:
- list_projects - List available project configurations

Usage:
    # CLI mode (with arguments)
    python3 mcp_server.py <story_id> [project_id]

    # MCP mode (no arguments - for VS Code/Copilot)
    python3 mcp_server.py
"""
import asyncio
import json
import os
import sys
import time
import traceback
from pathlib import Path

# Add project root to path
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Load environment variables
from dotenv import load_dotenv

load_dotenv()

# MCP imports
try:
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp.types import TextContent, Tool
    MCP_AVAILABLE = True
except ImportError:
    MCP_AVAILABLE = False
    print("MCP not installed. Run: pip install mcp", file=sys.stderr)

# Project imports
from core.services.test_generator import GenericTestGenerator
from infrastructure.export.csv_generator import CSVConfig, CSVGenerator
from infrastructure.export.objective_generator import ObjectiveGenerator
from infrastructure.repository_factory import (
    get_story_repository,
    get_test_repositories,
)
from projects.project_config import ProjectConfig, get_sample_cad_config


def load_project_config(project_id: str) -> ProjectConfig:
    """Load project configuration by ID."""
    config_path = PROJECT_ROOT / f"projects/configs/{project_id}.yaml"
    if config_path.exists():
        return ProjectConfig.load_from_yaml(str(config_path))
    elif project_id == "sample-cad":
        print(
            f"WARNING: project '{project_id}' resolved from built-in defaults — "
            f"no YAML found at projects/configs/{project_id}.yaml; "
            f"built-ins may be stale. Create the YAML to silence this.",
            file=sys.stderr
        )
        return get_sample_cad_config()
    else:
        raise ValueError(f"Project config not found: {project_id}")


def ensure_credentials(config: ProjectConfig):
    """Ensure all platform credentials are loaded from environment."""
    # ADO credentials (for source or target)
    if config.source_platform == 'ado' or config.target_platform == 'ado':
        if not config.ado.pat:
            config.ado.pat = os.getenv('ADO_PAT')

    # Jira credentials (for source)
    if config.source_platform == 'jira' and config.jira:
        if not config.jira.api_token:
            config.jira.api_token = os.getenv('JIRA_API_TOKEN')
        if not config.jira.base_url:
            config.jira.base_url = os.getenv('JIRA_BASE_URL', '')
        if not config.jira.email:
            config.jira.email = os.getenv('JIRA_EMAIL', '')

    # TestRail credentials (for target)
    if config.target_platform == 'testrail' and config.testrail:
        if not config.testrail.api_key:
            config.testrail.api_key = os.getenv('TESTRAIL_API_KEY')
        if not config.testrail.base_url:
            config.testrail.base_url = os.getenv('TESTRAIL_BASE_URL', '')
        if not config.testrail.email:
            config.testrail.email = os.getenv('TESTRAIL_EMAIL', '')


def list_available_projects() -> list:
    """List all available project configurations."""
    projects = []
    config_dir = PROJECT_ROOT / "projects/configs"
    if config_dir.exists():
        for yaml_file in config_dir.glob("*.yaml"):
            projects.append(yaml_file.stem)
    if "sample-cad" not in projects:
        projects.append("sample-cad")
    return sorted(projects)


def save_outputs(
    config: ProjectConfig,
    story_id: str,
    title: str,
    test_cases: list,
    output_dir: str = "output"
) -> dict:
    """Save generated outputs to files (CSV, objectives, JSON)."""
    output_path = PROJECT_ROOT / output_dir
    output_path.mkdir(exist_ok=True)

    # Clean title for filename
    safe_title = "".join(c if c.isalnum() or c in ' _-' else '_' for c in title)
    safe_title = safe_title.replace(' ', '_')[:50]
    suffix = "HYBRID"

    output_files = {}

    # CSV export (format depends on target platform)
    csv_path = output_path / f"{story_id}_{safe_title}_{suffix}_TESTS.csv"
    csv_config = CSVConfig(
        area_path=config.ado.area_path if config.target_platform == 'ado' else '',
        assigned_to=config.ado.assigned_to if config.target_platform == 'ado' else '',
        default_state=config.ado.default_state if config.target_platform == 'ado' else 'Design'
    )
    csv_gen = CSVGenerator(config=csv_config)
    csv_gen.generate_csv(test_cases=test_cases, output_file=str(csv_path))
    output_files['csv'] = str(csv_path)

    # Objectives TXT
    obj_path = output_path / f"{story_id}_{safe_title}_{suffix}_OBJECTIVES.txt"
    obj_gen = ObjectiveGenerator(config.objective_key_term_patterns)
    obj_gen.generate_objectives_file(test_cases, str(obj_path))
    output_files['objectives'] = str(obj_path)

    # Debug JSON
    json_path = output_path / f"{story_id}_{safe_title}_{suffix}_DEBUG.json"
    with open(json_path, 'w', encoding='utf-8') as f:
        json.dump({
            'story_id': story_id,
            'title': title,
            'project': config.project_id,
            'application': config.application.name,
            'source_platform': config.source_platform,
            'target_platform': config.target_platform,
            'test_cases': test_cases,
            'mode': 'hybrid'
        }, f, indent=2)
    output_files['debug_json'] = str(json_path)

    return output_files


def _apply_llm_correction(
    config: 'ProjectConfig',
    test_cases: list,
    story_id: str,
    title: str,
    acceptance_criteria: list,
    story_description: str = "",
) -> list:
    """Apply LLM correction to generated test cases."""
    from core.config.environment import EnvironmentConfig
    from core.services.embeddings.test_step_embedder import TestStepEmbedder

    provider_type = config.llm_provider
    api_key = EnvironmentConfig.get_llm_api_key(provider_type)
    if not api_key or api_key == "your-api-key-here":
        print(f"  API key for {provider_type} not configured, skipping LLM correction")
        return test_cases

    try:
        from core.services.llm.corrector import LLMCorrector
        print(f"  Applying LLM corrections via {provider_type} (this may take 30-60 seconds)...")
        corrector = LLMCorrector(
            api_key=api_key,
            model=config.llm_model,
            project_config=config,
            provider_type=provider_type,
        )

        embedder = TestStepEmbedder(
            collection_name=f"test_steps_{config.project_id}"
        )
        reference_steps = embedder.get_reference_steps(title, n_results=10)
        if reference_steps:
            print(f"  Found {len(reference_steps)} reference steps for correction")

        corrected = corrector.correct_test_cases(
            test_cases=test_cases,
            story_id=str(story_id),
            feature_name=title,
            acceptance_criteria=acceptance_criteria,
            reference_steps=reference_steps,
            story_description=story_description,
        )
        print(f"  LLM correction complete: {len(corrected)} test cases")
        return corrected
    except Exception as e:
        print(f"  LLM correction failed: {e}, using rule-based output")
        return test_cases


def _apply_self_judge(
    config: 'ProjectConfig',
    test_cases: list,
    story_title: str,
    story_description: str,
    acceptance_criteria: list,
) -> list:
    """Lightweight self-review using the corrector's own LLM provider."""
    from core.config.environment import EnvironmentConfig
    from core.services.llm.factory import create_llm_provider
    from core.services.quality.self_judge import SelfJudge

    try:
        provider_type = config.llm_provider
        api_key = EnvironmentConfig.get_llm_api_key(provider_type)
        if not api_key or api_key == "your-api-key-here":
            return test_cases

        llm_provider = create_llm_provider(
            provider_type=provider_type,
            model=config.llm_model,
            api_key=api_key,
            timeout=90,
        )
        if not llm_provider:
            return test_cases

        print(f"\n  Self-judge: Reviewing {len(test_cases)} test cases with {provider_type}/{config.llm_model}")

        self_judge = SelfJudge(llm_provider=llm_provider)
        verdict = self_judge.evaluate_and_fix(
            test_cases=test_cases,
            acceptance_criteria=acceptance_criteria,
            story_title=story_title,
            story_description=story_description,
        )

        status = "PASSED" if verdict.passed else "FIXED"
        print(
            f"  Self-judge: {status} — {verdict.total_issues} issues "
            f"({verdict.critical_count} critical, {verdict.major_count} major, "
            f"{verdict.minor_count} minor)"
        )

        if verdict.corrected_test_cases:
            return verdict.corrected_test_cases
        return test_cases

    except Exception as e:
        print(f"  Self-judge: Failed ({e}), continuing with uncorrected tests")
        return test_cases


def _apply_judge_validation(
    config: 'ProjectConfig',
    test_cases: list,
    story_data: dict,
    acceptance_criteria: list,
) -> list:
    """Apply Judge LLM validation after LLM correction, before CSV generation."""
    from core.config.environment import EnvironmentConfig
    from core.services.llm.factory import create_llm_provider
    from core.services.quality.judge import LLMJudge

    try:
        judge_api_key = EnvironmentConfig.get_llm_api_key(config.judge_provider)
        if not judge_api_key or judge_api_key == "your-api-key-here":
            print(f"  Judge: API key for {config.judge_provider} not configured, skipping")
            return test_cases

        judge_provider = create_llm_provider(
            provider_type=config.judge_provider,
            model=config.judge_model,
            timeout=config.judge_timeout,
            max_retries=2,
            api_key=judge_api_key,
        )

        if not judge_provider:
            print("  Judge: LLM provider unavailable, skipping validation")
            return test_cases

        judge = LLMJudge(
            llm_provider=judge_provider,
            max_rounds=config.judge_max_rounds,
            auto_fix=config.judge_auto_fix,
        )

        print(f"\n  Judge: Validating {len(test_cases)} test cases with {config.judge_provider}/{config.judge_model}")

        verdict = judge.evaluate_and_fix(
            test_cases=test_cases,
            story_data=story_data,
            acceptance_criteria=acceptance_criteria,
            app_config=config.application,
            rules=config.rules,
        )

        status = "PASSED" if verdict.passed else "ISSUES REMAIN"
        print(
            f"  Judge: {status} after {verdict.rounds_used} round(s) "
            f"— {verdict.total_issues} issues "
            f"({verdict.critical_count} critical, {verdict.major_count} major, "
            f"{verdict.minor_count} minor)"
        )

        if verdict.corrected_test_cases:
            return verdict.corrected_test_cases
        return test_cases

    except Exception as e:
        print(f"  Judge: Validation failed ({e}), using uncorrected tests")
        return test_cases


async def generate_tests_for_story(
    story_id: str,
    project_id: str = "sample-cad"
) -> dict:
    """
    WORKFLOW 1: Generate test cases for a story and save to output folder.

    Args:
        story_id: Work item ID from source platform (ADO/Jira)
        project_id: Project configuration ID

    Returns:
        Dict with generated test cases and output file paths
    """
    try:
        config = load_project_config(project_id)
        ensure_credentials(config)

        # Use repository factory for platform-agnostic story fetching
        story_repo = get_story_repository(config)
        story = story_repo.get_story(int(story_id))

        if not story:
            return {"error": f"Story {story_id} not found in {config.source_platform.upper()}"}

        criteria = story.acceptance_criteria
        if not criteria:
            return {"error": "No acceptance criteria found in story"}

        # Generate test cases
        generator = GenericTestGenerator(config)
        story_data = {
            'story_id': story_id,
            'title': story.title,
            'description': story.description or ""
        }
        test_cases = generator.generate_test_cases(story_data, criteria)

        # Optional LLM correction
        if config.llm_enabled:
            test_cases = _apply_llm_correction(
                config, test_cases, story_id, story.title, criteria,
                story_description=story.description or ""
            )

        # Judge validation (cross-LLM review)
        if config.judge_enabled:
            test_cases = _apply_judge_validation(
                config, test_cases, story_data, criteria
            )

        # Self-judge (final cleanup using corrector's own LLM)
        if config.self_judge_enabled and config.llm_enabled:
            test_cases = _apply_self_judge(
                config, test_cases,
                story_title=story.title,
                story_description=story.description or "",
                acceptance_criteria=criteria,
            )

        # Save outputs to files
        output_files = save_outputs(
            config=config,
            story_id=story_id,
            title=story.title,
            test_cases=test_cases,
            output_dir=config.output_dir or "output"
        )

        # Generate preview strings
        csv_config = CSVConfig(
            area_path=config.ado.area_path if config.target_platform == 'ado' else '',
            assigned_to=config.ado.assigned_to if config.target_platform == 'ado' else '',
            default_state=config.ado.default_state if config.target_platform == 'ado' else 'Design'
        )
        csv_gen = CSVGenerator(config=csv_config)
        csv_content = csv_gen.generate_csv_string(test_cases)
        obj_gen = ObjectiveGenerator(config.objective_key_term_patterns)
        objectives = obj_gen.generate_objectives_string(test_cases)

        return {
            "success": True,
            "workflow": "generate",
            "story_id": story_id,
            "story_title": story.title,
            "project": project_id,
            "source_platform": config.source_platform,
            "target_platform": config.target_platform,
            "test_count": len(test_cases),
            "acceptance_criteria_count": len(criteria),
            "output_files": output_files,
            "test_cases": [
                {"id": tc["id"], "title": tc["title"], "step_count": len(tc.get("steps", []))}
                for tc in test_cases
            ],
            "csv_preview": csv_content[:2000] + "..." if len(csv_content) > 2000 else csv_content,
            "objectives_preview": objectives[:1000] + "..." if len(objectives) > 1000 else objectives
        }

    except Exception as e:
        return {"error": str(e), "details": traceback.format_exc()}


async def upload_tests_for_story(
    story_id: str,
    project_id: str = "sample-cad",
    dry_run: bool = False
) -> dict:
    """
    WORKFLOW 2: Generate test cases and upload to target platform test suite.

    Args:
        story_id: Work item ID from source platform
        project_id: Project configuration ID
        dry_run: If True, preview without uploading

    Returns:
        Dict with upload results
    """
    try:
        config = load_project_config(project_id)
        ensure_credentials(config)

        target_platform = config.target_platform.upper()

        # Use repository factory for platform-agnostic operations
        story_repo = get_story_repository(config)
        suite_repo, case_repo = get_test_repositories(config)

        # Step 1: Find or create test suite/section
        suite_info = suite_repo.find_suite_by_story_id(int(story_id))

        if not suite_info:
            # Auto-create test suite
            story = story_repo.get_story(int(story_id))
            story_title = story.title if story else f"Story {story_id}"
            suite_name = f"{story_id} : {story_title}"

            if target_platform == 'ADO':
                # For ADO, use TestSuiteCreator
                from projects.test_suite_creator import TestSuiteCreator
                suite_creator = TestSuiteCreator(config)
                plan_info, suite_info_obj = suite_creator.create_test_organization(
                    story_id=str(story_id),
                    story_name=story_title
                )
                suite_info = {
                    'id': suite_info_obj.id,
                    'name': suite_info_obj.name,
                    'plan_id': plan_info.id
                }
            else:
                # For TestRail, create section via repository
                suite_info = suite_repo.create_suite(
                    plan_id=config.testrail.suite_id if config.testrail else 0,
                    suite_name=suite_name,
                    story_id=int(story_id)
                )

        # Step 2: Generate test cases
        gen_result = await generate_tests_for_story(story_id, project_id)
        if "error" in gen_result:
            return gen_result

        # Load full test cases from debug JSON
        debug_json_path = gen_result['output_files']['debug_json']
        with open(debug_json_path, 'r') as f:
            debug_data = json.load(f)
        test_cases = debug_data['test_cases']

        if dry_run:
            return {
                "success": True,
                "workflow": "upload",
                "mode": "dry_run",
                "story_id": story_id,
                "project": project_id,
                "target_platform": target_platform,
                "suite_info": suite_info,
                "test_count": len(test_cases),
                "output_files": gen_result['output_files'],
                "would_create": [tc['id'] for tc in test_cases]
            }

        # Step 3: Upload test cases using repository
        obj_gen = ObjectiveGenerator(config.objective_key_term_patterns)
        created = []
        failed = []

        plan_id = suite_info.get('plan_id', 0)
        suite_id = suite_info['id']

        for tc in test_cases:
            tc_id = tc.get('id', '')
            title = tc.get('title', '')
            steps = tc.get('steps', [])
            objective = tc.get('objective', '')

            # Format objective for platform
            formatted_objective = obj_gen.format_objective_for_ado(objective) if objective and target_platform == 'ADO' else objective

            try:
                # Create test case using repository
                work_item_id = case_repo.create_test_case(
                    title=title,
                    steps=steps,
                    objective=formatted_objective,
                    section_id=suite_id
                )

                if work_item_id:
                    # Add to suite (ADO needs explicit linking; TestRail handles via section_id)
                    if suite_repo.add_test_case_to_suite(plan_id, suite_id, work_item_id):
                        created.append({'id': work_item_id, 'tc_id': tc_id})
                    else:
                        failed.append({'tc_id': tc_id, 'error': 'Failed to add to suite'})
                else:
                    failed.append({'tc_id': tc_id, 'error': 'Failed to create'})
            except Exception as e:
                failed.append({'tc_id': tc_id, 'error': str(e)})

            time.sleep(0.3)  # Rate limiting

        return {
            "success": True,
            "workflow": "upload",
            "mode": "live",
            "story_id": story_id,
            "project": project_id,
            "target_platform": target_platform,
            "suite_info": suite_info,
            "created_count": len(created),
            "failed_count": len(failed),
            "created": created,
            "failed": failed,
            "output_files": gen_result['output_files']
        }

    except Exception as e:
        return {"error": str(e), "details": traceback.format_exc()}


async def get_story_details(story_id: str, project_id: str = "sample-cad") -> dict:
    """
    WORKFLOW 3: Get story details from source platform including acceptance criteria.

    Args:
        story_id: Work item ID
        project_id: Project configuration ID

    Returns:
        Dict with story details
    """
    try:
        config = load_project_config(project_id)
        ensure_credentials(config)

        # Use repository factory for platform-agnostic story fetching
        story_repo = get_story_repository(config)
        story = story_repo.get_story(int(story_id))

        if not story:
            return {"error": f"Story {story_id} not found in {config.source_platform.upper()}"}

        return {
            "success": True,
            "story_id": story_id,
            "source_platform": config.source_platform,
            "title": story.title,
            "description": story.description[:500] + "..." if story.description and len(story.description) > 500 else story.description,
            "acceptance_criteria": story.acceptance_criteria,
            "ac_count": len(story.acceptance_criteria)
        }

    except Exception as e:
        return {"error": str(e), "details": traceback.format_exc()}


async def create_bug_from_file(
    bug_file: str,
    project_id: str = "sample-cad",
    upload: bool = False,
    story_id: str = None,
    dry_run: bool = False
) -> dict:
    """
    WORKFLOW 4: Create a formatted bug report from a structured .txt file.

    Args:
        bug_file: Path to structured .txt bug file
        project_id: Project configuration ID
        upload: Whether to upload to ADO
        story_id: Optional parent story ID to link to
        dry_run: Preview without uploading

    Returns:
        Dict with bug report details and output file path
    """
    try:
        from core.application.use_cases.bug_formatter import BugHtmlFormatter
        from core.application.use_cases.bug_parser import BugFileParser

        config = load_project_config(project_id)
        ensure_credentials(config)

        # Parse
        parser = BugFileParser()
        bug = parser.parse(bug_file)

        errors = bug.validate()
        if errors:
            return {"error": f"Validation errors: {'; '.join(errors)}"}

        if story_id:
            bug.story_id = int(story_id)

        # Format
        formatter = BugHtmlFormatter()
        html_content = formatter.format(bug)

        # Save locally
        output_dir = PROJECT_ROOT / (config.output_dir or "output")
        output_dir.mkdir(exist_ok=True)
        safe_title = "".join(c if c.isalnum() or c in ' _-' else '_' for c in bug.title)
        safe_title = safe_title.replace(' ', '_')[:60]
        html_path = output_dir / f"BUG_{safe_title}.html"
        html_path.write_text(html_content, encoding='utf-8')

        result = {
            "success": True,
            "workflow": "create-bug",
            "title": bug.title,
            "issue": bug.issue,
            "steps_count": len(bug.steps),
            "attachments": bug.attachments,
            "html_path": str(html_path),
            "uploaded": False
        }

        # Upload if requested (skip if dry_run)
        if upload and not dry_run:
            from infrastructure.ado.ado_bug_repository import ADOBugRepository
            bug_repo = ADOBugRepository(config.ado)
            bug_id = bug_repo.create_bug(
                bug=bug,
                repro_steps_html=html_content,
                iteration_path=bug.iteration
            )
            if bug_id:
                bug_url = bug_repo.get_bug_url(bug_id)
                result["uploaded"] = True
                result["bug_id"] = bug_id
                result["bug_url"] = bug_url

                if bug.story_id:
                    linked = bug_repo.link_bug_to_story(bug_id, bug.story_id)
                    result["linked_to_story"] = bug.story_id if linked else None
            else:
                result["upload_error"] = "Failed to create bug in ADO"

        return result

    except Exception as e:
        return {"error": str(e), "details": traceback.format_exc()}


def run_cli():
    """Run in CLI mode (when arguments provided).

    Supports both styles:
        python3 mcp_server.py <story_id> [project_id]
        python3 mcp_server.py generate --story-id <id> --project <project>
    """
    import argparse

    # Check for command-style invocation
    if len(sys.argv) > 1 and sys.argv[1] in ('generate', 'upload', 'check', 'list'):
        command = sys.argv[1]
        parser = argparse.ArgumentParser(description='Test Generation MCP Server - CLI Mode')
        parser.add_argument('command', help='Command to run')
        parser.add_argument('--story-id', '--story', dest='story_id', help='Story ID from source platform')
        parser.add_argument('--project', default='sample-cad', help='Project config ID')
        parser.add_argument('--dry-run', action='store_true', help='Preview without uploading')

        args = parser.parse_args()

        if command == 'list':
            projects = list_available_projects()
            print("\nAvailable projects:")
            for p in projects:
                try:
                    cfg = load_project_config(p)
                    print(f"  - {p} (source: {cfg.source_platform}, target: {cfg.target_platform})")
                except Exception:
                    print(f"  - {p}")
            return True

        if not args.story_id:
            print("Error: --story-id is required for generate/upload/check commands")
            return False

        story_id = args.story_id
        project = args.project

    elif len(sys.argv) > 1:
        # Positional style: mcp_server.py <story_id> [project_id]
        story_id = sys.argv[1]
        project = sys.argv[2] if len(sys.argv) > 2 else "sample-cad"
        command = 'generate'
    else:
        return False

    # Load config to show platforms
    try:
        cfg = load_project_config(project)
        source_platform = cfg.source_platform.upper()
        target_platform = cfg.target_platform.upper()
    except Exception:
        source_platform = 'UNKNOWN'
        target_platform = 'UNKNOWN'

    print("\nMCP Test Generator - CLI Mode")
    print(f"Command: {command}")
    print(f"Story ID: {story_id}")
    print(f"Project: {project}")
    print(f"Source Platform: {source_platform}")
    print(f"Target Platform: {target_platform}\n")

    if command == 'generate':
        result = asyncio.run(generate_tests_for_story(story_id, project))
    elif command == 'upload':
        dry_run = '--dry-run' in sys.argv
        result = asyncio.run(upload_tests_for_story(story_id, project, dry_run=dry_run))
    elif command == 'check':
        result = asyncio.run(get_story_details(story_id, project))
    else:
        print(f"Unknown command: {command}")
        return False

    if result.get("success"):
        print("\nOperation complete")
        print(f"  Test cases: {result.get('test_count', 'N/A')}")
        if 'output_files' in result:
            print("  Output files:")
            for key, path in result.get('output_files', {}).items():
                print(f"    {key}: {path}")

    print(json.dumps(result, indent=2))
    return True


if MCP_AVAILABLE:
    server = Server("test-gen")

    @server.list_tools()
    async def list_tools():
        """List available MCP tools."""
        return [
            Tool(
                name="generate_tests",
                description="WORKFLOW 1: Generate test cases for a user story. Saves CSV, objectives, and JSON files to output folder. Does NOT upload to target platform.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "story_id": {
                            "type": "string",
                            "description": "The work item ID from source platform (e.g., '272889')"
                        },
                        "project": {
                            "type": "string",
                            "description": "Project configuration ID (default: 'sample-cad')",
                            "default": "sample-cad"
                        }
                    },
                    "required": ["story_id"]
                }
            ),
            Tool(
                name="upload_tests",
                description="WORKFLOW 2: Generate test cases AND upload to target platform test suite. Creates test suite if it doesn't exist. Use dry_run=true to preview without uploading.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "story_id": {
                            "type": "string",
                            "description": "The work item ID from source platform (e.g., '272889')"
                        },
                        "project": {
                            "type": "string",
                            "description": "Project configuration ID (default: 'sample-cad')",
                            "default": "sample-cad"
                        },
                        "dry_run": {
                            "type": "boolean",
                            "description": "If true, preview without uploading (default: false)",
                            "default": False
                        }
                    },
                    "required": ["story_id"]
                }
            ),
            Tool(
                name="check_story",
                description="WORKFLOW 3: Get details about a user story from source platform, including acceptance criteria.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "story_id": {
                            "type": "string",
                            "description": "The work item ID from source platform"
                        },
                        "project": {
                            "type": "string",
                            "description": "Project configuration ID",
                            "default": "sample-cad"
                        }
                    },
                    "required": ["story_id"]
                }
            ),
            Tool(
                name="list_projects",
                description="List all available project configurations for test generation.",
                inputSchema={
                    "type": "object",
                    "properties": {}
                }
            ),
            Tool(
                name="create_bug",
                description="WORKFLOW 4: Create a formatted bug report from a structured .txt file. Formats to the configured project's bug report template and optionally uploads to ADO.",
                inputSchema={
                    "type": "object",
                    "properties": {
                        "bug_file": {
                            "type": "string",
                            "description": "Path to structured .txt bug file"
                        },
                        "project": {
                            "type": "string",
                            "description": "Project configuration ID (default: 'sample-cad')",
                            "default": "sample-cad"
                        },
                        "upload": {
                            "type": "boolean",
                            "description": "Upload bug to ADO (default: false)",
                            "default": False
                        },
                        "story_id": {
                            "type": "string",
                            "description": "Link bug to parent story ID (optional)"
                        },
                        "dry_run": {
                            "type": "boolean",
                            "description": "Preview without uploading (default: false)",
                            "default": False
                        }
                    },
                    "required": ["bug_file"]
                }
            )
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):
        """Handle tool calls."""
        if name == "generate_tests":
            result = await generate_tests_for_story(
                story_id=arguments["story_id"],
                project_id=arguments.get("project", "sample-cad")
            )
            return [TextContent(type="text", text=json.dumps(result, indent=2))]

        elif name == "upload_tests":
            result = await upload_tests_for_story(
                story_id=arguments["story_id"],
                project_id=arguments.get("project", "sample-cad"),
                dry_run=arguments.get("dry_run", False)
            )
            return [TextContent(type="text", text=json.dumps(result, indent=2))]

        elif name == "check_story":
            result = await get_story_details(
                story_id=arguments["story_id"],
                project_id=arguments.get("project", "sample-cad")
            )
            return [TextContent(type="text", text=json.dumps(result, indent=2))]

        elif name == "list_projects":
            projects = list_available_projects()
            project_details = []
            for p in projects:
                try:
                    cfg = load_project_config(p)
                    project_details.append({
                        "id": p,
                        "source_platform": cfg.source_platform,
                        "target_platform": cfg.target_platform,
                        "application": cfg.application.name
                    })
                except Exception:
                    project_details.append({"id": p, "source_platform": "unknown", "target_platform": "unknown"})

            return [TextContent(
                type="text",
                text=json.dumps({
                    "available_projects": project_details,
                    "default": "sample-cad"
                }, indent=2)
            )]

        elif name == "create_bug":
            result = await create_bug_from_file(
                bug_file=arguments["bug_file"],
                project_id=arguments.get("project", "sample-cad"),
                upload=arguments.get("upload", False),
                story_id=arguments.get("story_id"),
                dry_run=arguments.get("dry_run", False)
            )
            return [TextContent(type="text", text=json.dumps(result, indent=2))]

        else:
            return [TextContent(type="text", text=f"Unknown tool: {name}")]

    async def main():
        """Run the MCP server."""
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    if len(sys.argv) > 1:
        run_cli()
    elif MCP_AVAILABLE:
        asyncio.run(main())
    else:
        print("MCP not available. Install with: pip install mcp")
        print("\nUsage: python3 mcp_server.py <story_id> [project_id]")
        print("\nAvailable projects:")
        for p in list_available_projects():
            print(f"  - {p}")
