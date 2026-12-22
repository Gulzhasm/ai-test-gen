"""Rules that keep generated suites from padding (story 299627, 30 Oct 2026).

The suite had six near-identical enable/disable tests, "Observe <field>" inventories,
exactly the prompt's max_total of 23 tests, a Pre-req that used a glossary meaning
instead of the term, and suite-wide judge issues that were never repaired.
"""
from types import SimpleNamespace

from core.interfaces.judge import IssueCategory, IssueSeverity, JudgeIssue, JudgeVerdict
from core.services.llm.corrector import LLMCorrector
from core.services.llm.prompt_builder import PromptBuilder, PromptContext
from core.services.quality.judge import LLMJudge
from core.services.quality.judge_prompts import (
    build_evaluation_prompt,
    build_fix_prompt,
)
from projects.project_config import ApplicationConfig
from workflows import GenerateWorkflow

PREFS_AC = "From My Profile, the user can enable or disable the Calendar, Dashboard and Reminder preferences."


def _ctx(**overrides):
    values = dict(app_name="SampleWeb", app_type="web", story_id="9", feature_name="Maintain My Profile",
                  acceptance_criteria=[PREFS_AC, "A missing User Name is not saved."],
                  platforms=["Chrome (Windows 11)"], qa_prep="", unavailable_features=[],
                  feature_notes={}, ui_surfaces=[], entry_points={},
                  prereq_template="Pre-req: Non-production SampleWeb environment.",
                  launch_step="Sign in.", launch_expected="The user is signed in.",
                  create_file_step="", create_file_expected="", close_step="Sign out of SampleWeb.",
                  forbidden_words=[], allowed_areas=[])
    values.update(overrides)
    return PromptContext(**values)


def _prompts(**overrides):
    b = PromptBuilder(_ctx(**overrides))
    return b.build_system_prompt(), b.build_user_prompt('{"test_cases": []}')


class TestFormStyleRules:
    def test_web_form_merges_preference_toggles(self):
        system, _ = _prompts()
        assert "ONE test that changes every listed value" in system
        assert "3 items × 2 states" not in system
        assert 'Never write a run of "Observe <field>" steps' in system

    def test_desktop_keeps_per_item_toggle_rule(self):
        system, _ = _prompts(app_type="desktop")
        assert "3 items × 2 states = 6 tests minimum" in system
        assert "NO HARDCODED TEST DATA" in system

    def test_form_style_uses_stated_values_and_boundaries(self):
        system, _ = _prompts()
        assert "TEST DATA FROM THE SOURCES" in system
        assert "exactly at the limit is saved" in system


class TestStrictPrompt:
    def test_no_test_count_targets_or_drawing_workflows(self):
        _, user = _prompts(strict_grounding=True)
        assert "COVERAGE REQUIREMENTS" in user
        assert "max_total" not in user and "min_total" not in user
        assert "state_undo" not in user and "Comprehensive Workflow Steps" not in user

    def test_accessibility_format_only_when_auto_tests_are_on(self):
        _, user = _prompts(strict_grounding=True, auto_accessibility_tests=False)
        assert "Accessibility Tests" not in user
        _, user = _prompts(strict_grounding=True, auto_accessibility_tests=True)
        assert "Accessibility Tests" in user

    def test_glossary_names_the_term_to_write(self):
        system, _ = _prompts(strict_grounding=True,
                             glossary={"the non-production SampleWeb environment": "the test environment under test"})
        assert '- write "the non-production SampleWeb environment" (it means: the test environment under test)' in system

    def test_menu_paths_only_from_sources(self):
        system, _ = _prompts(strict_grounding=True)
        assert "Use a menu path only when a source states it" in system
        assert "Select 'File' > 'Save'." not in system

    def test_document_roles_explained(self):
        docs = ('<requirement_documents>\n<document path="a.md" role="dependency">x</document>\n'
                '<document path="b.md" role="legacy_reference">y</document>\n</requirement_documents>')
        _, user = _prompts(strict_grounding=True, requirement_docs=docs)
        assert 'role="dependency": a story this story depends on' in user
        assert 'role="legacy_reference": the old system as observed' in user


# ---------------------------------------------------------------------------
# Judge
# ---------------------------------------------------------------------------

