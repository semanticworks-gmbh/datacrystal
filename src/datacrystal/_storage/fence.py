"""The commit fence both backends run inside their atomic apply (invariant 10).

The lease only notices a takeover at its next refresh, so a writer resumed after a long pause can
reach ``apply`` before that. The persisted ``next_tid`` is the state both writers share.
"""

from __future__ import annotations

from datacrystal._errors import LeaseLostError
from datacrystal._ids import TID_BASE
from datacrystal._storage.protocol import CommitBatch


def refuse_superseded_writer(batch: CommitBatch, persisted_next_tid: str | None) -> None:
    """Raise ``LeaseLostError`` if the store already holds a commit at or past the batch's TID.

    Call it under the write lock and before any change: only then can no other commit slip in
    between the comparison and the write. ``None`` means the store holds no commit yet.
    """
    next_tid = TID_BASE if persisted_next_tid is None else int(persisted_next_tid)
    if batch.tid < next_tid:
        raise LeaseLostError(
            f"another writer already committed up to TID {next_tid - 1} in this store — "
            f"refusing to write TID {batch.tid} over it; close this store and open it again"
        )
