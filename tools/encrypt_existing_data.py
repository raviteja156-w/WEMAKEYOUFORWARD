#!/usr/bin/env python3
"""
One-time (and re-runnable) migration: encrypt personal data that was stored as plaintext before field
encryption was added, or re-encrypt everything with a new key after rotating DATA_ENCRYPTION_KEYS.

    python tools/encrypt_existing_data.py --dry-run     # show what would change, write nothing
    python tools/encrypt_existing_data.py               # encrypt every plaintext sensitive value
    python tools/encrypt_existing_data.py --rotate      # decrypt with any key, re-encrypt with the NEWEST key

Safe to run repeatedly: values that are already encrypted are skipped (unless --rotate).
BACK UP YOUR DATA_ENCRYPTION_KEY(S) BEFORE RUNNING - encrypted data cannot be recovered without them.
"""
import argparse, os, sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from dotenv import load_dotenv
load_dotenv()
import encryption as enc
from db import get_db

PAGE = 500


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--rotate", action="store_true", help="re-encrypt already-encrypted values with the newest key")
    a = ap.parse_args()
    enc._fernet()                                     # fails early if no key is configured
    db = get_db(); grand = 0
    for table, spec in enc.SENSITIVE.items():
        cols = spec["text"] + spec["json"]; pk = spec["pk"]; changed = 0; start = 0
        while True:
            rows = db.table(table).select("*").order(pk).range(start, start + PAGE - 1).execute().data or []
            if not rows:
                break
            for row in rows:
                patch = {}
                for col in cols:
                    val = row.get(col)
                    if val in (None, "", [], {}):
                        continue
                    if enc.is_encrypted(val) and not a.rotate:
                        continue
                    plain = enc.decrypt_row(table, {col: val})[col]        # works for legacy plaintext too
                    if plain in (None, "", [], {}):
                        continue
                    patch[col] = enc.encrypt_json(plain) if col in spec["json"] else enc.encrypt(str(plain))
                if patch:
                    changed += 1
                    if not a.dry_run:
                        db.table(table).update(patch).eq(pk, row[pk]).execute()
            if len(rows) < PAGE:
                break
            start += PAGE
        grand += changed
        print(f"{table:<16} {'would update' if a.dry_run else 'updated'} {changed} row(s)  [{', '.join(cols)}]")
    print("done." if not a.dry_run else "dry run only - nothing was written.", f"Total rows: {grand}")


if __name__ == "__main__":
    main()