def _app():
    return ApplicationConfig(name="SampleWeb", app_type="web",
                             prereq_template="Pre-req: Non-production {app_name} environment.",
                             launch_step="Sign in.", launch_expected="The user is signed in.",
                             close_step="Sign out of {app_name}.", setup_step_policy="never",
                             main_ui_surfaces=["User Dropdown Menu"],
                             supported_platforms=["Chrome (Windows 11)"])


STRICT_STORY = {"story_id": "9", "title": "Profile", "description": "Edit the profile.",
                "strict_grounding": True, "legacy_terms": ["User Dropdown Menu"],
                "requirement_docs": "<requirement_documents>User Name maximum 40</requirement_documents>"}


def _tc(i):
    return {"id": f"9-{i:03d}", "title": f"9-{i:03d}: Profile / Save / Case {i}", "objective": "o",
            "steps": [{"action": "Pre-req: The test environment under test.", "expected": ""},
                      {"action": "Open My Profile.", "expected": "My Profile is displayed."}]}


class RecordingFixer:
    """Returns each batch with the Pre-req fixed and records the ids it was sent."""

    def __init__(self):
        self.batches = []

    def generate_json(self, prompt, **_kwargs):
        import json
        import re
        block = re.search(r"## TEST CASES TO CORRECT\n```json\n(.*?)\n```", prompt, re.S).group(1)
        tests = json.loads(block)
        self.batches.append([t["id"] for t in tests])
        for t in tests:
            t["steps"][0]["action"] = "Pre-req: Non-production SampleWeb environment."
        return {"test_cases": tests}


def _verdict(*issues):
    return JudgeVerdict(passed=False, issues=list(issues))


def _issue(tc_id, location):
    return JudgeIssue(test_case_id=tc_id, category=IssueCategory.INCONSISTENT_STEP_STRUCTURE,
                      severity=IssueSeverity.MAJOR, description="Pre-req wording",
                      violating_text="Pre-req: The test environment under test.",
                      suggested_fix="Pre-req: Non-production SampleWeb environment.", location=location)


