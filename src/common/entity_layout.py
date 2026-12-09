"""Shared entity category layout rules."""
import re

DEFAULT_ENTITY_CATEGORIES = ("shared-specs", "systems", "tools", "vendors", "people")
ENTITY_CATEGORY_SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def is_entity_category_slug(value: object) -> bool:
    return isinstance(value, str) and ENTITY_CATEGORY_SLUG_RE.fullmatch(value) is not None
