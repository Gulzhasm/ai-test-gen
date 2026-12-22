#!/usr/bin/env python3
"""
Generic Test Case Workflows - Multi-Project Support

Enhanced workflow engine supporting:
1. Multiple project configurations (YAML-based)
2. Application discovery for new projects
3. Auto test suite creation (for projects without QA Prep)
4. Backward compatibility with existing SampleCAD usage

Usage:
    # Using default project (sample-cad)
    python3 workflows.py generate --story-id 272973

    # Using specific project
    python3 workflows.py generate --story-id 12345 --project mediapedia-us

    # Initialize new project
    python3 workflows.py init-project --name "My App" --org "myorg" --project "MyProject"

    # Discover project from stories
    python3 workflows.py discover --story-id 12345 --project-name "mediapedia-us"
"""  # noqa: EXE001
import argparse
import glob
import json
import os
import re
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv()

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent))

from core.services.embeddings.test_step_embedder import TestStepEmbedder
from projects import ApplicationDiscovery, ProjectConfig, get_project_manager
from projects.test_suite_creator import TestSuiteCreator


class WorkflowStatus(Enum):
    SUCCESS = "success"
    FAILED = "failed"
    PARTIAL = "partial"


@dataclass
class WorkflowResult:
    """Result of workflow execution."""
    status: WorkflowStatus
    message: str
    data: dict[str, Any] = None

    def __post_init__(self):
        if self.data is None:
            self.data = {}


class IWorkflow(ABC):
    """Interface for all workflows."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Workflow name."""

    @property
    @abstractmethod
    def description(self) -> str:
        """Workflow description."""

    @abstractmethod
    def execute(self, config: ProjectConfig, **kwargs) -> WorkflowResult:
        """Execute the workflow with project configuration."""

    @abstractmethod
    def validate_inputs(self, **kwargs) -> str | None:
        """Validate inputs. Returns error message or None if valid."""


