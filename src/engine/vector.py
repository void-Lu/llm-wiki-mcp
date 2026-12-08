"""Optional offline embeddings for redacted passage projections."""
from __future__ import annotations

import json
import sqlite3
import struct
from collections.abc import Callable, Sequence
from math import isfinite
from typing import Any

from engine.files import EngineError
from retrieval.vector_provider import LocalBgeM3Provider, VectorProvider
from runtime.runtime_config import EmbeddingSettings


class Embeddings:
    def __init__(self, settings: EmbeddingSettings, provider: VectorProvider | None = None) -> None:
        self.settings = settings
        if provider is None:
            if settings.model_path is None:
                raise EngineError("model_missing")
            provider = LocalBgeM3Provider(
                settings.model_path, device=settings.device, batch_size=settings.batch_size,
                max_sequence_length=settings.max_sequence_length,
            )
        self.provider = provider

    def signature(self) -> str:
        return json.dumps(self.provider.identity().to_public_dict(), sort_keys=True)

    def refresh(self, conn: sqlite3.Connection, signature: str, old_signature: str | None) -> None:
        if signature != old_signature:
            conn.execute("DELETE FROM vectors")
        owner = "AND b.archive_id=p.archive_id" if _archive(conn) else ""
        lower = ("", "", -1)
        while rows := conn.execute(f"""
            SELECT p.archive_id,p.page_path,p.ordinal,p.heading,p.body,b.title
            FROM passages p JOIN passages_fts x USING(archive_id,page_path,ordinal)
            JOIN pages b ON b.page_path=p.page_path {owner}
            WHERE NOT EXISTS (SELECT 1 FROM vectors v
                              WHERE v.archive_id=p.archive_id AND v.page_path=p.page_path AND v.ordinal=p.ordinal)
                AND (p.archive_id,p.page_path,p.ordinal) > (?,?,?)
            ORDER BY p.archive_id,p.page_path,p.ordinal LIMIT ?
        """, (*lower, self.settings.batch_size)).fetchall():
            encoded = self.provider.embed_documents([f"{row[5]}\n{row[3]}\n{row[4]}" for row in rows])
            conn.executemany("INSERT INTO vectors VALUES(?,?,?,?)", (
                (*row[:3], self._pack(values)) for row, values in zip(rows, encoded, strict=True)
            ))
            lower = rows[-1][:3]

    def search(
        self, conn: sqlite3.Connection, query: str, rows: sqlite3.Cursor, check: Callable[[], None],
    ) -> list[dict[str, Any]]:
        try:
            check()
            signature = conn.execute("SELECT val FROM meta_state WHERE key='vector_signature'").fetchone()
            if signature is None or signature[0] != self.signature():
                return []
            check()
            vector = self.provider.embed_query(query)
            self._pack(vector)
            check()
            ranked: list[tuple[float, dict[str, Any]]] = []
            for row in rows:
                check()
                hit = dict(row)
                values = struct.unpack(f"<{len(vector)}f", hit.pop("embedding"))
                score = sum(left * right for left, right in zip(vector, values, strict=True))
                if score >= self.settings.min_vector_score:
                    ranked.append((score, hit))
            ranked.sort(key=lambda pair: (-pair[0], pair[1]["path"], pair[1]["ordinal"]))
            return [{**hit, "vector_score": score} for score, hit in ranked[:self.settings.candidate_limit]]
        finally:
            rows.close()

    def _pack(self, values: Sequence[float]) -> bytes:
        if len(values) != self.provider.identity().dimensions or any(not isfinite(value) for value in values):
            raise EngineError("invalid_embedding")
        return struct.pack(f"<{len(values)}f", *values)


def _archive(conn: sqlite3.Connection) -> bool:
    return any(row[1] == "archive_id" for row in conn.execute("PRAGMA table_info(pages)"))

