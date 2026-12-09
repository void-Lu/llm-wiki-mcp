import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

import pytest
import yaml

from engine.markdown import parse, render, render_fact
from engine.store import Store


def _page(page_id, title, body="", facts=(), metadata=None):
    if facts:
        body += "\n\n## Facts\n\n" + "".join(render_fact(key, value) for key, value in facts)
    return render({"id": page_id, "title": title, "type": "knowledge", **(metadata or {})}, body)


def _write(root, path, data):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def test_ordinary_pages_allow_nested_paths_but_not_wiki_root_or_specs(tmp_path):
    store = Store(tmp_path)
    accepted = store.execute([{"op": "upsert_page", "path": "wiki/concepts/a/b/page.md",
                               "content": "---\ntitle: Nested\n---\n# Nested\n\nBody."}])
    assert accepted["status"] == "committed"
    deep = store.execute([{"op": "upsert_page", "path": "wiki/a/b/c/d/e/f/page.md",
                           "content": "---\ntitle: Deep\n---\n# Deep\n\nBody."}])
    assert deep["status"] == "committed"
    for path in ("wiki/root.md", "wiki/.hidden/page.md", "wiki/entities/shared-specs/page.md", "wiki/projects/p/specs/page.md",
                 "wiki/a/b/c/d/e/f/g/h.md"):
        result = store.execute([{"op": "upsert_page", "path": path, "content": "# Rejected"}])
        assert result["code"] == "invalid_page_path", path


def test_move_page_preserves_ids_and_rewrites_links_with_confirmation(tmp_path):
    source = "wiki/global/old.md"
    _write(tmp_path, source, _page("P-001", "Old", "# Old\n\nSee [[P-001|self]].\n",
                                   [("M-001", {"entity": "old", "fact_key": "status", "value": "known"})]))
    _write(tmp_path, "wiki/global/ref.md", render(
        {"id": "P-002", "title": "Ref", "type": "knowledge", "supersedes": ["wiki/global/old"]},
        "# Ref\n\n[[old|alias]]\n[[wiki/global/old.md|full]]\n"
        "[old page](old.md#details)\n\n`[[old]]`\n\n```md\n[[old]]\n```\n"))
    spec_path = "wiki/projects/p/specs/ref.md"
    spec_bytes = _page("P-003", "Spec Ref", "# Spec Ref\n\n[[old]]")
    _write(tmp_path, spec_path, spec_bytes)
    store = Store(tmp_path)
    plan = store.execute([{"op": "move_page", "path": source,
                           "target_path": "wiki/concepts/topic/new.md"}])
    assert plan["status"] == "confirmation_required"
    assert plan["unresolved_spec_references"] == [{"path": spec_path, "target": "old"}]
    assert {item["action"] for item in plan["changes"]} == {"create", "update", "delete"}
    result = store.execute(confirm_plan_id=plan["plan_id"])
    assert result["status"] == "committed"
    moved = (tmp_path / "wiki/concepts/topic/new.md").read_text()
    assert "P-001" in moved and "M-001" in moved and "[[P-001|self]]" in moved
    assert not (tmp_path / source).exists()
    ref = (tmp_path / "wiki/global/ref.md").read_text()
    assert "[[wiki/concepts/topic/new|alias]]" in ref
    assert "[[wiki/concepts/topic/new.md|full]]" in ref
    assert "[old page](wiki/concepts/topic/new.md#details)" in ref
    assert parse(ref).metadata["supersedes"] == ["wiki/concepts/topic/new"]
    assert "`[[old]]`" in ref and "```md\n[[old]]\n```" in ref
    assert (tmp_path / spec_path).read_bytes() == spec_bytes
    assert result["unresolved_spec_references"] == [{"path": spec_path, "target": "old"}]


def test_move_page_updates_project_from_destination_or_explicit_override(tmp_path):
    source = "wiki/projects/old/page.md"
    _write(tmp_path, source, _page("P-001", "Page", "# Page", metadata={"project": "old"}))
    store = Store(tmp_path)
    plan = store.execute([{"op": "move_page", "path": source,
                           "target_path": "wiki/projects/new/reference/page.md"}])
    assert store.execute(confirm_plan_id=plan["plan_id"])["status"] == "committed"
    moved = (tmp_path / "wiki/projects/new/reference/page.md").read_text()
    assert "project: new" in moved and "updated:" in moved


