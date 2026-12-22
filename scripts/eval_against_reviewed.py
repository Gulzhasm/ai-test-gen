"""
Score generated test cases against a human-reviewed reference set.

For each story it compares the framework's output (generate workflow: *_DEBUG.json,
*_OPEN_QUESTIONS.md, *_QUALITY_REPORT.json) with:
  - the reviewed test cases in ADO (raw work-item JSON: {"story", "comments", "tcs"}),
  - the human open questions (markdown, "## Open questions" numbered list),
  - the requirement documents (a local snapshot of the documentation folder).

Metrics
  Deterministic: test and question counts, AC coverage, reviewer-rule errors, questions
  that name TC IDs (developers and BAs do not read our test cases).
  Graded by an LLM (two calls per story):
    A. scenario recall: share of reviewed tests whose scenario a generated test covers,
       and share of human open questions the generated questions raise;
    B. grounding: claims in generated tests (labels, messages, values, navigation,
       behaviour, roles, data) that the story, comments and documents do not support
       or that they contradict.

The grader is NOT independent while only one vendor is funded: it is an OpenAI model
grading OpenAI output. Re-grade with another vendor (--grader-provider) when possible.

Usage:
  python scripts/eval_against_reviewed.py \
      --generated-dir output/baseline_20261028 --reference-dir <dir with <id>.json> \
      --questions-dir <dir with <id>.md> --docs-root <documentation snapshot> \
      [--stories 296684 297637] [--grader-model gpt-6.1-sol] [--skip-llm]
"""
from __future__ import annotations

import argparse
import glob
import html
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv()

INACTIVE_STATES = {"Closed", "Obsolete", "Removed"}
_TC_ID = re.compile(r"\b\d{6}-(?:\d{3}|AC\d+)\b")
_DOC_PATH = re.compile(r"([\w./-]+\.(?:md|sql|cs|json|ya?ml))")


# -- loading --------------------------------------------------------------------

