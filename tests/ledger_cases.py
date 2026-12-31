"""Every kind of migration ledger, and what this release makes of it.

app/db.py's check_ledger decides this for a database, and classify_archive in
scripts/restore_database.sh decides it again for an archive, since the script
may run against an older image. Both must agree on every case here.
"""
from __future__ import annotations

TO_52 = frozenset(range(1, 53))

# id: applied, known, status, and the migration that shows it.
LEDGER_CASES = {
    "floor": (TO_52, TO_52, "supported", None),
    "pending": (TO_52, TO_52 | {53, 100}, "supported", None),
    "later-known-first": (TO_52 | {100}, TO_52 | {53, 100}, "supported", None),
    "all": (TO_52 | {53, 100}, TO_52 | {53, 100}, "supported", None),
    "empty-ledger": (frozenset(), TO_52, "unversioned", None),
    "newer": (TO_52 | {53}, TO_52, "unknown_migration", 53),
    "unknown-below-known": (TO_52 | {53, 100}, TO_52 | {100}, "unknown_migration", 53),
    "two-unknown": (TO_52 | {53, 101}, TO_52 | {100}, "unknown_migration", 101),
    "unknown-and-gaps": (frozenset({1, 2, 60}), TO_52, "unknown_migration", 60),
    "zero": (TO_52 | {0}, TO_52, "unknown_migration", 0),
    "oldest": (frozenset({1}), TO_52, "too_old", 1),
    "one-below-floor": (TO_52 - {52}, TO_52 | {100}, "too_old", 51),
    "gap-at-floor": (TO_52 - {52} | {100}, TO_52 | {100}, "damaged", 52),
    "gap-at-start": (TO_52 - {1}, TO_52, "damaged", 1),
    "gap-below-floor": (frozenset(range(1, 41)) - {30}, TO_52, "damaged", 30),
}
