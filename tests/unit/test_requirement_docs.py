"""Tests for the requirement documents loader (local source)."""
from infrastructure.docs.requirement_docs import RequirementDocsLoader


def _write(root, rel, text):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def test_loads_story_result_links_and_named_docs(tmp_path):
    _write(tmp_path, "story-results/123.md", "See [spec](../tracker/123.md#ac), [legacy](../legacy-ui/users.md) and [web](https://x.y/z.md).")
    _write(tmp_path, "tracker/123.md", "Tracker spec text")
    _write(tmp_path, "legacy-ui/users.md", "Old system screen")
    _write(tmp_path, "handoffs/story-123-review.md", "Handoff text")
    _write(tmp_path, "story-results/999.md", "Other story")
    loader = RequirementDocsLoader({"enabled": True, "source": "local", "local_root": str(tmp_path),
                                    "exclude": ["legacy-ui/"]})
    docs = loader.load(123)
    assert docs.paths() == ["story-results/123.md", "tracker/123.md", "handoffs/story-123-review.md"]
    assert [d.role for d in docs.docs] == ["story_result", "linked", "named"]
    assert "Old system" not in docs.grounding_text()


def test_prompt_block_respects_budget_and_order(tmp_path):
    _write(tmp_path, "story-results/5.md", "A" * 50 + " [t](../tracker/5.md)")
    _write(tmp_path, "tracker/5.md", "B" * 5000)
    docs = RequirementDocsLoader({"enabled": True, "source": "local", "local_root": str(tmp_path)}).load(5)
    block = docs.prompt_block(max_chars=1000)
    assert block.startswith("<requirement_documents>")
    assert block.index("story-results/5.md") < block.index("tracker/5.md")
    assert "truncated" in block


def test_disabled_or_missing_returns_empty(tmp_path):
    assert not RequirementDocsLoader({"enabled": False}).load(1).found
    assert not RequirementDocsLoader({"enabled": True, "source": "local", "local_root": str(tmp_path)}).load(1).found


def _ado_loader(tmp_path, commit, files):
    """ado_git loader whose HTTP layer serves `files` at `commit` and records each call."""
    loader = RequirementDocsLoader({"enabled": True, "source": "ado_git", "ado_repo": "Repo"},
                                   "org", "proj", cache_dir=tmp_path, pat="x")
    calls = []

    def fake_get(endpoint, params, as_json, pinned=True):
        calls.append((endpoint, params.get("path")))
        if endpoint == "commits":
            return {"value": [{"commitId": commit}]} if commit else None
        if as_json:
            return {"value": [{"path": f"/documentation/{p}", "gitObjectType": "blob"} for p in files]}
        return files.get(params["path"].removeprefix("/documentation/"))

    loader._ado_get = fake_get
    return loader, calls


def test_ado_cache_is_keyed_by_docs_commit(tmp_path):
    loader, _ = _ado_loader(tmp_path, "aaaaaaaaaaaa1", {"story-results/7.md": "old text"})
    assert loader.load(7).version == "aaaaaaaaaaaa1"

    # Same commit: served from cache, no file reads
    cached, calls = _ado_loader(tmp_path, "aaaaaaaaaaaa1", {"story-results/7.md": "changed"})
    assert cached.load(7).grounding_text() == "old text"
    assert [c for c in calls if c[0] == "items"] == []

    # New docs commit: the changed text is read
    fresh, _ = _ado_loader(tmp_path, "bbbbbbbbbbbb2", {"story-results/7.md": "changed"})
    docs = fresh.load(7)
    assert docs.grounding_text() == "changed" and docs.version == "bbbbbbbbbbbb2"


def test_ado_unknown_commit_bypasses_cache(tmp_path):
    loader, _ = _ado_loader(tmp_path, "aaaaaaaaaaaa1", {"story-results/7.md": "old text"})
    loader.load(7)
    unpinned, _ = _ado_loader(tmp_path, "", {"story-results/7.md": "head text"})
    docs = unpinned.load(7)
    assert docs.version == "" and docs.grounding_text() == "head text"


def test_two_hop_links_and_dependency_stories(tmp_path):
    _write(tmp_path, "story-results/10.md", "Spec: [tracker](../tracker/10.md)")
    _write(tmp_path, "tracker/10.md", "Depends on Story 20 is too short; depends on Stories 200001 and 200002. "
                                      "[plan](../plans/p.md) [old](../legacy-ui/page.md)")
    _write(tmp_path, "plans/p.md", "Plan text [deeper](q.md)")
    _write(tmp_path, "plans/q.md", "Hop three")
    _write(tmp_path, "legacy-ui/page.md", "Old screen labels")
    _write(tmp_path, "story-results/200001.md", "Dependency result")
    _write(tmp_path, "tracker/200002.md", "Dependency tracker with a shared Email rule")
    _write(tmp_path, "handoffs/story-200001-x.md", "Not a dependency file")
    base = {"enabled": True, "source": "local", "local_root": str(tmp_path), "exclude": ["legacy-ui/"]}

    one_hop = RequirementDocsLoader(base).load(10)
    assert one_hop.paths() == ["story-results/10.md", "tracker/10.md"]

    docs = RequirementDocsLoader(dict(base, link_depth=2, dependency_stories=True)).load(10)
    roles = {d.path: (d.role, d.depth) for d in docs.docs}
    assert roles["plans/p.md"] == ("linked", 2)
    assert "plans/q.md" not in roles                       # beyond link_depth
    assert roles["story-results/200001.md"][0] == "dependency"
    assert roles["tracker/200002.md"][0] == "dependency"
    assert "handoffs/story-200001-x.md" not in roles       # exact <id>.md only
    assert "legacy-ui/page.md" not in roles                # still excluded


def test_reference_only_docs_load_label_only_and_last(tmp_path):
    _write(tmp_path, "story-results/10.md", "[tracker](../tracker/10.md)")
    _write(tmp_path, "tracker/10.md", "[old](../legacy-ui/page.md)")
    _write(tmp_path, "legacy-ui/page.md", "Old screen [older](other.md)")
    _write(tmp_path, "legacy-ui/other.md", "Not followed")
    docs = RequirementDocsLoader({"enabled": True, "source": "local", "local_root": str(tmp_path),
                                  "link_depth": 3, "exclude": ["legacy-ui/"],
                                  "reference_only": ["legacy-ui/"]}).load(10)
    assert [(d.path, d.role) for d in docs.docs][-1] == ("legacy-ui/page.md", "legacy_reference")
    assert "legacy-ui/other.md" not in docs.paths()
    block = docs.prompt_block()
    assert block.index("tracker/10.md") < block.index("legacy-ui/page.md")