def test_merge_pages_moves_facts_and_archives_sources(tmp_path):
    target = "wiki/global/target.md"
    source = "wiki/global/source.md"
    _write(tmp_path, target, _page("P-001", "Target", "# Target\n\nOriginal target."))
    _write(tmp_path, source, _page("P-002", "Source", "# Source\n\nOriginal source.",
                                   [("M-002", {"entity": "source", "fact_key": "status", "value": "known"})]))
    _write(tmp_path, "wiki/global/ref.md", _page("P-003", "Ref", "# Ref\n\n[[P-002]]"))
    store = Store(tmp_path)
    plan = store.execute([{"op": "merge_pages", "path": target, "from_pages": [source],
                           "content": "# Target\n\nCombined content."}])
    assert plan["status"] == "confirmation_required"
    result = store.execute(confirm_plan_id=plan["plan_id"])
    assert result["status"] == "committed"
    merged = (tmp_path / target).read_text()
    assert "P-001" in merged and "M-002" in merged
    assert not (tmp_path / source).exists()
    ref = (tmp_path / "wiki/global/ref.md").read_text()
    assert "[[P-001]]" in ref
    receipt = next(tmp_path.glob("archives/bundles/*/*/*/merge-receipt.json"))
    assert json.loads(receipt.read_text())["target_page_id"] == "P-001"
    store.execute([{"op": "upsert_page", "path": "wiki/global/new.md", "content": "# New"}])
    assert "id: P-004" in (tmp_path / "wiki/global/new.md").read_text()
    store.execute([{"op": "upsert_fact", "path": "wiki/global/new.md", "entity": "new",
                    "fact_key": "state", "value": "active"}])
    assert "fact:M-003" in (tmp_path / "wiki/global/new.md").read_text()


def test_merge_pages_blocks_conflicting_fact_values(tmp_path):
    _write(tmp_path, "wiki/global/a.md", _page("P-001", "A", "# A", [
        ("M-001", {"entity": "item", "fact_key": "status", "value": "known"})]))
    _write(tmp_path, "wiki/global/b.md", _page("P-002", "B", "# B", [
        ("M-002", {"entity": "item", "fact_key": "status", "value": "unknown"})]))
    result = Store(tmp_path).execute([{"op": "merge_pages", "path": "wiki/global/a.md",
                                      "from_pages": ["wiki/global/b.md"], "content": "# A\n\nCombined."}])
    assert result["code"] == "fact_value_conflict"
    assert (tmp_path / "wiki/global/b.md").exists()


def test_merge_pages_supersedes_equal_facts_and_preserves_source_scope(tmp_path):
    common = {"entity": "item", "fact_key": "status", "value": "known", "project": "main"}
    _write(tmp_path, "wiki/projects/main/a.md", _page("P-001", "A", "# A", [("M-001", common)],
                                                        {"project": "main"}))
    _write(tmp_path, "wiki/projects/other/b.md", _page("P-002", "B", "# B", [
        ("M-002", common), ("M-003", {"entity": "source", "fact_key": "scope", "value": "preserve"})],
        {"project": "other"}))
    store = Store(tmp_path)
    plan = store.execute([{"op": "merge_pages", "path": "wiki/projects/main/a.md",
                           "from_pages": ["wiki/projects/other/b.md"], "content": "# A\n\nCombined."}])
    assert plan["status"] == "confirmation_required"
    assert store.execute(confirm_plan_id=plan["plan_id"])["status"] == "committed"
    content = (tmp_path / "wiki/projects/main/a.md").read_text()
    assert 'fact:M-001 {"entity": "item", "fact_key": "status", "value": "known", "project": "main"}' in content
    assert '"project": "main", "status": "superseded", "superseded_by": "M-001"' in content
    assert '"entity": "source", "fact_key": "scope", "value": "preserve", "project": "other"' in content


def test_merge_pages_requires_all_existing_references(tmp_path):
    _write(tmp_path, "wiki/global/a.md", _page("P-001", "A", "# A\n\n## References\n- Original citation"))
    _write(tmp_path, "wiki/global/b.md", _page("P-002", "B", "# B"))
    result = Store(tmp_path).execute([{"op": "merge_pages", "path": "wiki/global/a.md",
                                      "from_pages": ["wiki/global/b.md"], "content": "# A\n\nCombined."}])
    assert result["code"] == "source_removal"