class GenerateWorkflow(IWorkflow):
    """
    Generate test cases using project configuration.
    Uses GenericTestGenerator for project-agnostic generation.
    """

    @property
    def name(self) -> str:
        return "generate"

    @property
    def description(self) -> str:
        return "Generate test cases using project configuration"

    def validate_inputs(self, **kwargs) -> str | None:
        story_id = kwargs.get('story_id')
        if not story_id:
            return "story_id is required"
        if not isinstance(story_id, int) or story_id <= 0:
            return "story_id must be a positive integer"
        return None

    def _ensure_credentials(self, config: ProjectConfig):
        """Ensure all platform credentials are loaded from environment."""
        # ADO credentials
        if not config.ado.pat:
            config.ado.pat = os.getenv('ADO_PAT')

        # Jira credentials
        if config.jira and not config.jira.api_token:
            config.jira.api_token = os.getenv('JIRA_API_TOKEN')

        # TestRail credentials
        if config.testrail and not config.testrail.api_key:
            config.testrail.api_key = os.getenv('TESTRAIL_API_KEY')

    def execute(self, config: ProjectConfig, **kwargs) -> WorkflowResult:
        from core.services import GenericTestGenerator
        from core.services.llm.prompt_builder import (
            clean_acceptance_criteria,
            split_scope,
        )
        from core.services.platform_scope import select_story_platforms
        from core.services.quality.output_gate import OutputQualityGate
        from infrastructure import get_story_repository

        story_id = kwargs['story_id']
        output_dir = kwargs.get('output_dir') or config.output_dir or 'output'
        skip_correction = kwargs.get('skip_correction', False)

        # Determine source platform
        source_platform = config.source_platform.upper()

        print("\nWorkflow: Generate Test Cases")
        print(f"Project: {config.project_id} ({config.application.name})")
        print(f"Source Platform: {source_platform}")
        print(f"Story ID: {story_id}")
        print(f"Mode: {'Rule-based only' if skip_correction else 'Rule-based + LLM Correction'}\n")

        # Step 1: Fetch story data using platform-appropriate repository
        print(f"[1/3] Fetching story data from {source_platform}...")
        try:
            # Ensure credentials are set from environment
            self._ensure_credentials(config)

            story_repo = get_story_repository(config)
            story = story_repo.get_story(story_id)
            if not story:
                return WorkflowResult(
                    status=WorkflowStatus.FAILED,
                    message=f"Failed to fetch story {story_id} from {source_platform}"
                )
            qa_prep = story_repo.get_qa_prep(story_id) or ''
        except Exception as e:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message=f"Failed to fetch story from {source_platform}: {e}"
            )

        title = story.title
        acceptance_criteria = story.acceptance_criteria
        qa_rules = getattr(config, 'qa_rules', None)
        strict = bool(getattr(qa_rules, 'strict_grounding', False))

        # Requirement documents kept outside the work item (e.g. story-results/<id>.md
        # in the application repo) — the source for details the story text leaves open.
        requirement_docs_block, requirement_docs_text, requirement_doc_paths, story_result_text = "", "", [], ""
        requirement_docs_version = ""
        if (getattr(config, 'requirement_docs', None) or {}).get('enabled'):
            try:
                from infrastructure.docs.requirement_docs import RequirementDocsLoader
                docs = RequirementDocsLoader(
                    config.requirement_docs, config.ado.organization, config.ado.project
                ).load(story_id)
                requirement_docs_block = docs.prompt_block(int(config.requirement_docs.get('max_chars', 120000)))
                requirement_docs_text = docs.grounding_text()
                requirement_doc_paths = docs.paths()
                story_result_text = docs.story_result_text()
                requirement_docs_version = docs.version
                print(f"  Requirement docs: {len(requirement_doc_paths)} document(s)"
                      + (f" — {', '.join(requirement_doc_paths[:4])}{'...' if len(requirement_doc_paths) > 4 else ''}"
                         if requirement_doc_paths else " (none found for this story)"))
                if config.requirement_docs.get('source') == 'ado_git':
                    print(f"  Requirement docs version: {requirement_docs_version[:12] or 'unknown (not cached)'}")
            except Exception as e:  # noqa: BLE001 - docs are an enrichment, never fatal
                print(f"  Requirement docs: not loaded ({e})")
        self._open_questions = []

        print(f"  Title: {title}")
        print(f"  Acceptance Criteria: {len(acceptance_criteria)} items")
        print(f"  QA Prep: {'Found' if qa_prep else 'Not found (will auto-generate)'}")

        if not acceptance_criteria:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message="No acceptance criteria found"
            )

        # Step 2: Generate test cases using GenericTestGenerator
        print("\n[2/3] Generating test cases...")
        generator = GenericTestGenerator(config)
        # Include description in story_data for proper entry point detection
        description = getattr(story, 'description', '') or ''
        test_cases = generator.generate_test_cases(
            story_data={'story_id': story_id, 'title': title, 'description': description},
            criteria=acceptance_criteria,
            qa_prep_content=qa_prep
        )
        print(f"  Generated {len(test_cases)} test cases")

        # Inputs every LLM layer shares: the feature name (not the raw story
        # title), the cleaned in-scope ACs (the numbering ac_refs and the judge
        # use) and the platforms this story is in scope for.
        feature_name = generator._extract_feature_name(title)
        in_scope_acs, _ = split_scope(clean_acceptance_criteria(acceptance_criteria))
        in_scope_acs = in_scope_acs or list(acceptance_criteria)
        story_platforms = select_story_platforms(
            config.application.supported_platforms,
            in_scope_acs + [feature_name],
            getattr(config.application, 'platform_aliases', None),
        )
        print(f"  Platforms in scope: {', '.join(story_platforms) or 'none configured'}")
        story_data = {'story_id': story_id, 'title': title, 'description': description,
                      'platforms': story_platforms,
                      'requirement_docs': requirement_docs_block, 'strict_grounding': strict,
                      'legacy_terms': list(getattr(qa_rules, 'legacy_terms', []) or []) if strict else []}

        # Deterministic reviewer rules, grounded in the story text + requirement docs
        rule_checker = None
        if strict:
            from core.services.quality.qa_rules_checker import QARulesChecker, QARulesConfig, to_judge_issues
            grounding = "\n".join([title, description, "\n".join(acceptance_criteria), requirement_docs_text])
            rules_cfg = QARulesConfig(legacy_terms=list(qa_rules.legacy_terms), synonyms=dict(qa_rules.synonyms))
            checker = QARulesChecker(grounding, rules_cfg, ac_count=len(in_scope_acs),
                                     ac_texts=in_scope_acs, docs_text=story_result_text)

            def rule_checker(tcs, _checker=checker):
                return to_judge_issues(_checker.check(tcs))

        # Optional LLM correction
        if not skip_correction and config.llm_enabled:
            test_cases = self._apply_llm_correction(
                config, test_cases, story_id, title, acceptance_criteria, qa_prep,
                story_description=description, feature_name=feature_name,
                requirement_docs=requirement_docs_block,
            )

        # Judge validation (cross-LLM review)
        verdict = None
        if config.judge_enabled:
            test_cases, verdict = self._apply_judge_validation(
                config, test_cases,
                story_data=story_data,
                acceptance_criteria=in_scope_acs,
                feature_name=feature_name,
                rule_checker=rule_checker,
            )

        # Self-judge (final cleanup using corrector's own LLM)
        if config.self_judge_enabled and config.llm_enabled:
            test_cases = self._apply_self_judge(
                config, test_cases,
                story_title=title,
                story_description=description,
                acceptance_criteria=acceptance_criteria
            )

        # Drop fabricated filler tests and duplicates regardless of source layer
        test_cases = self._filter_irrelevant_tests(
            test_cases, acceptance_criteria,
            getattr(config.application, 'unavailable_features', []),
            config.application.supported_platforms,
            getattr(config.application, 'platform_aliases', None),
        )
        self._open_questions = self._reconcile_open_questions(self._open_questions, test_cases, story_id)

        # Deterministic gate: the same rules on every run, whatever the LLMs did
        gate = OutputQualityGate(
            config.application, config.rules, story_platforms, len(in_scope_acs)
        ).run(test_cases)
        self._print_gate(gate)

        rule_findings = []
        if strict:
            from core.services.quality.qa_rules_checker import summarize
            rule_findings = checker.check(test_cases)
            rs = summarize(rule_findings)
            print(f"  Reviewer rules: {rs['errors']} error(s), {rs['warnings']} warning(s) {rs['by_rule']}")

        # Step 3: Save outputs
        print("\n[3/3] Saving outputs...")
        output_files = self._save_outputs(
            config, story_id, title, description, acceptance_criteria,
            test_cases, output_dir, skip_correction,
            story_repo=story_repo,
            qa_prep_exists=bool(qa_prep),
            extra_debug={'requirement_docs': requirement_doc_paths,
                         'requirement_docs_version': requirement_docs_version,
                         'open_questions': self._open_questions},
        )
        output_files['quality_report'] = self._save_quality_report(
            output_dir, story_id, story_platforms, in_scope_acs, verdict, gate,
            rule_findings=rule_findings if strict else None,
            sources={"requirement_docs": requirement_doc_paths,
                     "requirement_docs_version": requirement_docs_version,
                     "generator": f"{config.llm_provider}/{config.llm_model}" if config.llm_enabled else "rule-based",
                     "judge": f"{config.judge_provider}/{config.judge_model}" if config.judge_enabled else "off",
                     "strict_grounding": strict},
        )
        if self._open_questions:
            output_files['open_questions'] = self._save_open_questions(
                output_dir, story_id, title, self._open_questions)

        problems = self._review_problems(config, verdict, gate)
        rule_errors = [f for f in rule_findings if f.severity == "error"]
        if rule_errors:
            problems.append(f"reviewer rules: {len(rule_errors)} error(s) — see quality report")

        print("\nGeneration complete")
        print(f"  Test cases: {len(test_cases)}")
        for key, path in output_files.items():
            print(f"  {key}: {path}")
        if problems:
            print("\nREVIEW REQUIRED before upload:")
            for problem in problems:
                print(f"  - {problem}")

        return WorkflowResult(
            status=WorkflowStatus.PARTIAL if problems else WorkflowStatus.SUCCESS,
            message=f"Generated {len(test_cases)} test cases"
                    + (f" — review required: {'; '.join(problems)}" if problems else ""),
            data={
                'test_cases': test_cases,
                'output_files': output_files,
                'story_id': story_id,
                'title': title,
                'problems': problems,
            }
        )

    @staticmethod
    def _print_gate(gate) -> None:
        status = "PASSED" if gate.passed else "ISSUES FOUND"
        print(f"\n  Quality gate: {status} — {gate.summary_line()}")
        serious = [f for f in gate.findings if f.severity != "minor"]
        for finding in serious[:12]:
            print(f"    [{finding.severity}] {finding.test_case_id} {finding.location}: "
                  f"{finding.message}")
        if len(serious) > 12:
            print(f"    … {len(serious) - 12} more in the quality report")

    @staticmethod
    def _review_problems(config: ProjectConfig, verdict, gate) -> list[str]:
        """Reasons a human must review the output before it is uploaded."""
        problems = []
        if config.judge_enabled:
            if verdict is None or not verdict.evaluated:
                reason = verdict.error if verdict is not None else "judge did not run"
                problems.append(f"output was not cross-validated by the judge ({reason})")
            else:
                if not verdict.passed:
                    problems.append(f"judge: {verdict.critical_count} critical and "
                                    f"{verdict.major_count} major issue(s) remain")
                if verdict.uncovered_acs:
                    problems.append(f"judge: AC(s) {', '.join(verdict.uncovered_acs)} not covered")
        if not gate.passed:
            problems.append(f"quality gate: {gate.count('critical')} critical and "
                            f"{gate.count('major')} major finding(s)")
        return problems

    @staticmethod
    def _reconcile_open_questions(questions, test_cases, story_id) -> list[str]:
        """Remove the test ID from a question whose test is not in the final suite.

        The test can go in a discarded judge round or the filter; its question may still
        stand, so it is kept without a citation rather than pointing at the wrong test.
        """
        known = {tc.get('id') for tc in test_cases}
        prefix = re.compile(rf"^\s*({story_id}-\w+):\s*")

        def clean(question):
            match = prefix.match(question)
            return question[match.end():] if match and match.group(1) not in known else question

        return [clean(q) for q in questions]

    @staticmethod
    def _save_open_questions(output_dir, story_id, title, questions) -> str:
        """Open questions the generator could not answer from the sources."""
        os.makedirs(output_dir, exist_ok=True)
        path = os.path.join(output_dir, f"{story_id}_OPEN_QUESTIONS.md")
        unique = list(dict.fromkeys(q.strip() for q in questions if q.strip()))
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"# Open questions: {story_id} {title}\n\n")
            f.writelines(f"{i}. {q}\n" for i, q in enumerate(unique, 1))
        return path

    @staticmethod
    def _save_quality_report(output_dir, story_id, story_platforms, in_scope_acs,
                             verdict, gate, rule_findings=None, sources=None) -> str:
        """Write the judge verdict and gate findings next to the CSV."""
        import json
        from datetime import datetime

        os.makedirs(output_dir, exist_ok=True)
        path = os.path.join(output_dir, f"{story_id}_QUALITY_REPORT.json")
        report = {
            "story_id": str(story_id),
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "story_platforms": story_platforms,
            "acceptance_criteria": {str(i): ac for i, ac in enumerate(in_scope_acs, 1)},
            "judge": (verdict.to_dict() if verdict is not None
                      else {"evaluated": False, "error": "judge disabled"}),
            "quality_gate": gate.to_dict(),
        }
        if sources is not None:
            report["sources"] = sources
        if rule_findings is not None:
            from dataclasses import asdict

            from core.services.quality.qa_rules_checker import summarize
            report["reviewer_rules"] = {"summary": summarize(rule_findings),
                                        "findings": [asdict(f) for f in rule_findings]}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2)
        return path

    def _apply_llm_correction(
        self,
        config: ProjectConfig,
        test_cases: list[dict],
        story_id: int,
        title: str,
        acceptance_criteria: list[str],
        qa_prep: str,
        story_description: str = "",
        feature_name: str = "",
        requirement_docs: str = "",
    ) -> list[dict]:
        """Apply LLM correction to generated test cases."""
        from core.config.environment import EnvironmentConfig
        provider_type = getattr(config, 'llm_provider', None) or os.getenv("LLM_PROVIDER", "openai")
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
                provider_type=provider_type
            )

            reference_steps = []
            if getattr(getattr(config, 'qa_rules', None), 'rag_reference_steps', True):
                embedder = TestStepEmbedder(
                    collection_name=f"test_steps_{config.project_id}"
                )
                reference_steps = embedder.get_reference_steps(title, n_results=10)
                if reference_steps:
                    print(f"  Found {len(reference_steps)} reference steps for correction")
            else:
                print("  Reference steps: disabled (qa_rules.rag_reference_steps)")


            corrected = corrector.correct_test_cases(
                test_cases=test_cases,
                story_id=str(story_id),
                feature_name=feature_name or title,
                acceptance_criteria=acceptance_criteria,
                qa_prep=qa_prep,
                reference_steps=reference_steps,
                story_description=story_description,
                requirement_docs=requirement_docs,
            )
            self._open_questions = list(getattr(corrector, 'last_open_questions', []) or [])
            print(f"  LLM correction complete: {len(corrected)} test cases"
                  + (f", {len(self._open_questions)} open question(s)" if self._open_questions else ""))
            return corrected
        except Exception as e:
            print(f"  LLM correction failed: {e}, using rule-based output")
            return test_cases

    def _filter_irrelevant_tests(
        self,
        test_cases: list[dict],
        acceptance_criteria: list[str],
        unavailable_features: list[str] | None = None,
        platforms: list[str] | None = None,
        platform_aliases: dict[str, list[str]] | None = None,
    ) -> list[dict]:
        """Drop fabricated 'unsupported feature is absent' filler tests and exact duplicates.

        The LLM-correction layer sometimes invents negative tests that verify a
        capability is NOT present (e.g. "No Multi-Object Selection Available").
        Such a test is filler when its title/objective is about the absence of
        an unavailable feature that no acceptance criterion mentions. Absence
        tests about anything else ("No 'Webpage not available' error page") are
        real tests and are kept. Duplicates must match on actions AND expected
        results — identical template actions with different oracles are
        different tests — AND on the platform the title names: the same steps
        on iPad and on Android Tablet are two tests (dropping them lost a whole
        platform on story 294626).
        """
        import re as _re

        from core.services.platform_scope import platforms_mentioned

        ac_text = " ".join(acceptance_criteria).lower()
        concepts = [f.lower() for f in (unavailable_features or []) if f]
        concepts += ["multi-object", "multi object", "unsupported feature"]
        absence = _re.compile(
            r"\b(?:no|not|absence of|unavailable|unsupported|no longer available)\b")

        def _is_absence_filler(tc: dict) -> bool:
            head = f"{tc.get('title', '')} {tc.get('objective', '')}".lower()
            if not absence.search(head):
                return False
            named = [c for c in concepts if c in head]
            # Legitimate only if an AC references the same concept.
            return bool(named) and not any(c in ac_text for c in named)

        def _step_signature(tc: dict) -> tuple:
            steps = tuple(
                (_re.sub(r"\s+", " ", s.get("action", "").strip().lower()),
                 _re.sub(r"\s+", " ", s.get("expected", "").strip().lower()))
                for s in tc.get("steps", [])
            )
            tags = frozenset(platforms_mentioned(
                tc.get("title", ""), platforms or [], platform_aliases, include_generic=False))
            return tags, steps

        kept: list[dict] = []
        seen_signatures = set()
        dropped_filler = []
        dropped_dupes = []
        for tc in test_cases:
            if _is_absence_filler(tc):
                dropped_filler.append(tc.get("id", "?"))
                continue
            sig = _step_signature(tc)
            if sig in seen_signatures:
                dropped_dupes.append(tc.get("id", "?"))
                continue
            seen_signatures.add(sig)
            kept.append(tc)

        if dropped_filler:
            print(f"  Filter: dropped {len(dropped_filler)} unsupported-feature filler test(s): {', '.join(dropped_filler)}")
        if dropped_dupes:
            print(f"  Filter: dropped {len(dropped_dupes)} duplicate test(s): {', '.join(dropped_dupes)}")
        return kept

    def _apply_self_judge(
        self,
        config: ProjectConfig,
        test_cases: list[dict],
        story_title: str,
        story_description: str,
        acceptance_criteria: list[str],
    ) -> list[dict]:
        """Lightweight self-review using the corrector's own LLM provider."""
        from core.config.environment import EnvironmentConfig
        from core.services.llm.factory import create_llm_provider
        from core.services.quality.self_judge import SelfJudge

        try:
            provider_type = getattr(config, 'llm_provider', None) or os.getenv("LLM_PROVIDER", "openai")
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
        self,
        config: ProjectConfig,
        test_cases: list[dict],
        story_data: dict,
        acceptance_criteria: list[str],
        feature_name: str = "",
        rule_checker=None,
    ) -> tuple:
        """Apply Judge LLM validation after LLM correction, before CSV generation.

        Returns ``(test_cases, verdict)``. When the judge cannot run, the verdict
        has ``evaluated=False`` so the run is reported as needing review instead
        of silently passing.
        """
        from core.config.environment import EnvironmentConfig
        from core.interfaces.judge import JudgeVerdict
        from core.services.llm.factory import create_llm_provider
        from core.services.quality.judge import LLMJudge

        def _not_evaluated(reason: str) -> tuple:
            print(f"  Judge: {reason} — output is NOT cross-validated")
            return test_cases, JudgeVerdict(passed=False, evaluated=False, error=reason)

        try:
            judge_api_key = EnvironmentConfig.get_llm_api_key(config.judge_provider)
            if not judge_api_key or judge_api_key == "your-api-key-here":
                return _not_evaluated(f"API key for {config.judge_provider} not configured")

            judge_provider = create_llm_provider(
                provider_type=config.judge_provider,
                model=config.judge_model,
                timeout=config.judge_timeout,
                max_retries=2,
                api_key=judge_api_key,
            )

            if not judge_provider:
                return _not_evaluated("judge LLM provider unavailable")

            # Fixes are applied by the CORRECTOR LLM (the one that authored the
            # content), not the judge — this keeps evaluate/fix on different models
            # so the judge re-validates fixes it didn't write. Falls back to the
            # judge LLM if the corrector provider can't be created.
            fixer_provider = None
            gap_filler = None
            correction_provider_type = getattr(config, 'llm_provider', None) or os.getenv("LLM_PROVIDER", "openai")
            try:
                corrector_api_key = EnvironmentConfig.get_llm_api_key(correction_provider_type)
                if corrector_api_key and corrector_api_key != "your-api-key-here":
                    fixer_provider = create_llm_provider(
                        provider_type=correction_provider_type,
                        model=config.llm_model,
                        api_key=corrector_api_key,
                        # A fix round rewrites many tests at once; the factory default
                        # timed out and the whole round was discarded.
                        timeout=max(config.judge_timeout, 300),
                    )
                    if config.llm_enabled:
                        from core.services.llm.corrector import LLMCorrector
                        gap_corrector = LLMCorrector(
                            api_key=corrector_api_key,
                            model=config.llm_model,
                            project_config=config,
                            provider_type=correction_provider_type,
                        )
                        gap_corrector._current_requirement_docs = story_data.get('requirement_docs', '')

                        def gap_filler(uncovered, current):
                            # Tests for ACs the judge reports as uncovered; the
                            # next judge round evaluates them like any other test.
                            new_tests = gap_corrector.generate_tests_for_uncovered_acs(
                                uncovered, current, str(story_data['story_id']),
                                feature_name or story_data.get('title', ''),
                                story_data.get('description', ''),
                            )
                            self._open_questions += gap_corrector.last_open_questions
                            gap_corrector.last_open_questions = []
                            return new_tests
            except Exception as e:
                print(f"  Judge: corrector fixer unavailable ({e}), judge LLM will fix")

            judge = LLMJudge(
                llm_provider=judge_provider,
                max_rounds=config.judge_max_rounds,
                auto_fix=config.judge_auto_fix,
                fixer_provider=fixer_provider,
                gap_filler=gap_filler,
                rule_checker=rule_checker,
            )

            print(f"\n  Judge: Validating {len(test_cases)} test cases with {config.judge_provider}/{config.judge_model}")

            verdict = judge.evaluate_and_fix(
                test_cases=test_cases,
                story_data=story_data,
                acceptance_criteria=acceptance_criteria,
                app_config=config.application,
                rules=config.rules,
            )

            if not verdict.evaluated:
                print(f"  Judge: NOT EVALUATED — {verdict.error}")
            else:
                status = "PASSED" if verdict.passed and not verdict.uncovered_acs else "ISSUES REMAIN"
                print(
                    f"  Judge: {status} — best version from {verdict.rounds_used} round(s) "
                    f"has {verdict.total_issues} issues "
                    f"({verdict.critical_count} critical, {verdict.major_count} major, "
                    f"{verdict.minor_count} minor)"
                )

            return (verdict.corrected_test_cases or test_cases), verdict

        except Exception as e:
            return _not_evaluated(f"validation failed ({e})")

    def _save_outputs(
        self,
        config: ProjectConfig,
        story_id: int,
        title: str,
        description: str,
        acceptance_criteria: list[str],
        test_cases: list[dict],
        output_dir: str,
        skip_correction: bool,
        story_repo=None,
        qa_prep_exists: bool = False,
        extra_debug: dict | None = None,
    ) -> dict[str, str]:
        """Save generated outputs to files."""
        import json

        from infrastructure.export import CSVGenerator, ObjectiveGenerator
        from infrastructure.export.csv_generator import CSVConfig
        from infrastructure.export.qa_summary_generator import QASummaryGenerator

        os.makedirs(output_dir, exist_ok=True)

        # Clean title for filename
        safe_title = "".join(c if c.isalnum() or c in ' _-' else '_' for c in title)
        safe_title = safe_title.replace(' ', '_')[:50]
        suffix = "HYBRID" if not skip_correction else "RULE_BASED"

        output_files = {}

        # CSV - always "Design" state (ADO requirement for import)
        # State transitions to "Ready" later via update-objectives workflow
        csv_config = CSVConfig(
            area_path=config.ado.area_path,
            assigned_to=config.ado.assigned_to,
            default_state="Design"
        )
        csv_path = os.path.join(output_dir, f"{story_id}_{safe_title}_{suffix}_TESTS.csv")
        CSVGenerator(config=csv_config).generate_csv(test_cases=test_cases, output_file=csv_path)
        output_files['csv'] = csv_path
        print(f"  CSV: {csv_path}")

        # Objectives
        obj_path = os.path.join(output_dir, f"{story_id}_{safe_title}_{suffix}_OBJECTIVES.txt")
        ObjectiveGenerator().generate_objectives_file(test_cases, obj_path)
        output_files['objectives'] = obj_path
        print(f"  Objectives: {obj_path}")

        # Resolve LLM provider/key (used by QA Summary, Playwright, Postman)
        from core.config.environment import EnvironmentConfig
        llm_provider = getattr(config, 'llm_provider', None) or os.getenv("LLM_PROVIDER", "openai")
        llm_api_key = EnvironmentConfig.get_llm_api_key(llm_provider)

        # QA Planning Summary (skip if QA Prep already exists in ADO)
        if qa_prep_exists:
            print("  QA Summary: Skipped (QA Prep already exists in ADO)")
        elif not getattr(getattr(config, 'qa_rules', None), 'write_qa_prep_summary', True):
            # Auto-written summaries are read back as "QA Prep" on the next run, so
            # unreviewed text would become a source. Off for strict projects.
            print("  QA Summary: Skipped (qa_rules.write_qa_prep_summary is off)")
        else:
            ac_text = '\n'.join(acceptance_criteria) if isinstance(acceptance_criteria, list) else acceptance_criteria
            story_data = {
                'story_id': story_id,
                'title': title,
                'description_text': description,
                'acceptance_criteria_text': ac_text
            }
            summary_generator = QASummaryGenerator(
                api_key=llm_api_key,
                model=config.llm_model if hasattr(config, 'llm_model') else "gpt-4o-mini",
                provider_type=llm_provider,
                ui_surfaces=config.rules.allowed_areas,
                app_name=config.application.name,
                platforms=config.application.supported_platforms
            )
            summary_text = summary_generator.generate_summary(story_data, test_cases)
            summary_path = summary_generator.save_summary(
                summary_text, story_id, output_dir, feature_name_safe=safe_title
            )
            output_files['qa_summary'] = summary_path
            print(f"  QA Summary: {summary_path}")

            # Upload QA summary to ADO QA Prep task
            if story_repo and hasattr(story_repo, 'update_qa_prep'):
                story_repo.update_qa_prep(story_id, summary_text)

        # Debug JSON
        json_path = os.path.join(output_dir, f"{story_id}_{safe_title}_{suffix}_DEBUG.json")
        with open(json_path, 'w', encoding='utf-8') as f:
            json.dump({
                'story_id': story_id,
                'title': title,
                'project': config.project_id,
                'application': config.application.name,
                'test_cases': test_cases,
                'mode': 'hybrid' if not skip_correction else 'rule_based',
                **(extra_debug or {}),
            }, f, indent=2)
        output_files['debug_json'] = json_path
        print(f"  Debug JSON: {json_path}")

        # --- Automation Script Generation (opt-in) ---
        playwright_content = None
        postman_collection = None

        # Playwright script generation
        if getattr(config, 'playwright_enabled', False) and config.llm_enabled:
            # Resolve the (optional) UI element inventory path for selector grounding
            inventory_path = None
            ui_ext = getattr(config.application, 'ui_extraction', None)
            _base = os.path.dirname(os.path.abspath(__file__))
            if ui_ext and getattr(ui_ext, 'inventory_path', ''):
                inv = ui_ext.inventory_path
                inventory_path = inv if os.path.isabs(inv) else os.path.join(_base, inv)

            pom_project_path = getattr(ui_ext, 'pom_project_path', '') if ui_ext else ''
            if pom_project_path and inventory_path and os.path.exists(inventory_path):
                # POM mode: generate page objects + a grounded spec into the standalone project
                print("  Generating POM Playwright project...")
                try:
                    from infrastructure.export.pom.pom_generator import PomGenerator
                    api_mocks = [
                        {"url_glob": m["url_glob"],
                         "body_file": m["body_file"] if os.path.isabs(m["body_file"]) else os.path.join(_base, m["body_file"])}
                        for m in (ui_ext.api_mocks or [])
                    ]
                    tab_names = [s.get("name") for s in (ui_ext.page_states or []) if s.get("name")]
                    pom_gen = PomGenerator(
                        project_path=pom_project_path,
                        app_name=config.application.name,
                        inventory_path=inventory_path,
                        tab_names=tab_names,
                        api_mocks=api_mocks,
                        provider_type=llm_provider,
                        model=config.llm_model if hasattr(config, 'llm_model') else "gpt-4o-mini",
                        api_key=llm_api_key,
                    )
                    playwright_content = pom_gen.generate_spec(
                        test_cases=test_cases, story_id=str(story_id), feature_name=title)
                    if playwright_content:
                        output_files['playwright_pom'] = pom_project_path
                except Exception as e:
                    print(f"  Warning: POM generation failed: {e}")
            else:
                # Flat mode: single grounded .spec.ts into the output dir
                print("  Generating Playwright script...")
                try:
                    from infrastructure.export.playwright_generator import (
                        PlaywrightGenerator,
                    )
                    pw_gen = PlaywrightGenerator(
                        app_name=config.application.name,
                        app_type=config.application.app_type,
                        provider_type=llm_provider,
                        model=config.llm_model if hasattr(config, 'llm_model') else "gpt-4o-mini",
                        api_key=llm_api_key,
                        inventory_path=inventory_path,
                    )
                    pw_path = os.path.join(output_dir, f"{story_id}_{safe_title}_PLAYWRIGHT.spec.ts")
                    playwright_content = pw_gen.generate_script(
                        test_cases=test_cases,
                        story_id=str(story_id),
                        feature_name=title,
                        output_file=pw_path
                    )
                    output_files['playwright'] = pw_path
                    print(f"  Playwright: {pw_path}")
                except Exception as e:
                    print(f"  Warning: Playwright generation failed: {e}")

        # Postman collection generation
        if getattr(config, 'postman_enabled', False) and config.llm_enabled:
            print("  Generating Postman collection...")
            try:
                from infrastructure.export.postman_generator import PostmanGenerator
                pm_gen = PostmanGenerator(
                    app_name=config.application.name,
                    provider_type=llm_provider,
                    model=config.llm_model if hasattr(config, 'llm_model') else "gpt-4o-mini",
                    api_key=llm_api_key
                )
                pm_path = os.path.join(output_dir, f"{story_id}_{safe_title}_POSTMAN.json")
                postman_collection = pm_gen.generate_collection(
                    story_id=str(story_id),
                    feature_name=title,
                    description=description,
                    acceptance_criteria=acceptance_criteria,
                    output_file=pm_path
                )
                output_files['postman'] = pm_path
                print(f"  Postman: {pm_path}")
            except Exception as e:
                print(f"  Warning: Postman generation failed: {e}")

        # Traceability matrix (auto-generated if any automation artifacts exist)
        if 'playwright' in output_files or 'postman' in output_files:
            try:
                from infrastructure.export.traceability_generator import (
                    TraceabilityGenerator,
                )
                trace_gen = TraceabilityGenerator()
                trace_path = os.path.join(output_dir, f"{story_id}_{safe_title}_TRACEABILITY.json")
                trace_gen.generate_traceability(
                    story_id=str(story_id),
                    story_title=title,
                    test_cases=test_cases,
                    output_files=output_files,
                    playwright_script=playwright_content,
                    postman_collection=postman_collection,
                    output_file=trace_path
                )
                output_files['traceability'] = trace_path
                print(f"  Traceability: {trace_path}")
            except Exception as e:
                print(f"  Warning: Traceability generation failed: {e}")

        return output_files


