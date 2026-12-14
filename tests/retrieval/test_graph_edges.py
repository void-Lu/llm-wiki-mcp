from types import SimpleNamespace

from retrieval.graph_edges import PageLink, resolve_wikilink
from engine.markdown import parse


def test_resolve_wikilink_accepts_short_page_ids() -> None:
    candidate = SimpleNamespace(frontmatter={"id": "P-1"})

    assert resolve_wikilink(PageLink("supersedes", "P-1"), {"wiki/global/target.md": candidate}, {}) == (
        "wiki/global/target.md"
    )
    assert parse("---\nid: P-1\n---\n\n# Short ID\n").page_id == "P-1"
