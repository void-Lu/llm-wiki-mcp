"""Read a complete local crawler export. Manifest paths are never opened."""

from typing import Any
from hashlib import sha256
import json
from urllib.parse import urlparse

import yaml

from engine.files import EngineError, digest


def require(value: object) -> None:
    if not value:
        raise EngineError("incomplete_snapshot")


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def _is_valid_http_url(value: object) -> bool:
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        return False
    try:
        parsed = urlparse(value)
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _is_positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _split_manifest_path(raw_path: str) -> tuple[str, ...]:
    require(raw_path and raw_path == raw_path.strip() and "\x00" not in raw_path)
    normalized = raw_path.replace("\\", "/").lstrip("/")
    parts = tuple(normalized.split("/"))
    require(all(part and part not in {".", ".."} for part in parts))
    return parts


def _safe_posix_path(raw_path: str, folder: str) -> tuple[str, ...]:
    require(
        raw_path and raw_path == raw_path.strip() and "\x00" not in raw_path
        and not raw_path.startswith("/") and "\\" not in raw_path
        and not (len(raw_path) >= 2 and raw_path[0].isalpha() and raw_path[1] == ":")
    )
    parts = tuple(raw_path.split("/"))
    require(parts[0] == folder and all(part and part not in {".", ".."} for part in parts))
    return parts


def body_sha256(data: bytes) -> str:
    text = data.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    body = text
    if text.startswith("---\n"):
        _, separator, rest = text[4:].partition("\n---\n")
        if separator:
            body = rest
        elif text.endswith("\n---"):
            body = ""
    return sha256(body.strip().encode("utf-8")).hexdigest()


def inventory(
    files: dict[str, bytes], *, source_root_name: str = ""
) -> tuple[dict[str, str], dict[str, int], dict[str, str]]:
    try:
        return _inventory(files, source_root_name)
    except EngineError:
        raise
    except (KeyError, IndexError, TypeError, ValueError, UnicodeError, yaml.YAMLError) as exc:
        raise EngineError("incomplete_snapshot") from exc