class UploadWorkflow(IWorkflow):
    """
    Generate test cases and upload to target platform (ADO or TestRail).
    Supports auto-creation of test suites for projects without pre-existing ones.
    """

    @property
    def name(self) -> str:
        return "upload"

    @property
    def description(self) -> str:
        return "Generate + Upload to target platform (ADO/TestRail)"

    def validate_inputs(self, **kwargs) -> str | None:
        story_id = kwargs.get('story_id')
        if not story_id:
            return "story_id is required"
        if not isinstance(story_id, int) or story_id <= 0:
            return "story_id must be a positive integer"
        return None

    def _ensure_credentials(self, config: ProjectConfig):
        """Ensure all platform credentials are loaded from environment."""
        # ADO credentials
        if not config.ado.pat:
            config.ado.pat = os.getenv('ADO_PAT')

        # Jira credentials
        if config.jira and not config.jira.api_token:
            config.jira.api_token = os.getenv('JIRA_API_TOKEN')

        # TestRail credentials
        if config.testrail and not config.testrail.api_key:
            config.testrail.api_key = os.getenv('TESTRAIL_API_KEY')

    def execute(self, config: ProjectConfig, **kwargs) -> WorkflowResult:
        from infrastructure import get_story_repository, get_test_repositories

        story_id = kwargs['story_id']
        output_dir = kwargs.get('output_dir') or config.output_dir or 'output'
        skip_correction = kwargs.get('skip_correction', False)
        dry_run = kwargs.get('dry_run', False)
        auto_create_suite = kwargs.get('auto_create_suite', True)

        # Determine platforms
        source_platform = config.source_platform.upper()
        target_platform = config.target_platform.upper()

        print("\nWorkflow: Generate + Upload")
        print(f"Project: {config.project_id} ({config.application.name})")
        print(f"Source Platform: {source_platform}")
        print(f"Target Platform: {target_platform}")
        print(f"Story ID: {story_id}")
        print(f"Mode: {'Dry Run' if dry_run else 'Live Upload'}")
        print(f"Auto-create suite: {'Yes' if auto_create_suite else 'No'}\n")

        # Initialize repositories using factory
        try:
            self._ensure_credentials(config)
            story_repo = get_story_repository(config)
            suite_repo, case_repo = get_test_repositories(config)
        except Exception as e:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message=f"Failed to initialize {target_platform} client: {e}"
            )

        # Step 1: Find or create test suite/section
        print(f"[1/4] Finding test suite in {target_platform}...")
        suite_info = suite_repo.find_suite_by_story_id(story_id)

        if not suite_info:
            if auto_create_suite:
                print("  No suite found. Creating new test suite...")
                try:
                    # Fetch story title for suite name
                    story = story_repo.get_story(story_id)
                    story_title = story.title if story else f"Story {story_id}"
                    suite_name = f"{story_id} : {story_title}"

                    # For ADO, use TestSuiteCreator; for TestRail, use suite_repo directly
                    if target_platform == 'ADO':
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
                        # TestRail: create section directly
                        suite_info = suite_repo.create_suite(
                            plan_id=config.testrail.suite_id if config.testrail else 0,
                            suite_name=suite_name,
                            story_id=story_id
                        )

                    print(f"  Created: {suite_info['name']}")
                except Exception as e:
                    return WorkflowResult(
                        status=WorkflowStatus.FAILED,
                        message=f"Failed to create test suite: {e}"
                    )
            else:
                return WorkflowResult(
                    status=WorkflowStatus.FAILED,
                    message=f"No test suite found matching pattern '{story_id} : ...'\n"
                            f"Use --auto-create-suite to create one automatically."
                )
        else:
            print(f"  Found: {suite_info['name']}")
            print(f"  Suite ID: {suite_info['id']}, Plan ID: {suite_info.get('plan_id', 'N/A')}")

        # Step 2: Generate test cases
        print("\n[2/4] Generating test cases...")
        generate_workflow = GenerateWorkflow()
        gen_result = generate_workflow.execute(
            config,
            story_id=story_id,
            output_dir=output_dir,
            skip_correction=skip_correction
        )

        if gen_result.status == WorkflowStatus.FAILED:
            return gen_result

        test_cases = gen_result.data['test_cases']

        # Step 3: Upload to ADO
        print(f"\n[3/4] Uploading {len(test_cases)} test cases...")

        if dry_run:
            print("\n[DRY RUN - No actual uploads]\n")
            for idx, tc in enumerate(test_cases, 1):
                print(f"  [{idx}] Would create: {tc['id']}")

            return WorkflowResult(
                status=WorkflowStatus.SUCCESS,
                message=f"Dry run: Would upload {len(test_cases)} test cases",
                data={
                    'test_cases': test_cases,
                    'suite_info': suite_info,
                    'dry_run': True
                }
            )

        # Live upload using repository
        upload_results = self._upload_test_cases(
            config, case_repo, suite_repo, suite_info, test_cases, target_platform
        )

        # Step 4: Summary
        print("\n[4/4] Upload complete")
        print(f"  Created: {len(upload_results['created'])}")
        print(f"  Failed: {len(upload_results['failed'])}")

        status = WorkflowStatus.SUCCESS if not upload_results['failed'] else WorkflowStatus.PARTIAL

        return WorkflowResult(
            status=status,
            message=f"Uploaded {len(upload_results['created'])}/{len(test_cases)} test cases",
            data={
                'created': upload_results['created'],
                'failed': upload_results['failed'],
                'suite_info': suite_info,
                'output_files': gen_result.data.get('output_files', {})
            }
        )

    def _upload_test_cases(
        self,
        config: ProjectConfig,
        case_repo,
        suite_repo,
        suite_info: dict,
        test_cases: list[dict],
        target_platform: str
    ) -> dict:
        """Upload test cases to target platform (ADO or TestRail)."""
        import time

        from infrastructure.export import ObjectiveGenerator

        results = {'created': [], 'failed': []}
        objective_gen = ObjectiveGenerator()

        plan_id = suite_info.get('plan_id', 0)
        suite_id = suite_info['id']

        for idx, tc in enumerate(test_cases, 1):
            tc_id = tc.get('id', '')
            title = tc.get('title', '')
            steps = tc.get('steps', [])
            objective = tc.get('objective', '')

            print(f"  [{idx}/{len(test_cases)}] {tc_id}...", end=' ')

            try:
                # Format objective for ADO if needed
                formatted_objective = objective
                if target_platform == 'ADO' and objective:
                    formatted_objective = objective_gen.format_objective_for_ado(objective)

                # Create test case using the repository
                work_item_id = case_repo.create_test_case(
                    title=title,
                    steps=steps,
                    objective=formatted_objective,
                    section_id=suite_id  # For TestRail
                )

                if work_item_id:
                    # Add to suite (for ADO; TestRail handles this automatically)
                    if suite_repo.add_test_case_to_suite(plan_id, suite_id, work_item_id):
                        results['created'].append({'id': work_item_id, 'tc_id': tc_id})
                        print(f"OK (ID: {work_item_id})")
                    else:
                        results['failed'].append({'tc_id': tc_id, 'error': 'Failed to add to suite'})
                        print("Failed to add to suite")
                else:
                    results['failed'].append({'tc_id': tc_id, 'error': 'Failed to create'})
                    print("Failed")
            except Exception as e:
                results['failed'].append({'tc_id': tc_id, 'error': str(e)})
                print(f"Failed: {e}")

            time.sleep(0.5)

        return results

    def _build_steps_xml(self, steps: list[dict]) -> str:
        """Build XML for test steps."""
        if not steps:
            return ""

        xml_parts = [f'<steps id="0" last="{len(steps)}">']

        for idx, step in enumerate(steps, start=1):
            action = step.get('action', '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
            expected = step.get('expected', '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

            xml_parts.append(f'  <step id="{idx}" type="ValidateStep">')
            xml_parts.append(f'    <parameterizedString isformatted="true">&lt;DIV&gt;&lt;P&gt;{action}&lt;/P&gt;&lt;/DIV&gt;</parameterizedString>')
            xml_parts.append(f'    <parameterizedString isformatted="true">&lt;DIV&gt;&lt;P&gt;{expected}&lt;/P&gt;&lt;/DIV&gt;</parameterizedString>')
            xml_parts.append('    <description/>')
            xml_parts.append('  </step>')

        xml_parts.append('</steps>')
        return '\n'.join(xml_parts)

    def _add_to_suite(self, ado_client, plan_id: int, suite_id: int, test_case_id: int) -> bool:
        """Add test case to test suite."""
        import requests

        url = f"{ado_client.base_url}/_apis/testplan/Plans/{plan_id}/Suites/{suite_id}/TestCase?api-version=7.1"
        body = [{'workItem': {'id': test_case_id}}]

        try:
            response = requests.post(url, headers=ado_client.headers, json=body)
            return response.status_code == 200
        except Exception:
            return False


class InitProjectWorkflow(IWorkflow):
    """
    Initialize a new project configuration.
    Creates YAML config file for the project.
    """

    @property
    def name(self) -> str:
        return "init-project"

    @property
    def description(self) -> str:
        return "Initialize a new project configuration"

    def validate_inputs(self, **kwargs) -> str | None:
        app_name = kwargs.get('app_name')
        if not app_name:
            return "app_name is required"
        return None

    def execute(self, config: ProjectConfig, **kwargs) -> WorkflowResult:
        app_name = kwargs['app_name']
        project_id = kwargs.get('project_id') or app_name.lower().replace(' ', '-')
        ado_org = kwargs.get('ado_org') or os.getenv('ADO_ORG', '')
        ado_project = kwargs.get('ado_project') or os.getenv('ADO_PROJECT', '')
        area_path = kwargs.get('area_path') or os.getenv('ADO_AREA_PATH', '')
        interactive = kwargs.get('interactive', False)

        print("\nWorkflow: Initialize New Project")
        print(f"Application: {app_name}")
        print(f"Project ID: {project_id}\n")

        # Create discovery for interactive mode
        discovery = ApplicationDiscovery()

        if interactive:
            print("Interactive mode - answer the following questions:\n")
            responses = {}

            for question in discovery.get_discovery_questions():
                q_text = question['question']
                hint = question.get('hint', '')

                if hint:
                    print(f"{q_text}")
                    print(f"  Hint: {hint}")
                else:
                    print(f"{q_text}")

                if question.get('type') == 'multi':
                    response = input("  > ").strip()
                elif 'options' in question:
                    for i, opt in enumerate(question['options'], 1):
                        print(f"  {i}. {opt}")
                    choice = input("  > ").strip()
                    try:
                        response = question['options'][int(choice) - 1]
                    except (ValueError, IndexError):
                        response = question['options'][0]
                else:
                    response = input("  > ").strip()

                responses[question['id']] = response
                print()

            discovered = discovery.discover_interactive(app_name, responses)
        else:
            # Minimal discovery
            discovered = discovery._get_minimal_discovery(app_name)

        # Create project config
        new_config = discovery.create_project_config(
            discovery=discovered,
            project_id=project_id,
            ado_org=ado_org,
            ado_project=ado_project,
            area_path=area_path,
            assigned_to=kwargs.get('assigned_to', os.getenv('ASSIGNED_TO', '')),
            qa_prep_pattern=kwargs.get('qa_prep_pattern'),  # None for no QA Prep
        )

        # Save to file
        config_path = new_config.save()
        print(f"Configuration saved to: {config_path}")

        # Register with project manager
        manager = get_project_manager()
        manager.register_project(new_config)

        return WorkflowResult(
            status=WorkflowStatus.SUCCESS,
            message=f"Project '{project_id}' initialized successfully",
            data={
                'project_id': project_id,
                'config_path': config_path,
                'application_name': app_name
            }
        )


class DiscoverWorkflow(IWorkflow):
    """
    Discover application characteristics from existing ADO stories.
    Uses story content to infer application configuration.
    """

    @property
    def name(self) -> str:
        return "discover"

    @property
    def description(self) -> str:
        return "Discover project configuration from stories"

    def validate_inputs(self, **kwargs) -> str | None:
        story_ids = kwargs.get('story_ids')
        if not story_ids:
            return "At least one story_id is required"
        return None

    def _ensure_credentials(self, config: ProjectConfig):
        """Ensure all platform credentials are loaded from environment."""
        # ADO credentials
        if not config.ado.pat:
            config.ado.pat = os.getenv('ADO_PAT')

        # Jira credentials
        if config.jira and not config.jira.api_token:
            config.jira.api_token = os.getenv('JIRA_API_TOKEN')

        # TestRail credentials
        if config.testrail and not config.testrail.api_key:
            config.testrail.api_key = os.getenv('TESTRAIL_API_KEY')

    def execute(self, config: ProjectConfig, **kwargs) -> WorkflowResult:
        from infrastructure import get_story_repository

        story_ids = kwargs['story_ids']
        project_name = kwargs.get('project_name', 'discovered-project')
        ado_org = kwargs.get('ado_org') or config.ado.organization
        ado_project = kwargs.get('ado_project') or config.ado.project

        source_platform = config.source_platform.upper()

        print("\nWorkflow: Discover Project from Stories")
        print(f"Source Platform: {source_platform}")
        print(f"Stories: {story_ids}")
        print(f"Target Project Name: {project_name}\n")

        # Fetch stories using platform-appropriate repository
        print(f"[1/3] Fetching stories from {source_platform}...")
        try:
            self._ensure_credentials(config)
            story_repo = get_story_repository(config)

            stories = []
            for story_id in story_ids:
                try:
                    story = story_repo.get_story(int(story_id))
                    if story:
                        # Convert to dict format expected by discovery
                        story_data = {
                            'title': story.title,
                            'description': story.description,
                            'acceptance_criteria': story.acceptance_criteria
                        }
                        stories.append(story_data)
                        print(f"  Fetched: {story_id} - {story.title[:50]}...")
                except Exception as e:
                    print(f"  Failed to fetch {story_id}: {e}")
        except Exception as e:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message=f"Failed to connect to {source_platform}: {e}"
            )

        if not stories:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message="No stories could be fetched"
            )

        # Discover application
        print("\n[2/3] Analyzing stories...")
        discovery = ApplicationDiscovery()
        discovered = discovery.discover_from_stories(stories)

        print(f"  Application Type: {discovered.app_type}")
        print(f"  UI Surfaces: {', '.join(discovered.main_ui_surfaces[:5])}...")
        print(f"  Platforms: {', '.join(discovered.supported_platforms)}")
        print(f"  Confidence: {discovered.confidence_score:.0%}")

        # Create and save config
        print("\n[3/3] Creating project configuration...")
        new_config = discovery.create_project_config(
            discovery=discovered,
            project_id=project_name,
            ado_org=ado_org,
            ado_project=ado_project,
            area_path=config.ado.area_path,
        )

        config_path = new_config.save()
        print(f"  Saved to: {config_path}")

        # Register
        manager = get_project_manager()
        manager.register_project(new_config)

        return WorkflowResult(
            status=WorkflowStatus.SUCCESS,
            message=f"Discovered and created project '{project_name}'",
            data={
                'project_id': project_name,
                'config_path': config_path,
                'discovered': {
                    'app_type': discovered.app_type,
                    'ui_surfaces': discovered.main_ui_surfaces,
                    'platforms': discovered.supported_platforms,
                    'confidence': discovered.confidence_score
                }
            }
        )


