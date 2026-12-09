"""Compare spec source trees with their isolated Vault destinations."""
from pathlib import Path
import re

from common.privacy import Privacy, io_path
from engine.files import EngineError, digest, read, scan
from engine.markdown import Page, _FENCE, parse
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
    if not source_root.is_dir():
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
            if not script and not path.endswith(".md"):
                continue
        elif not path.endswith(".md"):
            continue
        data = io_path(source).read_bytes()
        if data.startswith(b"\xef\xbb\xbf"):
            raise EngineError("invalid_spec_encoding")
        if script:
            data = data.decode().replace("\r\n", "\n").replace("\r", "\n").encode()
            if len(data) > 200_000:
                raise EngineError("spec_script_too_large")
        else:
            page = parse(data.decode())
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

