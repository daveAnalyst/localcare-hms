"""
Database connection, idempotent v1/v2 -> v3 migration, facility configuration loader,
and tamper-evident SHA-256 hash-chained audit logging for LocalCare HMS.
"""
import hashlib
import os
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

import crypto_utils as cu

try:
    import sqlcipher3  # type: ignore
    HAS_SQLCIPHER = True
except ImportError:
    sqlcipher3 = None  # type: ignore
    HAS_SQLCIPHER = False

NOW = "datetime('now','localtime')"
TODAY = "date('now','localtime')"
HMS_VERSION = "1.5.0"

HMS_RELEASES = [
    {
        "version": "1.5.0",
        "date": "2026-12-08",
        "title": "Phase C — Maternity/ANC, Immunisation, Theatre, Home Outreach, Roster & Sub-Roles",
        "highlights": [
            "Maternity, ANC Booking, Live Partograph SVG charting, Delivery/APGAR Register, and MOH 510 KEPI Immunisation tracking.",
            "Operating Theatre scheduling, mandatory WHO 3-Stage Surgical Safety Checklist, Intra-Op Vitals, Store consumable deduction, and Theatre billing.",
            "Geriatric & Chronic Home Care Outreach charting tied to patient records, Staff Duty Roster, Granular Sub-Role permissions (e.g. Night Pharmacy In-Charge, LPO Approval), and decluttered scrollable sidebar + Admin Hub.",
        ],
    },
    {
        "version": "1.4.0",
        "date": "2026-12-01",
        "title": "Phase B4 — Inpatient Wards, Bed Billing & Radiology",
        "highlights": [
            "Full Inpatient Wards & Bed Management with transfers, ward rounds, nursing MAR dosing, pro-rata bed billing, and discharge summaries.",
            "Radiology & Imaging worklist (X-Ray, Ultrasound, ECG, CT), scan attachment uploads, critical alerts, and FHIR DiagnosticReport.",
            "In-app Update Center (/admin/updates) with release history, online manifest check, and support SLA visibility.",
        ],
    },
    {
        "version": "1.3.0",
        "date": "2026-11-24",
        "title": "Phase B3 — In-Charge Approvals, Owner KPIs & MOH 204B",
        "highlights": [
            "Two-stage In-Charge and Approver sign-off for Store requisitions, LPOs, and Pharmacy counter purchases.",
            "Owner Executive Dashboard with daily collections, stock valuation, and rotating role delegation.",
            "MOH 204B morbidity, IDSR summary, SHA claims reporting, and optional KRA eTIMS outbox queue.",
        ],
    },
    {
        "version": "1.2.0",
        "date": "2026-11-18",
        "title": "Phase B2 — Stock-Take Reconciliation & Vendor Presets",
        "highlights": [
            "Physical stock-take variance reconciliation, CSV inventory import, and plain printable A4 shelf/batch labels.",
            "Modular preset switcher for Standalone Store, Pharmacy POS, Lab, Imaging, or Full Hospital deployments.",
        ],
    },
    {
        "version": "1.1.0",
        "date": "2026-11-10",
        "title": "Phase B1 — Main Store, Donations & Maker-Checker LPOs",
        "highlights": [
            "Central Main Store ledger, priced donations, opening balance backdating, and FEFO expiry control.",
            "Purchase Orders (LPO) with Goods Received Notes (GRN) and equipment asset maintenance register.",
        ],
    },
    {
        "version": "1.0.0",
        "date": "2026-11-01",
        "title": "Phase A — Outpatient Core & Kenya DHA Compliance",
        "highlights": [
            "Offline-first LAN server covering Reception, Triage, Doctor Consultation, Lab, Pharmacy, and Non-Destructive Billing.",
            "ODPC encrypted PII, SHA-256 hash-chained audit log, .hmsbak backups, and /api/v1 external bridge.",
        ],
    },
]

DEFAULT_SETTINGS = {
    "facility_name": "Health Facility",
    "facility_subtitle": "Outpatient & Clinical System",
    "registration_cert_no": "",
    "mfl_code": "",
    "sha_provider_code": "",
    "facility_address": "",
    "facility_phone": "",
    "hours_label": "Open 24 hours",
    "currency_code": "KES",
    "opd_prefix": "OPD",
    "next_opd_no": "1",
    "next_receipt_no": "1",
    "receipt_mode": "auto",
    "billing_mode": "internal",          # internal | external
    "password_max_age_days": "90",
    "idle_timeout_seconds": "600",
    "dha_env": "offline",                # offline | sandbox | production
    "dha_base_url": "https://api-uat.dha.go.ke",
    "plan_tier": "core_trial",           # core_trial | retainer | modular_pro
    "trial_ends_at": "",
    "next_checkup_date": "",
    "onboarding_complete": "1",
    "is_demo": "0",
    "allow_pharmacy_direct_stock": "1",  # Pharmacy can key opening balances & direct purchases
    "pharmacy_pending_dispensable": "1", # Whether pending-approval counter stock can dispense immediately
    "next_lpo_no": "101",
    "next_req_no": "1001",
    "next_stock_take_no": "101",
    "licensed_modules": "",
    "etims_enabled": "0",
    "etims_pin": "",
    "etims_bhf_id": "00",
    "etims_api_url": "",
    "support_plan": "trial_3mo",         # trial_3mo | active_sla | expired_call
    "support_expires_on": "",
    "developer_name": "David Angaya",
    "developer_contact": "+254 717 143 031",
    "update_manifest_url": "",
}

DEFAULT_ICD11_MAP = {
    "Malaria": ("1F40", "B54", 1),
    "Upper respiratory tract infection": ("CA07", "J06.9", 0),
    "Hypertension": ("BA00", "I10", 0),
    "Low back pain": ("ME84.2", "M54.5", 0),
    "Urinary tract infection": ("GC08", "N39.0", 0),
    "Gastroenteritis": ("1A40", "A09", 1),
    "Typhoid": ("1A07", "A01.0", 1),
    "Peptic ulcer disease": ("DA60", "K27.9", 0),
    "Skin infection": ("EA90", "L08.9", 0),
    "Anaemia": ("3A00", "D64.9", 0),
}

SUBROLE_PERMS: List[Tuple[str, str]] = [
    ("night_pharmacy_incharge", "Night Pharmacy In-Charge (Dispensing & Night Counter)"),
    ("approve_lpo", "Approve Supplier LPOs"),
    ("approve_purchase", "Approve Direct Purchases & Store Receipts"),
    ("approve_requisition", "Approve Department Requisitions"),
    ("approve_pharmacy_batch", "Verify Pharmacy Counter Stock Batches"),
    ("approve_void", "Void Billing Receipts"),
    ("manage_roster", "Manage Staff Duty Roster"),
]

SHIFT_SCOPES: List[Tuple[str, str]] = [
    ("all", "All Shifts"),
    ("morning", "Morning (7am–2pm)"),
    ("afternoon", "Afternoon (2pm–7pm)"),
    ("night", "Night (7pm–7am)"),
]