class ListProjectsWorkflow(IWorkflow):
    """List all available project configurations."""

    @property
    def name(self) -> str:
        return "list-projects"

    @property
    def description(self) -> str:
        return "List all available project configurations"

    def validate_inputs(self, **kwargs) -> str | None:
        return None

    def execute(self, config: ProjectConfig, **kwargs) -> WorkflowResult:
        manager = get_project_manager()
        manager.load_from_directory()

        projects = manager.list_projects()

        print("\nAvailable Projects\n")

        for project_id in projects:
            proj_config = manager.get_project(project_id)
            active = " (active)" if project_id == config.project_id else ""
            print(f"  {project_id}{active}")
            print(f"    Application: {proj_config.application.name}")
            print(f"    Source: {proj_config.source_platform}")
            print(f"    Target: {proj_config.target_platform}")
            print()

        return WorkflowResult(
            status=WorkflowStatus.SUCCESS,
            message=f"Found {len(projects)} projects",
            data={'projects': projects}
        )


class UploadExistingWorkflow(IWorkflow):
    """
    Upload existing test cases from files to target platform (ADO or TestRail).
    Skips generation and uses previously generated test cases.
    """

    @property
    def name(self) -> str:
        return "upload-existing"

    @property
    def description(self) -> str:
        return "Upload existing test cases to target platform (skip generation)"

    def validate_inputs(self, **kwargs) -> str | None:
        story_id = kwargs.get('story_id')
        if not story_id:
            return "story_id is required"
        if not isinstance(story_id, int) or story_id <= 0:
            return "story_id must be a positive integer"
        return None

    def _find_existing_files(self, story_id: int, output_dir: str) -> dict[str, str]:
        """Find existing test case files for a story."""
        found_files = {}

        if not os.path.exists(output_dir):
            return found_files

        patterns = {
            'json': f"{output_dir}/{story_id}_*DEBUG.json",
            'csv': f"{output_dir}/{story_id}_*TESTS.csv",
            'objectives': f"{output_dir}/{story_id}_*OBJECTIVES.txt"
        }

        for file_type, pattern in patterns.items():
            matches = glob.glob(pattern)
            if matches:
                found_files[file_type] = max(matches, key=os.path.getmtime)

        return found_files

    def _load_test_cases(self, json_file: str) -> list[dict] | None:
        """Load test cases from JSON file."""
        try:
            with open(json_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return data.get('test_cases', [])
        except Exception as e:
            print(f"  Failed to load test cases: {e}")
            return None

    def _ensure_credentials(self, config: ProjectConfig):
        """Ensure all platform credentials are loaded from environment."""
        # ADO credentials
        if not config.ado.pat:
            config.ado.pat = os.getenv('ADO_PAT')

        # Jira credentials
        if config.jira and not config.jira.api_token:
            config.jira.api_token = os.getenv('JIRA_API_TOKEN')

        # TestRail credentials
        if config.testrail and not config.testrail.api_key:
            config.testrail.api_key = os.getenv('TESTRAIL_API_KEY')

    def execute(self, config: ProjectConfig, **kwargs) -> WorkflowResult:
        from infrastructure import get_test_repositories

        story_id = kwargs['story_id']
        output_dir = kwargs.get('output_dir') or config.output_dir or 'output'
        target_platform = config.target_platform.upper()

        print("\nWorkflow: Upload Existing Test Cases")
        print(f"Project: {config.project_id} ({config.application.name})")
        print(f"Target Platform: {target_platform}")
        print(f"Story ID: {story_id}\n")

        # Step 1: Find existing files
        print("[1/3] Looking for existing test files...")
        existing_files = self._find_existing_files(story_id, output_dir)

        if not existing_files.get('json'):
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message=f"No existing test files found for story {story_id} in {output_dir}"
            )

        print(f"  Found: {existing_files['json']}")

        # Step 2: Load test cases
        print("\n[2/3] Loading test cases...")
        test_cases = self._load_test_cases(existing_files['json'])

        if not test_cases:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message="Failed to load test cases from file"
            )

        print(f"  Loaded {len(test_cases)} test cases")

        # Step 3: Upload using platform-appropriate repository
        print(f"\n[3/3] Uploading to {target_platform}...")

        # Ensure credentials are set
        self._ensure_credentials(config)

        try:
            suite_repo, case_repo = get_test_repositories(config)
        except Exception as e:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message=f"Failed to initialize {target_platform} client: {e}"
            )

        # Find test suite
        suite_info = suite_repo.find_suite_by_story_id(story_id)
        if not suite_info:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message=f"No test suite found for story {story_id}. Create one first or use 'upload' workflow."
            )

        print(f"  Found suite: {suite_info['name']}")

        # Upload using UploadWorkflow's method
        upload_workflow = UploadWorkflow()
        upload_results = upload_workflow._upload_test_cases(
            config, case_repo, suite_repo, suite_info, test_cases, target_platform
        )

        print("\nUpload complete")
        print(f"  Created: {len(upload_results['created'])}")
        print(f"  Failed: {len(upload_results['failed'])}")

        status = WorkflowStatus.SUCCESS if not upload_results['failed'] else WorkflowStatus.PARTIAL

        return WorkflowResult(
            status=status,
            message=f"Uploaded {len(upload_results['created'])}/{len(test_cases)} test cases",
            data={
                'created': upload_results['created'],
                'failed': upload_results['failed'],
                'suite_info': suite_info,
                'source_file': existing_files['json']
            }
        )


