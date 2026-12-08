"""Compare spec source trees with their isolated Vault destinations."""
from pathlib import Path

from common.privacy import Privacy, io_path
from engine.files import EngineError, digest, read, scan
from engine.markdown import parse
from engine.mutations import Batch, component

SHARED = "wiki/entities/shared-specs"


def plan_specs(
    root: Path,
    source_root: Path,
    *,
    mode: str,
    project: str = "",
    exclude_paths: tuple[str, ...] = (),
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
            shared_prefixes.add(prefix)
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
            parse(data.decode())
        wanted.add(path)
        target = f"{destination}/{path}"
        before = read(Privacy.path(root, target))
        batch.read_set[target] = digest(before)
        if before != data:
            batch.changes[target] = data
    for existing in scan(root, destination, "*"):
        relative = existing.relative_to(root).as_posix()
        path = relative.removeprefix(destination + "/")
        if path in wanted or skip(path):
            continue
        covered_prefix = next((item for item in shared_prefixes if path.startswith(item + "/")), None)
        shared_path = covered_prefix is not None and (
            covered_prefix.rsplit("/", 1)[-1] == "scripts" or path.endswith(".md")
        )
        legacy_page = mode == "shared" and bool(shared_prefixes) and "/" not in path and path.endswith(".md")
        if shared_path or legacy_page or (mode == "sync" and path.endswith(".md")):
            batch.read_set[relative] = digest(io_path(Privacy.path(root, relative)).read_bytes())
            batch.changes[relative] = None
    batch.results.append("committed" if batch.changes else "noop")
    return batch

