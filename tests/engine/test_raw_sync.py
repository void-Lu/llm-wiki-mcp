import base64
from io import BytesIO
import json
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import shutil
from zipfile import ZipFile

import pytest

from app import server
from common.privacy import io_path
from engine.files import PENDING, EngineError
from engine.index import IndexStore
from engine.raw_sync import DIRECTORY, encode, fingerprint, references_to, snapshot, state_path, sync
from engine.search import SearchEngine
from engine.store import Store
from engine.crawler_manifest import inventory

TARGET = "raw/sources/file/示例"


@pytest.fixture
def mirror(tmp_path):
    root, source = tmp_path / "vault", tmp_path / "source"
    root.mkdir()
    source.mkdir()
    for n in ["a.md", "b.md"]:
        (source / n).write_bytes(b"\xef\xbb\xbf# amber\r\n")
    return Store(root), dict(target=TARGET, source=source)


def commit(store, opts):
    plan = sync(store, **opts)
    assert plan["status"] == "preview", plan
    result = sync(store, apply=plan["plan_hash"], **opts)
    assert result["ok"], result
    return result


@pytest.mark.parametrize("dest", [None, "root/new.md"])
def test_manifest_rebind_review_and_recovery(tmp_path, dest):
    from engine.markdown import parse

    vault, source = tmp_path / "vault", tmp_path / "Docs Mirror"
    target = "raw/sources/file/Docs Mirror"
    store = Store(vault)
    home, old = "root/home.md", "root/old.md"
    pages = {home: "https://docs.example.com/root.html", old: "https://docs.example.com/old.html",
             "root/free.md": "https://docs.example.com/free.html"}
    files = _crawler_files(pages)
    _write_tree(vault / target, files)
    next_files = _crawler_files({home: pages[home], "root/new.md": pages[old]})
    next_files[home] += b"updated"
    _write_tree(source, next_files)
    path = "wiki/review.md"
    original = (f"---\nsources: [{target}/{home}, {target}/{old}]\n---\n# Test\n\n"
                f"## References\n- {target}/{home}\n- [old]({target}/{old})\n").encode()
    _write_tree(vault, {path: original})
    opts = dict(target=target, source=source, profile="manifest", adopt=True)
    blocked = sync(store, **opts)
    assert {c["path"] for c in blocked["conflicts"]} == {home, old}, blocked
    decisions = [dict(page=path, path=home, to=home), dict(page=path, path=old, to=dest)]
    assert sync(store, **opts, rebind=decisions[:1])["code"] == "mirror_conflict"
    opts["rebind"] = decisions
    preview = sync(store, **opts)
    assert preview["status"] == "preview", preview
    assert [d["action"] for d in preview["rebindings"][path]["decisions"]] == [
        "refresh", "move" if dest else "detach"
    ]
    page = vault / path
    assert page.read_bytes() == original
    page.write_bytes(original + b"\n## Edit\n")
    assert sync(store, apply=preview["plan_hash"], **opts)["code"] == "plan_base_mismatch"
    page.write_bytes(original)

    def stop(stage):
        if stage == "after_replace":
            raise OSError("interrupted")

    pending = sync(Store(vault, fault=stop), apply=preview["plan_hash"], **opts)
    assert pending["status"] == "recovery_pending", pending
    assert pending["affected_scopes"] == ["active", "raw"]
    staged = page.read_bytes()
    page.write_bytes(b"external")
    assert not store.recover()["ok"] and page.read_bytes() == b"external"
    page.write_bytes(staged)
    assert store.recover()["ok"]
    result = parse(page.read_text(encoding="utf8"))
    assert old not in result.body and not (vault / target / old).exists()
    assert not (vault / target / "root/free.md").exists()
    assert (vault / target / home).read_bytes() == next_files[home]
    assert result.metadata["source_hashes"] == {
        f"{target}/{n}": hashlib.sha256(next_files[n]).hexdigest() for n in [home, dest] if n
    }
    if dest:
        assert f"[old]({target.replace(' ', '%20')}/{dest})" in result.body
    else:
        assert result.metadata["review_required"]


def test_rebind_rejects_stale_hash_fact_and_unreviewed_target(mirror):
    from engine.markdown import render, render_fact

    store, opts = mirror
    commit(store, opts)
    for name in ("a.md", "b.md"):
        (opts["source"] / name).write_bytes(b"changed")
    page = "wiki/review.md"
    a, b = f"{TARGET}/a.md", f"{TARGET}/b.md"
    review = [dict(page=page, path="a.md", to="a.md")]
    _write_tree(store.root, {page: render({"sources": [a], "source_hashes": {a: "0" * 64}}, "# Test")})
    assert sync(store, **opts, rebind=review)["code"] == "invalid_sources"
    fact = render_fact("M-001", dict(entity="test", fact_key="source", value=a))
    _write_tree(store.root, {page: render({"sources": [a]}, "## Facts\n\n" + fact)})
    assert sync(store, **opts, rebind=review)["conflicts"][0]["short_id"] == "M-001"
    _write_tree(store.root, {page: render({"sources": [a, b]}, "# Test")})
    review[0]["to"] = "b.md"
    assert sync(store, **opts, rebind=review)["code"] == "invalid_sources"