class UpdateFromFeedbackWorkflow(IWorkflow):
    """
    Update existing test cases in ADO based on reviewer/customer feedback.

    Takes a CSV file exported from ADO and a text file with feedback,
    then applies ONLY the specific fixes mentioned in the feedback.

    Usage:
        python3 workflows.py update-from-feedback \
            --csv "exported_tests.csv" \
            --feedback "review_feedback.txt"
    """

    @property
    def name(self) -> str:
        return "update-from-feedback"

    @property
    def description(self) -> str:
        return "Update test cases in ADO based on reviewer feedback"

    def validate_inputs(self, **kwargs) -> str | None:
        csv_file = kwargs.get('csv_file')
        feedback_file = kwargs.get('feedback_file')

        if not csv_file:
            return "csv_file is required (--csv)"
        if not feedback_file:
            return "feedback_file is required (--feedback)"
        if not os.path.exists(csv_file):
            return f"CSV file not found: {csv_file}"
        if not os.path.exists(feedback_file):
            return f"Feedback file not found: {feedback_file}"
        return None

    def execute(self, config: ProjectConfig, **kwargs) -> WorkflowResult:

        csv_file = kwargs['csv_file']
        feedback_file = kwargs['feedback_file']
        dry_run = kwargs.get('dry_run', False)
        use_llm = kwargs.get('use_llm', False)
        output_file = kwargs.get('output_file', None)
        target_platform = config.target_platform.upper()

        print("\nWorkflow: Update Test Cases from Reviewer Feedback")
        print(f"Project: {config.project_id}")
        print(f"Target Platform: {target_platform}")
        print(f"CSV File: {csv_file}")
        print(f"Feedback File: {feedback_file}")
        print(f"Mode: {'Dry Run' if dry_run else 'Live Update'}")
        print(f"LLM Assistance: {'Enabled' if use_llm else 'Disabled (manual parsing)'}\n")

        # Step 1: Parse test cases from CSV
        print("[1/4] Parsing test cases from CSV...")
        test_cases = self._parse_csv(csv_file)
        print(f"  Found {len(test_cases)} test cases")

        # Step 2: Parse feedback
        print("\n[2/4] Parsing reviewer feedback...")
        feedback = self._parse_feedback(feedback_file)
        print(f"  General feedback items: {len(feedback['general'])}")
        print(f"  Test-specific feedback: {list(feedback['specific'].keys())}")

        # Step 3: Generate fixes
        print("\n[3/4] Generating fixes...")
        if use_llm:
            fixes = self._generate_fixes_with_llm(test_cases, feedback)
        else:
            fixes = self._generate_fixes_manual(test_cases, feedback)

        tests_to_update = [tc_id for tc_id in fixes if fixes[tc_id].get('has_changes')]
        print(f"  Tests with changes: {len(tests_to_update)}")

        # Preview changes with full detail
        self._preview_changes(test_cases, fixes, output_file)

        if dry_run:
            print("\n[DRY RUN] No changes made to ADO.")
            return WorkflowResult(
                status=WorkflowStatus.SUCCESS,
                message=f"Dry run: Would update {len(tests_to_update)} test cases",
                data={'fixes': fixes, 'dry_run': True}
            )

        # Step 4: Update target platform
        print(f"\n[4/4] Updating {target_platform}...")

        # Currently only ADO update is supported
        if target_platform != 'ADO':
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message=f"Update from feedback not yet supported for {target_platform}"
            )

        if not config.ado.pat:
            config.ado.pat = os.getenv('ADO_PAT')

        if not config.ado.pat:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message="ADO_PAT environment variable not set"
            )

        from infrastructure.ado import ADOHttpClient
        client = ADOHttpClient(
            organization=config.ado.organization,
            project=config.ado.project,
            pat=config.ado.pat
        )

        success, failed = self._update_ado(client, test_cases, fixes)

        print("\nUpdate complete")
        print(f"  Success: {success}")
        print(f"  Failed: {failed}")

        status = WorkflowStatus.SUCCESS if failed == 0 else WorkflowStatus.PARTIAL
        return WorkflowResult(
            status=status,
            message=f"Updated {success}/{success + failed} test cases",
            data={'success': success, 'failed': failed, 'fixes': fixes}
        )

    def _parse_csv(self, csv_file: str) -> dict[int, dict]:
        """Parse test cases from ADO-exported CSV."""
        import csv

        test_cases = {}
        current_id = None

        with open(csv_file, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row.get('ID') and row['ID'].strip():
                    current_id = int(row['ID'])
                    test_cases[current_id] = {
                        'title': row.get('Title', ''),
                        'state': row.get('State', 'Design'),
                        'area_path': row.get('Area Path', ''),
                        'assigned_to': row.get('Assigned To', ''),
                        'steps': []
                    }
                if current_id and row.get('Test Step'):
                    test_cases[current_id]['steps'].append({
                        'step_num': int(row['Test Step']),
                        'action': row.get('Step Action', ''),
                        'expected': row.get('Step Expected', '')
                    })
        return test_cases

    def _parse_feedback(self, feedback_file: str) -> dict[str, Any]:
        """Parse reviewer feedback from text file."""
        import re

        with open(feedback_file, 'r', encoding='utf-8') as f:
            content = f.read()

        feedback = {
            'general': [],
            'specific': {},
            'raw': content
        }

        lines = content.split('\n')
        current_test_id = None

        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue

            # Check for test-specific section (e.g., "AC1:", "015:", "Test 278139:")
            test_match = re.match(
                r'^(?:Test\s*)?(?:Case\s*)?(?:#)?(\d+|AC\d+)\s*[:]\s*(.*)?',
                stripped, re.IGNORECASE
            )
            if test_match:
                current_test_id = test_match.group(1)
                feedback['specific'][current_test_id] = []
                remaining = test_match.group(2)
                if remaining and remaining.strip():
                    feedback['specific'][current_test_id].append(remaining.strip())
                continue

            # Add to appropriate section
            if current_test_id:
                feedback['specific'][current_test_id].append(stripped)
            else:
                feedback['general'].append(stripped)

        return feedback

    def _generate_fixes_manual(self, test_cases: dict[int, dict], feedback: dict) -> dict[int, dict]:
        """
        Generate fixes by parsing feedback patterns manually.
        Applies ONLY the specific changes mentioned in feedback.
        """

        fixes = {}

        # Map test IDs in feedback to actual ADO IDs
        id_mapping = self._map_feedback_ids_to_ado_ids(test_cases, feedback)

        for tc_id, tc_data in test_cases.items():
            fix = {
                'title': tc_data['title'],  # Keep original title
                'state': 'Ready',  # Update state per feedback
                'steps': [{'action': s['action'], 'expected': s['expected']} for s in tc_data['steps']],
                'has_changes': False,
                'changes_made': []
            }

            # Check if this test has specific feedback
            feedback_id = id_mapping.get(tc_id)
            if feedback_id and feedback_id in feedback['specific']:
                specific_feedback = feedback['specific'][feedback_id]
                fix = self._apply_specific_feedback(fix, specific_feedback, tc_data)

            # Apply general feedback patterns
            fix = self._apply_general_feedback(fix, feedback['general'])

            # Check if state changed
            if tc_data['state'] != fix['state']:
                fix['has_changes'] = True
                fix['changes_made'].append(f"State: {tc_data['state']} -> {fix['state']}")

            fixes[tc_id] = fix

        return fixes

    def _map_feedback_ids_to_ado_ids(self, test_cases: dict, feedback: dict) -> dict[int, str]:
        """Map ADO test case IDs to feedback identifiers (AC1, 015, etc.)."""
        import re

        mapping = {}

        for tc_id, tc_data in test_cases.items():
            title = tc_data['title']

            # Extract test ID from title (e.g., "272972-AC1:" or "272972-015:")
            match = re.search(r'-(\d{3}|AC\d+)[:\s]', title)
            if match:
                test_num = match.group(1)
                mapping[tc_id] = test_num

        return mapping

    def _apply_specific_feedback(self, fix: dict, specific_feedback: list[str], original: dict) -> dict:
        """Apply test-specific feedback."""
        import re

        feedback_text = ' '.join(specific_feedback).lower()

        for line in specific_feedback:
            line_lower = line.lower()

            # Pattern: "Step X action should be expected result for step Y"
            merge_match = re.search(
                r'step\s*(\d+)\s*(?:action)?\s*should\s*be\s*(?:the\s*)?expected\s*(?:result)?\s*(?:for|of)\s*step\s*(\d+)',
                line_lower
            )
            if merge_match:
                source_step = int(merge_match.group(1)) - 1  # 0-indexed
                target_step = int(merge_match.group(2)) - 1

                if 0 <= source_step < len(fix['steps']) and 0 <= target_step < len(fix['steps']):
                    # Move source step's expected (or action content) to target step's expected
                    source_expected = fix['steps'][source_step]['expected']
                    if not source_expected:
                        # If source has no expected, use its action as the expected
                        source_expected = fix['steps'][source_step]['action']

                    fix['steps'][target_step]['expected'] = source_expected
                    fix['steps'].pop(source_step)
                    fix['has_changes'] = True
                    fix['changes_made'].append(f"Merged step {source_step + 1} into step {target_step + 1}")

            # Pattern: "Step X should be expected result of step Y" (without "action")
            merge_match2 = re.search(
                r'step\s*(\d+)\s*should\s*be\s*expected\s*(?:result)?\s*of\s*step\s*(\d+)',
                line_lower
            )
            if merge_match2 and not merge_match:
                source_step = int(merge_match2.group(1)) - 1
                target_step = int(merge_match2.group(2)) - 1

                if 0 <= source_step < len(fix['steps']) and 0 <= target_step < len(fix['steps']):
                    # Add expected result to target step based on the action pattern
                    target_action = fix['steps'][target_step]['action'].lower()

                    if 'create new drawing' in target_action or 'select create new' in target_action:
                        fix['steps'][target_step]['expected'] = 'Workspace is displayed and Home Screen is not visible.'
                    elif 'close project' in target_action:
                        fix['steps'][target_step]['expected'] = 'Home Screen is displayed.'
                    elif 'save' in target_action:
                        fix['steps'][target_step]['expected'] = 'File is saved successfully.'

                    fix['has_changes'] = True
                    fix['changes_made'].append(f"Added expected result to step {target_step + 1}")

        return fix

    def _apply_general_feedback(self, fix: dict, general_feedback: list[str]) -> dict:
        """Apply general feedback patterns to all tests."""
        feedback_text = ' '.join(general_feedback).lower()

        # Check for "ready state" feedback
        if 'ready state' in feedback_text or 'should be in ready' in feedback_text:
            fix['state'] = 'Ready'

        return fix

    def _generate_fixes_with_llm(self, test_cases: dict, feedback: dict) -> dict:
        """Use LLM to interpret feedback and generate fixes."""
        import json
        import re

        try:
            from openai import OpenAI
            api_key = os.getenv('OPENAI_API_KEY')
            if not api_key:
                print("  OPENAI_API_KEY not set, falling back to manual parsing")
                return self._generate_fixes_manual(test_cases, feedback)

            client = OpenAI(api_key=api_key)
        except ImportError:
            print("  OpenAI package not installed, falling back to manual parsing")
            return self._generate_fixes_manual(test_cases, feedback)

        # Build test cases for prompt
        tc_list = []
        for tc_id, tc_data in test_cases.items():
            tc_list.append({
                'id': tc_id,
                'title': tc_data['title'],
                'state': tc_data['state'],
                'steps': [{'step': i+1, 'action': s['action'], 'expected': s['expected']}
                         for i, s in enumerate(tc_data['steps'])]
            })

        prompt = f"""Apply ONLY the specific fixes from the reviewer feedback to these test cases.

FEEDBACK:
{feedback['raw']}

TEST CASES:
{json.dumps(tc_list, indent=2)}

RULES:
1. Keep original titles EXACTLY as they are
2. Apply ONLY the specific fixes mentioned in feedback
3. If feedback says "Step X should be expected result of step Y", merge step X into step Y's expected result
4. Change state to "Ready" if mentioned in feedback
5. Do NOT change tests that have no specific feedback

OUTPUT: JSON object where keys are test IDs (as strings), values have:
- title: SAME as original
- state: "Ready" or original
- steps: array of {{action, expected}}
- has_changes: true/false

Return ONLY valid JSON."""

        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": "Output only valid JSON. Apply only specific fixes mentioned."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.1,
            max_tokens=16000
        )

        result = response.choices[0].message.content.strip()
        if result.startswith("```"):
            result = re.sub(r'^```(?:json)?\n?', '', result)
            result = re.sub(r'\n?```$', '', result)

        fixes = json.loads(result)
        return {int(k): v for k, v in fixes.items()}

    def _preview_changes(self, test_cases: dict, fixes: dict, output_file: str = None):
        """Preview the changes that will be made with full detail."""
        print("\nDETAILED CHANGES TO BE APPLIED\n")

        tests_with_changes = [(tc_id, fix) for tc_id, fix in fixes.items() if fix.get('has_changes')]

        if not tests_with_changes:
            print("\nNo changes detected.")
            return

        for tc_id, fix in tests_with_changes:
            original = test_cases[tc_id]
            print(f"\nTest Case ID: {tc_id}")
            print(f"Title: {fix['title']}")
            print(f"State: {original['state']} → {fix['state']}")
            print(f"Steps: {len(original['steps'])} → {len(fix['steps'])}")

            if fix.get('changes_made'):
                print("\nChanges Applied:")
                for change in fix['changes_made']:
                    print(f"  • {change}")

            print("\n--- UPDATED STEPS (will be sent to ADO) ---")
            for i, step in enumerate(fix['steps'], 1):
                print(f"\n  Step {i}:")
                print(f"    Action:   {step['action']}")
                print(f"    Expected: {step['expected'] or '(empty)'}")

        # Output JSON - always save to output folder
        import json

        # Determine output file path
        if output_file:
            # If user specified path, use it
            final_output_path = output_file
        else:
            # Default to output folder with timestamp
            from datetime import datetime
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            output_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")
            os.makedirs(output_dir, exist_ok=True)
            final_output_path = os.path.join(output_dir, f"fixes_{timestamp}.json")

        output_data = {}
        for tc_id, fix in tests_with_changes:
            output_data[str(tc_id)] = {
                'title': fix['title'],
                'state': fix['state'],
                'steps': fix['steps']
            }
        with open(final_output_path, 'w') as f:
            json.dump(output_data, f, indent=2)
        print(f"\nFixes saved to: {final_output_path}")
        print(f"Summary: {len(tests_with_changes)} test case(s) will be updated")

    def _update_ado(self, client, test_cases: dict, fixes: dict) -> tuple:
        """Update test cases in ADO."""
        success = 0
        failed = 0

        for tc_id, fix in fixes.items():
            if not fix.get('has_changes'):
                continue

            print(f"  Updating {tc_id}...", end=" ")

            try:
                patch_doc = [
                    {"op": "replace", "path": "/fields/System.Title", "value": fix['title']},
                    {"op": "replace", "path": "/fields/System.State", "value": fix['state']},
                    {"op": "replace", "path": "/fields/Microsoft.VSTS.TCM.Steps",
                     "value": self._build_steps_xml(fix['steps'])}
                ]

                client.patch(f"_apis/wit/workitems/{tc_id}", data=patch_doc)
                print("OK")
                success += 1
            except Exception as e:
                print(f"FAILED - {e}")
                failed += 1

        return success, failed

    def _build_steps_xml(self, steps: list[dict]) -> str:
        """Build XML for test steps."""
        if not steps:
            return ""

        def escape_xml(text):
            return (text.replace('&', '&amp;').replace('<', '&lt;')
                    .replace('>', '&gt;').replace('"', '&quot;').replace("'", '&apos;'))

        xml_parts = [f'<steps id="0" last="{len(steps)}">']
        for idx, step in enumerate(steps, start=1):
            action = escape_xml(step.get('action', ''))
            expected = escape_xml(step.get('expected', ''))
            xml_parts.append(f'  <step id="{idx}" type="ValidateStep">')
            xml_parts.append(f'    <parameterizedString isformatted="true">&lt;DIV&gt;&lt;P&gt;{action}&lt;/P&gt;&lt;/DIV&gt;</parameterizedString>')
            xml_parts.append(f'    <parameterizedString isformatted="true">&lt;DIV&gt;&lt;P&gt;{expected}&lt;/P&gt;&lt;/DIV&gt;</parameterizedString>')
            xml_parts.append('    <description/>')
            xml_parts.append('  </step>')
        xml_parts.append('</steps>')
        return '\n'.join(xml_parts)


