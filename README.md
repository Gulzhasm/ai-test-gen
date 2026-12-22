# ai-test-gen

A framework that turns user stories and their acceptance criteria into manual test cases,
using a rule engine for the structure and a language model for the wording.

I built it for my MSc dissertation in Computer Science (Artificial Intelligence) at Queen
Mary University of London (2026), supervised by Dr Juntao Yu, and used it in the daily QA
work of a host organisation. I kept working on it after the dissertation, mainly on
stopping the model from inventing things.

## Why I built it

I have worked as a software tester and test automation lead for most of my career. Writing
test cases from user stories is slow, and two testers rarely write the same story the same
way. Language models looked like an obvious fix, so my first version simply asked a model to
write the tests.

The output read well but could not be trusted. In the first pilot, reviewers found tests
that referred to buttons and dialogs that existed in neither the story nor the application.
Watching a tester lose time looking for a dialog that did not exist changed how I designed
the rest of the project.

I stopped asking whether rules or a model were better and changed who does what. The rule
engine drafts every test: one per acceptance criterion, with its title, setup and closing
steps. The model only writes and polishes the steps, it sees previously accepted steps as
examples, and it has to return a fixed JSON format. The model became a polisher, not an
author.

## How it works

1. Read the story and its acceptance criteria from Azure DevOps (or Jira).
2. Build one draft test per acceptance criterion with the rule engine. The application's
   name, screens, platforms and unsupported features come from a project YAML file, so the
   same code works for different products.
3. Retrieve similar steps that reviewers accepted before (ChromaDB, all-MiniLM-L6-v2) and
   give them to the model as examples, so the wording stays consistent.
4. Ask the model to write and correct the steps. OpenAI, Gemini, Anthropic and local Ollama
   models are supported and chosen in the config.
5. Check that every acceptance criterion is covered. If one is not, make a targeted call to
   generate tests for it.
6. Review the result with an LLM judge from a different provider than the generator, and
   fix what it finds.
7. Save the tests as CSV and JSON for a person to review. Uploading to Azure DevOps is a
   separate command, so nothing reaches the test management system without a human check.

## What I found

The full write-up is in [evaluation/EVALUATION_WRITEUP.md](evaluation/EVALUATION_WRITEUP.md).
The evaluation used the production deployment, not a benchmark.

- Structural quality (Study 1). A deterministic scan of 996 generated test cases from 55
  stories: 65.9% had no structural issue at all, and 88.1% were clean once formatting-only
  issues were set aside (my target was 80%). The scan also ranks the most common failure
  modes, led by missing closing steps and prerequisites.
- Acceptance-criteria coverage (Study 2). On 8 stories (216 tests, 60 in-scope criteria),
  labelled by hand with the rules in
  [evaluation/ANNOTATION_PROTOCOL.md](evaluation/ANNOTATION_PROTOCOL.md): micro recall
  0.983, precision 0.991, F1 0.987, and F1 0.956 when low-confidence labels count against
  the tool. Recall stayed flat from easy to hard stories. Precision fell slightly.
- Effort (Study 3). In the pilot, test design for 207 test cases took about 5.5 hours
  instead of an estimated 34.5 hours by hand, roughly 84% less, at about $0.002 per test
  case. The manual figure is an estimate, not a timed study.

The limits matter as much as the numbers. I was the only annotator, and the labels were
drafted with AI assistance. Covering a criterion is not the same as
finding a fault. Everything ran on one product and mostly one model. The labelled data
quotes the host organisation's requirements, so it is not published here;
[evaluation/example.ac.yaml](evaluation/example.ac.yaml) shows the format.

## What I changed after the dissertation

When I used the framework on a second product, a web application with much richer
documentation, reviewers found invented menu paths, screen names, field names and error
messages again. Adding more instructions to the prompt did not stop this. So I moved the
checks into code:

- Source grounding. The story's requirement documents are passed to the generator and the
  judge. When a detail is not in the story, its comments or those documents, the model has
  to ask an open question instead of making the detail up.
- A reviewer-rule checker ([core/services/quality/qa_rules_checker.py](core/services/quality/qa_rules_checker.py)).
  It turns the 13 rules the human reviewer applied into deterministic checks: unsupported
  quotes, names and values, made-up roles, database steps, missing scenarios and more. Rule
  errors block the judge from passing a test.
- A scorer against human-reviewed tests
  ([scripts/eval_against_reviewed.py](scripts/eval_against_reviewed.py)). It measures how
  many of the reviewed scenarios and open questions the tool also produced, and how many of
  its claims the sources do not support.

