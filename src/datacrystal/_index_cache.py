"""Index cache sidecar (ADR-005 / #12): persist the built in-memory indexes to a
watermark-stamped file beside the store so the first query after a restart loads
them instead of rebuilding from an O(corpus) scan.

The cache is rebuildable derived data and **never the source of truth** (invariant 11, ADR-005):
a watermark, format or class-marker mismatch, or corruption, is ignored and the index rebuilds.
It is written outside the commit transaction, by temp file and rename.
It is never synced, so a checksum in front tells the torn file a power loss can leave.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, cast

import msgspec

from datacrystal._durable import sync_path
from datacrystal._records import crc, decode_scalar_tree, encode_scalar_tree

# Bumped when admitting datetime/date keys: the codec now routes temporal leaves
# through the record ext codes (#106) rather than msgspec's default datetime
# handling, which lossily encoded a naive datetime as a bare str. A pre-#106
# sidecar (format 1) is silently ignored and the index rebuilds — never
# authoritative (invariant 11), so a format bump is just a one-time rebuild.
# Format 3 records the defaults filled into old records, which format 2 could not check.
_CACHE_FORMAT = 3

_CRC_BYTES = 4  # big-endian, in front of the document; a sidecar without it fails the check

logger = logging.getLogger(__name__)


class IndexCache:
    """Read/write the per-typename index blobs in one sidecar file."""

    __slots__ = ("_path",)

    def __init__(self, path: Path) -> None:
        self._path = path

    def read(self, watermark: int) -> dict[str, Any] | None:
        """Return ``{"classes": {typename: blob}, "reverse": blob|None}`` if the cache is current.

        Return ``None`` (rebuild) when the cache is at another watermark or format, and never
        raise on a missing, truncated or foreign cache.
        A cache at another watermark is deleted: after a power loss or a restore took the store
        back, other commits reach the same watermark and the cache would answer for lost ones.
        ``reverse`` is optional (#63): a pre-#63 sidecar lacks it and the reverse index rebuilds.
        """
        try:
            raw = self._path.read_bytes()
        except OSError:
            return None
        try:
            document = memoryview(raw)[_CRC_BYTES:]
            if crc(document) != int.from_bytes(raw[:_CRC_BYTES]):
                return None
            decoded = decode_scalar_tree(document)
        except (msgspec.DecodeError, ValueError, EOFError):
            return None
        if not isinstance(decoded, dict):
            return None
        doc = cast("dict[str, Any]", decoded)
        if doc.get("format") != _CACHE_FORMAT:
            return None
        if doc.get("watermark") != watermark:
            logger.info("index_cache_discarded", extra={
                "reason": "watermark_mismatch", "cached_watermark": doc.get("watermark"),
                "store_watermark": watermark})
            self.discard()
            return None
        classes = doc.get("classes")
        if not isinstance(classes, dict):
            return None
        return {"classes": cast("dict[str, Any]", classes), "reverse": doc.get("reverse")}

    def discard(self) -> None:
        """Delete the cache for good: synced, so that a power loss cannot bring it back."""
        if self._path.exists():
            self._path.unlink()
            sync_path(self._path.parent)

    def write(self, watermark: int, blobs: dict[str, Any],
              reverse: dict[str, Any] | None = None) -> None:
        """Stamp the built forward blobs (and the reverse index, if built, #63) at ``watermark``.

        A temp file plus atomic rename leaves the prior valid cache, or none, after a crash.
        """
        payload = encode_scalar_tree(
            {"format": _CACHE_FORMAT, "watermark": watermark,
             "classes": blobs, "reverse": reverse}
        )
        tmp = self._path.with_name(self._path.name + ".tmp")
        with open(tmp, "wb") as f:
            f.write(crc(payload).to_bytes(_CRC_BYTES))
            f.write(payload)
        tmp.replace(self._path)