class UpdateObjectivesWorkflow(IWorkflow):
    """
    Update only the objectives/summary field for existing test cases in ADO.

    Can fetch test case IDs directly from ADO by story ID, or from an exported CSV file.

    Usage:
        # Fetch test cases from ADO by story ID (preferred)
        python3 workflows.py update-objectives --story-id 272265
        python3 workflows.py update-objectives --story-id 272265 --dry-run

        # Or use CSV export (legacy)
        python3 workflows.py update-objectives --csv "exported.csv" --story-id 272265
    """

    @property
    def name(self) -> str:
        return "update-objectives"

    @property
    def description(self) -> str:
        return "Update objectives/summary field for existing test cases in ADO"

    def validate_inputs(self, **kwargs) -> str | None:
        story_id = kwargs.get('story_id')
        csv_file = kwargs.get('csv_file')

        if not story_id:
            return "story_id is required"
        if not isinstance(story_id, int) or story_id <= 0:
            return "story_id must be a positive integer"
        # CSV is now optional - if not provided, will fetch from ADO
        if csv_file and not os.path.exists(csv_file):
            return f"CSV file not found: {csv_file}"
        return None

    def _find_existing_files(self, story_id: int, output_dir: str) -> dict[str, str]:
        """Find existing test case files for a story."""
        found_files = {}

        if not os.path.exists(output_dir):
            return found_files

        patterns = {
            'json': f"{output_dir}/{story_id}_*DEBUG.json",
            'objectives': f"{output_dir}/{story_id}_*OBJECTIVES.txt"
        }

        for file_type, pattern in patterns.items():
            matches = glob.glob(pattern)
            if matches:
                found_files[file_type] = max(matches, key=os.path.getmtime)

        return found_files

    def _load_test_cases(self, json_file: str) -> list[dict] | None:
        """Load test cases from JSON file."""
        try:
            with open(json_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return data.get('test_cases', [])
        except Exception as e:
            print(f"  Failed to load test cases: {e}")
            return None

    def _build_objectives_map(self, test_cases: list[dict]) -> dict[str, str]:
        """Build a map of test case ID pattern to formatted objective."""
        from infrastructure.export import ObjectiveGenerator

        obj_gen = ObjectiveGenerator()
        objectives_map = {}

        for tc in test_cases:
            tc_id = tc.get('id', '')  # e.g., "272265-AC1" or "272265-005"
            objective = tc.get('objective', '')

            if tc_id and objective:
                # Format objective for ADO
                formatted = obj_gen.format_objective_for_ado(objective)
                objectives_map[tc_id] = formatted
            elif tc_id:
                # Generate objective from title if not present
                title = tc.get('title', '')
                if title:
                    generated_obj = obj_gen.create_objective_from_title(title)
                    formatted = obj_gen.format_objective_for_ado(generated_obj)
                    objectives_map[tc_id] = formatted

        return objectives_map

    def _parse_ado_csv(self, csv_file: str) -> list[dict]:
        """
        Parse ADO-exported CSV to extract work item IDs and titles.

        Returns list of dicts with 'ado_id' and 'title' keys.
        """
        import csv

        test_cases = []

        with open(csv_file, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f)
            for row in reader:
                # Only process rows with an ID (test case header rows)
                if row.get('ID') and row['ID'].strip():
                    test_cases.append({
                        'ado_id': int(row['ID']),
                        'title': row.get('Title', '')
                    })

        return test_cases

    def _fetch_test_cases_from_ado(self, config: ProjectConfig, story_id: int) -> list[dict]:
        """
        Fetch test cases from ADO by finding the test suite for the story.

        Returns list of dicts with 'ado_id' and 'title' keys.
        """
        from infrastructure import get_test_repositories

        self._ensure_credentials(config)

        try:
            suite_repo, _ = get_test_repositories(config)

            # Find the test suite for this story
            suite_info = suite_repo.find_suite_by_story_id(story_id)
            if not suite_info:
                print(f"  No test suite found for story {story_id}")
                return []

            print(f"  Found suite: {suite_info['name']}")
            print(f"  Suite ID: {suite_info['id']}, Plan ID: {suite_info['plan_id']}")

            # Get test cases from the suite
            test_cases = suite_repo.get_test_cases_in_suite(
                suite_info['plan_id'],
                suite_info['id']
            )

            return test_cases
        except Exception as e:
            print(f"  Error fetching test cases from ADO: {e}")
            return []

    def _extract_test_id_from_title(self, title: str) -> str | None:
        """Extract test ID (e.g., '272265-AC1' or '272265-005') from title."""
        import re
        match = re.match(r'^(\d+-(?:AC\d+|\d+))', title)
        if match:
            return match.group(1)
        return None

    def _ensure_credentials(self, config: ProjectConfig):
        """Ensure ADO credentials are loaded from environment."""
        if not config.ado.pat:
            config.ado.pat = os.getenv('ADO_PAT')

    def execute(self, config: ProjectConfig, **kwargs) -> WorkflowResult:
        story_id = kwargs['story_id']
        csv_file = kwargs.get('csv_file')
        output_dir = kwargs.get('output_dir') or config.output_dir or 'output'
        dry_run = kwargs.get('dry_run', False)

        print("\nWorkflow: Update Objectives in ADO")
        print(f"Project: {config.project_id} ({config.application.name})")
        print(f"Story ID: {story_id}")
        print(f"Source: {'CSV File' if csv_file else 'ADO (fetch by story ID)'}")
        if csv_file:
            print(f"CSV File: {csv_file}")
        print(f"Mode: {'Dry Run' if dry_run else 'Live Update'}\n")

        # Step 1: Get ADO test cases (from CSV or directly from ADO)
        if csv_file:
            print("[1/4] Parsing ADO CSV file...")
            ado_test_cases = self._parse_ado_csv(csv_file)
            source_desc = f"CSV file: {csv_file}"
        else:
            print("[1/4] Fetching test cases from ADO...")
            ado_test_cases = self._fetch_test_cases_from_ado(config, story_id)
            source_desc = f"ADO test suite for story {story_id}"

        if not ado_test_cases:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message=f"No test cases found in {source_desc}"
            )

        print(f"  Found {len(ado_test_cases)} test cases")
        for tc in ado_test_cases:
            tc_id = self._extract_test_id_from_title(tc['title'])
            print(f"    [{tc['ado_id']}] {tc_id or tc['title'][:40]}")

        # Step 2: Find and load local objectives
        print("\n[2/4] Loading objectives from local files...")
        existing_files = self._find_existing_files(story_id, output_dir)

        if not existing_files.get('json'):
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message=f"No local test files found for story {story_id} in {output_dir}. Run 'generate' first."
            )

        print(f"  Found: {existing_files['json']}")

        test_cases = self._load_test_cases(existing_files['json'])
        if not test_cases:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message="Failed to load test cases from local file"
            )

        objectives_map = self._build_objectives_map(test_cases)
        print(f"  Loaded {len(objectives_map)} objectives")

        # Step 3: Match ADO IDs with objectives
        print("\n[3/4] Matching test cases with objectives...")
        matches = []
        for tc in ado_test_cases:
            tc_id = self._extract_test_id_from_title(tc['title'])
            if tc_id and tc_id in objectives_map:
                matches.append({
                    'ado_id': tc['ado_id'],
                    'tc_id': tc_id,
                    'objective': objectives_map[tc_id]
                })
                print(f"    [{tc['ado_id']}] {tc_id} -> Matched")
            else:
                print(f"    [{tc['ado_id']}] {tc_id or 'Unknown'} -> No match")

        if not matches:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message="No matching objectives found for test cases"
            )

        print(f"  Matched {len(matches)}/{len(ado_test_cases)} test cases")

        # Step 4: Update objectives in ADO
        print("\n[4/4] Updating objectives in ADO...")

        if dry_run:
            print("\n[DRY RUN - No changes made]\n")
            for m in matches:
                preview = m['objective'][:80] + "..." if len(m['objective']) > 80 else m['objective']
                print(f"  [{m['ado_id']}] {m['tc_id']}")
                print(f"    Would update to: {preview}\n")

            return WorkflowResult(
                status=WorkflowStatus.SUCCESS,
                message=f"Dry run: Would update {len(matches)} objectives",
                data={'dry_run': True, 'matches': len(matches)}
            )

        # Live update
        self._ensure_credentials(config)

        if not config.ado.pat:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message="ADO_PAT environment variable not set"
            )

        from infrastructure.ado import ADOHttpClient
        client = ADOHttpClient(
            organization=config.ado.organization,
            project=config.ado.project,
            pat=config.ado.pat
        )

        success = 0
        failed = 0

        # Always transition to "Ready" — tests are created in "Design" state,
        # update-objectives promotes them to "Ready" after objectives are set
        target_state = "Ready"
        print(f"  Target state: {target_state}")

        for m in matches:
            print(f"  [{m['ado_id']}] {m['tc_id']}...", end=" ")

            try:
                patch_doc = [
                    {
                        "op": "add",
                        "path": "/fields/System.Description",
                        "value": m['objective']
                    },
                    {
                        "op": "add",
                        "path": "/fields/System.State",
                        "value": target_state
                    }
                ]

                client.patch(f"_apis/wit/workitems/{m['ado_id']}?api-version=7.1", data=patch_doc)
                print("OK")
                success += 1
            except Exception as e:
                print(f"FAILED - {e}")
                failed += 1

        print("\nUpdate complete")
        print(f"  Success: {success}")
        print(f"  Failed: {failed}")

        status = WorkflowStatus.SUCCESS if failed == 0 else WorkflowStatus.PARTIAL
        return WorkflowResult(
            status=status,
            message=f"Updated {success}/{len(matches)} objectives",
            data={'success': success, 'failed': failed}
        )