def get_connection(db_path: str) -> sqlite3.Connection:
    db_key = os.environ.get("HMS_DB_KEY", "").strip()
    if HAS_SQLCIPHER and db_key and sqlcipher3 is not None:
        con = sqlcipher3.connect(db_path, check_same_thread=False)
        escaped = db_key.replace("'", "''")
        con.execute(f"PRAGMA key = '{escaped}'")
    else:
        con = sqlite3.connect(db_path, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")
    con.execute("PRAGMA synchronous = FULL")
    con.execute("PRAGMA busy_timeout = 5000")
    return con


def _cols(con: sqlite3.Connection, table: str) -> set:
    return {r["name"] for r in con.execute(f"PRAGMA table_info({table})").fetchall()}


def _has_table(con: sqlite3.Connection, table: str) -> bool:
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


def _safe_add_col(con: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
    if _has_table(con, table) and col not in _cols(con, table):
        con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def _table_sql(con: sqlite3.Connection, table: str) -> str:
    row = con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return str(row["sql"] or "") if row else ""


def migrate_db(con: sqlite3.Connection) -> None:
    """Idempotently upgrade an existing Slice 1-3 or v3 database to Schema v3.1 without data loss."""
    if not _has_table(con, "settings"):
        return

    # 1. Users & user_roles
    _safe_add_col(con, "users", "reg_no", "TEXT")
    _safe_add_col(con, "users", "must_change_password", "INTEGER NOT NULL DEFAULT 0")
    _safe_add_col(con, "users", "last_password_change", "TEXT")
    con.execute(f"UPDATE users SET last_password_change = {NOW} WHERE last_password_change IS NULL")
    con.execute("""
        CREATE TABLE IF NOT EXISTS user_roles (
          user_id INTEGER NOT NULL REFERENCES users(id),
          role TEXT NOT NULL,
          PRIMARY KEY (user_id, role)
        )
    """)
    for u in con.execute("SELECT id, role FROM users").fetchall():
        con.execute("INSERT OR IGNORE INTO user_roles(user_id, role) VALUES (?,?)", (u["id"], u["role"]))

    # Upgrade users / user_roles CHECK constraints to allow 'approver' and 'radiographer' if needed
    u_sql = _table_sql(con, "users")
    ur_sql = _table_sql(con, "user_roles")
    if (
        ("CHECK" in u_sql and ("'approver'" not in u_sql or "'radiographer'" not in u_sql))
        or ("CHECK" in ur_sql and ("'approver'" not in ur_sql or "'radiographer'" not in ur_sql))
    ):
        con.execute("PRAGMA foreign_keys = OFF")
        try:
            if "CHECK" in u_sql and ("'approver'" not in u_sql or "'radiographer'" not in u_sql):
                con.execute("DROP TABLE IF EXISTS users__new")
                con.execute("""
                    CREATE TABLE users__new (
                      id INTEGER PRIMARY KEY,
                      name TEXT NOT NULL,
                      username TEXT NOT NULL UNIQUE,
                      password_hash TEXT,
                      role TEXT NOT NULL CHECK (role IN
                        ('reception','finance','nurse','doctor','lab','radiographer','pharmacy','storekeeper','incharge','approver','owner','admin')),
                      shift TEXT CHECK (shift IN ('day','night','both')),
                      reg_no TEXT,
                      active INTEGER NOT NULL DEFAULT 1,
                      must_change_password INTEGER NOT NULL DEFAULT 0,
                      last_password_change TEXT NOT NULL DEFAULT (datetime('now','localtime'))
                    )
                """)
                con.execute("""
                    INSERT INTO users__new(id, name, username, password_hash, role, shift, reg_no, active, must_change_password, last_password_change)
                    SELECT id, name, username, password_hash, role, shift, reg_no, active, must_change_password, last_password_change FROM users
                """)
                con.execute("DROP TABLE users")
                con.execute("ALTER TABLE users__new RENAME TO users")
            if "CHECK" in ur_sql and ("'approver'" not in ur_sql or "'radiographer'" not in ur_sql):
                con.execute("DROP TABLE IF EXISTS user_roles__new")
                con.execute("""
                    CREATE TABLE user_roles__new (
                      user_id INTEGER NOT NULL REFERENCES users(id),
                      role TEXT NOT NULL CHECK (role IN
                        ('reception','finance','nurse','doctor','lab','radiographer','pharmacy','storekeeper','incharge','approver','owner','admin')),
                      PRIMARY KEY (user_id, role)
                    )
                """)
                con.execute("INSERT INTO user_roles__new(user_id, role) SELECT user_id, role FROM user_roles")
                con.execute("DROP TABLE user_roles")
                con.execute("ALTER TABLE user_roles__new RENAME TO user_roles")
        finally:
            con.execute("PRAGMA foreign_keys = ON")

    _safe_add_col(con, "login_log", "ip_address", "TEXT")

    # 2. Patients (SHA, NUPI, ODPC consent, merge lineage, blind hashes)
    for col, ddl in [
        ("id_number_hash", "TEXT"),
        ("sha_number", "TEXT"),
        ("sha_number_hash", "TEXT"),
        ("nupi", "TEXT"),
        ("hie_consent", "INTEGER NOT NULL DEFAULT 0"),
        ("hie_consent_at", "TEXT"),
        ("merged_into_patient_id", "INTEGER"),
    ]:
        _safe_add_col(con, "patients", col, ddl)
    con.execute("CREATE INDEX IF NOT EXISTS idx_patients_id_hash ON patients(id_number_hash)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_patients_nupi ON patients(nupi)")
    for p in con.execute("SELECT id, id_number, sha_number FROM patients WHERE id_number IS NOT NULL AND id_number_hash IS NULL").fetchall():
        plain_id = cu.decrypt_field(p["id_number"])
        if plain_id and plain_id != "[encrypted]":
            con.execute("UPDATE patients SET id_number_hash=? WHERE id=?", (cu.blind_index(plain_id), p["id"]))

    # 3. Visits (inpatient/external hooks + SHA claim metadata + ward/imaging stations)
    for col, ddl in [
        ("care_setting", "TEXT NOT NULL DEFAULT 'outpatient'"),
        ("external_ref", "TEXT"),
        ("sha_preauth_code", "TEXT"),
        ("sha_case_code", "TEXT"),
        ("disposition", "TEXT"),
        ("preferred_ward_id", "INTEGER"),
        ("admission_note", "TEXT"),
    ]:
        _safe_add_col(con, "visits", col, ddl)

    v_sql = _table_sql(con, "visits")
    if v_sql and ("'ward'" not in v_sql or "'imaging'" not in v_sql):
        con.execute("PRAGMA foreign_keys = OFF")
        try:
            con.execute("DROP TABLE IF EXISTS visits__new")
            con.execute("""
                CREATE TABLE visits__new (
                  id INTEGER PRIMARY KEY,
                  patient_id INTEGER NOT NULL REFERENCES patients(id),
                  visit_date TEXT NOT NULL DEFAULT (date('now','localtime')),
                  visit_type TEXT NOT NULL DEFAULT 'new' CHECK (visit_type IN ('new','revisit')),
                  care_setting TEXT NOT NULL DEFAULT 'outpatient' CHECK (care_setting IN ('outpatient','observation','inpatient')),
                  purpose TEXT NOT NULL DEFAULT 'consultation'
                    CHECK (purpose IN ('consultation','checkup','nurse_only','course_dose','external_rx')),
                  referred_from TEXT NOT NULL DEFAULT 'none'
                    CHECK (referred_from IN ('community_unit','other_facility','within','none')),
                  reason TEXT,
                  payer TEXT NOT NULL DEFAULT 'cash' CHECK (payer IN ('cash','sha','external')),
                  external_ref TEXT,
                  sha_preauth_code TEXT,
                  sha_case_code TEXT,
                  disposition TEXT CHECK (disposition IN ('treated','admitted','referred_out','left','deceased')),
                  brought_by_name TEXT,
                  brought_by_phone TEXT,
                  brought_by_relation TEXT,
                  current_station TEXT NOT NULL DEFAULT 'finance_eligibility' CHECK (current_station IN
                    ('reception','finance_eligibility','triage','doctor','lab','imaging','nurse','ward',
                     'finance_billing','pharmacy','observation','done')),
                  outcome TEXT CHECK (outcome IN ('treated','admitted','referred_out','left','deceased')),
                  preferred_ward_id INTEGER,
                  admission_note TEXT,
                  next_checkup_date TEXT,
                  created_by INTEGER REFERENCES users(id),
                  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                  closed_at TEXT
                )
            """)
            con.execute("""
                INSERT INTO visits__new(id, patient_id, visit_date, visit_type, care_setting, purpose, referred_from, reason,
                    payer, external_ref, sha_preauth_code, sha_case_code, disposition, brought_by_name, brought_by_phone,
                    brought_by_relation, current_station, outcome, preferred_ward_id, admission_note, next_checkup_date, created_by, created_at, closed_at)
                SELECT id, patient_id, visit_date, visit_type, care_setting, purpose, referred_from, reason,
                    payer, external_ref, sha_preauth_code, sha_case_code, disposition, brought_by_name, brought_by_phone,
                    brought_by_relation, current_station, outcome, preferred_ward_id, admission_note, next_checkup_date, created_by, created_at, closed_at
                FROM visits
            """)
            con.execute("DROP TABLE visits")
            con.execute("ALTER TABLE visits__new RENAME TO visits")
            con.execute("CREATE INDEX IF NOT EXISTS idx_visits_station ON visits(current_station)")
            con.execute("CREATE INDEX IF NOT EXISTS idx_visits_date ON visits(visit_date)")
            con.execute("CREATE INDEX IF NOT EXISTS idx_visits_patient ON visits(patient_id)")
        finally:
            con.execute("PRAGMA foreign_keys = ON")

    # 4. Diagnoses (ICD-11 primary + ICD-10 + IDSR flag)
    _safe_add_col(con, "diagnoses", "icd11_code", "TEXT")
    _safe_add_col(con, "diagnoses", "icd10_code", "TEXT")
    _safe_add_col(con, "diagnoses", "is_notifiable", "INTEGER NOT NULL DEFAULT 0")
    for name, (icd11, icd10, notif) in DEFAULT_ICD11_MAP.items():
        con.execute(
            "UPDATE diagnoses SET icd11_code=COALESCE(icd11_code, ?), icd10_code=COALESCE(icd10_code, COALESCE(code, ?)),"
            " is_notifiable=CASE WHEN is_notifiable=0 THEN ? ELSE is_notifiable END WHERE name=?",
            (icd11, icd10, notif, name),
        )
    con.execute("UPDATE diagnoses SET icd10_code=code WHERE icd10_code IS NULL AND code IS NOT NULL")

    # 5. Lab tests LOINC
    _safe_add_col(con, "lab_tests", "loinc_code", "TEXT")

    # 6. Procedure orders (if upgrading from schema v1)
    con.execute("""
        CREATE TABLE IF NOT EXISTS procedure_orders (
          id INTEGER PRIMARY KEY,
          visit_id INTEGER NOT NULL REFERENCES visits(id),
          service_id INTEGER NOT NULL REFERENCES services(id),
          qty REAL NOT NULL DEFAULT 1,
          note TEXT,
          status TEXT NOT NULL DEFAULT 'pending',
          ordered_by INTEGER REFERENCES users(id),
          ordered_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
          done_by INTEGER REFERENCES users(id),
          done_at TEXT
        )
    """)

    # 7. Receipts (non-destructive voiding + eTIMS hook)
    for col, ddl in [
        ("etims_ref", "TEXT"),
        ("status", "TEXT NOT NULL DEFAULT 'valid'"),
        ("void_reason", "TEXT"),
        ("voided_by", "INTEGER"),
        ("voided_at", "TEXT"),
    ]:
        _safe_add_col(con, "receipts", col, ddl)

    # 8. Audit log (hash chaining + category + IP)
    for col, ddl in [
        ("event_category", "TEXT NOT NULL DEFAULT 'general'"),
        ("ip_address", "TEXT"),
        ("prev_hash", "TEXT"),
        ("entry_hash", "TEXT"),
    ]:
        _safe_add_col(con, "audit_log", col, ddl)

    # 9. Sync outbox & external API clients
    con.execute("""
        CREATE TABLE IF NOT EXISTS sync_outbox (
          id INTEGER PRIMARY KEY,
          target TEXT NOT NULL CHECK (target IN ('dha_hie','external_webhook','kra_etims')),
          entity_type TEXT NOT NULL,
          entity_id INTEGER,
          fhir_resource_type TEXT,
          idempotency_key TEXT UNIQUE,
          payload_json TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','acknowledged','failed')),
          attempts INTEGER NOT NULL DEFAULT 0,
          last_error TEXT,
          next_retry_at TEXT,
          created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
          sent_at TEXT
        )
    """)
    so_sql = _table_sql(con, "sync_outbox")
    if so_sql and "'kra_etims'" not in so_sql:
        con.execute("PRAGMA foreign_keys = OFF")
        try:
            con.execute("DROP TABLE IF EXISTS sync_outbox__new")
            con.execute("""
                CREATE TABLE sync_outbox__new (
                  id INTEGER PRIMARY KEY,
                  target TEXT NOT NULL CHECK (target IN ('dha_hie','external_webhook','kra_etims')),
                  entity_type TEXT NOT NULL,
                  entity_id INTEGER,
                  fhir_resource_type TEXT,
                  idempotency_key TEXT UNIQUE,
                  payload_json TEXT NOT NULL,
                  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','acknowledged','failed')),
                  attempts INTEGER NOT NULL DEFAULT 0,
                  last_error TEXT,
                  next_retry_at TEXT,
                  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                  sent_at TEXT
                )
            """)
            con.execute("""
                INSERT INTO sync_outbox__new(id, target, entity_type, entity_id, fhir_resource_type, idempotency_key,
                    payload_json, status, attempts, last_error, next_retry_at, created_at, sent_at)
                SELECT id, target, entity_type, entity_id, fhir_resource_type, idempotency_key,
                    payload_json, status, attempts, last_error, next_retry_at, created_at, sent_at FROM sync_outbox
            """)
            con.execute("DROP TABLE sync_outbox")
            con.execute("ALTER TABLE sync_outbox__new RENAME TO sync_outbox")
        finally:
            con.execute("PRAGMA foreign_keys = ON")
    con.execute("CREATE INDEX IF NOT EXISTS idx_outbox_status ON sync_outbox(status, target)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS api_clients (
          id INTEGER PRIMARY KEY,
          name TEXT NOT NULL UNIQUE,
          token_prefix TEXT NOT NULL,
          token_hash TEXT NOT NULL UNIQUE,
          scopes TEXT NOT NULL DEFAULT 'rx:write,billing:read,billing:clear',
          webhook_url TEXT,
          webhook_secret TEXT,
          active INTEGER NOT NULL DEFAULT 1,
          created_by INTEGER REFERENCES users(id),
          created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)

    # 10. Pharmacy & Store Phase B1 upgrades (unit_cost, backdating transaction_date, approval workflow)
    for col, ddl in [
        ("unit_cost", "REAL NOT NULL DEFAULT 0"),
        ("donor_or_supplier", "TEXT"),
        ("transaction_date", "TEXT"),
        ("approval_status", "TEXT NOT NULL DEFAULT 'approved'"),
        ("approved_by", "INTEGER"),
        ("approved_at", "TEXT"),
        ("approval_note", "TEXT"),
        ("store_batch_id", "INTEGER"),
    ]:
        _safe_add_col(con, "drug_batches", col, ddl)
    if _has_table(con, "drug_batches"):
        con.execute("UPDATE drug_batches SET transaction_date=COALESCE(date(received_at), date('now','localtime')) WHERE transaction_date IS NULL")

    for col, ddl in [
        ("transaction_date", "TEXT"),
        ("note", "TEXT"),
    ]:
        _safe_add_col(con, "stock_movements", col, ddl)
    if _has_table(con, "stock_movements"):
        con.execute("UPDATE stock_movements SET transaction_date=COALESCE(date(at), date('now','localtime')) WHERE transaction_date IS NULL")

    if _has_table(con, "stock_movements"):
        con.execute("DROP VIEW IF EXISTS v_stock_daily")
        con.execute("""
            CREATE VIEW v_stock_daily AS
            WITH daily AS (
              SELECT drug_id, COALESCE(transaction_date, date(at)) AS day,
                     SUM(CASE WHEN reason='receive' THEN change_units ELSE 0 END) AS received,
                     SUM(CASE WHEN reason='dispense' THEN -change_units ELSE 0 END) AS dispensed,
                     SUM(CASE WHEN reason IN ('adjust','expired','damaged') THEN change_units ELSE 0 END) AS adjusted,
                     SUM(change_units) AS net
              FROM stock_movements GROUP BY drug_id, COALESCE(transaction_date, date(at))
            )
            SELECT drug_id, day, received, dispensed, adjusted,
                   SUM(net) OVER (PARTITION BY drug_id ORDER BY day) - net AS opening,
                   SUM(net) OVER (PARTITION BY drug_id ORDER BY day) AS closing
            FROM daily
        """)

    # Store & Requisitions tables (Phase B1 / Slice 4b)
    con.execute("""
        CREATE TABLE IF NOT EXISTS store_items (
          id INTEGER PRIMARY KEY,
          name TEXT NOT NULL,
          category TEXT NOT NULL CHECK (category IN ('medicine','non_pharm','lab_reagent','equipment')),
          unit TEXT NOT NULL,
          reorder_level INTEGER NOT NULL DEFAULT 0,
          default_unit_cost REAL NOT NULL DEFAULT 0,
          drug_id INTEGER REFERENCES drugs(id),
          active INTEGER NOT NULL DEFAULT 1,
          UNIQUE (name, category, unit)
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS store_batches (
          id INTEGER PRIMARY KEY,
          item_id INTEGER NOT NULL REFERENCES store_items(id),
          batch_no TEXT,
          expiry_date TEXT,
          qty_received INTEGER NOT NULL,
          qty_remaining INTEGER NOT NULL,
          source TEXT NOT NULL CHECK (source IN ('purchase','donation','opening_balance')),
          unit_cost REAL NOT NULL DEFAULT 0,
          total_value REAL NOT NULL DEFAULT 0,
          selling_price_set REAL,
          donor_or_supplier TEXT,
          invoice_or_ref TEXT,
          transaction_date TEXT NOT NULL DEFAULT (date('now','localtime')),
          received_by INTEGER REFERENCES users(id),
          created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_store_batches_item ON store_batches(item_id, expiry_date)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS store_movements (
          id INTEGER PRIMARY KEY,
          item_id INTEGER NOT NULL REFERENCES store_items(id),
          batch_id INTEGER REFERENCES store_batches(id),
          change_units INTEGER NOT NULL,
          reason TEXT NOT NULL CHECK (reason IN ('receive','issue_pharmacy','issue_lab','issue_ward','opening','adjust','expired','damaged')),
          transaction_date TEXT NOT NULL DEFAULT (date('now','localtime')),
          note TEXT,
          user_id INTEGER REFERENCES users(id),
          at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS issue_requisitions (
          id INTEGER PRIMARY KEY,
          req_no TEXT NOT NULL UNIQUE,
          department TEXT NOT NULL CHECK (department IN ('pharmacy','lab','clinical','general')),
          status TEXT NOT NULL DEFAULT 'requested' CHECK (status IN ('requested','approved','issued','confirmed','rejected')),
          transaction_date TEXT NOT NULL DEFAULT (date('now','localtime')),
          requested_by INTEGER REFERENCES users(id),
          requested_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
          approved_by INTEGER REFERENCES users(id),
          approved_at TEXT,
          approval_note TEXT,
          issued_by INTEGER REFERENCES users(id),
          issued_at TEXT,
          confirmed_by INTEGER REFERENCES users(id),
          confirmed_at TEXT,
          note TEXT
        )
    """)
    _safe_add_col(con, "issue_requisitions", "approved_by", "INTEGER REFERENCES users(id)")
    _safe_add_col(con, "issue_requisitions", "approved_at", "TEXT")
    _safe_add_col(con, "issue_requisitions", "approval_note", "TEXT")
    ir_sql = _table_sql(con, "issue_requisitions")
    if ir_sql and "'approved'" not in ir_sql:
        con.execute("PRAGMA foreign_keys = OFF")
        try:
            con.execute("DROP TABLE IF EXISTS issue_requisitions__new")
            con.execute("""
                CREATE TABLE issue_requisitions__new (
                  id INTEGER PRIMARY KEY,
                  req_no TEXT NOT NULL UNIQUE,
                  department TEXT NOT NULL CHECK (department IN ('pharmacy','lab','clinical','general')),
                  status TEXT NOT NULL DEFAULT 'requested' CHECK (status IN ('requested','approved','issued','confirmed','rejected')),
                  transaction_date TEXT NOT NULL DEFAULT (date('now','localtime')),
                  requested_by INTEGER REFERENCES users(id),
                  requested_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
                  approved_by INTEGER REFERENCES users(id),
                  approved_at TEXT,
                  approval_note TEXT,
                  issued_by INTEGER REFERENCES users(id),
                  issued_at TEXT,
                  confirmed_by INTEGER REFERENCES users(id),
                  confirmed_at TEXT,
                  note TEXT
                )
            """)
            con.execute("""
                INSERT INTO issue_requisitions__new(id, req_no, department, status, transaction_date, requested_by,
                    requested_at, approved_by, approved_at, approval_note, issued_by, issued_at, confirmed_by, confirmed_at, note)
                SELECT id, req_no, department, status, transaction_date, requested_by,
                    requested_at, approved_by, approved_at, approval_note, issued_by, issued_at, confirmed_by, confirmed_at, note
                FROM issue_requisitions
            """)
            con.execute("DROP TABLE issue_requisitions")
            con.execute("ALTER TABLE issue_requisitions__new RENAME TO issue_requisitions")
        finally:
            con.execute("PRAGMA foreign_keys = ON")
    con.execute("""
        CREATE TABLE IF NOT EXISTS issue_requisition_items (
          id INTEGER PRIMARY KEY,
          requisition_id INTEGER NOT NULL REFERENCES issue_requisitions(id),
          item_id INTEGER NOT NULL REFERENCES store_items(id),
          qty_requested INTEGER NOT NULL,
          qty_issued INTEGER NOT NULL DEFAULT 0,
          qty_confirmed INTEGER NOT NULL DEFAULT 0,
          shortfall_note TEXT
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS purchase_requisitions (
          id INTEGER PRIMARY KEY,
          lpo_no TEXT UNIQUE,
          supplier_name TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending_approval' CHECK (status IN ('pending_approval','approved','received','rejected')),
          transaction_date TEXT NOT NULL DEFAULT (date('now','localtime')),
          total_cost REAL NOT NULL DEFAULT 0,
          requested_by INTEGER REFERENCES users(id),
          requested_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
          approved_by INTEGER REFERENCES users(id),
          approved_at TEXT,
          delivery_note_no TEXT,
          received_by INTEGER REFERENCES users(id),
          received_at TEXT,
          note TEXT
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS purchase_requisition_items (
          id INTEGER PRIMARY KEY,
          purchase_id INTEGER NOT NULL REFERENCES purchase_requisitions(id),
          item_id INTEGER NOT NULL REFERENCES store_items(id),
          qty_ordered INTEGER NOT NULL,
          unit_cost REAL NOT NULL DEFAULT 0,
          qty_received INTEGER NOT NULL DEFAULT 0
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS equipment_register (
          id INTEGER PRIMARY KEY,
          asset_tag TEXT NOT NULL UNIQUE,
          name TEXT NOT NULL,
          category TEXT,
          location TEXT,
          condition TEXT NOT NULL DEFAULT 'good' CHECK (condition IN ('good','fair','needs_repair','condemned')),
          serial_no TEXT,
          unit_cost REAL NOT NULL DEFAULT 0,
          acquired_date TEXT NOT NULL DEFAULT (date('now','localtime')),
          source TEXT NOT NULL DEFAULT 'purchase' CHECK (source IN ('purchase','donation','opening_balance')),
          note TEXT,
          recorded_by INTEGER REFERENCES users(id),
          created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS stock_takes (
          id INTEGER PRIMARY KEY,
          take_no TEXT NOT NULL UNIQUE,
          location TEXT NOT NULL CHECK (location IN ('store','pharmacy')),
          take_date TEXT NOT NULL DEFAULT (date('now','localtime')),
          status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','posted','cancelled')),
          note TEXT,
          created_by INTEGER REFERENCES users(id),
          created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
          posted_by INTEGER REFERENCES users(id),
          posted_at TEXT
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS stock_take_items (
          id INTEGER PRIMARY KEY,
          stock_take_id INTEGER NOT NULL REFERENCES stock_takes(id),
          store_item_id INTEGER REFERENCES store_items(id),
          drug_id INTEGER REFERENCES drugs(id),
          item_name TEXT NOT NULL,
          unit TEXT NOT NULL,
          system_qty INTEGER NOT NULL,
          counted_qty INTEGER NOT NULL,
          variance_qty INTEGER NOT NULL,
          unit_cost REAL NOT NULL DEFAULT 0,
          variance_value REAL NOT NULL DEFAULT 0,
          reason TEXT
        )
    """)

    # Link existing drugs into store_items automatically if store_items has none yet
    if _has_table(con, "drugs"):
        for d in con.execute("SELECT id, name, strength, unit, reorder_level FROM drugs WHERE active=1").fetchall():
            sname = f"{d['name']} {d['strength']}".strip() if d["strength"] else d["name"]
            con.execute(
                "INSERT OR IGNORE INTO store_items(name, category, unit, reorder_level, drug_id) VALUES (?,'medicine',?,?,?)",
                (sname, d["unit"], d["reorder_level"], d["id"]),
            )

    # 11. Inpatient Wards & Radiology / Imaging tables (Phase B4)
    ph_sql = _table_sql(con, "price_history")
    if ph_sql and "'imaging_study'" not in ph_sql:
        con.execute("PRAGMA foreign_keys = OFF")
        try:
            con.execute("DROP TABLE IF EXISTS price_history__new")
            con.execute("""
                CREATE TABLE price_history__new (
                  id INTEGER PRIMARY KEY,
                  item_type TEXT NOT NULL CHECK (item_type IN ('service','lab_test','drug','imaging_study')),
                  item_id INTEGER NOT NULL,
                  old_price REAL,
                  new_price REAL NOT NULL,
                  changed_by INTEGER REFERENCES users(id),
                  at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
                )
            """)
            con.execute("INSERT INTO price_history__new SELECT id, item_type, item_id, old_price, new_price, changed_by, at FROM price_history")
            con.execute("DROP TABLE price_history")
            con.execute("ALTER TABLE price_history__new RENAME TO price_history")
        finally:
            con.execute("PRAGMA foreign_keys = ON")

    bi_sql = _table_sql(con, "bill_items")
    if bi_sql and ("'bed_day'" not in bi_sql or "'imaging'" not in bi_sql):
        con.execute("PRAGMA foreign_keys = OFF")
        try:
            con.execute("DROP TABLE IF EXISTS bill_items__new")
            con.execute("""
                CREATE TABLE bill_items__new (
                  id INTEGER PRIMARY KEY,
                  bill_id INTEGER NOT NULL REFERENCES bills(id),
                  item_type TEXT NOT NULL CHECK (item_type IN ('service','lab_test','drug','imaging','bed_day','other')),
                  item_ref_id INTEGER,
                  description TEXT NOT NULL,
                  qty REAL NOT NULL DEFAULT 1,
                  unit_price REAL NOT NULL,
                  amount REAL NOT NULL,
                  is_auto INTEGER NOT NULL DEFAULT 0
                )
            """)
            con.execute("INSERT INTO bill_items__new SELECT id, bill_id, item_type, item_ref_id, description, qty, unit_price, amount, is_auto FROM bill_items")
            con.execute("DROP TABLE bill_items")
            con.execute("ALTER TABLE bill_items__new RENAME TO bill_items")
        finally:
            con.execute("PRAGMA foreign_keys = ON")

    con.execute("""
        CREATE TABLE IF NOT EXISTS wards (
          id INTEGER PRIMARY KEY,
          name TEXT NOT NULL UNIQUE,
          ward_type TEXT NOT NULL DEFAULT 'general'
            CHECK (ward_type IN ('general','male','female','paediatric','maternity','icu','isolation','private')),
          default_daily_rate REAL NOT NULL DEFAULT 600,
          active INTEGER NOT NULL DEFAULT 1,
          created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS beds (
          id INTEGER PRIMARY KEY,
          ward_id INTEGER NOT NULL REFERENCES wards(id),
          bed_code TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'available' CHECK (status IN ('available','occupied','cleaning','maintenance')),
          daily_rate REAL,
          active INTEGER NOT NULL DEFAULT 1,
          UNIQUE (ward_id, bed_code)
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_beds_ward_status ON beds(ward_id, status)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS admissions (
          id INTEGER PRIMARY KEY,
          visit_id INTEGER NOT NULL UNIQUE REFERENCES visits(id),
          ward_id INTEGER NOT NULL REFERENCES wards(id),
          bed_id INTEGER NOT NULL REFERENCES beds(id),
          admitting_doctor_id INTEGER REFERENCES users(id),
          admitted_by INTEGER REFERENCES users(id),
          admission_reason TEXT,
          status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','discharged')),
          admitted_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
          discharged_at TEXT,
          discharged_by INTEGER REFERENCES users(id),
          discharge_outcome TEXT CHECK (discharge_outcome IN ('treated','referred_out','left','deceased')),
          discharge_summary TEXT,
          discharge_instructions TEXT,
          follow_up_date TEXT
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_admissions_status ON admissions(status)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS bed_transfers (
          id INTEGER PRIMARY KEY,
          admission_id INTEGER NOT NULL REFERENCES admissions(id),
          from_bed_id INTEGER REFERENCES beds(id),
          to_bed_id INTEGER NOT NULL REFERENCES beds(id),
          daily_rate REAL NOT NULL,
          started_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
          ended_at TEXT,
          reason TEXT,
          by_user_id INTEGER REFERENCES users(id)
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_bed_transfers_adm ON bed_transfers(admission_id)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS ward_rounds (
          id INTEGER PRIMARY KEY,
          admission_id INTEGER NOT NULL REFERENCES admissions(id),
          visit_id INTEGER NOT NULL REFERENCES visits(id),
          round_type TEXT NOT NULL DEFAULT 'doctor_round' CHECK (round_type IN ('doctor_round','nurse_note','handoff')),
          subjective_objective TEXT,
          assessment TEXT,
          plan_note TEXT,
          recorded_by INTEGER REFERENCES users(id),
          recorded_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_ward_rounds_adm ON ward_rounds(admission_id)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS inpatient_med_admins (
          id INTEGER PRIMARY KEY,
          visit_id INTEGER NOT NULL REFERENCES visits(id),
          prescription_id INTEGER NOT NULL REFERENCES prescriptions(id),
          dose_number INTEGER NOT NULL,
          note TEXT,
          given_by INTEGER REFERENCES users(id),
          given_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_ipd_mar_visit ON inpatient_med_admins(visit_id, prescription_id)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS imaging_studies (
          id INTEGER PRIMARY KEY,
          name TEXT NOT NULL UNIQUE,
          modality TEXT NOT NULL DEFAULT 'X-Ray'
            CHECK (modality IN ('X-Ray','Ultrasound','CT','MRI','ECG','Echo','Other')),
          body_part TEXT,
          loinc_code TEXT,
          price REAL NOT NULL DEFAULT 0,
          turnaround_mins INTEGER,
          active INTEGER NOT NULL DEFAULT 1
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS imaging_requests (
          id INTEGER PRIMARY KEY,
          visit_id INTEGER NOT NULL REFERENCES visits(id),
          study_id INTEGER NOT NULL REFERENCES imaging_studies(id),
          urgency TEXT NOT NULL DEFAULT 'routine' CHECK (urgency IN ('routine','urgent')),
          clinical_indication TEXT,
          status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','in_progress','reported','cancelled')),
          requested_by INTEGER REFERENCES users(id),
          requested_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_img_req_visit ON imaging_requests(visit_id, status)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS imaging_reports (
          id INTEGER PRIMARY KEY,
          request_id INTEGER NOT NULL UNIQUE REFERENCES imaging_requests(id),
          findings TEXT NOT NULL,
          impression TEXT NOT NULL,
          critical_flag INTEGER NOT NULL DEFAULT 0,
          attachment_path TEXT,
          reported_by INTEGER REFERENCES users(id),
          reported_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)

    # 12. Phase C tables: Granular Sub-Roles, Staff Roster, Maternity/ANC/Immunisation, Theatre, Home Outreach
    con.execute("""
        CREATE TABLE IF NOT EXISTS user_permissions (
          id INTEGER PRIMARY KEY,
          user_id INTEGER NOT NULL REFERENCES users(id),
          perm_key TEXT NOT NULL,
          shift_scope TEXT NOT NULL DEFAULT 'all' CHECK (shift_scope IN ('all','morning','afternoon','night')),
          department TEXT,
          granted_by INTEGER REFERENCES users(id),
          granted_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
          UNIQUE (user_id, perm_key)
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_user_perms_uid ON user_permissions(user_id)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS staff_roster (
          id INTEGER PRIMARY KEY,
          roster_date TEXT NOT NULL,
          shift_type TEXT NOT NULL CHECK (shift_type IN ('morning','afternoon','night','on_call')),
          department TEXT NOT NULL,
          user_id INTEGER NOT NULL REFERENCES users(id),
          is_incharge INTEGER NOT NULL DEFAULT 0,
          notes TEXT,
          created_by INTEGER REFERENCES users(id),
          created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
          UNIQUE (roster_date, shift_type, department, user_id)
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_roster_date ON staff_roster(roster_date, shift_type)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS anc_profiles (
          id INTEGER PRIMARY KEY,
          patient_id INTEGER NOT NULL REFERENCES patients(id),
          anc_no TEXT NOT NULL UNIQUE,
          lmp_date TEXT NOT NULL,
          edd_date TEXT NOT NULL,
          gravida INTEGER NOT NULL DEFAULT 1,
          parity TEXT NOT NULL DEFAULT '0+0',
          blood_group TEXT,
          rhesus TEXT DEFAULT 'Unknown' CHECK (rhesus IN ('+','-','Unknown')),
          hiv_status TEXT NOT NULL DEFAULT 'unknown' CHECK (hiv_status IN ('negative','positive','unknown')),
          syphilis_vdrl TEXT NOT NULL DEFAULT 'not_done',
          hb_gdl REAL,
          risk_level TEXT NOT NULL DEFAULT 'normal' CHECK (risk_level IN ('normal','high_risk')),
          risk_notes TEXT,
          status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','delivered','closed')),
          created_by INTEGER REFERENCES users(id),
          created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_anc_patient ON anc_profiles(patient_id)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS anc_visits (
          id INTEGER PRIMARY KEY,
          anc_profile_id INTEGER NOT NULL REFERENCES anc_profiles(id),
          visit_id INTEGER REFERENCES visits(id),
          visit_date TEXT NOT NULL DEFAULT (date('now','localtime')),
          visit_number INTEGER NOT NULL DEFAULT 1,
          gestation_weeks INTEGER,
          weight_kg REAL,
          bp_sys INTEGER,
          bp_dia INTEGER,
          fundal_height_cm REAL,
          fhr_bpm INTEGER,
          presentation TEXT,
          urine_protein TEXT DEFAULT 'nil',
          iptp_given INTEGER NOT NULL DEFAULT 0,
          ttv_given INTEGER NOT NULL DEFAULT 0,
          ifas_given INTEGER NOT NULL DEFAULT 0,
          clinical_notes TEXT,
          next_anc_date TEXT,
          recorded_by INTEGER REFERENCES users(id),
          recorded_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_anc_visits_profile ON anc_visits(anc_profile_id)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS deliveries (
          id INTEGER PRIMARY KEY,
          patient_id INTEGER NOT NULL REFERENCES patients(id),
          anc_profile_id INTEGER REFERENCES anc_profiles(id),
          visit_id INTEGER REFERENCES visits(id),
          labour_started_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
          membrane_status TEXT DEFAULT 'intact',
          status TEXT NOT NULL DEFAULT 'in_labour' CHECK (status IN ('in_labour','delivered','pnc_done')),
          delivery_mode TEXT CHECK (delivery_mode IN ('SVD','Assisted Vacuum','Assisted Forceps','Caesarean Section','Breech')),
          delivered_at TEXT,
          outcome TEXT CHECK (outcome IN ('live_birth','stillbirth','neonatal_death')),
          newborn_sex TEXT CHECK (newborn_sex IN ('M','F','Other')),
          birth_weight_g INTEGER,
          apgar_1 INTEGER,
          apgar_5 INTEGER,
          oxytocin_10iu INTEGER NOT NULL DEFAULT 0,
          blood_loss_ml INTEGER,
          placenta_complete INTEGER NOT NULL DEFAULT 1,
          pnc_notes TEXT,
          delivered_by INTEGER REFERENCES users(id),
          created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_deliveries_patient ON deliveries(patient_id, status)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS partograph_entries (
          id INTEGER PRIMARY KEY,
          delivery_id INTEGER NOT NULL REFERENCES deliveries(id),
          hours_since_active REAL NOT NULL DEFAULT 0,
          cervical_dilation_cm REAL NOT NULL,
          descent_fifths INTEGER,
          contractions_per_10m INTEGER,
          fhr_bpm INTEGER,
          liquor TEXT DEFAULT 'Clear',
          moulding TEXT DEFAULT '0',
          bp_sys INTEGER,
          bp_dia INTEGER,
          pulse INTEGER,
          temp_c REAL,
          oxytocin_mu INTEGER DEFAULT 0,
          notes TEXT,
          recorded_by INTEGER REFERENCES users(id),
          recorded_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_parto_delivery ON partograph_entries(delivery_id)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS immunisation_records (
          id INTEGER PRIMARY KEY,
          patient_id INTEGER NOT NULL REFERENCES patients(id),
          visit_id INTEGER REFERENCES visits(id),
          vaccine_name TEXT NOT NULL,
          dose_label TEXT NOT NULL,
          given_date TEXT NOT NULL DEFAULT (date('now','localtime')),
          batch_no TEXT,
          expiry_date TEXT,
          site TEXT DEFAULT 'Left thigh',
          vvm_status TEXT DEFAULT 'Stage 1 (Good)',
          next_due_date TEXT,
          adverse_event TEXT,
          given_by INTEGER REFERENCES users(id),
          created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_imm_patient ON immunisation_records(patient_id, given_date)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS theatre_cases (
          id INTEGER PRIMARY KEY,
          patient_id INTEGER NOT NULL REFERENCES patients(id),
          visit_id INTEGER REFERENCES visits(id),
          theatre_room TEXT NOT NULL DEFAULT 'Theatre 1'
            CHECK (theatre_room IN ('Theatre 1','Theatre 2','Minor Theatre','Maternity Theatre')),
          procedure_name TEXT NOT NULL,
          urgency TEXT NOT NULL DEFAULT 'elective' CHECK (urgency IN ('elective','emergency')),
          scheduled_at TEXT NOT NULL,
          surgeon_id INTEGER REFERENCES users(id),
          anaesthetist_id INTEGER REFERENCES users(id),
          scrub_nurse_id INTEGER REFERENCES users(id),
          asa_grade TEXT DEFAULT 'ASA I',
          anaesthesia_type TEXT DEFAULT 'General' CHECK (anaesthesia_type IN ('General','Spinal','Regional','Local','Sedation')),
          status TEXT NOT NULL DEFAULT 'scheduled' CHECK (status IN ('scheduled','in_theatre','recovery','completed','cancelled')),
          sign_in_done INTEGER NOT NULL DEFAULT 0,
          sign_in_by INTEGER REFERENCES users(id),
          sign_in_at TEXT,
          time_out_done INTEGER NOT NULL DEFAULT 0,
          time_out_by INTEGER REFERENCES users(id),
          time_out_at TEXT,
          sign_out_done INTEGER NOT NULL DEFAULT 0,
          sign_out_by INTEGER REFERENCES users(id),
          sign_out_at TEXT,
          checklist_notes TEXT,
          indication TEXT,
          operative_findings TEXT,
          ebl_ml INTEGER DEFAULT 0,
          post_op_orders TEXT,
          procedure_fee REAL NOT NULL DEFAULT 0,
          billed INTEGER NOT NULL DEFAULT 0,
          started_at TEXT,
          completed_at TEXT,
          created_by INTEGER REFERENCES users(id),
          created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_theatre_status ON theatre_cases(status, scheduled_at)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS theatre_vitals (
          id INTEGER PRIMARY KEY,
          case_id INTEGER NOT NULL REFERENCES theatre_cases(id),
          phase TEXT NOT NULL DEFAULT 'intra_op' CHECK (phase IN ('pre_op','intra_op','recovery')),
          bp_sys INTEGER,
          bp_dia INTEGER,
          pulse INTEGER,
          spo2 INTEGER,
          rr INTEGER,
          temp_c REAL,
          notes TEXT,
          recorded_by INTEGER REFERENCES users(id),
          recorded_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_theatre_vitals_case ON theatre_vitals(case_id)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS theatre_consumables (
          id INTEGER PRIMARY KEY,
          case_id INTEGER NOT NULL REFERENCES theatre_cases(id),
          store_item_id INTEGER NOT NULL REFERENCES store_items(id),
          qty REAL NOT NULL,
          unit_cost REAL NOT NULL DEFAULT 0,
          selling_charge REAL NOT NULL DEFAULT 0,
          recorded_by INTEGER REFERENCES users(id),
          recorded_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_theatre_cons_case ON theatre_consumables(case_id)")
    con.execute("""
        CREATE TABLE IF NOT EXISTS home_visits (
          id INTEGER PRIMARY KEY,
          patient_id INTEGER NOT NULL REFERENCES patients(id),
          visit_id INTEGER REFERENCES visits(id),
          scheduled_date TEXT NOT NULL,
          assigned_to INTEGER REFERENCES users(id),
          status TEXT NOT NULL DEFAULT 'scheduled' CHECK (status IN ('scheduled','completed','cancelled')),
          address_landmark TEXT,
          caregiver_contact TEXT,
          mobility_status TEXT DEFAULT 'Ambulatory with support',
          reason TEXT NOT NULL,
          bp_sys INTEGER,
          bp_dia INTEGER,
          pulse INTEGER,
          temp_c REAL,
          spo2 INTEGER,
          rbs_mmol REAL,
          assessment_notes TEXT,
          meds_reviewed TEXT,
          visit_fee REAL NOT NULL DEFAULT 0,
          billed INTEGER NOT NULL DEFAULT 0,
          next_visit_date TEXT,
          completed_by INTEGER REFERENCES users(id),
          completed_at TEXT,
          created_by INTEGER REFERENCES users(id),
          created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_home_visits_date ON home_visits(scheduled_date, status)")

    # 13. Default settings keys
    for k, v in DEFAULT_SETTINGS.items():
        con.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?,?)", (k, v))

    # Backfill hash chain on any legacy unhashed audit rows so chain starts cleanly
    unhashed = con.execute("SELECT * FROM audit_log WHERE entry_hash IS NULL ORDER BY id").fetchall()
    if unhashed:
        last_row = con.execute("SELECT entry_hash FROM audit_log WHERE entry_hash IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        prev = last_row["entry_hash"] if last_row else "GENESIS"
        for row in unhashed:
            eh = _compute_audit_hash(
                prev, row["user_id"], row["event_category"] or "general", row["action"],
                row["table_name"], row["record_id"], row["old_value"], row["new_value"], row["at"]
            )
            con.execute("UPDATE audit_log SET prev_hash=?, entry_hash=? WHERE id=?", (prev, eh, row["id"]))
            prev = eh
    con.commit()


# ------------------------------------------------------------------ Tamper-Evident Audit Chain
def _compute_audit_hash(
    prev_hash: str, user_id: Optional[int], category: str, action: str,
    table_name: Optional[str], record_id: Optional[int],
    old_value: Optional[str], new_value: Optional[str], at: str
) -> str:
    parts = [
        prev_hash or "GENESIS",
        "" if user_id is None else str(user_id),
        category or "general",
        action or "",
        table_name or "",
        "" if record_id is None else str(record_id),
        old_value or "",
        new_value or "",
        at or "",
    ]
    payload = "|".join(parts).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def audit(
    con: sqlite3.Connection,
    user_id: Optional[int],
    action: str,
    table: Optional[str],
    record_id: Optional[int],
    old: Any = None,
    new: Any = None,
    category: str = "general",
    ip: Optional[str] = None,
) -> None:
    """Append a tamper-evident SHA-256 hash-chained audit entry."""
    ts = con.execute(f"SELECT {NOW}").fetchone()[0]
    last = con.execute("SELECT entry_hash FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    prev = (last["entry_hash"] if last and last["entry_hash"] else "GENESIS")
    old_s = None if old is None else str(old)[:500]
    new_s = None if new is None else str(new)[:500]
    act = action[:200]
    eh = _compute_audit_hash(prev, user_id, category, act, table, record_id, old_s, new_s, ts)
    con.execute(
        """INSERT INTO audit_log(user_id, event_category, action, table_name, record_id, old_value, new_value,
           ip_address, prev_hash, entry_hash, at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (user_id, category, act, table, record_id, old_s, new_s, ip, prev, eh, ts),
    )


def verify_audit_chain(con: sqlite3.Connection) -> Tuple[bool, int, Optional[int]]:
    """Verify every audit_log row's hash chain from the beginning. Returns (ok, checked_count, broken_id)."""
    rows = con.execute("SELECT * FROM audit_log ORDER BY id").fetchall()
    prev = "GENESIS"
    for r in rows:
        if (r["prev_hash"] or "") != prev:
            return False, len(rows), r["id"]
        expected = _compute_audit_hash(
            prev, r["user_id"], r["event_category"] or "general", r["action"],
            r["table_name"], r["record_id"], r["old_value"], r["new_value"], r["at"]
        )
        if not r["entry_hash"] or r["entry_hash"] != expected:
            return False, len(rows), r["id"]
        prev = r["entry_hash"]
    return True, len(rows), None


# ------------------------------------------------------------------ Facility Context & PII Helpers
def get_facility_settings(con: sqlite3.Connection) -> Dict[str, str]:
    out = dict(DEFAULT_SETTINGS)
    for r in con.execute("SELECT key, value FROM settings").fetchall():
        out[r["key"]] = r["value"]
    return out


def store_patient_pii(id_number: str, sha_number: str = "") -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Return (id_stored, id_hash, sha_stored, sha_hash)."""
    id_clean = id_number.strip()
    sha_clean = sha_number.strip()
    return (
        cu.encrypt_field(id_clean),
        cu.blind_index(id_clean),
        cu.encrypt_field(sha_clean),
        cu.blind_index(sha_clean),
    )


def read_patient_pii(row) -> Dict[str, Optional[str]]:
    d = dict(row)
    d["id_number"] = cu.decrypt_field(d.get("id_number"))
    d["sha_number"] = cu.decrypt_field(d.get("sha_number"))
    return d


def compute_admission_bed_charges(con: sqlite3.Connection, visit_id: int) -> List[Dict[str, Any]]:
    """Return itemized bed-day billing segments for an inpatient admission."""
    import math
    from datetime import datetime

    adm = con.execute(
        "SELECT id, admitted_at, discharged_at, status FROM admissions WHERE visit_id=?",
        (visit_id,),
    ).fetchone()
    if not adm:
        return []
    now_str = con.execute(f"SELECT {NOW}").fetchone()[0]
    segs = con.execute(
        """SELECT bt.id, bt.to_bed_id AS bed_id, bt.daily_rate, bt.started_at, bt.ended_at,
                  b.bed_code, w.name AS ward_name
           FROM bed_transfers bt
           JOIN beds b ON b.id = bt.to_bed_id
           JOIN wards w ON w.id = b.ward_id
           WHERE bt.admission_id=?
           ORDER BY bt.id""",
        (adm["id"],),
    ).fetchall()
    if not segs:
        return []

    out: List[Dict[str, Any]] = []
    for s in segs:
        start_s = (s["started_at"] or adm["admitted_at"] or now_str)[:19]
        end_s = (s["ended_at"] or adm["discharged_at"] or now_str)[:19]
        try:
            start_dt = datetime.strptime(start_s, "%Y-%m-%d %H:%M:%S")
            end_dt = datetime.strptime(end_s, "%Y-%m-%d %H:%M:%S")
            hours = max(0.0, (end_dt - start_dt).total_seconds() / 3600.0)
        except ValueError:
            hours = 24.0
        days = int(math.ceil(hours / 24.0)) if hours >= 12.0 else 0
        out.append({
            "bed_id": s["bed_id"],
            "ward_name": s["ward_name"],
            "bed_code": s["bed_code"],
            "daily_rate": float(s["daily_rate"] or 0),
            "hours": round(hours, 1),
            "days": days,
            "started_at": start_s,
            "ended_at": s["ended_at"] or adm["discharged_at"],
        })
    if sum(x["days"] for x in out) == 0:
        out[-1]["days"] = 1
    out = [x for x in out if x["days"] > 0]
    for x in out:
        x["amount"] = round(x["days"] * x["daily_rate"], 2)
    return out

