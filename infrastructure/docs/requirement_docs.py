"""
Requirement documents loader.

Some teams keep the refined requirements of a story next to the code rather than
in the work item, for example ``documentation/story-results/<story id>.md`` per story
in the application's git repo, linking to tracker specs, verification records, QA
runbooks, UI state/schema docs and answered customer questions. Test cases generated
from the work item alone had to guess these details, which is where many
hallucinations came from.

This loader collects, for one story:
  1. the story-results file (``<story_results_dir>/<id>.md``),
  2. every repository document it links to, up to ``link_depth`` hops
     (relative markdown links; hop 2 reaches the specs that the tracker links to),
  3. any other document whose path contains the story id,
  4. with ``dependency_stories``, the story-results and tracker files of every story
     that the story's own documents name ("depends on ... Story 297882"), because
     rules such as a shared validation rule live there,
skipping excluded paths (for example legacy-system descriptions, which must not
set expectations for a rewrite). Paths under ``reference_only`` are the exception:
when the story-results file or a document it links to points at them, they are loaded with the role
``legacy_reference`` (never followed further), and the prompt limits their use to
on-screen labels, messages and field limits. Documents are cached on disk, per commit of the
documentation folder (ado_git), so a docs change is picked up on the next run.

Configuration (project YAML)::

    requirement_docs:
      enabled: true
      source: ado_git            # or "local"
      ado_repo: My App           # ado_git: repository name in the ADO project
      branch: main               # ado_git: optional
      local_root: ""             # local: path to the documentation folder
      root: /documentation       # folder inside the repo
      story_results_dir: story-results
      follow_links: true
      link_depth: 1              # hops of relative links followed from the story-results file
      dependency_stories: false  # also load docs of stories named in the story's own docs
      exclude: [project-planning/legacy-ui/]
      reference_only: []         # excluded prefixes still loaded, label-only, when linked directly
      max_chars: 120000          # prompt budget for all documents together

The returned text is reference DATA. Prompts must present it as such.
"""
from __future__ import annotations

import base64
import json
import os
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

_LINK = re.compile(r"\]\(((?!https?:|mailto:|#)[^)\s#]+\.md)(?:#[^)]*)?\)")
# "Story 299292", "Stories 299292 and 297882", "Story #297882, 297883"
_STORY_REF = re.compile(r"\bStor(?:y|ies)\s+#?\d{5,7}(?:\s*(?:,|and|or)\s*#?\d{5,7})*", re.IGNORECASE)
_STORY_NUM = re.compile(r"\d{5,7}")


@dataclass
class RequirementDoc:
    path: str          # path relative to the documentation root
    text: str
    role: str          # "story_result" | "linked" | "named" | "dependency" | "legacy_reference"
    depth: int = 0     # link hops from the story-results file ("linked" only)

    def rank(self) -> tuple[int, int]:
        """Prompt order: the story's own spec first, background and legacy last."""
        if self.role == "story_result":
            return (0, 0)
        if self.role == "linked":
            return (1, 0) if self.depth <= 1 else (4, self.depth)
        return ({"named": 2, "dependency": 3, "legacy_reference": 5}.get(self.role, 6), 0)


@dataclass
class RequirementDocs:
    story_id: int
    docs: list[RequirementDoc] = field(default_factory=list)
    version: str = ""  # ado_git: commit the documents were read at ("" = unknown)

    @property
    def found(self) -> bool:
        return bool(self.docs)

    def grounding_text(self) -> str:
        """All document text, for deterministic grounding checks (no budget)."""
        return "\n".join(d.text for d in self.docs)

    def prompt_block(self, max_chars: int = 120_000) -> str:
        """Fenced reference block for an LLM prompt, story-results first, within budget."""
        if not self.docs:
            return ""
        parts, used = [], 0
        for d in sorted(self.docs, key=RequirementDoc.rank):
            remaining = max_chars - used
            if remaining <= 500:
                parts.append(f'<document path="{d.path}" omitted="budget"/>')
                continue
            body = d.text if len(d.text) <= remaining else d.text[:remaining] + "\n[... truncated ...]"
            parts.append(f'<document path="{d.path}" role="{d.role}">\n{body}\n</document>')
            used += len(body)
        return "<requirement_documents>\n" + "\n".join(parts) + "\n</requirement_documents>"

    def story_result_text(self) -> str:
        """Text of the story's own story-results file (the most specific document)."""
        return "\n".join(d.text for d in self.docs if d.role == "story_result")

    def paths(self) -> list[str]:
        return [d.path for d in self.docs]