@pytest.mark.parametrize("phase", ["before_manifest", "after_replace", "after_audit", "before_return"])
def test_merge_pages_recovery_across_publication_boundaries(tmp_path, phase):
    source = "wiki/global/source.md"
    _write(tmp_path, "wiki/global/target.md", _page("P-001", "Target", "# Target"))
    _write(tmp_path, source, _page("P-002", "Source", "# Source"))

    def fail_at(current):
        if current == phase:
            raise SystemExit(57)

    store = Store(tmp_path, fault=fail_at)
    plan = store.execute([{"op": "merge_pages", "path": "wiki/global/target.md",
                           "from_pages": [source], "content": "# Target\n\nCombined."}])
    with pytest.raises(SystemExit, match="57"):
        store.execute(confirm_plan_id=plan["plan_id"])
    recovered = Store(tmp_path).recover()
    if phase == "before_manifest":
        assert recovered["status"] == "noop"
        assert (tmp_path / source).exists()
    else:
        assert recovered["status"] in {"committed", "noop"}
        assert not (tmp_path / source).exists()


def test_merge_pages_recovery_blocks_an_external_change(tmp_path):
    source = "wiki/global/source.md"
    target = "wiki/global/target.md"
    _write(tmp_path, target, _page("P-001", "Target", "# Target"))
    _write(tmp_path, source, _page("P-002", "Source", "# Source"))

    def fail_after_replace(phase):
        if phase == "after_replace":
            raise SystemExit(57)

    store = Store(tmp_path, fault=fail_after_replace)
    plan = store.execute([{"op": "merge_pages", "path": target, "from_pages": [source],
                           "content": "# Target\n\nCombined."}])
    with pytest.raises(SystemExit, match="57"):
        store.execute(confirm_plan_id=plan["plan_id"])
    (tmp_path / target).write_text("outside edit", encoding="utf-8")
    assert Store(tmp_path).recover()["code"] == "recovery_hash_conflict"
    assert (tmp_path / source).exists()


def test_move_page_repairs_implicit_and_parent_relative_outgoing_links(tmp_path):
    source = "wiki/global/moving.md"
    body = ("# Moving\n\n[[P-001|self]]\n[[./sibling|sib]]\n[[../upper]]\n"
            "[[./sibling.md|sib-md]]\n[[../upper.md|upper-md]]\n"
            "[sibling](sibling.md#details)\n[extensionless](sibling)\n[parent](../upper.md#section)\n"
            "[ambiguous](missing.md)\n`[code](sibling.md)`\n")
    _write(tmp_path, source, _page("P-001", "Moving", body, metadata={
        "supersedes": ["P-001", "wiki/global/moving", "moving"],
        "superseded_by": "[[P-001|self]]",
    }))
    _write(tmp_path, "wiki/global/sibling.md", _page("P-002", "Sibling", "# Sibling"))
    _write(tmp_path, "wiki/upper.md", _page("P-003", "Upper", "# Upper"))
    _write(tmp_path, "wiki/other/sibling.md", _page("P-006", "Other sibling", "# Sibling"))
    _write(tmp_path, "wiki/other/upper.md", _page("P-007", "Other upper", "# Upper"))
    _write(tmp_path, "wiki/one/missing.md", _page("P-004", "Missing one", "# One"))
    _write(tmp_path, "wiki/two/missing.md", _page("P-005", "Missing two", "# Two"))
    store = Store(tmp_path)

    plan = store.execute([{"op": "move_page", "path": source,
                           "target_path": "wiki/concepts/new/moving.md"}])
    assert plan["status"] == "confirmation_required"
    assert store.execute(confirm_plan_id=plan["plan_id"])["status"] == "committed"

    moved = parse((tmp_path / "wiki/concepts/new/moving.md").read_text())
    assert "[[wiki/global/sibling|sib]]" in moved.body
    assert "[[wiki/upper]]" in moved.body
    assert "[[wiki/global/sibling.md|sib-md]]" in moved.body
    assert "[[wiki/upper.md|upper-md]]" in moved.body
    assert "[sibling](wiki/global/sibling.md#details)" in moved.body
    assert "[extensionless](wiki/global/sibling)" in moved.body
    assert "[parent](wiki/upper.md#section)" in moved.body
    assert "[ambiguous](missing.md)" in moved.body
    assert "`[code](sibling.md)`" in moved.body
    assert "[[P-001|self]]" in moved.body
    assert moved.metadata["supersedes"] == []
    assert "superseded_by" not in moved.metadata


