"""Reconciliation (WP 1.14): ledger versus broker holdings on one date.

The broker quantity is compared with the quantity *credited* to the demat on `as_of`, so a
buy (T+1) or a corporate-action credit that is booked but not yet in the demat is never a
false alarm. It shows up as `pending_qty` instead. A mismatch means the ledger needs a look.

The book must hold entries up to `as_of` only (later sells would already have reduced its
lots), so a book with a trade after `as_of` raises. The broker quantity must be the demat
(CDSL) quantity, excluding T1 shares; app holdings that include T1 give false mismatches.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from pi.ledger.book import Book


@dataclass(frozen=True)
class BrokerHolding:
    security_id: int
    demat: str
    qty: int
    as_of: date


@dataclass(frozen=True)
class Mismatch:
    security_id: int
    demat: str
    ledger_qty: int  # everything the ledger holds, credited or not
    broker_qty: int
    pending_qty: int  # ledger_qty minus the part credited on as_of


def reconcile(book: Book, holdings: Sequence[BrokerHolding], as_of: date) -> list[Mismatch]:
    """Keys where the broker quantity differs from the ledger's credited quantity on as_of."""
    if book.trades and max(t[0] for t in book.trades) > as_of:
        raise ValueError(f"book has trades after {as_of}; build it from entries up to as_of")
    broker: dict[tuple[int, str], int] = {}
    for h in holdings:
        if h.as_of != as_of:
            raise ValueError(f"holding {h.security_id}/{h.demat} is as of {h.as_of}, not {as_of}")
        key = (h.security_id, h.demat)
        broker[key] = broker.get(key, 0) + h.qty
    keys = set(broker) | {(lot.security, lot.demat) for lot in book.open_lots()}
    out = []
    for sec, demat in sorted(keys):
        credited = book.credited_qty(sec, demat, as_of)
        held = broker.get((sec, demat), 0)
        if credited != held:
            total = book.quantity(sec, demat)
            out.append(Mismatch(sec, demat, total, held, total - credited))
    return out