class RequirementDocsLoader:
    """Loads requirement documents for a story from a local folder or an ADO git repo."""

    def __init__(self, settings: dict, organization: str = "", project: str = "",
                 cache_dir: str | Path = "output/.cache/requirement_docs", pat: str | None = None):
        self.s = settings or {}
        self.enabled = bool(self.s.get("enabled"))
        self.source = self.s.get("source", "local")
        self.root = "/" + str(self.s.get("root", "/documentation")).strip("/")
        self.results_dir = str(self.s.get("story_results_dir", "story-results")).strip("/")
        self.exclude = [e.strip("/") for e in self.s.get("exclude", [])]
        self.follow_links = self.s.get("follow_links", True)
        self.link_depth = max(0, int(self.s.get("link_depth", 1))) if self.follow_links else 0
        self.dependency_stories = bool(self.s.get("dependency_stories", False))
        self.reference_only = [e.strip("/") for e in self.s.get("reference_only", [])]
        self.org, self.project = organization, project
        self.repo = self.s.get("ado_repo", "")
        self.branch = self.s.get("branch")
        self.local_root = Path(self.s["local_root"]).expanduser() if self.s.get("local_root") else None
        self._cache_root = Path(cache_dir) / re.sub(r"[^\w.-]+", "_", f"{self.org}_{self.project}_{self.repo or 'local'}")
        self.cache = self._cache_root
        self._pat = pat or os.getenv("ADO_PAT", "")
        self._tree: list[str] | None = None
        self._commit: str | None = None

    # -- public ---------------------------------------------------------------

    def load(self, story_id: int) -> RequirementDocs:
        result = RequirementDocs(story_id)
        if not self.enabled:
            return result
        if self.source == "ado_git":
            result.version = self._resolve_commit()
        seen: set[str] = set()

        def add(rel: str, role: str, depth: int = 0) -> str | None:
            if rel in seen:
                return None
            text = self._read(rel)
            if text is None:
                return None
            seen.add(rel)
            result.docs.append(RequirementDoc(rel, text, role, depth))
            return text

        main = f"{self.results_dir}/{story_id}.md"
        main_text = add(main, "story_result")
        frontier = [(main, main_text)] if main_text is not None else []
        for depth in range(1, self.link_depth + 1):
            next_frontier = []
            for base, body in frontier:
                for rel in self._links(base, body):
                    if rel in seen:
                        continue
                    if self._matches(rel, self.reference_only):
                        if depth <= 2:            # linked from the story-results file or its tracker
                            add(rel, "legacy_reference")
                        continue
                    if self._excluded(rel):
                        continue
                    text = add(rel, "linked", depth)
                    if text is not None:
                        next_frontier.append((rel, text))
            frontier = next_frontier

        for rel in self._named_paths(story_id):
            if rel in seen or self._excluded(rel) or self._matches(rel, self.reference_only):
                continue
            add(rel, "named")

        if self.dependency_stories:
            own = [d.text for d in result.docs
                   if d.role == "story_result" or (d.role == "linked" and d.depth <= 1)]
            for dep in self._dependency_ids("\n".join(own), story_id):
                for rel in self._story_paths(dep):
                    if not (self._excluded(rel) or self._matches(rel, self.reference_only)):
                        add(rel, "dependency")
        return result

    # -- helpers --------------------------------------------------------------

    def _resolve_commit(self) -> str:
        """Pin reads to the latest commit that touched the documentation folder.

        The cache lives under that commit, so a docs change starts a fresh cache
        instead of serving the old text forever (the docs changed 7 of 9 cached
        files within two days). When the commit cannot be resolved (offline),
        reads go to the branch head and the cache is not used.
        """
        if self._commit is not None:
            return self._commit
        params = {"searchCriteria.itemPath": self.root, "searchCriteria.$top": 1}
        if self.branch:
            params.update({"searchCriteria.itemVersion.version": self.branch,
                           "searchCriteria.itemVersion.versionType": "branch"})
        data = self._ado_get("commits", params, as_json=True, pinned=False)
        commits = (data or {}).get("value") or []
        self._commit = commits[0]["commitId"] if commits else ""
        self.cache = self._cache_root / (self._commit[:12] or "unversioned")
        return self._commit

    def _excluded(self, rel: str) -> bool:
        return self._matches(rel, self.exclude)

    @staticmethod
    def _matches(rel: str, prefixes: list[str]) -> bool:
        return any(rel.startswith(e) or f"/{e}" in f"/{rel}" for e in prefixes)

    @staticmethod
    def _dependency_ids(text: str, story_id: int) -> list[str]:
        """Story numbers named as "Story N" / "Stories N and M" in the story's own documents."""
        ids = [n for m in _STORY_REF.finditer(text) for n in _STORY_NUM.findall(m.group(0))]
        return [n for n in dict.fromkeys(ids) if n != str(story_id)]

    def _story_paths(self, story: str) -> list[str]:
        """Files named exactly <story>.md: its story-results file and its tracker spec."""
        return [p for p in self._list_tree() if posixpath.basename(p) == f"{story}.md"]

    @staticmethod
    def _links(base_rel: str, text: str) -> list[str]:
        base_dir = posixpath.dirname(base_rel)
        out = []
        for m in _LINK.finditer(text):
            rel = posixpath.normpath(posixpath.join(base_dir, m.group(1)))
            if not rel.startswith(".."):
                out.append(rel)
        return list(dict.fromkeys(out))

    def _named_paths(self, story_id: int) -> list[str]:
        sid = str(story_id)
        return [p for p in self._list_tree() if sid in posixpath.basename(p) and p.endswith(".md")]

    def _list_tree(self) -> list[str]:
        if self._tree is not None:
            return self._tree
        tree: list[str] = []
        if self.source == "local" and self.local_root and self.local_root.exists():
            tree = [str(p.relative_to(self.local_root)).replace(os.sep, "/") for p in self.local_root.rglob("*.md")]
        elif self.source == "ado_git":
            cached = self.cache / "_tree.json"
            if self._commit and cached.exists():   # unpinned reads are never served from cache
                tree = json.loads(cached.read_text())
            else:
                data = self._ado_get("items", {"scopePath": self.root, "recursionLevel": "Full"}, as_json=True)
                if data:
                    prefix = self.root.rstrip("/") + "/"
                    tree = [i["path"][len(prefix):] for i in data.get("value", [])
                            if i.get("gitObjectType") == "blob" and i["path"].startswith(prefix)]
                    cached.parent.mkdir(parents=True, exist_ok=True)
                    cached.write_text(json.dumps(tree))
        self._tree = tree
        return tree

    def _read(self, rel: str) -> str | None:
        if self.source == "local":
            if not self.local_root:
                return None
            p = self.local_root / rel
            return p.read_text(errors="replace") if p.is_file() else None
        cached = self.cache / rel
        if self._commit and cached.is_file():
            return cached.read_text(errors="replace")
        text = self._ado_get("items", {"path": f"{self.root}/{rel}"}, as_json=False)
        if text is None:
            return None
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_text(text)
        return text

    def _ado_get(self, endpoint: str, params: dict, as_json: bool, pinned: bool = True):
        if requests is None or not (self.org and self.project and self.repo and self._pat):
            return None
        url = (f"https://dev.azure.com/{self.org}/{self.project}/_apis/git/repositories/"
               f"{requests.utils.quote(self.repo)}/{endpoint}")
        q = dict(params, **{"api-version": "7.1"})
        if pinned and self._commit:
            q.update({"versionDescriptor.version": self._commit, "versionDescriptor.versionType": "commit"})
        elif pinned and self.branch:
            q.update({"versionDescriptor.version": self.branch, "versionDescriptor.versionType": "branch"})
        token = base64.b64encode(f":{self._pat}".encode()).decode()
        headers = {"Authorization": f"Basic {token}", "Accept": "application/json" if as_json else "text/plain"}
        try:
            r = requests.get(url, params=q, headers=headers, timeout=30)
        except requests.RequestException:
            return None
        if r.status_code != 200:
            return None
        return r.json() if as_json else r.text


def load_for_story(project_config, story_id: int) -> RequirementDocs:
    """Convenience: build a loader from a project config object/dict and load one story."""
    settings = _get(project_config, "requirement_docs") or {}
    ado = _get(project_config, "ado") or {}
    loader = RequirementDocsLoader(settings, _get(ado, "organization") or "", _get(ado, "project") or "")
    return loader.load(story_id)


def _get(obj, key):
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(key)
    return getattr(obj, key, None)