class TestSuiteWideRepair:
    def test_set_level_issue_is_applied_to_every_test_in_batches(self):
        tests = [_tc(i) for i in range(1, 15)]
        fixer = RecordingFixer()
        judge = LLMJudge(llm_provider=SimpleNamespace(), fixer_provider=fixer)
        fixed = judge.fix_issues(tests, _verdict(_issue("9-001", "set_level")), STRICT_STORY, ["AC"], _app())
        assert [len(b) for b in fixer.batches] == [6, 6, 2]
        assert all(t["steps"][0]["action"] == "Pre-req: Non-production SampleWeb environment." for t in fixed)

    def test_per_test_issue_sends_only_that_test(self):
        tests = [_tc(i) for i in range(1, 15)]
        fixer = RecordingFixer()
        judge = LLMJudge(llm_provider=SimpleNamespace(), fixer_provider=fixer)
        fixed = judge.fix_issues(tests, _verdict(_issue("9-003", "step_1_action")), STRICT_STORY, ["AC"], _app())
        assert fixer.batches == [["9-003"]]
        assert fixed[0]["steps"][0]["action"] == "Pre-req: The test environment under test."

    def test_failed_batch_keeps_its_originals(self):
        tests = [_tc(i) for i in range(1, 8)]
        fixer = RecordingFixer()
        calls = {"n": 0}
        real = fixer.generate_json

        def flaky(**kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("timeout")
            return real(**kwargs)

        fixer.generate_json = flaky
        judge = LLMJudge(llm_provider=SimpleNamespace(), fixer_provider=fixer)
        fixed = judge.fix_issues(tests, _verdict(_issue("9-001", "set_level")), STRICT_STORY, ["AC"], _app())
        assert fixed[0]["steps"][0]["action"].startswith("Pre-req: Non-production")
        assert fixed[6]["steps"][0]["action"] == "Pre-req: The test environment under test."


    def test_coverage_gap_is_not_copied_into_every_test(self):
        tests = [_tc(i) for i in range(1, 8)]
        fixer = RecordingFixer()
        judge = LLMJudge(llm_provider=SimpleNamespace(), fixer_provider=fixer)
        gap = JudgeIssue(test_case_id="9-001", category=IssueCategory.MISSING_AC_COVERAGE,
                         severity=IssueSeverity.MAJOR, description="AC8 needs a 375 px test.",
                         violating_text="AC8", suggested_fix=None, location="set_level")
        assert judge.fix_issues(tests, _verdict(gap), STRICT_STORY, ["AC"], _app()) is tests
        assert fixer.batches == []

    def test_gap_filler_receives_the_missing_part(self):
        seen = []
        judge = LLMJudge(llm_provider=SimpleNamespace(), fixer_provider=RecordingFixer(),
                         gap_filler=lambda uncovered, current: seen.extend(uncovered) or [])
        gap = JudgeIssue(test_case_id="9-001", category=IssueCategory.MISSING_AC_COVERAGE,
                         severity=IssueSeverity.MAJOR, description="AC8 needs a 375 px test.",
                         violating_text="AC8", suggested_fix=None, location="set_level")
        verdict = _verdict(gap)
        verdict.ac_coverage = {"8": False}
        acs = [f"AC text {n}" for n in range(1, 9)]
        judge._repair([_tc(1)], verdict, STRICT_STORY, acs, _app())
        assert seen == [(8, "AC text 8 [missing part: AC8 needs a 375 px test.]")]


class TestStrictJudgePrompts:
    def test_evaluation_drops_legacy_surfaces_and_menu_rule(self):
        prompt = build_evaluation_prompt([_tc(1)], STRICT_STORY, ["AC"], _app(), SimpleNamespace(forbidden_words=[]))
        assert "Valid UI Surfaces: only screens and controls named" in prompt
        assert "Legacy terms (old system; never valid unless a source states them): User Dropdown Menu" in prompt
        assert "navigate using exact menu paths" not in prompt
        assert '"Open <screen name>." is correct' in prompt

    def test_non_strict_evaluation_unchanged(self):
        story = {"story_id": "9", "title": "t", "description": "d"}
        prompt = build_evaluation_prompt([_tc(1)], story, ["AC"], _app(), SimpleNamespace(forbidden_words=[]))
        assert "- Valid UI Surfaces: User Dropdown Menu" in prompt
        assert "navigate using exact menu paths" in prompt

    def test_fix_prompt_has_docs_and_set_level_note(self):
        issue = {"test_case_id": "all test cases", "location": "set_level", "description": "d"}
        prompt = build_fix_prompt([_tc(1)], [issue], STRICT_STORY, ["AC"], _app())
        assert "User Name maximum 40" in prompt
        assert 'apply to EVERY test case below' in prompt
        assert "overrides the rules in the system prompt" in prompt


def _case(tc_id, title="Area / Part / Thing", action="Do it."):
    return {"id": tc_id, "title": f"{tc_id}: {title}", "objective": f"Verify {title}.", "ac_refs": [1],
            "steps": [{"action": "Pre-req: X.", "expected": ""}, {"action": action, "expected": "Y."}]}


class TestOpenQuestionIds:
    """Story 299627: 7 of 14 questions cited the wrong test after renumbering."""

    def test_renumbering_moves_the_questions_with_their_tests(self):
        corrector = LLMCorrector()
        corrector.last_open_questions = ["9-045: Which Email rule?", "9-050: Which address part?", "No ID here?"]
        corrector._renumber_test_ids([_case("9-AC1"), _case("9-045"), _case("9-050")], "9")
        assert corrector.last_open_questions == ["9-005: Which Email rule?", "9-010: Which address part?", "No ID here?"]

    def test_shifted_ids_do_not_chain(self):
        questions = ["9-050: first", "9-045: second"]
        assert LLMCorrector._remap_test_ids(questions, {"9-050": "9-045", "9-045": "9-040"}) == ["9-045: first", "9-040: second"]

    def test_a_similar_id_is_not_rewritten(self):
        assert LLMCorrector._remap_test_ids(["9-0451: x"], {"9-045": "9-040"}) == ["9-0451: x"]

    def test_a_removed_duplicates_question_moves_to_the_survivor(self):
        corrector = LLMCorrector()
        corrector.last_open_questions = ["9-015: Which rule?"]
        tests = [_case("9-AC1", "Sign In / Form / Opens", "Open the form."), _case("9-005"),
                 _case("9-010", "Report / Export / Downloads", "Download the report."), _case("9-015")]
        kept = corrector._remove_duplicate_tests(tests, "9")
        assert [t["id"] for t in kept] == ["9-AC1", "9-005", "9-010"]
        assert corrector.last_open_questions == ["9-005: Which rule?"]

    def test_a_question_keeps_no_citation_to_a_test_that_is_gone(self):
        reconcile = GenerateWorkflow._reconcile_open_questions
        questions = ["9-005: Kept?", "9-090: Gone?", "No ID?"]
        assert reconcile(questions, [_case("9-005")], 9) == ["9-005: Kept?", "Gone?", "No ID?"]

    def test_gap_fill_questions_use_the_assigned_ids(self):
        corrector = LLMCorrector()
        corrector._call_llm = lambda *_: {"test_cases": [_case("9-500")], "open_questions": ["9-500: Which part?"]}
        new_tests = corrector._generate_missing_ac_tests("9", "F", [(1, "AC one")], 80, existing_tests=[])
        assert new_tests[0]["id"] == "9-085"
        assert corrector.last_open_questions == ["9-085: Which part?"]


_APP = SimpleNamespace(
    name="SampleWeb", get_prereq_step=lambda: "Pre-req: X.", get_launch_step=lambda: "Sign in.",
    launch_expected="The user is signed in.", get_create_file_step=lambda: "", create_file_expected="",
    get_close_step=lambda: "Sign out.", supported_platforms=["Chrome"], main_ui_surfaces=[], entry_points={},
    unavailable_features=[], feature_notes={}, app_type="web")


UNCOVERED = {"ac_coverage": {"1": True, "2": False}}
COVERED = {"ac_coverage": {"1": True, "2": True}}


class TestLateTestRepair:
    """Story 299627: a gap-filled test was judged in the last round and never repaired."""

    @staticmethod
    def _judge(judge_responses, fixer=None, gap_tests=None):
        class Fake:
            def __init__(self, responses):
                self.responses, self.calls = list(responses), 0

            def generate_json(self, **_):
                self.calls += 1
                return self.responses.pop(0)

        llm = Fake(judge_responses)
        fix = Fake(fixer or [])
        judge = LLMJudge(llm_provider=llm, fixer_provider=fix, max_rounds=2,
                         gap_filler=lambda *_: list(gap_tests or []))
        return judge, llm, fix

    ORIGINAL = _case("9-AC1")
    LATE = _case("9-085", "Area / Part / Late", "Late step.")
    @staticmethod
    def _issue(tc_id, severity="major"):
        return {"test_case_id": tc_id, "category": "empty_expected_result", "severity": severity,
                "description": "d", "location": "step_6_expected"}

    def _run(self, judge):
        return judge.evaluate_and_fix([self.ORIGINAL], {"story_id": "9", "title": "T", "description": "D"},
                                      ["AC one", "AC two"], _APP, SimpleNamespace(forbidden_words=[]))

    def test_a_late_test_gets_one_more_round(self):
        fixed = _case("9-085", "Area / Part / Late", "Fixed step.")
        judge, llm, fix = self._judge(
            [{"issues": [], **UNCOVERED}, {"issues": [self._issue("9-085")], **COVERED},
             {"issues": [], **COVERED}],
            [{"test_cases": [fixed]}], [self.LATE])
        verdict = self._run(judge)
        assert verdict.passed and verdict.rounds_used == 3 and llm.calls == 3 and fix.calls == 1
        assert verdict.corrected_test_cases[-1]["steps"] == fixed["steps"]

    def test_an_issue_on_an_earlier_test_gets_no_extra_round(self):
        judge, llm, fix = self._judge(
            [{"issues": [], **UNCOVERED}, {"issues": [self._issue("9-AC1")], **COVERED}],
            gap_tests=[self.LATE])
        verdict = self._run(judge)
        assert verdict.rounds_used == 2 and llm.calls == 2 and fix.calls == 0

    def test_a_minor_issue_on_a_late_test_gets_no_extra_round(self):
        judge, llm, _ = self._judge(
            [{"issues": [], **UNCOVERED}, {"issues": [self._issue("9-085", "minor")], **COVERED}],
            gap_tests=[self.LATE])
        self._run(judge)
        assert llm.calls == 2

    def test_only_one_extra_round_is_allowed(self):
        issue = {"issues": [self._issue("9-085")], **COVERED}
        judge, llm, _ = self._judge(
            [{"issues": [], **UNCOVERED}, issue, issue],
            [{"test_cases": [_case("9-085", "Area / Part / Late", "Still bad.")]}], [self.LATE])
        self._run(judge)
        assert llm.calls == 3