class CreateBugWorkflow(IWorkflow):
    """Create a formatted bug report from a structured .txt file.

    Usage:
        # Local only (save HTML to output/)
        python3 workflows.py create-bug --file bug.txt

        # Upload to ADO
        python3 workflows.py create-bug --file bug.txt --upload

        # Upload and link to parent story
        python3 workflows.py create-bug --file bug.txt --upload --story-id 272261
    """

    @property
    def name(self) -> str:
        return "create-bug"

    @property
    def description(self) -> str:
        return "Create a formatted bug report from a .txt file"

    def validate_inputs(self, **kwargs) -> str | None:
        bug_file = kwargs.get('bug_file')
        if not bug_file:
            return "bug_file is required (--file)"
        if not os.path.exists(bug_file):
            return f"Bug file not found: {bug_file}"
        return None

    def execute(self, config: ProjectConfig, **kwargs) -> WorkflowResult:
        from core.application.use_cases.bug_formatter import BugHtmlFormatter
        from core.application.use_cases.bug_parser import BugFileParser

        bug_file = kwargs['bug_file']
        upload = kwargs.get('upload', False)
        dry_run = kwargs.get('dry_run', False)
        story_id = kwargs.get('story_id')
        output_dir = config.output_dir or 'output'

        mode = 'Dry run (preview)' if dry_run else ('Upload to ADO' if upload else 'Local only')
        print("\nWorkflow: Create Bug Report")
        print(f"Project: {config.project_id} ({config.application.name})")
        print(f"Input File: {bug_file}")
        print(f"Mode: {mode}")
        if story_id:
            print(f"Link to Story: {story_id}")
        print()

        # Step 1: Parse the .txt file
        print("[1/3] Parsing bug file...")
        parser = BugFileParser()
        try:
            bug = parser.parse(bug_file)
        except (ValueError, FileNotFoundError) as e:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message=f"Failed to parse bug file: {e}"
            )

        # Validate bug report
        errors = bug.validate()
        if errors:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message=f"Bug validation errors: {'; '.join(errors)}"
            )

        print(f"  Title: {bug.title}")
        print(f"  Issue: {bug.issue[:80]}{'...' if len(bug.issue) > 80 else ''}")
        print(f"  Steps: {len(bug.steps)}")
        print(f"  Attachments: {len(bug.attachments)}")
        if bug.is_wcag:
            print("  Type: WCAG/Accessibility")

        # Override story_id from CLI if provided
        if story_id:
            bug.story_id = story_id
        elif bug.story_id:
            story_id = bug.story_id

        # Step 2: Format as ADO HTML
        print("\n[2/3] Formatting bug report...")
        formatter = BugHtmlFormatter()
        html_content = formatter.format(bug)

        # Save HTML locally
        os.makedirs(output_dir, exist_ok=True)
        safe_title = "".join(c if c.isalnum() or c in ' _-' else '_' for c in bug.title)
        safe_title = safe_title.replace(' ', '_')[:60]
        html_path = os.path.join(output_dir, f"BUG_{safe_title}.html")
        with open(html_path, 'w', encoding='utf-8') as f:
            f.write(html_content)
        print(f"  Saved HTML: {html_path}")

        # Step 3: Upload to ADO (if requested and not dry-run)
        if upload and not dry_run:
            print("\n[3/3] Uploading to ADO...")
            self._ensure_credentials(config)
            if not config.ado or not config.ado.pat:
                return WorkflowResult(
                    status=WorkflowStatus.FAILED,
                    message="ADO_PAT environment variable not set"
                )

            from infrastructure.ado.ado_bug_repository import ADOBugRepository
            bug_repo = ADOBugRepository(config.ado)

            bug_id = bug_repo.create_bug(
                bug=bug,
                repro_steps_html=html_content,
                iteration_path=bug.iteration
            )

            if not bug_id:
                return WorkflowResult(
                    status=WorkflowStatus.FAILED,
                    message="Failed to create bug in ADO"
                )

            bug_url = bug_repo.get_bug_url(bug_id)
            print(f"  Created Bug #{bug_id}")
            print(f"  URL: {bug_url}")

            # Link to parent story if provided
            if story_id:
                if bug_repo.link_bug_to_story(bug_id, story_id):
                    print(f"  Linked to Story #{story_id}")
                else:
                    print(f"  WARNING: Failed to link to Story #{story_id}")

            return WorkflowResult(
                status=WorkflowStatus.SUCCESS,
                message=f"Bug #{bug_id} created in ADO: {bug_url}",
                data={
                    'bug_id': bug_id,
                    'bug_url': bug_url,
                    'title': bug.title,
                    'html_path': html_path,
                    'story_id': story_id
                }
            )
        elif dry_run:
            print("\n[3/3] Dry run — skipped ADO upload")
            print(f"  Would create bug: {bug.title}")
            print(f"  Would assign to: {config.ado.assigned_to if config.ado else 'N/A'}")
            print(f"  Would set area: {config.ado.area_path if config.ado else 'N/A'}")
            if story_id:
                print(f"  Would link to story: #{story_id}")
            return WorkflowResult(
                status=WorkflowStatus.SUCCESS,
                message=f"Dry run complete. Bug report saved: {html_path}",
                data={
                    'title': bug.title,
                    'html_path': html_path,
                    'story_id': story_id,
                    'dry_run': True
                }
            )
        else:
            print("\n[3/3] Skipped (no --upload flag)")
            return WorkflowResult(
                status=WorkflowStatus.SUCCESS,
                message=f"Bug report saved locally: {html_path}",
                data={
                    'title': bug.title,
                    'html_path': html_path,
                    'story_id': story_id
                }
            )

    def _ensure_credentials(self, config: ProjectConfig):
        """Ensure ADO credentials are loaded."""
        if config.ado and not config.ado.pat:
            config.ado.pat = os.getenv('ADO_PAT')


