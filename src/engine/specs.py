"""Compare spec source trees with their isolated Vault destinations."""
from pathlib import Path
import re
import hashlib


from common.privacy import Privacy, io_path
from common.privacy_policy import LocatorError, normalize_vault_relative
from engine.files import EngineError, digest, read, scan
from engine.markdown import Page, _FENCE, parse, render
from engine.mutations import Batch, component

SHARED = "wiki/entities/shared-specs"
_PLACEHOLDER = re.compile(
    r"(?:to fill|to be filled(?:\s+(?:in|out|later|here|by\s+the\s+team))?|"
    r"to be\s+(?:added|determined|defined|written|documented|completed)|"
    r"todo(?:\s*[:：\-]\s*(?:to fill|fill(?:\s+(?:in|out|this|here))?|tbd|tba|placeholder|add\s+\S.*))?|"
    r"tbd|tba|wip|placeholder|coming soon|none|n/a|empty|"
    r"待补充|待填写|待完善|待定|占位(?:符)?|暂无(?:内容)?)",
    re.IGNORECASE,
)


def plan_spec_page(
    root: Path, target_path: str, content: str, *, preserve_unknown_frontmatter: bool = True,
    remove_frontmatter_keys: tuple[str, ...] = (),
) -> Batch:
    if not isinstance(target_path, str):
        raise EngineError("invalid_spec_request")
    try:
        normalized = normalize_vault_relative(target_path)
    except (LocatorError, TypeError) as exc:
        raise EngineError("invalid_spec_request") from exc
    if normalized != target_path:
        raise EngineError("invalid_spec_request")
    path = Privacy.path(root, normalized).relative_to(root).as_posix()
    relative = path.removeprefix(SHARED + "/")
    parts = relative.split("/")
    canonical = (len(parts) >= 4 and parts[1] == "specs"
                 and parts[2] in {"common", "scenarios"} and parts[-1].lower().endswith(".md"))
    flat = ((len(parts) == 1 and parts[0].lower().endswith(".md"))
            or (len(parts) >= 3 and parts[0] == "specs" and parts[1] in {"common", "scenarios"}
                and parts[-1].lower().endswith(".md")))
    if not path.startswith(SHARED + "/") or not (canonical or flat):
        raise EngineError("invalid_spec_request")
    if type(preserve_unknown_frontmatter) is not bool or any(not isinstance(key, str) for key in remove_frontmatter_keys):
        raise EngineError("invalid_spec_request")
    incoming = parse(content)
    before = read(Privacy.path(root, path))
    metadata = dict(incoming.metadata)
    if before is not None and preserve_unknown_frontmatter:
        previous = parse(before.decode("utf-8"))
        metadata = {**previous.metadata, **metadata}
    for key in remove_frontmatter_keys:
        metadata.pop(key, None)
    data = render(metadata, incoming.body)
    batch = Batch(read_set={path: digest(before)}, results=["committed"])
    if before != data:
        batch.changes[path] = data
    return batch