def test_recovery_rejects_malformed_rebinding_map(mirror):
    store, opts = mirror
    commit(store, opts)
    (opts["source"] / "a.md").write_bytes(b"updated")
    page = "wiki/review.md"
    _write_tree(store.root, {page: f"---\nsources: [{TARGET}/a.md]\n---\n# Review\n".encode()})
    decisions = [dict(page=page, path="a.md", to="a.md")]
    preview = sync(store, **opts, rebind=decisions)

    def stop(stage):
        if stage == "after_replace":
            raise OSError("interrupt")

    pending = sync(Store(store.root, fault=stop), **opts, rebind=decisions, apply=preview["plan_hash"])
    assert pending["status"] == "recovery_pending"
    pending_path = io_path(store.root / PENDING)
    record = json.loads(pending_path.read_bytes())
    staged = store.root / record["sync"]["staged"]
    staged = io_path(staged)
    state_payload = json.loads(staged.read_bytes())
    original_state = json.loads(json.dumps(state_payload["state"]))
    state_payload["state"]["rebindings"] = []
    state_payload["hash"] = fingerprint(state_payload["state"])
    staged.write_bytes(json.dumps(state_payload, separators=(",", ":")).encode())
    record["sync"]["hash"] = str(hashlib.sha256(staged.read_bytes()).hexdigest())
    pending_path.write_text(json.dumps(record), encoding="utf-8")
    recovered = store.recover()
    assert not recovered["ok"] and recovered["code"] == "invalid_commit_manifest"

    state_payload["state"] = {**original_state, "undo": None, "ignore_archive_references": True}
    state_payload["hash"] = fingerprint(state_payload["state"])
    staged.write_bytes(json.dumps(state_payload, separators=(",", ":")).encode())
    record["sync"]["hash"] = hashlib.sha256(staged.read_bytes()).hexdigest()
    pending_path.write_text(json.dumps(record), encoding="utf-8")
    recovered = store.recover()
    assert not recovered["ok"] and recovered["code"] == "invalid_commit_manifest"


def test_restore_rebind_options_fail_before_vault_reads(tmp_path):
    from engine.raw_sync import plan

    with pytest.raises(EngineError, match="invalid_command"):
        plan(tmp_path / "missing", "invalid", None, None, False, "operation", rebind=[{}])
    with pytest.raises(EngineError, match="invalid_command"):
        plan(tmp_path / "missing", "invalid", None, None, False, "operation",
             ignore_archive_references=True)


def test_rebind_keeps_both_archive_dependencies(mirror):
    store, opts = mirror
    commit(store, opts)
    for i, name in enumerate(("a.md", "b.md"), 1):
        path = "wiki/global/" + name
        _write_tree(store.root, {path: f"---\nid: P-00{i}\ntitle: History {i}\nsources: [{TARGET}/{name}]\n---\n# History\n".encode()})
        plan = store.execute([dict(op="archive", paths=[path], reason="deprecated")])
        assert "plan_id" in plan, plan
        assert store.execute(confirm_plan_id=plan["plan_id"])["ok"]
        (opts["source"] / name).write_bytes(b"updated")
    _write_tree(store.root, {"wiki/live.md": f"## References\n- {TARGET}/a.md\n".encode()})
    result = sync(store, **opts, rebind=[dict(page="wiki/live.md", path="a.md", to="a.md")],
                  ignore_archive_references=False)
    assert result["code"] == "mirror_conflict" and "plan_hash" not in result
    assert len({c["page"] for c in result["conflicts"] if c["page"].startswith("archives/")}) == 2


def test_ignore_archive_references_is_explicit_and_survives_recovery(mirror):
    from engine.markdown import parse

    store, opts = mirror
    commit(store, opts)
    for i, name in enumerate(("a.md", "b.md"), 1):
        page_path = f"wiki/global/history-{i}.md"
        page = f"---\nid: P-00{i}\ntitle: History {i}\nsources: [{TARGET}/{name}]\n---\n# History\n"
        _write_tree(store.root, {page_path: page.encode()})
        plan = store.execute([dict(op="archive", paths=[page_path], reason="deprecated")])
        assert "plan_id" in plan, plan
        assert store.execute(confirm_plan_id=plan["plan_id"])["ok"]
    (opts["source"] / "a.md").write_bytes(b"updated")
    live = "wiki/live.md"
    content = f"---\nsources: [{TARGET}/a.md]\n---\n# Live\n\n## References\n- {TARGET}/a.md\n"
    _write_tree(store.root, {live: content.encode()})
    decisions = [dict(page=live, path="a.md", to="a.md")]
    assert sync(store, **opts, rebind=decisions, ignore_archive_references=False)["code"] == "mirror_conflict"

    preview = sync(store, **opts, rebind=decisions, ignore_archive_references=True)
    assert preview["status"] == "preview" and preview["archive_references_skipped"], preview
    assert not preview["conflicts"]
    assert sync(store, **opts, rebind=decisions, ignore_archive_references=False,
                apply=preview["plan_hash"])["code"] == "plan_base_mismatch"

    archives = {
        path.relative_to(store.root).as_posix(): hashlib.sha256(io_path(path).read_bytes()).hexdigest()
        for path in (store.root / "archives").rglob("*")
        if io_path(path).is_file()
    }

    def stop(stage):
        if stage == "after_replace":
            raise OSError("interrupted")

    pending = sync(
        Store(store.root, fault=stop),
        **opts,
        rebind=decisions,
        ignore_archive_references=True,
        apply=preview["plan_hash"],
    )
    assert pending["status"] == "recovery_pending", pending
    assert store.recover()["ok"]
    page = parse((store.root / live).read_text(encoding="utf-8"))
    assert page.metadata["source_hashes"][f"{TARGET}/a.md"] == hashlib.sha256(b"updated").hexdigest()
    assert (store.root / TARGET / "a.md").read_bytes() == b"updated"
    assert archives == {
        path.relative_to(store.root).as_posix(): hashlib.sha256(io_path(path).read_bytes()).hexdigest()
        for path in (store.root / "archives").rglob("*")
        if io_path(path).is_file()
    }