def test_move_page_updates_locked_project_in_preview_conflicts(tmp_path):
    source = "wiki/projects/old/page.md"
    _write(tmp_path, source, _page("P-001", "Page", "# Page", metadata={
        "project": "old", "locked_fields": ["project"],
    }))
    store = Store(tmp_path)
    plan = store.execute([{"op": "move_page", "path": source,
                           "target_path": "wiki/projects/new/page.md"}])
    assert plan["status"] == "confirmation_required"
    assert "locked_field_violation" in plan["conflicts"]
    assert store.execute(confirm_plan_id=plan["plan_id"])["status"] == "committed"


def test_move_page_rewrites_a_same_stem_link_when_the_new_snapshot_is_ambiguous(tmp_path):
    source = "wiki/global/old.md"
    _write(tmp_path, source, _page("P-001", "Old", "# Old"))
    _write(tmp_path, "wiki/global/ref.md", _page("P-002", "Ref", "# Ref\n\n[[old]]"))
    _write(tmp_path, "wiki/other/old.md", _page("P-003", "Another Old", "# Other"))
    store = Store(tmp_path)
    plan = store.execute([{"op": "move_page", "path": source,
                           "target_path": "wiki/concepts/old.md"}])
    assert store.execute(confirm_plan_id=plan["plan_id"])["status"] == "committed"
    assert "[[wiki/concepts/old]]" in (tmp_path / "wiki/global/ref.md").read_text()


def test_move_page_keeps_a_unique_same_stem_wikilink(tmp_path):
    source = "wiki/global/old.md"
    _write(tmp_path, source, _page("P-001", "Old", "# Old"))
    _write(tmp_path, "wiki/global/ref.md", _page("P-002", "Ref", "# Ref\n\n[[old]]"))
    store = Store(tmp_path)
    plan = store.execute([{"op": "move_page", "path": source,
                           "target_path": "wiki/concepts/old.md"}])
    assert store.execute(confirm_plan_id=plan["plan_id"])["status"] == "committed"
    assert "[[old]]" in (tmp_path / "wiki/global/ref.md").read_text()


def test_move_page_reports_spec_references_even_when_link_updates_are_disabled(tmp_path):
    source = "wiki/global/old.md"
    spec = "wiki/projects/demo/specs/reference.md"
    _write(tmp_path, source, _page("P-001", "Old", "# Old"))
    spec_content = _page("P-002", "Reference", "# Reference\n\n[[old]] [old](../../../global/old.md)",
                         metadata={"superseded_by": "P-001"})
    _write(tmp_path, spec, spec_content)
    store = Store(tmp_path)
    plan = store.execute([{"op": "move_page", "path": source,
                           "target_path": "wiki/concepts/old.md", "update_links": False}])
    assert plan["status"] == "confirmation_required"
    assert {item["target"] for item in plan["unresolved_spec_references"]} == {
        "old", "../../../global/old.md", "P-001",
    }
    assert all(item["path"] == spec for item in plan["unresolved_spec_references"])
    result = store.execute(confirm_plan_id=plan["plan_id"])
    assert result["unresolved_spec_references"] == plan["unresolved_spec_references"]
    assert (tmp_path / spec).read_bytes() == spec_content


@pytest.mark.parametrize("target_kind", ["same", "case", "file", "directory"])
def test_move_page_rejects_case_and_disk_collisions(tmp_path, target_kind):
    source = "wiki/global/source.md"
    _write(tmp_path, source, _page("P-001", "Source", "# Source"))
    targets = {
        "same": source,
        "case": "wiki/global/SOURCE.md",
        "file": "wiki/concepts/topic/existing.md",
        "directory": "wiki/concepts/topic/folder.md",
    }
    target = targets[target_kind]
    if target_kind == "file":
        _write(tmp_path, target, b"unindexed collision")
    elif target_kind == "directory":
        (tmp_path / target).mkdir(parents=True)
    result = Store(tmp_path).execute([{"op": "move_page", "path": source, "target_path": target}])
    assert result["code"] == "target_already_exists"


def test_existing_historically_deep_page_can_be_updated_in_place(tmp_path):
    path = "wiki/a/b/c/d/e/f/g/h/page.md"
    _write(tmp_path, path, _page("P-001", "Legacy", "# Before"))
    result = Store(tmp_path).execute([{"op": "upsert_page", "path": path,
                                      "content": "---\ntitle: Updated\n---\n# Updated"}])
    assert result["status"] == "committed"
    assert "# Updated" in (tmp_path / path).read_text()


