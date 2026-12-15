"""
Nightly / Manual Encrypted Backup & Restore CLI for LocalCare HMS.
Uses SQLite's online WAL backup API and authenticated encryption (`.hmsbak`).

Examples:
    python backup.py create
    python backup.py verify backups/hms_20261123_020000.hmsbak
    python backup.py restore backups/hms_20261123_020000.hmsbak --target hospital.db
"""
import argparse
import os
import sys

import crypto_utils as cu

HERE = os.path.dirname(os.path.abspath(__file__))


def _resolve_key(cli_key: str) -> str:
    k = (cli_key or os.environ.get("HMS_FIELD_KEY", "")).strip()
    if len(k) < 8:
        sys.exit("Pass --key <at-least-8-chars> or set HMS_FIELD_KEY in your environment.")
    return k


def main():
    parser = argparse.ArgumentParser(description="LocalCare HMS encrypted backup utility")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_create = sub.add_parser("create", help="Create a new encrypted .hmsbak snapshot")
    p_create.add_argument("--db", default=os.environ.get("HMS_DB", os.path.join(HERE, "hospital.db")))
    p_create.add_argument("--out", default=os.environ.get("HMS_BACKUP_DIR", os.path.join(HERE, "backups")))
    p_create.add_argument("--key", default="")

    p_verify = sub.add_parser("verify", help="Verify integrity & decryptability of a .hmsbak file")
    p_verify.add_argument("file")
    p_verify.add_argument("--key", default="")

    p_restore = sub.add_parser("restore", help="Verify and restore a .hmsbak file to target SQLite path")
    p_restore.add_argument("file")
    p_restore.add_argument("--target", default=os.environ.get("HMS_DB", os.path.join(HERE, "hospital.db")))
    p_restore.add_argument("--key", default="")

    args = parser.parse_args()
    key = _resolve_key(args.key)

    if args.cmd == "create":
        if not os.path.exists(args.db):
            sys.exit(f"Source database not found: {args.db}")
        out = cu.create_encrypted_backup(args.db, args.out, key, label="hms")
        res = cu.verify_backup_file(out, key)
        print(f"Created & verified: {out} ({res['size_bytes']} bytes, sha256={res['sha256'][:12]}...)")
    elif args.cmd == "verify":
        res = cu.verify_backup_file(args.file, key)
        print(f"Verified OK: {args.file} ({res['size_bytes']} bytes, sha256={res['sha256']})")
    elif args.cmd == "restore":
        cu.restore_encrypted_backup(args.file, args.target, key)
        print(f"Restored cleanly to {args.target}")


if __name__ == "__main__":
    main()