class WorkflowEngine:
    """Orchestrates workflow execution with project configuration."""

    def __init__(self):
        self._workflows: dict[str, IWorkflow] = {}
        self._project_manager = get_project_manager()
        self._register_workflows()

    def _register_workflows(self):
        """Register all available workflows."""
        workflows = [
            GenerateWorkflow(),
            UploadWorkflow(),
            UploadExistingWorkflow(),
            InitProjectWorkflow(),
            DiscoverWorkflow(),
            ListProjectsWorkflow(),
            UpdateFromFeedbackWorkflow(),
            UpdateObjectivesWorkflow(),
            CreateBugWorkflow(),
        ]
        for workflow in workflows:
            self._workflows[workflow.name] = workflow

    def get_workflow(self, name: str) -> IWorkflow | None:
        """Get workflow by name."""
        return self._workflows.get(name)

    def list_workflows(self) -> list[str]:
        """List all available workflow names."""
        return list(self._workflows.keys())

    def execute(self, workflow_name: str, project_id: str = None, **kwargs) -> WorkflowResult:
        """Execute a workflow by name with project configuration."""
        workflow = self.get_workflow(workflow_name)

        if not workflow:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message=f"Unknown workflow: {workflow_name}. Available: {self.list_workflows()}"
            )

        # Load project configs
        self._project_manager.load_from_directory()

        # Get project configuration
        if project_id:
            config = self._project_manager.get_project(project_id)
            if not config:
                return WorkflowResult(
                    status=WorkflowStatus.FAILED,
                    message=f"Project not found: {project_id}. Run 'list-projects' to see available projects."
                )
            self._project_manager.set_active_project(project_id)
        else:
            config = self._project_manager.get_or_create_default()

        # Validate inputs
        error = workflow.validate_inputs(**kwargs)
        if error:
            return WorkflowResult(
                status=WorkflowStatus.FAILED,
                message=f"Validation error: {error}"
            )

        # Execute with config
        return workflow.execute(config, **kwargs)


def main():
    parser = argparse.ArgumentParser(
        description="Generic Test Case Workflows - Multi-Project Support",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Workflows:
  generate              Generate test cases for a story
  upload                Generate + Upload to ADO test suite
  upload-existing       Upload existing test cases to ADO (skip generation)
  update-objectives     Update objectives/summary field for existing test cases in ADO
  update-from-feedback  Update test cases based on reviewer feedback
  init-project          Initialize a new project configuration
  discover              Discover project config from ADO stories
  create-bug            Create a formatted bug report from a .txt file
  list-projects         List all available project configurations

Examples:
  # Using default project (sample-cad)
  python3 workflows.py generate --story-id 272889

  # Using specific project
  python3 workflows.py generate --story-id 12345 --project mediapedia-us

  # Upload existing tests (skip generation)
  python3 workflows.py upload-existing --story-id 273566

  # Generate and upload
  python3 workflows.py upload --story-id 273566

  # Update objectives in ADO (fetches test cases directly from ADO)
  python3 workflows.py update-objectives --story-id 272265
  python3 workflows.py update-objectives --story-id 272265 --dry-run

  # Update objectives in ADO (from CSV export - legacy)
  python3 workflows.py update-objectives --csv "exported.csv" --story-id 272265

  # Update tests based on reviewer feedback
  python3 workflows.py update-from-feedback --csv "tests.csv" --feedback "feedback.txt"
  python3 workflows.py update-from-feedback --csv "tests.csv" --feedback "feedback.txt" --dry-run
  python3 workflows.py update-from-feedback --csv "tests.csv" --feedback "feedback.txt" --use-llm

  # Initialize new project
  python3 workflows.py init-project --name "MediaPedia" --org myorg --ado-project MediaPedia

  # Discover from stories
  python3 workflows.py discover --story-ids 12345 12346 --project-name my-app

  # Create bug report (local only)
  python3 workflows.py create-bug --file bugs/sample_bug.txt

  # Create bug report and upload to ADO
  python3 workflows.py create-bug --file bugs/sample_bug.txt --upload

  # Create bug and link to parent story
  python3 workflows.py create-bug --file bugs/sample_bug.txt --upload --story-id 272261

  # List projects
  python3 workflows.py list-projects
        """
    )

    # Global arguments
    parser.add_argument('--project', '-p', dest='project_id', help='Project configuration to use')

    subparsers = parser.add_subparsers(dest='workflow', help='Workflow to execute')

    # Generate workflow
    gen_parser = subparsers.add_parser('generate', help='Generate test cases')
    gen_parser.add_argument('--story-id', type=int, required=True, help='ADO Story ID')
    gen_parser.add_argument('--output-dir', default=None, help='Output directory')
    gen_parser.add_argument('--skip-correction', action='store_true', help='Skip LLM correction')

    # Upload workflow
    upload_parser = subparsers.add_parser('upload', help='Generate + Upload to ADO')
    upload_parser.add_argument('--story-id', type=int, required=True, help='ADO Story ID')
    upload_parser.add_argument('--output-dir', default=None, help='Output directory')
    upload_parser.add_argument('--skip-correction', action='store_true', help='Skip LLM correction')
    upload_parser.add_argument('--dry-run', action='store_true', help='Preview without uploading')
    upload_parser.add_argument('--auto-create-suite', action='store_true', default=True,
                               help='Auto-create test suite if not found')
    upload_parser.add_argument('--no-auto-create-suite', action='store_false', dest='auto_create_suite',
                               help='Fail if test suite not found')

    # Init project workflow
    init_parser = subparsers.add_parser('init-project', help='Initialize new project')
    init_parser.add_argument('--name', dest='app_name', required=True, help='Application name')
    init_parser.add_argument('--id', dest='project_id', help='Project ID (defaults to app name)')
    init_parser.add_argument('--org', dest='ado_org', help='ADO organization')
    init_parser.add_argument('--ado-project', help='ADO project name')
    init_parser.add_argument('--area-path', help='ADO area path')
    init_parser.add_argument('--interactive', '-i', action='store_true', help='Interactive mode')

    # Discover workflow
    discover_parser = subparsers.add_parser('discover', help='Discover from stories')
    discover_parser.add_argument('--story-ids', nargs='+', required=True, help='Story IDs to analyze')
    discover_parser.add_argument('--project-name', required=True, help='Name for discovered project')
    discover_parser.add_argument('--org', dest='ado_org', help='ADO organization')
    discover_parser.add_argument('--ado-project', help='ADO project name')

    # Upload existing workflow
    upload_existing_parser = subparsers.add_parser('upload-existing', help='Upload existing test cases to ADO')
    upload_existing_parser.add_argument('--story-id', type=int, required=True, help='ADO Story ID')
    upload_existing_parser.add_argument('--output-dir', default=None, help='Output directory to search for files')

    # List projects workflow
    subparsers.add_parser('list-projects', help='List all projects')

    # Update from feedback workflow
    feedback_parser = subparsers.add_parser('update-from-feedback',
                                            help='Update test cases based on reviewer feedback')
    feedback_parser.add_argument('--csv', dest='csv_file', required=True,
                                 help='CSV file exported from ADO with existing test cases')
    feedback_parser.add_argument('--feedback', dest='feedback_file', required=True,
                                 help='Text file with reviewer/customer feedback')
    feedback_parser.add_argument('--dry-run', action='store_true',
                                 help='Preview changes without updating ADO')
    feedback_parser.add_argument('--use-llm', action='store_true',
                                 help='Use LLM to interpret feedback (requires OPENAI_API_KEY)')
    feedback_parser.add_argument('--output', dest='output_file',
                                 help='Save fixes to JSON file for review before applying')

    # Update objectives workflow
    objectives_parser = subparsers.add_parser('update-objectives',
                                              help='Update objectives/summary field for existing test cases in ADO')
    objectives_parser.add_argument('--csv', dest='csv_file', required=False, default=None,
                                   help='CSV file exported from ADO (optional - if not provided, fetches from ADO)')
    objectives_parser.add_argument('--story-id', type=int, required=True,
                                   help='Story ID to find local objective files and test suite in ADO')
    objectives_parser.add_argument('--output-dir', default=None,
                                   help='Directory containing local test files')
    objectives_parser.add_argument('--dry-run', action='store_true',
                                   help='Preview changes without updating ADO')

    # Create bug workflow
    bug_parser = subparsers.add_parser('create-bug',
                                        help='Create a formatted bug report from a .txt file')
    bug_parser.add_argument('--file', dest='bug_file', required=True,
                             help='Structured .txt file with bug details')
    bug_parser.add_argument('--upload', action='store_true',
                             help='Upload bug to ADO (default: local only)')
    bug_parser.add_argument('--dry-run', action='store_true',
                             help='Preview formatted bug without uploading (use with --upload)')
    bug_parser.add_argument('--story-id', type=int, default=None,
                             help='Link bug to parent story ID')

    args = parser.parse_args()

    if not args.workflow:
        parser.print_help()
        sys.exit(1)

    # Convert args to kwargs
    kwargs = vars(args).copy()
    workflow_name = kwargs.pop('workflow')
    project_id = kwargs.pop('project_id', None)

    # Execute workflow
    engine = WorkflowEngine()
    result = engine.execute(workflow_name, project_id=project_id, **kwargs)

    # Exit code
    if result.status == WorkflowStatus.FAILED:
        print(f"\nERROR: {result.message}")
        sys.exit(1)
    elif result.status == WorkflowStatus.PARTIAL:
        print(f"\nWARNING: {result.message}")
        sys.exit(0)
    else:
        print(f"\nSUCCESS: {result.message}")
        sys.exit(0)


if __name__ == '__main__':
    main()
