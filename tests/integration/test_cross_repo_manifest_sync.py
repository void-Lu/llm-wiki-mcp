from __future__ import annotations

import hashlib
import json
from pathlib import Path

from app.cli import main
from engine.crawler_manifest import inventory
from engine.raw_sync import tree


ROOT_URL = "https://docs.example.com/root.html"
URLS = {name: f"https://docs.example.com/{name}.html" for name in ("move", "body", "metadata", "deprecated")}
TARGET = "raw/sources/file/docs"


def _page(path: str, url: str, body: str, extra: str = "") -> bytes:
    return f'---\nsource: "{url}"\n{extra}---\n{body.strip()}\n'.encode()


def _snapshot(root: Path, *, current: bool) -> None:
    paths = {"root/home.md": (ROOT_URL, "# Root\n\nRoot page.", "")}
    if current:
        paths.update({
            "root/new-move.md": (URLS["move"], "# Moved\n\nStable body.", ""),
            "root/body.md": (URLS["body"], "# Body\n\nNew body.", ""),
            "root/metadata.md": (URLS["metadata"], "# Metadata\n\nStable body.", "published: 2026-12-15\n"),
        })
    else:
        paths.update({
            "root/move.md": (URLS["move"], "# Moved\n\nStable body.", ""),
            "root/body.md": (URLS["body"], "# Body\n\nOld body.", ""),
            "root/metadata.md": (URLS["metadata"], "# Metadata\n\nStable body.", "published: 2026-12-14\n"),
            "root/deprecated.md": (URLS["deprecated"], "# Deprecated\n\nRetired body.", ""),
        })
    urls = [url for url, _, _ in paths.values()]
    tree = {url: {"depth": 0 if url == ROOT_URL else 1,
                  "children": [item for item in urls if item != ROOT_URL] if url == ROOT_URL else []}
            for url in urls}
    toc = {"manifest_schema": 1, "root_url": ROOT_URL, "max_depth": 10, "total_pages": len(paths),
           "tree": tree, "update_check": {"checked_at": "2026-12-15", "scope": "none",
           "changed_urls": [], "errors": []}}
    report = {"manifest_schema": 1, "root_url": ROOT_URL, "max_depth": 10, "toc_pages": len(paths),
              "stats": {"total_failed": 0, "failed_urls": [], "errors": [], "queued_pages": len(paths),
                        "total_crawled": len(paths), "successful_urls": urls}}
    moved = {"root/new-move.md": "root/move.md"} if current else {}
    entries = {url: {"path": path, "body_sha256": hashlib.sha256(body.strip().encode()).hexdigest()}
               for path, (url, body, _) in paths.items()}
    files = {
        "manifest/root/_toc_manifest.json": json.dumps(toc).encode(),
        "manifest/root/_manifest.json": json.dumps(report).encode(),
        "manifest/root/_path_aliases.json": b'{"aliases":[]}',
        "manifest/root/_url_paths.json": json.dumps({"manifest_schema": 1, "root_url": ROOT_URL,
            "updated_at": "2026-12-15T18:00:00+08:00", "entries": entries, "moved_from": moved}).encode(),
    }
    if current:
        files["manifest/root/_deprecated.json"] = json.dumps({"deprecated": [{
            "path": r"C:\crawl\Docs Mirror\root\deprecated.md", "url": URLS["deprecated"],
        }]}).encode()
        paths["root/deprecated.md"] = (URLS["deprecated"], "# Deprecated\n\nRetired body.", "")
    for path, (url, body, extra) in paths.items():
        files[path] = _page(path, url, body, extra)
    for relative, data in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    if current:
        (root / "root/move.md").unlink(missing_ok=True)


def test_cross_repo_manifest_sync_review_and_verify(tmp_path: Path, capfd) -> None:
    vault, source = tmp_path / "vault", tmp_path / "Docs Mirror"
    vault.mkdir()
    source.mkdir()
    _snapshot(source, current=False)
    base = ["raw", "sync", "--root", str(vault), "--source", str(source), "--target", TARGET,
            "--profile", "manifest"]
    assert main([*base, "--dry-run"]) == 0
    first = json.loads(capfd.readouterr().out)
    assert "plan_hash" in first, first
    assert main([*base, "--apply", first["plan_hash"]]) == 0
    capfd.readouterr()

    page = vault / "wiki/review.md"
    page.parent.mkdir(parents=True)
    paths = ["root/move.md", "root/body.md", "root/metadata.md", "root/deprecated.md"]
    sources = ", ".join(f"{TARGET}/{path}" for path in paths)
    refs = "\n".join(f"- [{path}]({TARGET}/{path})" for path in paths)
    page.write_text(f"---\nsources: [{sources}]\n---\n# Review\n\n## References\n{refs}\n", encoding="utf-8")

    _snapshot(source, current=True)
    inventory(tree(source, "."), source_root_name=source.name)
    suggestions_path, review_path = tmp_path / "rebind.json", tmp_path / "review-list.json"
    assert main([*base, "--dry-run", "--emit-rebind-suggestions", str(suggestions_path),
                 "--emit-review-list", str(review_path)]) == 2
    report = json.loads(capfd.readouterr().out)
    assert "changes" in report, report
    kinds = {row["change_kind"] for row in report["changes"]}
    assert {"moved_only", "body_changed", "metadata_only", "deprecated"} <= kinds
    suggestions = json.loads(suggestions_path.read_text(encoding="utf-8"))
    grouped_review = json.loads(review_path.read_text(encoding="utf-8"))
    assert any(row["path"] == "root/move.md" and row["to"] == "root/new-move.md" for row in suggestions)
    assert any(row["content_review_required"] for row in grouped_review["body_changed"])

    rebind = tmp_path / "approved.json"
    rebind.write_text(json.dumps(suggestions), encoding="utf-8")
    assert main([*base, "--rebind", str(rebind), "--dry-run"]) == 0
    plan = json.loads(capfd.readouterr().out)
    assert main([*base, "--rebind", str(rebind), "--apply", plan["plan_hash"]]) == 0
    applied = json.loads(capfd.readouterr().out)
    assert applied["ok"]
    assert main(["raw", "verify", "--root", str(vault)]) == 0
    assert json.loads(capfd.readouterr().out)["ok"]
