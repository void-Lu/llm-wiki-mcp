"""Parse persisted Markdown identities and render page and Fact updates."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import yaml

from common.content_redaction import redact_for_index

PAGE_ID = re.compile(r"P-[0-9]{3,}")
FACT_ID = re.compile(r"M-[0-9]{3,}")
_HEADING = re.compile(r" {0,3}(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE = re.compile(r" {0,3}(\x60{3,}|~{3,})(.*)")
_FACT = re.compile(r"(?m)^ {0,3}<!-- fact:(M-[0-9]{3,})\s+((?:(?!<!--)[\s\S])*?)\s*-->[ \t]*(?:\n|$)")


@dataclass(frozen=True)
class Fact:
    short_id: str
    data: dict[str, str]
    start: int
    end: int

    @property
    def status(self) -> str:
        return self.data.get("status", "active")

    def visible(self, now: datetime) -> bool:
        until = self.data.get("valid_until")
        return self.status == "active" and (not until or timestamp(until) > now)


def timestamp(value: str | date) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if not isinstance(value, str):
        raise ValueError("invalid_timestamp")
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def _validate_metadata(metadata: dict[str, Any]) -> None:
    if "description" in metadata and not isinstance(metadata["description"], str):
        raise ValueError("invalid_frontmatter")
    if "updated" in metadata or "updated_at" in metadata:
        timestamp(metadata["updated"] if "updated" in metadata else metadata["updated_at"])
    status = metadata.get("status", "active")
    # Existing project pages use workflow statuses such as accepted/resolved.
    if not isinstance(status, str):
        raise ValueError("invalid_frontmatter")
    if "superseded_by" in metadata and (not isinstance(metadata["superseded_by"], str)
                                         or not metadata["superseded_by"].strip()):
        raise ValueError("invalid_frontmatter")
    tier = metadata.get("tier", "fact")
    if not isinstance(tier, str) or tier not in {"model", "observation", "fact"}:
        raise ValueError("invalid_frontmatter")
    for key in ("supersedes", "contradicts", "extends"):
        value = metadata.get(key, [])
        if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) or not item.strip() for item in value):
            raise ValueError("invalid_frontmatter")


@dataclass(frozen=True)
class Section:
    title: str
    level: int
    start: int
    end: int


@dataclass(frozen=True)
class Page:
    metadata: dict[str, Any]
    body: str
    sections: tuple[Section, ...]
    facts: tuple[Fact, ...]

    @property
    def page_id(self) -> str | None:
        identifier = self.metadata.get("id")
        if isinstance(identifier, str) and PAGE_ID.fullmatch(identifier):
            return identifier
        return None

    def visible_body(self) -> str:
        body = self.body
        for fact in reversed(self.facts):
            body = body[:fact.start] + body[fact.end:]
        # Malformed anchors carry no Fact evidence.
        return re.sub(r"<!--\s*fact:.*?(?:-->|\Z)", "", body, flags=re.S)

    def passages(self) -> list[tuple[str, str]]:
        # Redact the whole body before splitting, including text crossing headings.
        safe = redact_for_index(self.visible_body()).text
        headings = sections(safe)
        return [
            (title, chunk)
            for title, start, end in [
                ("", 0, headings[0].start if headings else len(safe)),
                *((section.title, section.start, headings[i + 1].start if i + 1 < len(headings) else len(safe))
                  for i, section in enumerate(headings)),
            ]
            for chunk in _chunks(safe[start:end])
        ]


def _chunks(body: str) -> list[str]:
    chunks = []
    remaining = body.strip()
    while remaining:
        if len(remaining) <= 2400:
            chunks.append(remaining)
            break
        cut = max(remaining.rfind("\n", 1200, 2400), remaining.rfind(" ", 1200, 2400))
        cut = cut if cut > 0 else 2400
        chunks.append(remaining[:cut].strip())
        remaining = remaining[cut:].lstrip()
    return chunks


def structural_text(body: str) -> str:
    """Mask fenced code while preserving character offsets."""
    fence = ""
    lines = []
    for line in body.splitlines(keepends=True):
        marker = _FENCE.fullmatch(line.rstrip("\r\n"))
        if fence:
            lines.append(re.sub(r"[^\r\n]", " ", line))
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = ""
        elif marker:
            fence = marker[1]
            lines.append(re.sub(r"[^\r\n]", " ", line))
        else:
            lines.append(line)
    return "".join(lines)


def sections(body: str) -> tuple[Section, ...]:
    headings = []
    offset = 0
    structure = re.sub(r"<!--[\s\S]*?-->", lambda match: re.sub(r"[^\n]", " ", match[0]), structural_text(body))
    for line in structure.splitlines(keepends=True):
        if match := _HEADING.fullmatch(line.rstrip("\r\n")):
            headings.append((match[2], len(match[1]), offset))
        offset += len(line)
    return tuple(
        Section(title, level, start, next((pos for _, depth, pos in headings[i + 1:] if depth <= level), len(body)))
        for i, (title, level, start) in enumerate(headings)
    )


def parse(text: str, *, strict_frontmatter: bool = True) -> Page:
    body = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    metadata: dict[str, Any] = {}
    if frontmatter := re.match(r"\A---[ \t]*\n(.*?)^---[ \t]*\n?", body, re.M | re.S):
        try:
            decoded = yaml.safe_load(frontmatter[1])
            if decoded is not None:
                if not isinstance(decoded, dict) or any(not isinstance(key, str) for key in decoded):
                    raise ValueError("invalid_frontmatter")
                metadata = decoded
                _validate_metadata(metadata)
            body = body[frontmatter.end():]
        except (ValueError, yaml.YAMLError):
            if strict_frontmatter:
                raise
            metadata = {}
    headings = sections(body)
    structure = structural_text(body)
    facts = []
    for section in headings:
        if section.title != "Facts" or section.level != 2:
            continue
        for match in _FACT.finditer(structure, section.start, section.end):
            try:
                data = yaml.safe_load(match[2])
                if (not isinstance(data, dict)
                        or any(not isinstance(k, str) or not isinstance(v, str) for k, v in data.items())
                        or not all(data.get(key) for key in ("entity", "fact_key", "value"))
                        or data.get("status", "active") not in {"active", "superseded", "deprecated"}):
                    continue
                if data.get("valid_until"):
                    timestamp(data["valid_until"])
            except (ValueError, yaml.YAMLError):
                continue
            facts.append(Fact(match[1], data, match.start(), match.end()))
    if len({fact.short_id for fact in facts}) != len(facts):
        raise ValueError("duplicate_fact_id")
    return Page(metadata, body, headings, tuple(facts))


def render(metadata: dict[str, Any], body: str) -> bytes:
    title = metadata.get("title")
    if isinstance(title, str) and title.strip():
        lines = body.splitlines(keepends=True)
        index = 0
        while index < len(lines) and not lines[index].strip():
            index += 1
        if index < len(lines):
            first = lines[index].rstrip("\r\n")
            if (heading := _HEADING.fullmatch(first)) and len(heading[1]) == 1:
                body = "".join(lines[index + 1:])
        body = f"# {title.strip().splitlines()[0]}\n\n{body.lstrip()}"
    header = yaml.safe_dump(metadata, allow_unicode=True, sort_keys=False)
    return f"---\n{header}---\n{body.rstrip()}\n".encode()


def render_fact(short_id: str, data: dict[str, str]) -> str:
    import json
    payload = json.dumps(data, ensure_ascii=False).replace("--", r"\u002d\u002d")
    return f"<!-- fact:{short_id} {payload} -->\n"


def add_fact(page: Page, short_id: str, data: dict[str, str]) -> bytes:
    anchor = render_fact(short_id, data)
    for section in page.sections:
        if section.level == 2 and section.title == "Facts":
            body = page.body[:section.end].rstrip() + "\n" + anchor + "\n" + page.body[section.end:]
            return render(page.metadata, body)
    return render(page.metadata, page.body.rstrip() + "\n\n## Facts\n\n" + anchor)

