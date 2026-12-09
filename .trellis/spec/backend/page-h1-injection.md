# Markdown Page Rendering

`engine.markdown.render` is the single renderer for page facts and content. A page has one canonical H1 from its title. The renderer removes a leading H1 from the supplied body before writing the canonical title; headings inside the body remain content. Parsing, rendering and Fact ID preservation share the same engine representation.

The v2 server validates content size and metadata before passing a request to the engine. A failed render or validation leaves source bytes unchanged. Existing pages without persistent IDs remain readable; IDs assigned by a successful update are stable thereafter.

Anchors: `src/engine/markdown.py`, `src/engine/mutations.py`, `tests/engine/test_core.py`.
