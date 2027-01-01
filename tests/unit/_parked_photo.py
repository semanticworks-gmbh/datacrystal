"""A photo that holds an async commit in the middle of its write, on either backend."""

from __future__ import annotations

import threading
from collections.abc import Iterable
from typing import cast

import datacrystal as dc


class ParkedPhoto:
    """A photo whose second read, the one inside the write, waits until the test lets it go on."""

    def __init__(self) -> None:
        self.reads = 0
        self.writing = threading.Event()
        self.release = threading.Event()
        self.fails = False

    def source(self) -> bytes:
        """Return the value for a ``dc.Blob`` field, typed as what the field reads back."""
        return cast("bytes", dc.BlobSource(5, self.chunks))

    def chunks(self) -> Iterable[bytes]:
        """Yield the photo; the write is the second reader."""
        self.reads += 1
        if self.reads == 2:
            self.writing.set()
            if not self.release.wait(timeout=10):
                raise TimeoutError("the test forgot to release the write")
            if self.fails:
                raise OSError("injected write fault")
        return [b"topaz"]