def test_round_trip(mirror):
    store, opts = mirror
    root, source = store.root, opts["source"]
    dest = root / TARGET
    assert sync(store, **opts)["ok"] and not list(root.iterdir())
    result = commit(store, opts)
    untouched = (dest / "b.md").stat().st_mtime_ns
    with sqlite3.connect(store.index.path("raw")) as connection:
        epoch = connection.execute("SELECT val FROM meta_state WHERE key='write_epoch'").fetchone()[0]
    assert (
        (dest / "a.md").read_bytes()
        == (dest / "b.md").read_bytes()
        == (source / "a.md").read_bytes()
    )
    assert sync(store, **opts)["status"] == "noop"
    assert (dest / "b.md").stat().st_mtime_ns == untouched
    with sqlite3.connect(store.index.path("raw")) as connection:
        assert connection.execute("SELECT val FROM meta_state WHERE key='write_epoch'").fetchone()[0] == epoch
    assert (
        sync(store, **opts, apply=result["plan_hash"])["code"] == "plan_base_mismatch"
    )
    assert not store.execute(
        [{"op": "ingest_raw", "path": f"{TARGET}/manual.md", "content": "# manual"}]
    )["ok"]
    assert not sync(store, **opts, adopt=True)["ok"]
    (source / "a.md").write_text("changed")
    (source / "b.md").rename(source / "c.md")
    result = commit(store, opts)
    assert not (dest / "b.md").exists()
    restore = dict(target=TARGET, restore=result["operation_id"])
    (root / "wiki").mkdir()
    page = root / "wiki/p.md"
    for content in [
        f"---\nsources: [{TARGET}/a.md]\n---\n",
        f"## References\n- {TARGET}/c.md",
    ]:
        page.write_text(content, encoding="utf8")
        assert sync(store, **restore)["code"] == "mirror_conflict"
    page.unlink()
    commit(store, restore)
    assert not (dest / "c.md").exists()
    assert (dest / "a.md").read_bytes() == (dest / "b.md").read_bytes()
    assert not sync(store, **restore)["ok"]
    (dest / "b.md").unlink()
    assert sync(store, **opts)["code"] == "mirror_drift"


@pytest.mark.parametrize(
    "stage",
    [
        "before_manifest",
        "after_replace",
        "before_commit:raw",
        "before_baseline",
        "before_audit",
        "after_audit",
    ],
)
def test_interruption(mirror, stage):
    store, opts = mirror

    def fail(point):
        if point == stage:
            raise OSError("stop")

    plan = sync(store, **opts)
    result = sync(Store(store.root, fault=fail), apply=plan["plan_hash"], **opts)
    assert not result["ok"]
    if stage == "before_manifest":
        assert not (store.root / PENDING).exists()
        assert not list(store.root.rglob("*.tmp"))
        return
    assert result["status"] == "recovery_pending"
    assert result["stage"] and result["disk_may_be_written"] is True
    assert result["operation_id"] and result["projection_state"] == "pending"
    assert result["affected_scopes"] == ["raw"]
    assert not {"plan_hash", "changes", "groups", "conflicts"} & result.keys()
    if stage == "after_replace":
        p = store.root / TARGET / "a.md"
        data = p.read_bytes()
        p.write_bytes(b"manual")
        assert not store.recover()["ok"] and p.read_bytes() == b"manual"
        p.write_bytes(data)
    assert store.recover()["ok"]
    assert store.recover()["status"] == "noop"
    assert len((store.root / ".llm-wiki/ops.jsonl").read_bytes().splitlines()) == 1
    assert sync(store, **opts)["status"] == "noop"


def test_adopt_and_undo(mirror):
    store, opts = mirror
    dest = store.root / TARGET
    dest.mkdir(parents=True)
    for p in opts["source"].iterdir():
        (dest / p.name).write_bytes(p.read_bytes())
    assert sync(store, **opts)["code"] == "adoption_required"
    result = commit(store, dict(opts, adopt=True))
    assert result["status"] == "committed"
    commit(store, dict(target=TARGET, restore=result["operation_id"]))
    assert sync(store, **opts)["code"] == "adoption_required"


def test_cli(mirror):
    store, opts = mirror
    p = opts["source"] / ("长" * 80) / ("长" * 80) / ("b" * 100 + ".md")
    io_path(p.parent).mkdir(parents=True)
    io_path(p).write_bytes(b"long")

    def run(*extra):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.cli",
                "raw",
                "sync",
                "--root",
                store.root,
                "--source",
                opts["source"],
                "--target",
                TARGET,
                *extra,
            ],
            env={
                **os.environ,
                "PYTHONPATH": str(Path("src").resolve()),
                "PYTHONUTF8": "1",
            },
            capture_output=True,
        )
        assert str(store.root).encode() not in result.stdout
        return json.loads(result.stdout)

    plan = run()
    assert run("--apply", plan["plan_hash"])["ok"]
    citation = f"- {TARGET}/a.md\n"
    sample = f"```\n{citation}```\n"
    page = "wiki/example.md"
    _write_tree(store.root, {page: ("## References\n" + citation + sample).encode()})
    (opts["source"] / "a.md").unlink()
    review = store.root.parent / "review.json"
    decision = dict(page=page, path="a.md", to=None)
    review.write_text(json.dumps([decision, decision]))
    assert run("--rebind", review)["code"] == "invalid_sources"
    review.write_text(json.dumps([decision]))
    preview = run("--rebind", review, "--dry-run")
    assert preview["rebindings"][page]["decisions"] == [{"path": "a.md", "action": "detach"}]
    assert run("--rebind", review, "--apply", preview["plan_hash"])["ok"]
    assert (store.root / page).read_text(encoding="utf8").endswith("## References\n" + sample)
    assert (
        io_path(store.root / TARGET / p.relative_to(opts["source"])).read_bytes()
        == b"long"
    )


def test_unsafe(mirror):
    store, opts = mirror
    for target in [
        "wiki/a",
        "raw/sources/file",
        "raw/sources/file/../wiki",
        TARGET + "/aux",
        TARGET + "/a.",
    ]:
        assert not sync(store, **dict(opts, target=target))["ok"]
    plan = sync(store, **opts)
    (opts["source"] / "b.md").unlink()
    assert not sync(store, **opts, apply=plan["plan_hash"])["ok"]
    (opts["source"] / "manifest.json").write_bytes(b"{}")
    assert not sync(store, **opts)["ok"]
    assert not (store.root / TARGET).exists()


