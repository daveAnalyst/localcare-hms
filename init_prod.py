"""
Create a fresh, EMPTY production database for a real hospital installation: no demo patients, no demo staff.
Refuses to run if hospital.db already exists.

Two modes:
  1. Field Analyst / Browser Onboarding Wizard mode (recommended for hospital sales/demos/installs):
       python init_prod.py --wizard
     Creates an empty Schema v3 database with onboarding_complete='0'. On first browser visit,
     /onboarding opens so the analyst/facility admin enters Facility Name, Reg Cert No., MFL code,
     billing mode, DHA environment, and creates the Hospital Admin account; then /onboarding locks forever.

  2. Non-interactive CLI mode:
       python init_prod.py "Facility Name"
     Creates one 'admin' account with a random one-time temporary password (must_change_password=1).
"""
import os
import secrets
import sys

import core_db as cdb
import crypto_utils as cu

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("HMS_DB", os.path.join(HERE, "hospital.db"))


def temp_password() -> str:
    chars = [secrets.choice("abcdefghjkmnpqrstuvwxyz") for _ in range(8)] + [secrets.choice("23456789") for _ in range(3)]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def _init_empty_db(db_path: str) -> cdb.sqlite3.Connection:
    con = cdb.get_connection(db_path)
    with open(os.path.join(HERE, "schema.sql"), encoding="utf-8") as f:
        con.executescript(f.read())
    cdb.migrate_db(con)
    # Seed baseline WHO ICD-11 diagnoses & common consultation fee = 0/200 template without patient data
    con.executemany(
        "INSERT OR IGNORE INTO diagnoses(name, code, icd11_code, icd10_code, is_notifiable) VALUES (?,?,?,?,?)",
        [
            ("Malaria", "1F40", "1F40", "B54", 1),
            ("Upper respiratory tract infection", "CA07", "CA07", "J06.9", 0),
            ("Hypertension", "BA00", "BA00", "I10", 0),
            ("Low back pain", "ME84.2", "ME84.2", "M54.5", 0),
            ("Urinary tract infection", "GC08", "GC08", "N39.0", 0),
            ("Gastroenteritis", "1A40", "1A40", "A09", 1),
            ("Typhoid", "1A07", "1A07", "A01.0", 1),
            ("Peptic ulcer disease", "DA60", "DA60", "K27.9", 0),
            ("Skin infection", "EA90", "EA90", "L08.9", 0),
            ("Anaemia", "3A00", "3A00", "D64.9", 0),
        ],
    )
    con.execute("INSERT OR IGNORE INTO services(name, category, price) VALUES ('Consultation', 'outpatient', 200)")
    con.executemany(
        "INSERT OR IGNORE INTO imaging_studies(name, modality, body_part, loinc_code, price, turnaround_mins) VALUES (?,?,?,?,?,?)",
        [
            ("Chest X-Ray (PA)", "X-Ray", "Chest", "30746-2", 1200, 30),
            ("Abdominal Ultrasound", "Ultrasound", "Abdomen", "24558-9", 2000, 30),
            ("Obstetric Ultrasound", "Ultrasound", "Pelvis", "11525-3", 1800, 30),
            ("12-Lead ECG", "ECG", "Heart", "11524-6", 1000, 15),
        ],
    )
    return con


def main():
    if len(sys.argv) < 2:
        sys.exit('Usage:\n  python init_prod.py --wizard\n  python init_prod.py "Facility Name"')
    if os.path.exists(DB):
        sys.exit(f"{DB} already exists. Nothing was changed.")

    con = _init_empty_db(DB)
    arg = sys.argv[1].strip()

    if arg == "--wizard":
        con.execute("INSERT INTO settings(key, value) VALUES ('onboarding_complete', '0') ON CONFLICT(key) DO UPDATE SET value='0'")
        con.execute("INSERT INTO settings(key, value) VALUES ('is_demo', '0') ON CONFLICT(key) DO UPDATE SET value='0'")
        cdb.audit(con, None, "init_prod_wizard", "settings", None, new="Awaiting browser /onboarding", category="admin")
        con.commit()
        con.close()
        print("Empty production database created in Wizard mode.")
        print("Start the server and open http://127.0.0.1:8000/onboarding in your browser.")
        return

    con.execute("INSERT INTO settings(key, value) VALUES ('facility_name', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (arg,))
    con.execute("INSERT INTO settings(key, value) VALUES ('onboarding_complete', '1') ON CONFLICT(key) DO UPDATE SET value='1'")
    con.execute("INSERT INTO settings(key, value) VALUES ('is_demo', '0') ON CONFLICT(key) DO UPDATE SET value='0'")
    pw = temp_password()
    uid = con.execute(
        f"INSERT INTO users(name, username, password_hash, role, must_change_password, last_password_change)"
        f" VALUES (?,?,?,?,1,{cdb.NOW})",
        ("Administrator", "admin", cu.hash_password(pw), "admin"),
    ).lastrowid
    con.execute("INSERT INTO user_roles(user_id, role) VALUES (?, 'admin')", (uid,))
    cdb.audit(con, uid, "init_prod_cli", "settings", None, new=arg, category="admin")
    con.commit()
    con.close()
    print(f"Empty production database created for '{arg}'.")
    print(f"Sign in as  admin  with the temporary password:  {pw}")
    print("You will be asked to choose your own password straight away. This password is not shown again.")


if __name__ == "__main__":
    main()