def test_confirm_plan_id_is_consumed_by_only_one_concurrent_call(tmp_path):
    store = Store(tmp_path)
    _write(tmp_path, "wiki/global/source.md", _page("P-001", "Source", "# Source"))
    plan = store.execute([{"op": "move_page", "path": "wiki/global/source.md",
                           "target_path": "wiki/concepts/topic/source.md"}])
    assert plan["status"] == "confirmation_required"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: store.execute(confirm_plan_id=plan["plan_id"]), range(2)))
    assert sum(result.get("status") == "committed" for result in results) == 1
    assert sum(result.get("code") == "plan_unknown_or_expired" for result in results) == 1


def test_merge_pages_combines_multiple_sources_and_filters_self_relations(tmp_path):
    target = "wiki/global/target.md"
    source_one = "wiki/global/source-one.md"
    source_two = "wiki/global/source-two.md"
    _write(tmp_path, target, _page("P-001", "Target", "# Target", metadata={
        "aliases": ["keep", "duplicate"], "tags": ["base"], "locked_fields": ["tags"],
        "related_objects": ["P-001", "wiki/global/source-one", "target", "wiki/global/other"],
        "superseded_by": "[[P-001|self]]",
    }))
    _write(tmp_path, source_one, _page("P-002", "Source One", "# One", metadata={
        "aliases": ["duplicate", "absorbed"], "tags": ["one"],
        "related_objects": ["P-001", "[[wiki/global/source-two|source]]"],
    }))
    _write(tmp_path, source_two, _page("P-003", "Source Two", "# Two", metadata={
        "aliases": [f"alias-{index}" for index in range(55)], "tags": ["two"],
        "related_objects": ["wiki/global/other.md"],
    }))
    _write(tmp_path, "wiki/global/other.md", _page("P-004", "Other", "# Other"))
    store = Store(tmp_path)
    plan = store.execute([{"op": "merge_pages", "path": target,
                           "from_pages": [source_one, source_two],
                           "content": "# Target\n\nMerged.\n\n[source](source-one.md)",
                           "related_objects": ["target", "wiki/global/other"],
                           "superseded_by": "P-001"}])
    assert plan["status"] == "confirmation_required"
    assert "locked_field_violation" in plan["conflicts"]
    result = store.execute(confirm_plan_id=plan["plan_id"])
    assert result["status"] == "committed", result
    merged = parse((tmp_path / target).read_text())
    assert len(merged.metadata["aliases"]) == 50
    assert merged.metadata["aliases"][0] == "keep"
    assert "Source One" in merged.metadata["aliases"] and "Source Two" in merged.metadata["aliases"]
    assert merged.metadata["tags"] == ["base", "one", "two"]
    assert merged.metadata["related_objects"] == ["wiki/global/other"]
    assert "superseded_by" not in merged.metadata
    assert "[source](wiki/global/target.md)" in merged.body
    assert not (tmp_path / source_one).exists() and not (tmp_path / source_two).exists()


def test_merge_pages_keeps_external_relations_and_clears_self_loops_without_link_updates(tmp_path):
    target = "wiki/global/target.md"
    source = "wiki/global/source.md"
    _write(tmp_path, target, _page("P-001", "Target", "# Target", metadata={
        "extends": ["[[P-001|self]]"],
        "related_objects": ["P-001", "target", "wiki/global/other"],
        "superseded_by": "[[P-001|self]]",
    }))
    _write(tmp_path, source, _page("P-002", "Source", "# Source", metadata={
        "extends": ["wiki/global/other.md"],
        "related_objects": ["wiki/global/source"],
    }))
    _write(tmp_path, "wiki/global/other.md", _page("P-003", "Other", "# Other"))
    store = Store(tmp_path)

    plan = store.execute([{"op": "merge_pages", "path": target, "from_pages": [source],
                           "content": "# Target\n\nMerged.", "update_links": False}])
    assert plan["status"] == "confirmation_required"
    result = store.execute(confirm_plan_id=plan["plan_id"])
    assert result["status"] == "committed", result

    merged = parse((tmp_path / target).read_text())
    assert merged.metadata["extends"] == ["wiki/global/other.md"]
    assert merged.metadata["related_objects"] == ["wiki/global/other"]
    assert "superseded_by" not in merged.metadata
    assert "wiki/global/other.md" not in merged.metadata
    assert "wiki/global/other" not in merged.metadata