def test_target_hidden_directory_and_external_frontmatter(mirror):
    store, opts = mirror
    assert sync(store, **dict(opts, target=TARGET + "/nested"))["code"] == "invalid_mirror"
    (opts["source"] / ".git").mkdir()
    assert sync(store, **opts)["code"] == "incomplete_snapshot"
    (opts["source"] / ".git").rmdir()
    source_file = opts["source"] / "a.md"
    source_file.write_bytes(b"---\nvalue: [not valid yaml\n---\n# External\n")
    plan = sync(store, **opts)
    assert plan["status"] == "preview"
    assert sync(store, apply=plan["plan_hash"], **opts)["ok"]
    assert (store.root / TARGET / "a.md").read_bytes() == source_file.read_bytes()


def test_zero_change_adopt_and_corrupt_noop_index(mirror):
    store, opts = mirror
    destination = store.root / TARGET
    destination.mkdir(parents=True)
    for source in opts["source"].glob("*.md"):
        (destination / source.name).write_bytes(source.read_bytes())
    plan = sync(store, **opts, adopt=True)
    assert plan["status"] == "preview" and not plan["changes"]
    result = sync(store, **opts, adopt=True, apply=plan["plan_hash"])
    assert result["ok"] and result["projection_state"] == "rebuild_required"
    store.index.close()
    io_path(store.index.path("raw")).write_bytes(b"not sqlite")
    noop = sync(store, **opts)
    assert noop["status"] == "noop" and noop["projection_state"] == "rebuild_required"


def test_mirror_drift_shape_and_top_level_manifest_filename(mirror, tmp_path):
    store, opts = mirror
    commit(store, opts)
    (store.root / TARGET / "a.md").write_bytes(b"manual")
    drift = sync(store, **opts)
    assert drift["code"] == "mirror_drift"
    assert {"target", "profile", "roots", "groups", "changes", "counts"} <= drift.keys()
    assert isinstance(drift["conflicts"][0], dict)

    other_root, source = tmp_path / "other-vault", tmp_path / "other-source"
    other_root.mkdir()
    source.mkdir()
    (source / "a.md").write_bytes(b"# source")
    other_store = Store(other_root)
    other_opts = dict(target=TARGET, source=source)
    (other_store.root / TARGET).mkdir(parents=True)
    (other_store.root / TARGET / "manifest").write_text("local", encoding="utf8")
    blocked = sync(other_store, **other_opts, adopt=True)
    assert blocked["code"] == "mirror_conflict"


def test_undo_archive_is_external_hash_checked_and_keeps_one_generation(mirror):
    store, opts = mirror
    first = commit(store, opts)
    (opts["source"] / "a.md").write_bytes(b"new bytes")
    second = commit(store, opts)
    state_file = next(io_path(store.root / DIRECTORY).rglob("current.json"))
    state = json.loads(io_path(state_file).read_bytes())["state"]
    undo = state["undo"]
    archive = io_path(store.root / undo["archive"])
    assert archive.is_file() and hashlib.sha256(archive.read_bytes()).hexdigest() == undo["archive_hash"]
    assert io_path(state_file).stat().st_size < 10_000
    assert len(list(io_path(archive.parent).glob("*.zip"))) == 1
    assert first["operation_id"] != second["operation_id"]
    archive.write_bytes(b"corrupt backup")
    assert sync(store, target=TARGET, restore=second["operation_id"])["code"] == "invalid_mirror"


def test_legacy_inline_undo_state_remains_restorable(mirror):
    store, opts = mirror
    commit(store, opts)
    old = io_path(store.root / TARGET / "a.md").read_bytes()
    (opts["source"] / "a.md").write_bytes(b"updated")
    second = commit(store, opts)
    current = state_path(store.root, TARGET)
    state = json.loads(io_path(current).read_bytes())["state"]
    undo = state["undo"]
    archive_path = io_path(store.root / undo["archive"])
    with ZipFile(BytesIO(archive_path.read_bytes())) as archive:
        old_bytes = {
            name: base64.b64encode(archive.read(name)).decode()
            for name, value in undo["members"].items() if value is not None
        }
    old_bytes.update({name: None for name, value in undo["members"].items() if value is None})
    state["version"] = 1
    state["undo"] = {"baseline": undo["baseline"], "files": undo["files"], "bytes": old_bytes}
    io_path(current).write_bytes(encode({"state": state, "hash": fingerprint(state)}))
    opts_restore = dict(target=TARGET, restore=second["operation_id"])
    assert sync(store, **opts_restore)["status"] == "preview"
    result = commit(store, opts_restore)
    assert result["ok"] and io_path(store.root / TARGET / "a.md").read_bytes() == old


def test_source_hash_matching_is_case_insensitive_and_fact_conflicts_name_fact(tmp_path):
    root = tmp_path / "vault"
    (root / "wiki").mkdir(parents=True)
    target = "raw/sources/file/Docs"
    content_hash = hashlib.sha256(b"new").hexdigest()
    page = root / "wiki/source.md"
    page.write_text(
        f"---\nsource_hashes:\n  {target.upper()}/A.MD: {content_hash}\n---\n# Ref\n",
        encoding="utf8",
    )
    changes = {"a.md": {"old": None, "new": content_hash}}
    assert references_to(root, target, changes) == []

    from engine.markdown import render, render_fact

    page.write_bytes(
        render({"id": "P-1", "title": "Fact ref"},
               "## Facts\n\n" + render_fact("M-007", {
                   "entity": "source", "fact_key": "path", "value": f"{target}/a.md",
               })),
    )
    conflicts = references_to(root, target, {"a.md": {"old": content_hash, "new": None}})
    assert conflicts and conflicts[0]["short_id"] == "M-007"


def test_default_skips_archive_scan_but_keeps_active_reference_conflicts(mirror):
    store, opts = mirror
    commit(store, opts)
    (opts["source"] / "a.md").write_bytes(b"updated source")
    page = "wiki/global/live.md"
    _write_tree(store.root, {page: f"---\nsources: [{TARGET}/a.md]\n---\n# Live\n".encode()})

    result = sync(store, **opts)

    assert result["code"] == "mirror_conflict"
    assert result["archive_references_skipped"] is True
    assert any(row["page"] == page and row["reason"] == "referenced" for row in result["conflicts"])