def export_specs(
    root: Path, *, mode: str = "shared", project: str = "", target_path: str | None = None,
    scope: str | None = None, output_root: Path | None = None,
) -> dict[str, object]:
    base = SHARED if mode == "shared" else f"wiki/projects/{component(project)}/specs" if mode == "sync" and project else None
    if base is None:
        raise EngineError("invalid_spec_mode")
    if target_path is not None:
        if not isinstance(target_path, str):
            raise EngineError("invalid_spec_request")
        try:
            normalized_target = normalize_vault_relative(target_path)
        except (LocatorError, TypeError) as exc:
            raise EngineError("invalid_spec_request") from exc
        if (normalized_target != target_path or not normalized_target.startswith(base + "/")
                or not normalized_target.lower().endswith(".md")):
            raise EngineError("invalid_spec_request")
        target_path = normalized_target
    files = {}
    target_inner = target_path.removeprefix(base + "/") if target_path else None
    target_parent = Path(target_inner).parent if target_inner else None
    target_stem = Path(target_inner).stem if target_inner else None
    for source in scan(root, base, "*"):
        relative = source.relative_to(root).as_posix()
        inner = relative.removeprefix(base + "/")
        sidecar = (target_inner is not None and Path(inner).parent == target_parent
                   and Path(inner).stem == target_stem)
        if target_path is not None and relative != target_path and not sidecar:
            continue
        if scope is not None and not inner.startswith(scope.rstrip("/") + "/"):
            continue
        files[inner] = io_path(source).read_bytes()
    if target_path is not None and target_path.removeprefix(base + "/") not in files:
        raise EngineError("content_not_found")
    if output_root is None:
        if target_path is None:
            raise EngineError("invalid_spec_request")
        total = sum(len(data) for data in files.values())
        if total > 64_000:
            raise EngineError("spec_export_too_large")
        page_inner = target_path.removeprefix(base + "/")
        page_data = files[page_inner]
        try:
            content = page_data.decode("utf-8-sig")
            sidecars = {path: data.decode("utf-8-sig") for path, data in files.items() if path != page_inner}
        except UnicodeDecodeError as exc:
            raise EngineError("invalid_spec_encoding") from exc
        return {"ok": True, "target_path": target_path, "content": content,
                "sidecars": sidecars}
    destination = output_root.expanduser()
    if not destination.is_absolute():
        raise EngineError("invalid_output_path")
    try:
        resolved, vault = io_path(destination).resolve(), io_path(root).resolve()
        vault_lexical = root.expanduser().absolute()
    except (OSError, RuntimeError) as exc:
        raise EngineError("invalid_output_path") from exc
    if any(path == base_path or path.is_relative_to(base_path)
           for path in (destination, resolved) for base_path in (vault, vault_lexical)):
        raise EngineError("invalid_output_path")
    for path in (destination, *destination.parents):
        try:
            Privacy.check_link(io_path(path).lstat())
        except FileNotFoundError:
            continue
        except LocatorError as exc:
            raise EngineError("invalid_output_path") from exc
    try:
        io_path(destination).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise EngineError("invalid_output_path") from exc
    exported = []
    for relative, data in sorted(files.items()):
        target = destination / relative
        current = destination
        for part in Path(relative).parts[:-1]:
            current /= part
            try:
                info = io_path(current).lstat()
            except FileNotFoundError:
                info = None
            if info is not None:
                try:
                    Privacy.check_link(info)
                except LocatorError as exc:
                    raise EngineError("invalid_output_path") from exc
                if not io_path(current).is_dir():
                    raise EngineError("invalid_output_path")
            else:
                io_path(current).mkdir()
        try:
            target_info = io_path(target).lstat()
        except FileNotFoundError:
            target_info = None
        if target_info is not None:
            try:
                Privacy.check_link(target_info)
            except LocatorError as exc:
                raise EngineError("invalid_output_path") from exc
        try:
            io_path(target).write_bytes(data)
        except OSError as exc:
            raise EngineError("invalid_output_path") from exc
        exported.append({"path": relative, "sha256": hashlib.sha256(data).hexdigest()})
    return {"ok": True, "files": exported}
_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+.+?[ \t]*#*[ \t]*$")
_RULE = re.compile(r"^ {0,3}(?:[-*_][ \t]*){3,}$")
_LIST = re.compile(r"^(?:[-+*][ \t]+|\d+[.)][ \t]+)(?:\[[ xX]\][ \t]+)?")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")


def _placeholder_line(line: str) -> bool:
    line = re.sub(r"^\s*>\s*", "", line).lstrip()
    line = _LIST.sub("", line)
    line = line.strip()
    while len(line) >= 2 and line[0] in "*_`" and line[-1] == line[0]:
        line = line[1:-1].strip()
    line = re.sub(r"[.!:：。！…]+$", "", line).strip()
    return bool(_PLACEHOLDER.fullmatch(line))


