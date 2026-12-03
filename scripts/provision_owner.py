"""Provision the initial bot owner locally without loading credentials or using Telegram."""

import argparse
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import sys

# Allow running `python scripts/provision_owner.py` from the repository root.
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import storage  # noqa: E402 -- deliberately does not import config or load .env


class OwnerProvisionError(ValueError):
    """An owner cannot be provisioned without changing an existing owner."""


def provision_owner(owner_user_id: int, database: Path | None = None) -> bool:
    """Return True for a new owner, False for an unchanged owner; never replace one."""
    if type(owner_user_id) is not int or owner_user_id <= 0:
        raise OwnerProvisionError("Owner user ID must be a positive integer.")

    database = Path(database) if database is not None else storage.DB_PATH
    storage.initialize_storage(database)
    with closing(sqlite3.connect(database, timeout=10)) as db, db:
        # Lock before reading so two simultaneous invocations cannot both claim it.
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT value FROM settings WHERE key = ?", ("owner_user_id",)
        ).fetchone()
        if row is not None:
            value = row[0]
            if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*", value):
                raise OwnerProvisionError(
                    "Saved owner is invalid; refusing to overwrite it."
                )
            if value != str(owner_user_id):
                raise OwnerProvisionError(
                    "An owner is already configured; refusing to replace it."
                )
            return False

        db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            ("owner_user_id", str(owner_user_id)),
        )
    return True


def positive_user_id(value: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]*", value):
        raise argparse.ArgumentTypeError("Use a positive integer Telegram user ID.")
    try:
        return int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("The user ID is invalid.") from error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner-user-id", required=True, type=positive_user_id)
    parser.add_argument(
        "--database", type=Path, default=None,
        help="SQLite database path (default: the application's configured data directory).",
    )
    args = parser.parse_args(argv)
    try:
        created = provision_owner(args.owner_user_id, args.database)
    except OwnerProvisionError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (sqlite3.Error, OSError):
        print("Could not provision owner; check database access and try again.", file=sys.stderr)
        return 1
    print("Initial owner configured." if created else "Owner already configured; unchanged.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