def _crawler_files(pages: dict[str, str], *, depth: int = 50, root_name: str = "Docs Mirror",
                    deprecated: list[dict[str, object]] | None = None) -> dict[str, bytes]:
    root_url = "https://docs.example.com/root.html"
    urls = list(pages.values())
    tree = {
        url: {"depth": 0 if url == root_url else 1,
              "children": [item for item in urls if item != root_url] if url == root_url else []}
        for url in urls
    }
    toc = {
        "manifest_schema": 1, "crawler_version": 13, "root_url": root_url,
        "max_depth": depth, "total_pages": len(urls), "tree": tree,
        "update_check": {"errors": [], "changed_urls": [], "scope": "none"},
    }
    report = {
        "crawler_version": 13, "root_url": root_url, "max_depth": depth,
        "toc_pages": len(urls),
        "stats": {"total_failed": 0, "failed_urls": [], "errors": [],
                  "queued_pages": len(urls), "total_crawled": len(urls),
                  "successful_urls": urls},
    }
    files = {
        "manifest/root/_manifest.json": json.dumps(report).encode(),
        "manifest/root/_toc_manifest.json": json.dumps(toc).encode(),
        "manifest/root/_path_aliases.json": b'{"aliases":[]}',
    }
    if deprecated is not None:
        files["manifest/root/_deprecated.json"] = json.dumps({"deprecated": deprecated}).encode()
    for path, url in pages.items():
        files[path] = f"---\nsource: {url}\n---\n# {path}\n".encode()
    return files


def _write_tree(root: Path, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        path = root / name
        io_path(path.parent).mkdir(parents=True, exist_ok=True)
        io_path(path).write_bytes(data)


def _add_crawler_root(files: dict[str, bytes], folder: str, root_url: str, depth: int = 50) -> None:
    toc = {
        "manifest_schema": 1, "crawler_version": 13, "root_url": root_url,
        "max_depth": depth, "total_pages": 1,
        "tree": {root_url: {"depth": 0, "children": []}},
        "update_check": {"errors": [], "changed_urls": [], "scope": "none"},
    }
    report = {
        "crawler_version": 13, "root_url": root_url, "max_depth": depth,
        "toc_pages": 1,
        "stats": {"total_failed": 0, "failed_urls": [], "errors": [],
                  "queued_pages": 1, "total_crawled": 1,
                  "successful_urls": [root_url]},
    }
    files[f"manifest/{folder}/_manifest.json"] = json.dumps(report).encode()
    files[f"manifest/{folder}/_toc_manifest.json"] = json.dumps(toc).encode()
    files[f"{folder}/home.md"] = f"---\nsource: {root_url}\n---\n# {folder}\n".encode()


def test_manifest_adopt_cleans_only_proven_legacy_and_supports_verified_old_snapshot(tmp_path):
    vault = tmp_path / "vault"
    source = tmp_path / "Docs Mirror"
    retired_url = "https://docs.example.com/retired.html"
    pages = {
        "root/home.md": "https://docs.example.com/root.html",
        **{f"root/reuse-{i}.md": f"https://docs.example.com/reuse-{i}.html" for i in range(4)},
    }
    retired = [{"path": "C:\\crawl\\Docs Mirror\\root\\retired.md",
                "url": retired_url, "archived": False}]
    files = _crawler_files(pages, deprecated=retired)
    files["root/retired.md"] = f"---\nsource: {retired_url}\n---\n# retired\n".encode()
    _write_tree(source, files)
    root = "raw/sources/file/Docs Mirror"
    destination = vault / root
    _write_tree(destination, files)
    sentinels = {
        "wiki/keep.md": b"wiki sentinel",
        "archives/keep.json": b"archive sentinel",
        "raw/keep.md": b"raw sentinel",
    }
    for name, data in sentinels.items():
        path = vault / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    store = Store(vault)
    opts = dict(target=root, source=source, profile="manifest", adopt=True)
    plan = sync(store, **opts)
    assert plan["status"] == "preview"
    assert any(row["reason"] == "deprecated" for row in plan["changes"])
    applied = sync(store, **opts, apply=plan["plan_hash"])
    assert applied["ok"]
    assert set(p.relative_to(destination).as_posix() for p in destination.rglob("*.md")) == set(pages)
    assert {name: (vault / name).read_bytes() for name in sentinels} == sentinels

    moved_pages = dict(pages)
    moved_pages["root/reuse-moved.md"] = moved_pages.pop("root/reuse-0.md")
    shutil.rmtree(source)
    _write_tree(source, _crawler_files(moved_pages))
    updated = sync(store, **dict(opts, adopt=False))
    assert updated["status"] == "preview"
    assert any(item.get("moved_from") == "root/reuse-0.md" for item in updated["changes"])
    assert sync(store, **dict(opts, adopt=False), apply=updated["plan_hash"])["ok"]

    old = _crawler_files({"root/home.md": pages["root/home.md"], "root/old.md": "https://docs.example.com/old.html"})
    new_pages = {"root/home.md": pages["root/home.md"], "root/new.md": "https://docs.example.com/old.html"}
    new = _crawler_files(new_pages)
    fallback_vault = tmp_path / "fallback-vault"
    fallback_vault.mkdir()
    fallback_destination = fallback_vault / root
    _write_tree(fallback_destination, old)
    (fallback_destination / "root" / "unknown.md").write_bytes(b"unknown local file")
    fallback_source = tmp_path / "fallback-source" / "Docs Mirror"
    _write_tree(fallback_source, new)
    fallback_opts = dict(target=root, source=fallback_source, profile="manifest", adopt=True)
    fallback_store = Store(fallback_vault)
    assert sync(fallback_store, **fallback_opts)["code"] == "mirror_conflict"
    (fallback_destination / "root" / "unknown.md").unlink()
    fallback = sync(fallback_store, **fallback_opts)
    assert fallback["status"] == "preview" and any(
        item.get("moved_from") == "root/old.md" for item in fallback["changes"]
    )


def test_manifest_structural_errors_are_incomplete_snapshot():
    with pytest.raises(EngineError, match="incomplete_snapshot"):
        inventory({"manifest/root/_manifest.json": b"{}"})


def test_manifest_root_set_depth_and_duplicate_url_changes_block(tmp_path):
    vault, source = tmp_path / "vault", tmp_path / "Docs Mirror"
    vault.mkdir()
    pages = {"root/home.md": "https://docs.example.com/root.html",
             "root/a.md": "https://docs.example.com/a.html"}
    full = _crawler_files(pages)
    _add_crawler_root(full, "second", "https://developer.acme.dev/second.html")
    _write_tree(source, full)
    opts = dict(target="raw/sources/file/Docs Mirror", source=source, profile="manifest")
    store = Store(vault)
    commit(store, opts)
    target = vault / opts["target"]
    before = {p.relative_to(target).as_posix(): p.read_bytes() for p in target.rglob("*") if p.is_file()}

    shutil.rmtree(source)
    _write_tree(source, _crawler_files(pages))
    assert sync(store, **opts)["code"] == "incomplete_snapshot"
    assert {p.relative_to(target).as_posix(): p.read_bytes() for p in target.rglob("*") if p.is_file()} == before

    reduced = _crawler_files(pages, depth=6)
    _add_crawler_root(reduced, "second", "https://developer.acme.dev/second.html")
    shutil.rmtree(source)
    _write_tree(source, reduced)
    assert sync(store, **opts)["code"] == "incomplete_snapshot"

    duplicate = _crawler_files({"root/home.md": pages["root/home.md"],
                                 "root/a.md": pages["root/a.md"],
                                 "root/b.md": pages["root/a.md"]})
    shutil.rmtree(source)
    _write_tree(source, duplicate)
    assert sync(store, **opts)["code"] == "incomplete_snapshot"


def test_restore_archive_and_same_name_target_are_blocked_for_mirror(mirror):
    store, opts = mirror
    target_file = f"{TARGET}/a.md"
    path = store.root / target_file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"archived raw")
    plan = store.execute([{"op": "archive", "paths": [target_file], "reason": "deprecated"}])
    assert plan["status"] == "confirmation_required"
    archived = store.execute(confirm_plan_id=plan["plan_id"])
    assert archived["ok"]
    from engine.archive import bundles

    archive_id = next(bundles(store.root))[1].manifest.archive_id
    (opts["source"] / "a.md").unlink()
    (opts["source"] / "b.md").write_bytes(b"mirror page")
    commit(store, opts)
    restore = store.execute([{"op": "restore", "archive_id": archive_id}])
    assert restore["status"] == "confirmation_required"
    assert store.execute(confirm_plan_id=restore["plan_id"])["code"] == "managed_raw_path"
    archive_plan = store.execute([{"op": "archive", "paths": [f"{TARGET}/b.md"], "reason": "deprecated"}])
    assert archive_plan["status"] == "confirmation_required"
    assert store.execute(confirm_plan_id=archive_plan["plan_id"])["code"] == "managed_raw_path"
    (opts["source"] / "a.md").write_bytes(b"archived raw")
    assert sync(store, **opts, ignore_archive_references=False)["code"] == "mirror_conflict"


