"""The inbox (WP 1.2, ADR-0004): files you download by hand go into data/inbox/.

For each file, oldest first:
- parse and validate it (pi.ingest.parsers);
- store it bitemporally (a byte-identical file already stored is a duplicate, not a new
  version; zipped and unzipped copies of one file are the same file);
- move it to data/processed/YYYY/MM/ (by trade date), or, if it fails validation, to
  data/quarantine/ with a <name>.reason.txt beside it.

Nothing is ever deleted, and an existing file is never overwritten: a name clash gets a
numeric suffix. Hidden files (.DS_Store and the like) are skipped.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pi.ingest.parsers import MIN_ROWS, ParseError, parse_file
from pi.store.clock import IST, require_aware
from pi.store.raw import RawStore, RawStoreError


@dataclass(frozen=True)
class InboxResult:
    name: str
    status: str  # stored | duplicate | quarantined
    detail: str
    fmt: str | None = None
    trade_date: str | None = None


def _free_path(target: Path) -> Path:
    if not target.exists():
        return target
    stem, suffix = target.name.split(".", 1) if "." in target.name else (target.name, "")
    for i in range(1, 10_000):
        candidate = target.with_name(f"{stem}__{i}{'.' + suffix if suffix else ''}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"no free name for {target}")


def _move(src: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = _free_path(dest_dir / src.name)
    os.replace(src, dest)
    return dest


def process_inbox(
    data_dir: Path, store: RawStore, now: datetime, min_rows: int = MIN_ROWS
) -> list[InboxResult]:
    now = require_aware(now)
    inbox = data_dir / "inbox"
    if not inbox.is_dir():
        return []
    files = sorted(
        (p for p in inbox.iterdir() if p.is_file() and not p.name.startswith(".")),
        key=lambda p: (p.stat().st_mtime, p.name),
    )
    results = []
    for path in files:
        try:
            parsed = parse_file(path, min_rows)
            # A multi-day file (e.g. an index history download) yields one Parsed per day.
            parts = parsed if isinstance(parsed, list) else [parsed]
            if not parts:
                raise ParseError("file contained no usable rows")
            # A file dated after today would become 'known' before it exists: refuse it.
            today = now.astimezone(IST).date()
            future = sorted({p.trade_date for p in parts if p.trade_date > today})
            if future:
                raise ParseError(f"file is dated in the future ({future[0]}); check its date")
            versions = [
                store.write(
                    part.source,
                    part.trade_date,
                    part.frame,
                    source_file_sha=hashlib.sha256(part.content).hexdigest(),
                    ingested_at=now,
                )
                for part in parts
            ]
        except (ParseError, RawStoreError, OSError) as exc:
            dest = _move(path, data_dir / "quarantine")
            dest.with_name(dest.name + ".reason.txt").write_text(f"{type(exc).__name__}: {exc}\n")
            results.append(InboxResult(path.name, "quarantined", str(exc)))
            continue
        last = max(p.trade_date for p in parts)
        _move(path, data_dir / "processed" / f"{last.year:04d}" / f"{last.month:02d}")
        span = parts[0].trade_date.isoformat()
        if len(parts) > 1:
            span = f"{min(p.trade_date for p in parts).isoformat()}..{last.isoformat()}"
        stored = [v for v in versions if v is not None]
        if not stored:
            results.append(
                InboxResult(path.name, "duplicate", "already stored", parts[0].fmt, span)
            )
        else:
            rows = sum(p.frame.height for p in parts)
            detail = f"{parts[0].source}: {len(stored)}/{len(parts)} day(s) new, {rows} rows"
            results.append(InboxResult(path.name, "stored", detail, parts[0].fmt, span))
    return results
