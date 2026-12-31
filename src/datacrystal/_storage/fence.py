"""The commit fence both backends run inside their atomic apply (invariant 10).

The lock file keeps a second writer out, but not where it was removed, where a datacrystal up to
0.10.0 ignores it, or on a file system without locks. The persisted ``next_tid`` is the state both
writers share.
"""

from __future__ import annotations

from datacrystal._errors import LeaseLostError
from datacrystal._ids import TID_BASE
from datacrystal._storage.protocol import CommitBatch


def refuse_superseded_writer(batch: CommitBatch, persisted_next_tid: str | None) -> None:
    """Raise ``LeaseLostError`` unless the batch's TID directly follows the store's last commit.

    Call it under the write lock and before any change: only then can no other commit slip in
    between the comparison and the write. ``None`` means the store holds no commit yet. A TID
    past the next one is refused too: that writer lost count, and invariant 5 forbids the gap.
    """
    next_tid = TID_BASE if persisted_next_tid is None else int(persisted_next_tid)
    if batch.tid != next_tid:
        raise LeaseLostError(
            f"the store is at TID {next_tid - 1}, so another writer committed or this one lost "
            f"count — refusing to write TID {batch.tid}; close this store and open it again"
        )