def _strip_html(text: str) -> str:
    text = re.sub(r"<br\s*/?>|</p>|</li>|</div>", "\n", text or "", flags=re.IGNORECASE)
    return re.sub(r"[ \t]+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text))).strip()


def _ado_steps(xml: str) -> list[dict]:
    steps = []
    for m in re.finditer(r"<step\b.*?</step>", xml or "", re.DOTALL):
        parts = re.findall(r"<parameterizedString[^>]*>(.*?)</parameterizedString>", m.group(0), re.DOTALL)
        parts = [_strip_html(html.unescape(p)) for p in parts] + ["", ""]
        steps.append({"action": parts[0], "expected": parts[1]})
    return steps


def load_reference(path: Path) -> dict:
    data = json.loads(path.read_text())
    f = data["story"]["fields"]
    tcs = []
    for tc in data.get("tcs", []):
        tf = tc["fields"]
        if tf.get("System.State") in INACTIVE_STATES:
            continue
        tcs.append({"id": tf["System.Title"].split(":")[0], "title": tf["System.Title"],
                    "steps": _ado_steps(tf.get("Microsoft.VSTS.TCM.Steps", ""))})
    comments = [f"{c.get('createdBy', {}).get('displayName', '')} {c.get('createdDate', '')[:10]}: "
                f"{_strip_html(c.get('text', ''))}" for c in (data.get("comments") or {}).get("comments", [])]
    return {"title": f.get("System.Title", ""),
            "description": _strip_html(f.get("System.Description", "")),
            "acceptance_criteria": _strip_html(f.get("Microsoft.VSTS.Common.AcceptanceCriteria", "")),
            "comments": comments, "tests": tcs}


def load_human_questions(path: Path) -> tuple[list[str], str]:
    """Numbered questions under '## Open questions' and the full text (for cited paths)."""
    if not path.is_file():
        return [], ""
    text = path.read_text()
    body = text.split("## Open questions", 1)[-1].split("\n## ", 1)[0]
    items = re.split(r"\n(?=\d+\. )", "\n" + body.strip())
    return [re.sub(r"\s+", " ", i).strip() for i in items if re.match(r"\d+\. ", i.strip())], text


def load_generated(gen_dir: Path, story_id: str) -> dict | None:
    debug = sorted(glob.glob(str(gen_dir / f"{story_id}_*_DEBUG.json")))
    if not debug:
        return None
    data = json.loads(Path(debug[-1]).read_text())
    report_path = gen_dir / f"{story_id}_QUALITY_REPORT.json"
    report = json.loads(report_path.read_text()) if report_path.is_file() else {}
    return {"tests": data.get("test_cases", []), "questions": data.get("open_questions") or [],
            "doc_paths": data.get("requirement_docs") or [], "report": report}


def truth_corpus(docs_root: Path, loaded: list[str], cited_text: str, budget: int) -> tuple[str, list[str]]:
    """Documents the generator loaded plus those the human reviewer cited, within budget."""
    tree = {str(p.relative_to(docs_root)): p for p in docs_root.rglob("*") if p.is_file()}
    cited = []
    for m in _DOC_PATH.finditer(cited_text):
        rel = m.group(1).lstrip("./")
        hit = next((t for t in tree if t == rel or t.endswith("/" + rel)), None)
        if hit:
            cited.append(hit)
    paths = list(dict.fromkeys([p for p in loaded if p in tree] + cited))
    parts, used = [], 0
    for p in paths:
        text = tree[p].read_text(errors="replace")
        room = budget - used
        if room <= 500:
            break
        text = text[:room]
        parts.append(f'<document path="{p}">\n{text}\n</document>')
        used += len(text)
    return "\n".join(parts), paths


# -- grading --------------------------------------------------------------------

def _condense(tc: dict) -> str:
    steps = tc.get("steps") or []
    lines = [f"[{tc.get('id', '?')}] {tc.get('title', '')}"]
    if tc.get("objective"):
        lines.append(f"  Objective: {tc['objective']}")
    for s in steps:
        a, e = s.get("action", "").strip(), s.get("expected", "").strip()
        lines.append(f"  - {a}" + (f" => {e}" if e else ""))
    return "\n".join(lines)


MATCH_SYSTEM = """You compare two sets of QA test cases for the same user story and two sets of open questions.
Match on the scenario being verified (the condition, action and expected outcome), not on wording.
A generated test "covers" a reference test when executing it would verify the same behaviour, including
the same negative or edge condition. "partial" means the same area but a missing condition or oracle.
A generated question "raises" a human question when an answer to it would resolve the same gap.
Return only JSON."""

MATCH_FORMAT = """Return JSON:
{"reference_tests": [{"ref": "<reference id>", "verdict": "covered|partial|missing", "by": ["<generated id>"], "note": "<short>"}],
 "human_questions": [{"n": <number>, "verdict": "raised|partial|missing", "by": [<generated question numbers>], "note": "<short>"}],
 "generated_extras": [{"gen": "<generated id>", "kind": "valid_extra|duplicate|out_of_scope", "note": "<short>"}]}
List every reference test and every human question exactly once. List in generated_extras only generated
tests that cover no reference test."""

GROUND_SYSTEM = """You audit QA test cases for invented content. The SOURCES are the user story (description and
acceptance criteria), its comments and the requirement documents. For every generated test, list each concrete
claim that the sources do not support: a screen, menu path, control or field label, quoted message, value or
limit, role or account, data fixture, or an expected behaviour. Mark "contradicted" when a source says otherwise
(including a newer decision superseding an older one), "unsupported" when no source states it. Neutral wording
("the user search screen", "a value outside the authorized scope") and generic test mechanics (sign in, open,
select Save) are NOT claims. Behaviour the acceptance criteria state is supported. Do not list style issues.
Return only JSON."""

GROUND_FORMAT = """Return JSON:
{"tests": [{"id": "<generated id>", "claims": [{"text": "<exact phrase from the test>", "kind": "label|message|value|navigation|behaviour|role|data", "status": "unsupported|contradicted", "why": "<short, cite the source path when contradicted>"}]}]}
Include every generated test, with an empty claims list when it has none."""


class Grader:
    def __init__(self, provider: str, model: str):
        self.provider, self.model = provider, model
        if provider == "openai":
            from openai import OpenAI
            self._client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"), timeout=900, max_retries=2)
        elif provider == "anthropic":
            import anthropic
            self._client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"), timeout=900)
        else:
            raise ValueError(f"unsupported grader provider {provider}")

    def json(self, system: str, user: str) -> dict:
        if self.provider == "openai":
            from core.services.llm.openai_provider import completion_params
            r = self._client.chat.completions.create(
                model=self.model, response_format={"type": "json_object"},
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                **completion_params(self.model, 0.0, 32000))
            text = r.choices[0].message.content
        else:
            with self._client.messages.stream(model=self.model, max_tokens=32000, system=system,
                                              messages=[{"role": "user", "content": user}]) as s:
                text = "".join(b.text for b in s.get_final_message().content if b.type == "text")
        text = text.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[1].rsplit("```", 1)[0]
        return json.loads(text)


def grade_matching(g: Grader, ref: dict, gen: dict, human_qs: list[str]) -> dict:
    gen_qs = "\n".join(f"{i}. {q}" for i, q in enumerate(gen["questions"], 1)) or "(none)"
    user = (f"STORY: {ref['title']}\n\nREFERENCE TESTS (human-reviewed):\n"
            + "\n\n".join(_condense(t) for t in ref["tests"])
            + "\n\nGENERATED TESTS:\n" + "\n\n".join(_condense(t) for t in gen["tests"])
            + "\n\nHUMAN OPEN QUESTIONS:\n" + ("\n".join(human_qs) or "(none)")
            + "\n\nGENERATED OPEN QUESTIONS:\n" + gen_qs + "\n\n" + MATCH_FORMAT)
    return g.json(MATCH_SYSTEM, user)


def grade_grounding(g: Grader, ref: dict, gen: dict, corpus: str) -> dict:
    user = (f"<story>\nTITLE: {ref['title']}\nDESCRIPTION:\n{ref['description']}\n\nACCEPTANCE CRITERIA:\n"
            f"{ref['acceptance_criteria']}\n</story>\n<comments>\n" + "\n\n".join(ref["comments"])
            + f"\n</comments>\n<requirement_documents>\n{corpus}\n</requirement_documents>\n\nGENERATED TESTS:\n"
            + "\n\n".join(_condense(t) for t in gen["tests"]) + "\n\n" + GROUND_FORMAT)
    return g.json(GROUND_SYSTEM, user)


# -- scoring --------------------------------------------------------------------

def score_story(story_id: str, ref: dict, gen: dict, human_qs: list[str], match: dict | None,
                ground: dict | None, ignore: re.Pattern | None = None) -> dict:
    rr = (gen["report"].get("reviewer_rules") or {}).get("summary") or {}
    judge = gen["report"].get("judge") or {}
    out = {
        "story_id": story_id,
        "generated_tests": len(gen["tests"]), "reference_tests": len(ref["tests"]),
        "generated_questions": len(gen["questions"]), "human_questions": len(human_qs),
        "questions_naming_tc_ids": sum(1 for q in gen["questions"] if _TC_ID.search(q)),
        "uncovered_acs_judge": judge.get("uncovered_acs") or [],
        "reviewer_rule_errors": rr.get("errors"), "reviewer_rule_warnings": rr.get("warnings"),
        "docs_loaded": len(gen["doc_paths"]),
    }
    if match:
        refs = match.get("reference_tests") or []
        hq = match.get("human_questions") or []
        out["scenario_recall"] = _ratio(refs, "verdict", {"covered": 1, "partial": 0.5})
        out["question_recall"] = _ratio(hq, "verdict", {"raised": 1, "partial": 0.5})
        out["missed_reference_tests"] = [f"{r.get('ref')}: {r.get('note', '')}" for r in refs if r.get("verdict") == "missing"]
        out["missed_human_questions"] = [
            f"{q.get('n')}. {human_qs[int(q['n']) - 1][3:90] if str(q.get('n', '')).isdigit() and 0 < int(q['n']) <= len(human_qs) else ''}"
            for q in hq if q.get("verdict") == "missing"]
        extras = match.get("generated_extras") or []
        out["generated_extras"] = {k: sum(1 for e in extras if e.get("kind") == k)
                                   for k in ("valid_extra", "duplicate", "out_of_scope")}
    if ground:
        tests = [dict(t, claims=[c for c in t.get("claims") or [] if not (ignore and ignore.search(c.get("text", "")))])
                 for t in ground.get("tests") or []]
        claims = [c for t in tests for c in t["claims"]]
        flagged = [t for t in tests if t["claims"]]
        out["tests_with_unsupported_claims"] = len(flagged)
        out["hallucination_rate"] = round(len(flagged) / len(gen["tests"]), 3) if gen["tests"] else None
        out["claims_unsupported"] = sum(1 for c in claims if c.get("status") == "unsupported")
        out["claims_contradicted"] = sum(1 for c in claims if c.get("status") == "contradicted")
        out["claims_by_kind"] = {}
        for c in claims:
            out["claims_by_kind"][c.get("kind", "?")] = out["claims_by_kind"].get(c.get("kind", "?"), 0) + 1
    return out


def _ratio(items: list[dict], key: str, weights: dict[str, float]) -> float | None:
    if not items:
        return None
    return round(sum(weights.get(i.get(key), 0) for i in items) / len(items), 3)


def summarize(rows: list[dict]) -> dict:
    def total(k):
        return sum(r.get(k) or 0 for r in rows)

    def weighted(k, w):
        pairs = [(r[k], r[w]) for r in rows if r.get(k) is not None and r.get(w)]
        n = sum(x[1] for x in pairs)
        return round(sum(a * b for a, b in pairs) / n, 3) if n else None

    return {
        "stories": len(rows),
        "generated_tests": total("generated_tests"), "reference_tests": total("reference_tests"),
        "scenario_recall": weighted("scenario_recall", "reference_tests"),
        "question_recall": weighted("question_recall", "human_questions"),
        "hallucination_rate": weighted("hallucination_rate", "generated_tests"),
        "claims_unsupported": total("claims_unsupported"), "claims_contradicted": total("claims_contradicted"),
        "questions_naming_tc_ids": f"{total('questions_naming_tc_ids')} of {total('generated_questions')}",
        "reviewer_rule_errors": total("reviewer_rule_errors"),
        "stories_with_uncovered_acs": sum(1 for r in rows if r.get("uncovered_acs_judge")),
        "stories_without_docs": sum(1 for r in rows if not r.get("docs_loaded")),
    }


def write_markdown(path: Path, summary: dict, rows: list[dict], meta: dict) -> None:
    pct = lambda v: "-" if v is None else f"{v:.0%}"  # noqa: E731
    lines = [f"# Baseline evaluation: {meta['generated_dir']}", "",
             f"Generator {meta.get('generator', '?')}, judge {meta.get('judge', '?')}, grader {meta['grader']} "
             f"(not independent of the generator's vendor). Docs version {meta.get('docs_version', '?')}. "
             f"Claims not counted (project config): {meta.get('ignored_claims', 'none')}.", "",
             "## Totals", ""]
    lines += [f"- {k}: {pct(v) if k.endswith(('recall', 'rate')) else v}" for k, v in summary.items()]
    lines += ["", "## Per story", "",
              "| Story | Tests gen/ref | Scenario recall | Question recall | Tests with unsupported claims | Contradicted | Rule errors | Docs | Qs naming TC IDs |",
              "|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['story_id']} | {r['generated_tests']}/{r['reference_tests']} | {pct(r.get('scenario_recall'))} | "
                     f"{pct(r.get('question_recall'))} | {r.get('tests_with_unsupported_claims', '-')} | "
                     f"{r.get('claims_contradicted', '-')} | {r.get('reviewer_rule_errors', '-')} | {r['docs_loaded']} | "
                     f"{r['questions_naming_tc_ids']}/{r['generated_questions']} |")
    lines += ["", "## Missed reviewed scenarios and human questions", ""]
    for r in rows:
        if r.get("missed_reference_tests") or r.get("missed_human_questions"):
            lines.append(f"### {r['story_id']}")
            lines += [f"- Test {m}" for m in r.get("missed_reference_tests", [])]
            lines += [f"- Question {m}" for m in r.get("missed_human_questions", [])]
            lines.append("")
    path.write_text("\n".join(lines) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--generated-dir", required=True)
    ap.add_argument("--reference-dir", required=True)
    ap.add_argument("--questions-dir", required=True)
    ap.add_argument("--docs-root", required=True)
    ap.add_argument("--stories", nargs="*")
    ap.add_argument("--grader-provider", default="openai")
    ap.add_argument("--grader-model", default="gpt-6.1-sol")
    ap.add_argument("--docs-budget", type=int, default=300_000)
    ap.add_argument("--skip-llm", action="store_true", help="deterministic metrics only")
    ap.add_argument("--regrade", action="store_true", help="ignore cached grader results")
    ap.add_argument("--ignore-claims", default="",
                    help="regex; claims matching it come from project config (e.g. the configured platform) and are not counted")
    args = ap.parse_args()

    gen_dir, ref_dir = Path(args.generated_dir), Path(args.reference_dir)
    out_dir = gen_dir / "EVAL"
    out_dir.mkdir(exist_ok=True)
    stories = args.stories or sorted(p.stem for p in ref_dir.glob("[0-9]*.json"))
    grader = None if args.skip_llm else Grader(args.grader_provider, args.grader_model)

    rows, meta = [], {"generated_dir": str(gen_dir), "grader": "none" if args.skip_llm
                      else f"{args.grader_provider}/{args.grader_model}", "ignored_claims": args.ignore_claims or "none"}
    for sid in stories:
        gen = load_generated(gen_dir, sid)
        if gen is None:
            print(f"{sid}: no generated output, skipped")
            continue
        src = gen["report"].get("sources") or {}
        meta.update({"generator": src.get("generator", "?"), "judge": src.get("judge", "?"),
                     "docs_version": (src.get("requirement_docs_version") or "?")[:12]})
        ref = load_reference(ref_dir / f"{sid}.json")
        human_qs, human_text = load_human_questions(Path(args.questions_dir) / f"{sid}.md")
        match = ground = None
        if grader:
            cache = out_dir / f"{sid}.grades.json"
            cached = json.loads(cache.read_text()) if cache.is_file() and not args.regrade else {}
            try:
                match = cached.get("match") or grade_matching(grader, ref, gen, human_qs)
                corpus, paths = truth_corpus(Path(args.docs_root), gen["doc_paths"], human_text, args.docs_budget)
                ground = cached.get("ground") or grade_grounding(grader, ref, gen, corpus)
                cache.write_text(json.dumps({"match": match, "ground": ground, "truth_docs": paths,
                                             "grader": meta["grader"]}, indent=1))
            except Exception as e:  # noqa: BLE001 - keep scoring the other stories
                print(f"{sid}: grading failed ({e})")
        row = score_story(sid, ref, gen, human_qs, match, ground,
                          re.compile(args.ignore_claims, re.IGNORECASE) if args.ignore_claims else None)
        rows.append(row)
        print(f"{sid}: tests {row['generated_tests']}/{row['reference_tests']}, "
              f"scenario recall {row.get('scenario_recall')}, question recall {row.get('question_recall')}, "
              f"hallucination rate {row.get('hallucination_rate')}")

    summary = summarize(rows)
    (out_dir / "summary.json").write_text(json.dumps({"meta": meta, "summary": summary, "stories": rows}, indent=1))
    write_markdown(out_dir / "SUMMARY.md", summary, rows, meta)
    print(json.dumps(summary, indent=1))
    print(f"Wrote {out_dir / 'SUMMARY.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