def test_restore_marks_pages_with_missing_raw_dependencies(tmp_path):
    from engine.markdown import parse

    root = tmp_path / "vault"
    root.mkdir()
    page = "wiki/global/history.md"
    dependency = "raw/sources/file/docs/old.md"
    (root / "wiki/global").mkdir(parents=True)
    (root / page).write_text(
        f"---\nid: P-001\ntitle: History\nsources: [{dependency}]\nunknown_key: retained\n---\n# History\n",
        encoding="utf-8",
    )
    store = Store(root)
    plan = store.execute([{"op": "archive", "paths": [page], "reason": "deprecated"}])
    assert plan["status"] == "confirmation_required"
    archived = store.execute(confirm_plan_id=plan["plan_id"])
    assert archived["ok"]
    from engine.archive import bundles
    archive_id = next(bundles(root))[1].manifest.archive_id

    restore = store.execute([{"op": "restore", "archive_id": archive_id}])
    assert restore["status"] == "confirmation_required"
    assert restore["missing_raw_dependencies"] == [dependency]
    assert restore["flagged_review_pages"] == [page]
    applied = store.execute(confirm_plan_id=restore["plan_id"])
    assert applied["missing_raw_dependencies"] == [dependency]
    restored = parse((root / page).read_text(encoding="utf-8"))
    assert restored.metadata["review_required"] is True
    assert restored.metadata["unknown_key"] == "retained"


def test_raw_consumers_observe_committed_refresh(mirror, monkeypatch):
    store, opts = mirror
    source_file = opts["source"] / "a.md"
    source_file.write_bytes(b"# firstuniqueomega")
    commit(store, opts)
    source_file.write_bytes(b"# seconduniqueomega")
    commit(store, opts)
    search = SearchEngine(store.root)
    monkeypatch.setattr(server, "_engines", lambda _vault: (search, store))
    listed = server.wiki_list(scope="raw", path_prefix=TARGET).structured_content
    assert any(item["path"] == f"{TARGET}/a.md" for item in listed["items"])
    page = server.wiki_get(target=f"{TARGET}/a.md", scope="raw").structured_content
    assert "seconduniqueomega" in page["text"]
    found = server.wiki_recall("seconduniqueomega", scope="raw", raw_fallback=False,
                               format="json").structured_content
    missing = server.wiki_recall("firstuniqueomega", scope="raw", raw_fallback=False,
                                 format="json").structured_content
    assert any(hit["path"] == f"{TARGET}/a.md" for hit in found["hits"])
    assert not any(hit["path"] == f"{TARGET}/a.md" for hit in missing["hits"])


def test_publish_rebuilds_damaged_schema_even_for_same_operation(tmp_path):
    index = IndexStore(tmp_path)
    operation = "a" * 32
    index.publish(("raw",), operation_id=operation, force=True)
    with sqlite3.connect(index.path("raw")) as connection:
        connection.execute("DROP TABLE graph_edges")
    index.publish(("raw",), operation_id=operation, force=True)
    with sqlite3.connect(index.path("raw")) as connection:
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='graph_edges'"
        ).fetchone()