## Running it

You need Python 3.10 and an API key for at least one model provider. Azure DevOps access is
only needed to read real stories or upload tests.

```bash
git clone https://github.com/Gulzhasm/ai-test-gen.git
cd ai-test-gen
python3.10 -m venv venv310
source venv310/bin/activate
pip install -r requirements.txt
cp .env.example .env   # then add ADO_PAT and an API key
```

Every command names its project, and `--project` goes before the command:

```bash
python workflows.py list-projects
python workflows.py --project sample-cad generate --story-id <story-id>
python workflows.py --project sample-cad upload --story-id <story-id> --dry-run
```

| Command | What it does |
|---|---|
| `list-projects` | Lists the project configs in `projects/configs/` |
| `generate` | Generates tests and saves them in `output/` |
| `upload` | Generates and uploads to an Azure DevOps test suite |
| `upload-existing` | Uploads tests you have already generated and reviewed |
| `update-objectives` | Updates the summary field of tests already in Azure DevOps |
| `update-from-feedback` | Rewrites tests from reviewer feedback |
| `create-bug` | Formats a bug report from a `.txt` file and can upload it |
| `init-project`, `discover` | Create a new project config, by hand or from existing stories |

Three things that caught me out:

1. If you leave out `--project`, the run uses `sample-cad` and still reports success. Always
   pass it.
2. A partial run exits with code 0, so check the output, not only the exit code.
3. A run without a `<story-id>_PROMPTS_DEBUG.txt` file in `output/` did not call the model;
   the rule engine output was saved on its own.

The full command reference is in [docs/CLI_REFERENCE.md](docs/CLI_REFERENCE.md). There is
also a Dockerfile ([DOCKER_QUICKSTART.md](DOCKER_QUICKSTART.md)) and an MCP server for using
the workflows from an IDE ([integrations/MCP_README.md](integrations/MCP_README.md)).

## Adding a project

All product knowledge lives in one YAML file, so adding an application should not need code
changes. Three examples are included:

- [sample-cad.yaml](projects/configs/sample-cad.yaml): a fictional desktop drawing app
- [sample-web.yaml](projects/configs/sample-web.yaml): a fictional web app with sign-in
- [gap-trader.yaml](projects/configs/gap-trader.yaml): a small trading dashboard of my own,
  used to test UI grounding ([docs/UI_GROUNDING.md](docs/UI_GROUNDING.md))

The most important fields are the application type (installed or signed into), the screens
that may appear in test titles, and the features the product does not have, so the model
does not test them. [docs/ONBOARDING_GUIDE.md](docs/ONBOARDING_GUIDE.md) walks through the
rest. A unit test generates tests for each sample project and fails if one project's
vocabulary leaks into another's.

Strict grounding is switched on per project:

```yaml
qa_rules:
  strict_grounding: true           # rules and sources in the prompt, rule checks in the judge loop
  use_qa_prep_as_source: false     # earlier, unreviewed QA text is not a source
  rag_reference_steps: false       # no reference steps from earlier runs or other projects
  auto_accessibility_tests: false  # only when a criterion or document asks for them
  enforce_min_test_count: false    # a minimum count made the model pad with invented tests

requirement_docs:
  enabled: true
  source: ado_git                  # or local, with local_root: path/to/documentation
  ado_repo: My App
  root: /documentation
```

## Repository layout

```
workflows.py          command-line entry point
core/                 domain models, generation, LLM providers, judge, quality checks
infrastructure/       Azure DevOps, Jira and TestRail clients, ChromaDB, CSV export
projects/             project config loader and the sample configs
integrations/         MCP server
scripts/              evaluation scripts and Azure DevOps utilities
evaluation/           write-up, annotation protocol, Study 2 results
tests/                unit and integration tests
docs/                 CLI reference, onboarding guide, UI grounding notes
```

The code follows Clean Architecture: interfaces and domain logic in `core/`, external
systems behind adapters in `infrastructure/`.

## Tests

```bash
python -m pytest tests/unit
```

All 407 unit tests pass.

## What I would do next

- Measure fault detection, not only coverage: seed faults (mutation analysis) and count how
  many the generated tests would catch.
- Add a second annotator and report agreement (Cohen's kappa).
- Repeat the evaluation with several models and products.
- Time the manual baseline instead of estimating it.
- Build the self-healing step for automated UI tests, which I designed for the dissertation
  but did not implement.

## A note on the data

The host organisation's product names, Azure DevOps details and evaluation data have been
removed. The examples use the fictional products SampleCAD and SampleWeb.