def is_placeholder_spec(page: Page) -> bool:
    if page.facts:
        return False
    outside: list[str] = []
    fence = ""
    code_lines: list[str] = []
    for line in page.body.splitlines():
        marker = _FENCE.fullmatch(line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                if any(item.strip() and not _placeholder_line(item.strip()) for item in code_lines):
                    return False
                code_lines.clear()
                fence = ""
            else:
                code_lines.append(line)
        elif marker:
            fence = marker[1]
            code_lines = []
        else:
            outside.append(line)
    if fence and any(item.strip() and not _placeholder_line(item.strip()) for item in code_lines):
        return False

    text = re.sub(r"<!--[\s\S]*?-->", "", "\n".join(outside))
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        if index + 1 < len(lines) and "|" in lines[index] and _TABLE_RULE.fullmatch(lines[index + 1]):
            index += 2
            while index < len(lines) and "|" in lines[index]:
                cells = [cell.strip() for cell in lines[index].strip().strip("|").split("|")]
                if any(cell and cell.strip("-: ") and not _placeholder_line(cell) for cell in cells):
                    return False
                index += 1
            continue
        line = lines[index].strip()
        if line and not _RULE.fullmatch(lines[index]) and not _HEADING.fullmatch(lines[index]):
            if not _placeholder_line(line):
                return False
        index += 1
    return True


def plan_specs(
    root: Path,
    source_root: Path,
    *,
    mode: str,
    project: str = "",
    exclude_paths: tuple[str, ...] = (),
    skip_placeholders: bool = False,
) -> Batch:
    if mode == "sync":
        destination = f"wiki/projects/{component(project)}/specs"
    elif mode == "shared":
        destination = SHARED
    else:
        raise EngineError("invalid_spec_mode")
    Privacy.path(Path(source_root.anchor), source_root.relative_to(source_root.anchor).as_posix(),
                 check_sensitive=False)
    if not io_path(source_root).is_dir():
        raise EngineError("spec_source_missing")
    batch = Batch()
    wanted: set[str] = set()
    skipped_sources: set[str] = set()
    shared_prefixes: set[str] = set()
    excluded = tuple(
        Privacy.path(source_root, path.rstrip("/\\")).relative_to(source_root).as_posix()
        for path in exclude_paths
    )

    def skip(path: str) -> bool:
        return any(path == item or path.startswith(item + "/") for item in excluded)

    for source in scan(source_root, ".", "*"):
        path = source.relative_to(source_root).as_posix()
        if skip(path):
            continue
        script = False
        if mode == "shared":
            parts = path.split("/")
            if parts[0] in {"specs", "scripts"}:
                category = parts[0]
                prefix = category
            elif len(parts) >= 3 and parts[1] in {"specs", "scripts"}:
                category = parts[1]
                prefix = "/".join(parts[:2])
            else:
                continue
            script = category == "scripts"
        elif not path.endswith(".md"):
            continue
        data = io_path(source).read_bytes()
        if script:
            if data.startswith(b"\xef\xbb\xbf"):
                raise EngineError("invalid_spec_encoding")
            data = data.decode().replace("\r\n", "\n").replace("\r", "\n").encode()
            if len(data) > 200_000:
                raise EngineError("spec_script_too_large")
        elif mode == "shared" and not path.lower().endswith(".md"):
            if data.startswith(b"\xef\xbb\xbf"):
                raise EngineError("invalid_spec_encoding")
            try:
                data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise EngineError("invalid_spec_encoding") from exc
            if len(data) > 200_000:
                raise EngineError("spec_sidecar_too_large")
        else:
            if data.startswith(b"\xef\xbb\xbf"):
                raise EngineError("invalid_spec_encoding")
            page = parse(data.decode("utf-8"))
            if skip_placeholders and is_placeholder_spec(page):
                skipped_sources.add(path)
                batch.skipped_placeholders.append(f"{destination}/{path}")
                continue
        if mode == "shared":
            shared_prefixes.add(prefix)
        wanted.add(path)
        target = f"{destination}/{path}"
        before = read(Privacy.path(root, target))
        batch.read_set[target] = digest(before)
        if before != data:
            batch.changes[target] = data
    for existing in scan(root, destination, "*"):
        relative = existing.relative_to(root).as_posix()
        path = relative.removeprefix(destination + "/")
        if path in wanted or path in skipped_sources or skip(path):
            continue
        covered_prefix = next((item for item in shared_prefixes if path.startswith(item + "/")), None)
        shared_path = covered_prefix is not None and (
            covered_prefix.rsplit("/", 1)[-1] == "scripts" or path.endswith(".md")
        )
        manages_specs = any(item == "specs" or item.endswith("/specs") for item in shared_prefixes)
        legacy_page = mode == "shared" and manages_specs and "/" not in path and path.endswith(".md")
        if shared_path or legacy_page or (mode == "sync" and path.endswith(".md")):
            batch.read_set[relative] = digest(io_path(Privacy.path(root, relative)).read_bytes())
            batch.changes[relative] = None
    batch.skipped_placeholders.sort()
    batch.results.append("committed" if batch.changes else "noop")
    return batch