@pytest.mark.skipif(os.name != "nt", reason="Windows extended paths are platform-specific")
def test_windows_extended_path_containment_and_long_registry(tmp_path):
    parent = tmp_path / (
        "parent-" + "v" * max(1, 160 - len(str(tmp_path)) - len("parent-"))
    )
    parent.mkdir()
    source = parent / "inside"
    source.mkdir()
    (source / "a.md").write_bytes(b"# source")
    resolved_source = str(source.resolve()).replace("/", "\\")
    extended = Path("\\\\?\\" + resolved_source.removeprefix("\\\\?\\"))
    with pytest.raises(EngineError, match="invalid_mirror"):
        snapshot(extended, parent, "markdown")

    vault = tmp_path / (
        "vault-" + "v" * max(1, 170 - len(str(tmp_path)) - len("vault-"))
    )
    vault.mkdir()
    source_outside = tmp_path / "outside-source"
    source_outside.mkdir()
    (source_outside / "a.md").write_bytes(b"# source")
    alias_vault = tmp_path / "alias-vault"
    alias_vault.mkdir()
    alias_store = Store(alias_vault)
    commit(alias_store, dict(target=TARGET, source=source_outside))
    resolved_outside = str(source_outside.resolve()).replace("/", "\\")
    extended_source = Path("\\\\?\\" + resolved_outside.removeprefix("\\\\?\\"))
    assert sync(alias_store, target=TARGET, source=extended_source)["status"] == "noop"

    store = Store(vault)
    opts = dict(target=TARGET, source=source_outside)
    commit(store, opts)
    current = state_path(vault, TARGET)
    registered = current.with_name("registered")
    assert len(str(current)) > 259
    io_path(current).unlink()
    assert io_path(registered).exists()
    assert sync(store, **opts)["code"] == "invalid_mirror"


def test_manifest_complete_manifest():
    root = "https://docs.example.com/root.html"
    page = "https://developer.acme.dev/page.html"
    tree = {root: {"depth": 0, "children": [page]}, page: {"depth": 1, "children": []}}
    toc = {
        "manifest_schema": 1,
        "crawler_version": 13,
        "root_url": root,
        "max_depth": 2,
        "total_pages": 2,
        "tree": tree,
        "update_check": {"errors": [], "changed_urls": [], "scope": "none"},
    }
    report = {
        "crawler_version": 13,
        "root_url": root,
        "max_depth": 2,
        "toc_pages": 2,
        "stats": {
            "total_failed": 0,
            "failed_urls": [],
            "errors": [],
            "queued_pages": 2,
            "total_crawled": 2,
            "successful_urls": [root, page],
        },
    }

    def snapshot(urls):
        files = {
            "manifest/root/_manifest.json": json.dumps(report).encode(),
            "manifest/root/_toc_manifest.json": json.dumps(toc).encode(),
            "manifest/root/_path_aliases.json": b'{"aliases":[]}',
        }
        for n, url in enumerate(urls):
            files[f"root/{n}.md"] = f"---\nsource: {url}\n---\n# page\n".encode()
        return files

    assert len(inventory(snapshot([root, page]))[0]) == 2
    with pytest.raises(ValueError):
        inventory(snapshot([root]))
    failed = json.loads(json.dumps(report))
    failed["stats"]["total_failed"] = 1
    with pytest.raises(ValueError):
        inventory(
            {
                **snapshot([root, page]),
                "manifest/root/_manifest.json": json.dumps(failed).encode(),
            }
        )


def test_manifest_url_path_contract_and_change_metadata():
    from engine.crawler_manifest import change_metadata

    url = "https://docs.example.com/root.html"
    files = _crawler_files({"root/home.md": url})
    body_hash = hashlib.sha256(b"# root/home.md").hexdigest()
    files["manifest/root/_url_paths.json"] = json.dumps({
        "manifest_schema": 1, "root_url": url, "updated_at": "2026-12-15T18:00:00+08:00",
        "entries": {url: {"path": "root/home.md", "body_sha256": body_hash}},
        "moved_from": {"root/new.md": "root/old.md"},
    }).encode()
    _, _, legacy = inventory(files, source_root_name="Docs Mirror")
    assert "manifest/root/_url_paths.json" in legacy
    moved, bodies = change_metadata(files)
    assert moved == {"root/new.md": "root/old.md"}
    assert bodies["root/home.md"] == body_hash

    manifest = json.loads(files["manifest/root/_url_paths.json"])
    manifest["moved_from"] = {"../outside.md": "root/old.md"}
    files["manifest/root/_url_paths.json"] = json.dumps(manifest).encode()
    with pytest.raises(EngineError, match="incomplete_snapshot"):
        inventory(files, source_root_name="Docs Mirror")


@pytest.mark.parametrize("bad_path", [
    "/root/home.md", r"root\home.md", "root//home.md", "root/./home.md", "root/../home.md",
    "C:root/home.md", "root/\x00home.md", "other/home.md",
])
def test_url_paths_and_moved_from_require_safe_posix_paths(bad_path):
    url = "https://docs.example.com/root.html"
    base = _crawler_files({"root/home.md": url})
    path_key = "manifest/root/_url_paths.json"
    manifest = {
        "manifest_schema": 1, "root_url": url, "entries": {url: {"path": "root/home.md"}},
        "moved_from": {"root/new.md": "root/old.md"},
    }
    for invalid in (
        {**manifest, "entries": {url: {"path": bad_path}}},
        {**manifest, "moved_from": {bad_path: "root/old.md"}},
        {**manifest, "moved_from": {"root/new.md": bad_path}},
    ):
        with pytest.raises(EngineError, match="incomplete_snapshot"):
            inventory({**base, path_key: json.dumps(invalid).encode()}, source_root_name="Docs Mirror")


