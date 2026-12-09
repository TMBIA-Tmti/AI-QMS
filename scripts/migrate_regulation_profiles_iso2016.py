"""Migrate stored regulation profiles to the ISO 13485:2016 checklist numbering.

Usage (from the project root):

    python -X utf8 scripts/migrate_regulation_profiles_iso2016.py [--dry-run] [DIR ...]

Without DIR arguments both ``src/regulations`` and ``data/regulations`` are
processed.  Every ``*.json`` profile without the ``checklist_numbering`` stamp
is migrated in place with
``src.analysis.regulation_profile_migration.migrate_profile_dict`` (see that
module for the merge policy) and written atomically through
``src.utils.safe_io.atomic_write_json`` (UTF-8, ``ensure_ascii=False``,
indent 2 — the format the files already use).

* ``--dry-run`` reports what would change and writes nothing.
* Idempotent: stamped files are reported as "already" and left untouched.
* A file that cannot be parsed, is not a profile object, or does not validate
  after migration is left untouched and reported; the exit status is then 1.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.analysis.clause_numbering import ISO_13485_2016_CLAUSES  # noqa: E402
from src.analysis.regulation_profile_migration import (  # noqa: E402
    migrate_profile_dict,
    validate_profile_dict,
)
from src.utils.safe_io import atomic_write_json  # noqa: E402

DEFAULT_DIRS = (ROOT / "src" / "regulations", ROOT / "data" / "regulations")
_COUNT_KEYS = ("renamed", "merged", "merged_sources", "added", "related_changed", "deltas_moved")


def _describe(stats: dict) -> str:
    return (
        f"renamed {stats['renamed']}, merged {stats['merged']} "
        f"(from {stats['merged_sources']} legacy entries), added {stats['added']}, "
        f"related-clause lists changed {stats['related_changed']}, deltas moved {stats['deltas_moved']}"
    )


def _process_file(path: Path, dry_run: bool, totals: dict) -> bool:
    """Migrate one file; print one report line (plus details). Returns False on failure."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        print(f"  !! {path.name}: cannot parse ({exc}); left untouched")
        totals["failed"] += 1
        return False
    if not isinstance(data, dict):
        print(f"  !! {path.name}: not a profile object ({type(data).__name__}); left untouched")
        totals["failed"] += 1
        return False

    stats: dict = {}
    try:
        migrated, changed = migrate_profile_dict(data, stats=stats)
    except ValueError as exc:
        print(f"  !! {path.name}: {exc}; left untouched")
        totals["failed"] += 1
        return False

    problems = validate_profile_dict(migrated)
    if problems:
        print(f"  !! {path.name}: does not validate after migration; left untouched")
        for problem in problems:
            print(f"       - {problem}")
        totals["failed"] += 1
        return False

    iso_mapped = migrated.get("iso_mapped") or {}
    missing = [c for c in ISO_13485_2016_CLAUSES if c not in iso_mapped]
    odd_related = sorted({
        cid
        for req in migrated.get("unique_requirements") or []
        if isinstance(req, dict) and isinstance(req.get("related_iso_clauses"), list)
        for cid in req["related_iso_clauses"]
        if isinstance(cid, str) and cid not in ISO_13485_2016_CLAUSES
    })

    if not changed:
        print(f"  {path.name}: already in 2016 numbering, nothing to do")
        totals["already"] += 1
    else:
        verb = "would migrate" if dry_run else "migrated"
        print(f"  {path.name}: {verb} — {_describe(stats)}")
        if not dry_run:
            atomic_write_json(path, migrated)
        totals["migrated"] += 1
        for key in _COUNT_KEYS:
            totals[key] += stats[key]
    if missing:
        print(f"       note: no entry for 2016 clauses {missing}")
    if odd_related:
        print(f"       note: related_iso_clauses outside the 67 leaf clauses kept as written: {odd_related}")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("dirs", nargs="*", type=Path, help="profile directories (default: src/ and data/regulations)")
    parser.add_argument("--dry-run", action="store_true", help="report what would change, write nothing")
    args = parser.parse_args(argv)

    ok = True
    for directory in args.dirs or list(DEFAULT_DIRS):
        totals = {"migrated": 0, "already": 0, "failed": 0, **{k: 0 for k in _COUNT_KEYS}}
        files = sorted(directory.glob("*.json")) if directory.is_dir() else []
        print(f"{directory} ({len(files)} files){' [dry run]' if args.dry_run else ''}")
        for path in files:
            ok = _process_file(path, args.dry_run, totals) and ok
        print(
            f"  => {'would migrate' if args.dry_run else 'migrated'} {totals['migrated']}, "
            f"already current {totals['already']}, failed {totals['failed']}; {_describe(totals)}"
        )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