def test_merge_pages_preserves_global_fact_scope_when_target_is_project_scoped(tmp_path):
    target = "wiki/projects/main/target.md"
    source = "wiki/global/source.md"
    _write(tmp_path, target, _page("P-001", "Target", "# Target", [
        ("M-001", {"entity": "item", "fact_key": "status", "value": "project", "project": "main"})],
        {"project": "main"}))
    _write(tmp_path, source, _page("P-002", "Source", "# Source", [
        ("M-002", {"entity": "item", "fact_key": "status", "value": "global"})]))
    store = Store(tmp_path)
    plan = store.execute([{"op": "merge_pages", "path": target, "from_pages": [source],
                           "content": "# Target\n\nCombined."}])
    assert plan["status"] == "confirmation_required"
    result = store.execute(confirm_plan_id=plan["plan_id"])
    assert result["status"] == "committed", result
    facts = {fact.short_id: fact for fact in parse((tmp_path / target).read_text()).facts}
    assert facts["M-002"].data["project"] == ""
    assert facts["M-002"].status == "active"


def test_merge_pages_validates_provenance_and_reports_shrink(tmp_path):
    raw_one, raw_two = b"first evidence", b"second evidence"
    _write(tmp_path, "raw/sources/one.txt", raw_one)
    _write(tmp_path, "raw/sources/two.txt", raw_two)
    source_one, source_two = "raw/sources/one.txt", "raw/sources/two.txt"
    target, source = "wiki/global/target.md", "wiki/global/source.md"
    long_body = "# Target\n\n" + "Detailed target evidence. " * 30
    _write(tmp_path, target, _page("P-001", "Target", long_body, metadata={
        "sources": [source_one], "source_hashes": {source_one: sha256(raw_one).hexdigest()},
    }))
    _write(tmp_path, source, _page("P-002", "Source", "# Source", metadata={
        "sources": [source_two], "source_hashes": {source_two: sha256(raw_two).hexdigest()},
    }))
    store = Store(tmp_path)
    plan = store.execute([{"op": "merge_pages", "path": target, "from_pages": [source],
                           "content": "# Target\n\nShort."}])
    assert plan["status"] == "confirmation_required"
    assert "destructive_or_duplicate" in plan["conflicts"]
    assert any(detail["kind"] == "shrink" for detail in plan["conflict_details"])
    assert store.execute(confirm_plan_id=plan["plan_id"])["status"] == "committed"
    merged = parse((tmp_path / target).read_text())
    assert set(merged.metadata["sources"]) == {source_one, source_two}
    assert merged.metadata["source_hashes"] == {
        source_one: sha256(raw_one).hexdigest(), source_two: sha256(raw_two).hexdigest(),
    }


def test_merge_pages_rejects_conflicting_expected_source_hash_aliases(tmp_path):
    target, source = "wiki/global/target.md", "wiki/global/source.md"
    _write(tmp_path, target, _page("P-001", "Target", "# Target"))
    _write(tmp_path, source, _page("P-002", "Source", "# Source"))
    result = Store(tmp_path).execute([{"op": "merge_pages", "path": target, "from_pages": [source],
                                      "expected_source_hashes": {"P-002": "a" * 64, source: "b" * 64},
                                      "content": "# Target\n\nCombined."}])
    assert result["code"] == "invalid_operation_fields"


def test_merge_pages_restore_does_not_overwrite_a_new_source_page(tmp_path):
    target, source = "wiki/global/target.md", "wiki/global/source.md"
    _write(tmp_path, target, _page("P-001", "Target", "# Target"))
    _write(tmp_path, source, _page("P-002", "Source", "# Source"))
    store = Store(tmp_path)
    plan = store.execute([{"op": "merge_pages", "path": target, "from_pages": [source],
                           "content": "# Target\n\nCombined."}])
    assert store.execute(confirm_plan_id=plan["plan_id"])["status"] == "committed"
    manifest = next((tmp_path / "archives/bundles").rglob("manifest.yaml"))
    archive_id = yaml.safe_load(manifest.read_text())["archive_id"]
    _write(tmp_path, source, _page("P-003", "New Source", "# New"))
    result = store.execute([{"op": "restore", "archive_id": archive_id}])
    assert result["code"] == "restore_target_conflict"
    assert "P-003" in (tmp_path / source).read_text()
