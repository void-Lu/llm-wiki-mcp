# Optional Local Vector Retrieval

Vector support is optional. Default installation and lexical/graph retrieval do not load a model or make network calls. `vector build|update` and configured vector search use only an explicitly supplied local model. The wheel's core import must succeed when the vector dependency is absent.

Vector rows are rebuildable projections in the corresponding scope index. They contain normalized vectors and stable page/passage identity, not external model downloads or a replacement source of truth. Invalid dimensions, non-finite values and model identity changes fail closed.

The v2 `SearchEngine` owns query composition and `VectorProvider` owns local embedding. Retrieval quality is proven only by a current identity-matched reviewed dataset; repository fixtures are execution tests.

Anchors: `src/engine/vector.py`, `src/engine/search.py`, `src/retrieval/vector_provider.py`, `tests/engine/test_core.py`.