def _inventory(
    files: dict[str, bytes],
    source_root_name: str,
) -> tuple[dict[str, str], dict[str, int], dict[str, str]]:
    manifests: dict[str, dict[str, Any]] = {}
    retired: dict[str, set[str]] = {}
    legacy: dict[str, str] = {}
    for name, data in files.items():
        if not name.startswith("manifest/"):
            continue
        parts_name = name.split("/")
        require(len(parts_name) == 3 and parts_name[1] and parts_name[2])
        _, folder, filename = parts_name
        obj = json.loads(data, object_pairs_hook=_unique)
        require(isinstance(obj, dict))
        if filename == "_deprecated.json":
            require(isinstance(obj["deprecated"], list))
            for item in obj["deprecated"]:
                require(isinstance(item, dict) and isinstance(item.get("path"), str))
                require(_is_valid_http_url(item.get("url")))
                parts = _split_manifest_path(item["path"])
                parent = "_deprecated_archive" if item.get("archived") else source_root_name
                positions = [
                    i for i in range(1, len(parts) - 1)
                    if parts[i - 1] == parent and parts[i] == folder
                ]
                require(len(positions) == 1)
                pos = positions[0]
                rel = "/".join(parts[pos - int(bool(item.get("archived"))) :])
                retired.setdefault(rel, set()).add(item["url"])
        elif filename == "_path_aliases.json":
            require(
                isinstance(obj["aliases"], list)
                and all(
                    isinstance(x, dict) and x["source_file"] for x in obj["aliases"]
                )
            )
        elif filename == "_url_paths.json":
            require(type(obj.get("manifest_schema")) is int and obj["manifest_schema"] == 1)
            require(_is_valid_http_url(obj.get("root_url")))
            require(isinstance(obj.get("entries"), dict))
            entry_paths: set[str] = set()
            for url, entry in obj["entries"].items():
                require(_is_valid_http_url(url) and isinstance(entry, dict))
                require(isinstance(entry.get("path"), str))
                _safe_posix_path(entry["path"], folder)
                require(entry["path"] not in entry_paths)
                entry_paths.add(entry["path"])
                body_hash = entry.get("body_sha256")
                require(body_hash is None or (isinstance(body_hash, str) and len(body_hash) == 64
                        and all(ch.lower() in "0123456789abcdef" for ch in body_hash)))
            moved = obj.get("moved_from", {})
            require(isinstance(moved, dict))
            for destination, previous in moved.items():
                require(isinstance(destination, str) and isinstance(previous, str))
                _safe_posix_path(destination, folder)
                _safe_posix_path(previous, folder)
        elif filename == "_manifest.json":
            stats = obj.get("stats")
            require(isinstance(stats, dict))
            summary = stats.get("change_summary")
            if summary is not None:
                require(isinstance(summary, dict))
                for stat_name in ("added", "body_changed", "metadata_only", "moved", "deprecated", "failed"):
                    if stat_name in summary:
                        require(type(summary[stat_name]) is int and summary[stat_name] >= 0)
                for list_name in ("added_urls", "body_changed_urls", "metadata_only_urls", "moved_urls", "deprecated_urls"):
                    if list_name in summary:
                        require(isinstance(summary[list_name], list)
                                and all(_is_valid_http_url(url) for url in summary[list_name]))
            moved = stats.get("moved_from", {})
            require(isinstance(moved, dict))
            for destination, previous in moved.items():
                require(isinstance(destination, str) and isinstance(previous, str))
                _safe_posix_path(destination, folder)
                _safe_posix_path(previous, folder)
        else:
            require(filename == "_toc_manifest.json")
        manifests.setdefault(folder, {})[filename] = obj
        legacy[name] = "manifest"

    roots: dict[str, int] = {}
    remaining: dict[str, set[str]] = {}
    for folder, pair in manifests.items():
        toc, report = pair["_toc_manifest.json"], pair["_manifest.json"]
        root, depth, tree = toc["root_url"], toc["max_depth"], toc["tree"]
        require(type(toc["manifest_schema"]) is int and toc["manifest_schema"] == 1)
        for manifest in (toc, report):
            if "manifest_schema" in manifest:
                require(type(manifest["manifest_schema"]) is int and manifest["manifest_schema"] == 1)
            if "crawler_version" in manifest:
                require(_is_positive_int(manifest["crawler_version"]))
        if "crawler_version" in toc and "crawler_version" in report:
            require(toc["crawler_version"] == report["crawler_version"])
        require(
            _is_valid_http_url(root)
            and root == report["root_url"]
            and root not in roots
            and isinstance(tree, dict)
            and root in tree
        )
        if "_url_paths.json" in pair:
            path_manifest = pair["_url_paths.json"]
            require(path_manifest["root_url"] == root)
            for url, entry in path_manifest["entries"].items():
                require(url in tree and entry["path"] in files)
        require(type(depth) is int and depth > 0 and depth == report["max_depth"])
        require(len(tree) == toc["total_pages"] == report["toc_pages"])
        stats, check = report["stats"], toc["update_check"]
        require(
            stats["total_failed"] == 0 and stats["failed_urls"] == stats["errors"] == []
        )
        require(
            check["errors"] == check["changed_urls"] == [] and check["scope"] == "none"
        )
        require(
            stats["queued_pages"]
            == stats["total_crawled"]
            == len(stats["successful_urls"])
        )
        require(set(stats["successful_urls"]) <= tree.keys())
        for url, node in tree.items():
            require(_is_valid_http_url(url) and 0 <= node["depth"] <= depth)
            require(
                isinstance(node["children"], list)
                and set(node["children"]) <= tree.keys()
            )
        roots[root] = depth
        remaining[folder] = set(tree)

    active = {}
    for name, data in files.items():
        if name in legacy:
            continue
        require(name.lower().endswith(".md"))
        text = data.decode("utf-8-sig").replace("\r\n", "\n")
        header, sep, body = text[4:].partition("\n---\n")
        require(text.startswith("---\n") and sep and body.strip())
        metadata = yaml.safe_load(header)
        require(isinstance(metadata, dict) and isinstance(metadata.get("source"), str))
        url = metadata["source"]
        folder = name.split("/")[0]
        if (
            folder in manifests
            and url in manifests[folder]["_toc_manifest.json"]["tree"]
        ):
            require(url in remaining[folder])
            remaining[folder].remove(url)
            active[name] = str(
                digest(
                    (
                        manifests[folder]["_manifest.json"]["root_url"] + "\n" + url
                    ).encode()
                )
            )
        else:
            require(url in retired.get(name, set()))
            legacy[name] = "deprecated"
    require(active and not any(remaining.values()))
    return active, roots, legacy


def change_metadata(files: dict[str, bytes]) -> tuple[dict[str, str], dict[str, str]]:
    moved: dict[str, str] = {}
    bodies: dict[str, str] = {}
    for name, data in files.items():
        if not name.lower().endswith(".md"):
            continue
        bodies[name] = body_sha256(data)
    for folder in {name.split("/")[1] for name in files if name.startswith("manifest/") and len(name.split("/")) == 3}:
        prefix = f"manifest/{folder}/"
        metadata: dict[str, Any] = {}
        for filename in ("_manifest.json", "_url_paths.json"):
            raw = files.get(prefix + filename)
            if raw:
                parsed = json.loads(raw)
                require(isinstance(parsed, dict))
                metadata[filename] = parsed
        report_moved = metadata.get("_manifest.json", {}).get("stats", {}).get("moved_from", {})
        path_map = metadata.get("_url_paths.json", {})
        if isinstance(report_moved, dict):
            moved.update({key: value for key, value in report_moved.items()
                          if isinstance(key, str) and isinstance(value, str)})
        if isinstance(path_map, dict):
            rows = path_map.get("moved_from", {})
            if isinstance(rows, dict):
                moved.update({key: value for key, value in rows.items()
                              if isinstance(key, str) and isinstance(value, str)})
            entries = path_map.get("entries", {})
            if isinstance(entries, dict):
                for entry in entries.values():
                    if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                        body_hash = entry.get("body_sha256")
                        if isinstance(body_hash, str) and len(body_hash) == 64:
                            bodies[entry["path"]] = body_hash.lower()
    aliases = {name.split("/")[1] for name in files
               if name.startswith("manifest/") and len(name.split("/")) == 3}
    require(all(path.split("/", 1)[0] in aliases and old.split("/", 1)[0] in aliases
                for path, old in moved.items()))
    return moved, bodies
