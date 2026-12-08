# Runtime and Build Provenance

Runtime provenance reports the package version separately from the source revision and dirty-build state. The installed wheel's metadata is authoritative for package version; revision and dirty values come from the build backend. A package version must never be presented as a Git revision.

`wiki_list(include_status=true)` may expose the current runtime identity with other status fields. The status call does not run Git, access the network, or read source files. `pyproject.toml` is the package-version source; the five plugin manifests and wheel filenames use that version during assembly.

Anchors: `src/runtime/runtime_provenance.py`, `build_backend.py`, `tests/test_build_backend.py`, `tests/test_wiki_plugins.py`.