def test_body_sha256_is_shared_and_handles_unclosed_frontmatter_and_tail_delimiter(tmp_path):
    from engine.crawler_manifest import body_sha256

    unclosed = b"---\r\ntitle: Open\r\n# body\r\n"
    expected = hashlib.sha256(unclosed.replace(b"\r\n", b"\n").strip()).hexdigest()
    assert body_sha256(unclosed) == expected
    assert body_sha256(b"---\ntitle: Closed\n---") == hashlib.sha256(b"").hexdigest()
    assert body_sha256(b"---\ntitle: Closed\n---\nBody\n") == hashlib.sha256(b"Body").hexdigest()

    source = tmp_path / "source"
    root = tmp_path / "vault"
    source.mkdir()
    root.mkdir()
    page = source / "UPPER.MD"
    page.write_bytes(unclosed)
    _, state, _ = snapshot(source, root, "markdown")
    assert state["body_sha256"]["UPPER.MD"] == expected


def test_adopt_reports_unknown_binary_file_as_mirror_conflict(mirror):
    store, opts = mirror
    destination = store.root / TARGET
    io_path(destination).mkdir(parents=True)
    io_path(destination / "a.md").write_bytes(b"\xff\xfeunknown")

    result = sync(store, **opts, adopt=True)

    assert result["code"] == "mirror_conflict"
    assert any(row["path"] == "a.md" and row["reason"] == "unknown_owner" for row in result["conflicts"])


@pytest.mark.parametrize(
    ("toc_version", "report_version"),
    [(14, 14), (1, 1), (None, None), (14, None), (None, 9)],
)
def test_manifest_accepts_positive_or_omitted_crawler_versions(toc_version, report_version):
    files = _crawler_files({"root/home.md": "https://docs.example.com/root.html"})
    for name, version in (("_toc_manifest.json", toc_version), ("_manifest.json", report_version)):
        key = f"manifest/root/{name}"
        manifest = json.loads(files[key])
        if version is None:
            manifest.pop("crawler_version", None)
        else:
            manifest["crawler_version"] = version
        files[key] = json.dumps(manifest).encode()
    assert set(inventory(files)[0]) == {"root/home.md"}


@pytest.mark.parametrize(
    ("toc_version", "report_version"),
    [(0, 13), (-1, 13), (True, 13), (False, 13), ("13", 13), (13, 14)],
)
def test_manifest_rejects_invalid_crawler_versions(toc_version, report_version):
    files = _crawler_files({"root/home.md": "https://docs.example.com/root.html"})
    for name, version in (("_toc_manifest.json", toc_version), ("_manifest.json", report_version)):
        key = f"manifest/root/{name}"
        manifest = json.loads(files[key])
        manifest["crawler_version"] = version
        files[key] = json.dumps(manifest).encode()
    with pytest.raises(EngineError, match="incomplete_snapshot"):
        inventory(files)


@pytest.mark.parametrize("schema", [True, 2])
def test_manifest_rejects_unsupported_schema(schema):
    files = _crawler_files({"root/home.md": "https://docs.example.com/root.html"})
    toc_key = "manifest/root/_toc_manifest.json"
    toc = json.loads(files[toc_key])
    toc["manifest_schema"] = schema
    files[toc_key] = json.dumps(toc).encode()
    with pytest.raises(EngineError, match="incomplete_snapshot"):
        inventory(files)


@pytest.mark.parametrize(
    "url", ["ftp://docs.example.com/page", "file:///page", "https:///page", "https://docs.example.com/a\nb"],
)
def test_manifest_rejects_non_http_or_malformed_page_urls(url):
    files = _crawler_files({
        "root/home.md": "https://docs.example.com/root.html",
        "root/page.md": "https://docs.example.com/page.html",
    })
    toc_key, report_key = "manifest/root/_toc_manifest.json", "manifest/root/_manifest.json"
    toc, report = json.loads(files[toc_key]), json.loads(files[report_key])
    tree = toc["tree"]
    page = "https://docs.example.com/page.html"
    node = tree.pop(page)
    tree[url] = node
    tree[toc["root_url"]]["children"] = [url]
    report["stats"]["successful_urls"] = [toc["root_url"], url]
    files[toc_key], files[report_key] = json.dumps(toc).encode(), json.dumps(report).encode()
    with pytest.raises(EngineError, match="incomplete_snapshot"):
        inventory(files)


@pytest.mark.parametrize(
    ("raw_path", "archived", "expected"),
    [
        (r"C:\crawl\Docs Mirror\root\retired.md", False, "root/retired.md"),
        (r"/crawl/Docs Mirror/root/retired.md", False, "root/retired.md"),
        (r"raw\Docs Mirror\_deprecated_archive\root\retired.md", True,
         "_deprecated_archive/root/retired.md"),
        ("raw/Docs Mirror/_deprecated_archive/root/retired.md", True,
         "_deprecated_archive/root/retired.md"),
    ],
)
def test_manifest_deprecated_paths_accept_windows_and_posix_forms(raw_path, archived, expected):
    retired_url = "https://docs.example.com/retired.html"
    retired_file = expected
    files = _crawler_files(
        {"root/home.md": "https://docs.example.com/root.html"},
        deprecated=[{"path": raw_path, "url": retired_url, "archived": archived}],
    )
    files[retired_file] = f"---\nsource: {retired_url}\n---\n# retired\n".encode()
    _, _, legacy = inventory(files, source_root_name="Docs Mirror")
    assert legacy[retired_file] == "deprecated"


@pytest.mark.parametrize(
    "raw_path",
    [r"C:\crawl\Docs Mirror\root\..\retired.md", "/crawl/Docs Mirror/root/./retired.md",
     "/crawl//Docs Mirror/root/retired.md", "/crawl/Docs Mirror/root/retired.md/"],
)
def test_manifest_deprecated_paths_reject_traversal_and_empty_segments(raw_path):
    files = _crawler_files(
        {"root/home.md": "https://docs.example.com/root.html"},
        deprecated=[{"path": raw_path, "url": "https://docs.example.com/retired.html"}],
    )
    with pytest.raises(EngineError, match="incomplete_snapshot"):
        inventory(files, source_root_name="Docs Mirror")
