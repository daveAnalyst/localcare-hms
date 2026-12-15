"""
Safely upgrade an existing Slice 1-3 hospital.db to Schema v3 in place (non-destructive & idempotent).
Run:
    python migrate.py
    python migrate.py --db /path/to/hospital.db
"""
import argparse
import os
import sys

import core_db as cdb

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    parser = argparse.ArgumentParser(description="Upgrade an existing LocalCare HMS SQLite database to Schema v3.")
    parser.add_argument("--db", default=os.environ.get("HMS_DB", os.path.join(HERE, "hospital.db")), help="Path to SQLite DB")
    args = parser.parse_args()

    if not os.path.exists(args.db):
        sys.exit(f"Database file not found: {args.db}")

    con = cdb.get_connection(args.db)
    try:
        cdb.migrate_db(con)
        ok, count, broken = cdb.verify_audit_chain(con)
    finally:
        con.close()

    print(f"Migration complete for {args.db}.")
    print(f"Audit chain verification: {'OK' if ok else f'FAILED at #{broken}'} ({count} entries).")


if __name__ == "__main__":
    main()
