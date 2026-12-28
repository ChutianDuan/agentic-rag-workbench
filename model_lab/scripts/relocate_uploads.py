"""Rebind verified upload records after moving the project. Read-only by default."""

import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path

from application.rag.infra.mysql import get_mysql_connection
from project_paths import PROJECT_ROOT


def matches(path: Path, row: dict) -> bool:
    if path.is_symlink() or not path.is_file() or path.stat().st_size != row["size_bytes"]:
        return False
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest() == row["sha256"].lower()


def plan(rows: list[dict], previous_root: Path, root: Path) -> list[dict]:
    """Use the known directory layout and exact filenames, never a hash-only match."""
    allowed = {previous_root.resolve() / "data/uploads", Path("uploads")}
    uploads = root / "data/uploads"
    if uploads.is_symlink() or not uploads.resolve().is_relative_to(root.resolve()):
        raise ValueError("Expected a local data/uploads directory")
    # Deleting one document also deletes its file. A target must have a single owner.
    uses: Counter[Path] = Counter()
    candidates = []
    for row in rows:
        source = Path(row["storage_path"])
        if source.parent in allowed and source.name not in ("", ".", ".."):
            target = uploads / source.name
            candidates.append((row, target))
        else:
            target = root / source
        uses[Path(os.path.abspath(target))] += 1
    return [
        {**row, "new_path": target.relative_to(root).as_posix()}
        for row, target in candidates
        if uses[Path(os.path.abspath(target))] == 1 and matches(target, row)
    ]


def read_rows(cursor, *, lock: bool = False) -> list[dict]:
    sql = "SELECT id, storage_path, sha256, size_bytes FROM documents ORDER BY id"
    cursor.execute(sql + (" FOR UPDATE" if lock else ""))
    return list(cursor.fetchall())


def apply(conn, changes: list[dict], backup: Path, *, snapshot: list[dict]) -> None:
    """Persist a private, exclusive backup before starting the conditional updates."""
    fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(changes, output, ensure_ascii=False, indent=2)
        output.flush()
        os.fsync(output.fileno())
    conn.begin()
    try:
        with conn.cursor() as cursor:
            # An intervening insert or path update can invalidate a previously unique target.
            if read_rows(cursor, lock=True) != snapshot:
                raise RuntimeError("Document paths changed. Run the read-only check again.")
            for row in changes:
                cursor.execute(
                    """UPDATE documents SET storage_path=%s, updated_at=updated_at
                       WHERE id=%s AND BINARY storage_path=%s AND sha256=%s AND size_bytes=%s""",
                    (row["new_path"], row["id"], row["storage_path"], row["sha256"], row["size_bytes"]),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(f"Document {row['id']} changed. All path updates rolled back.")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous-root", required=True, type=Path, help="Previous absolute project root or relative path")
    parser.add_argument("--apply", action="store_true", help="Commit only verified path changes")
    parser.add_argument("--backup", type=Path, help="New, private JSON file (required with --apply)")
    args = parser.parse_args()
    if args.apply != bool(args.backup):
        parser.error("--apply and --backup must be used together")
    with closing(get_mysql_connection()) as conn:
        with conn.cursor() as cursor:
            cursor.execute("START TRANSACTION READ ONLY")
            rows = read_rows(cursor)
            conn.rollback()
        changes = plan(rows, args.previous_root, PROJECT_ROOT)
        print(f"Documents: {len(rows)}. Verified changes: {len(changes)}. Unchanged: {len(rows) - len(changes)}.")
        if changes:
            print("Verified document IDs:", ", ".join(str(row["id"]) for row in changes))
        if args.apply and changes:
            apply(conn, changes, args.backup, snapshot=rows)
            print("Committed verified paths. Keep the backup private.")
        else:
            print("No changes written.")


if __name__ == "__main__":
    main()
