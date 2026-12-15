"""
Automated verification suite for LocalCare HMS (Phase A + B1 + B2).
- Core DB, Crypto, Migration, Tamper-Evident Audit, Backups, FHIR R4 & SSRF tests run everywhere with Python stdlib.
- Full FastAPI HTTP integration tests (Onboarding, CSRF, RBAC, Store, Stock-Take, CSV, Labels, Presets, /api/v1)
  run automatically when `fastapi` and `httpx` are installed (e.g. inside your VS Code venv).

Run:
    python -m unittest discover -s tests -v
    pytest -v tests/test_hms.py
"""
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from typing import Any, Tuple

HMS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HMS_DIR not in sys.path:
    sys.path.insert(0, HMS_DIR)

import core_db as cdb
import crypto_utils as cu
import dha_sync as ds

try:
    import fastapi  # noqa: F401
    import httpx  # noqa: F401
    from fastapi.testclient import TestClient  # type: ignore
    HAS_FASTAPI = True
except Exception:
    TestClient = None  # type: ignore
    HAS_FASTAPI = False


def _row(con: sqlite3.Connection, sql: str, params: Tuple[Any, ...] = ()) -> sqlite3.Row:
    row = con.execute(sql, params).fetchone()
    assert row is not None, f"Expected row for query: {sql}"
    return row


def _scalar(con: sqlite3.Connection, sql: str, params: Tuple[Any, ...] = ()) -> Any:
    return _row(con, sql, params)[0]


def _insert_id(con: sqlite3.Connection, sql: str, params: Tuple[Any, ...] = ()) -> int:
    rid = con.execute(sql, params).lastrowid
    assert rid is not None, f"Expected lastrowid for insert: {sql}"
    return int(rid)


class CoreHMSComplianceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="hms_test_")
        self.old_field_key = os.environ.get("HMS_FIELD_KEY")
        os.environ["HMS_FIELD_KEY"] = "test-master-encryption-key-2026"

    def tearDown(self):
        if self.old_field_key is None:
            os.environ.pop("HMS_FIELD_KEY", None)
        else:
            os.environ["HMS_FIELD_KEY"] = self.old_field_key
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fresh_schema_db(self, name: str = "test.db") -> str:
        path = os.path.join(self.tmp, name)
        con = cdb.get_connection(path)
        with open(os.path.join(HMS_DIR, "schema.sql"), encoding="utf-8") as f:
            con.executescript(f.read())
        cdb.migrate_db(con)
        con.close()
        return path

    def test_password_hashing_and_legacy_rounds(self):
        h = cu.hash_password("Clinic2026!")
        self.assertTrue(h.startswith("pbkdf2$"))
        self.assertTrue(cu.verify_password("Clinic2026!", h))
        self.assertFalse(cu.verify_password("wrong", h))
        # Legacy 100k round hash compatibility
        import hashlib
        salt = "abcd1234abcd1234"
        legacy = f"pbkdf2${salt}$" + hashlib.pbkdf2_hmac("sha256", b"Legacy99", salt.encode(), 100_000).hex()
        self.assertTrue(cu.verify_password("Legacy99", legacy))

    def test_pii_encryption_and_blind_index(self):
        enc, idx, sha_enc, sha_idx = cdb.store_patient_pii(" 30123456 ", " sha-8899 ")
        assert enc is not None and sha_enc is not None
        self.assertTrue(enc.startswith("enc:v1:"))
        self.assertTrue(sha_enc.startswith("enc:v1:"))
        self.assertEqual(cu.decrypt_field(enc), "30123456")
        self.assertEqual(cu.decrypt_field(sha_enc), "sha-8899")
        self.assertEqual(idx, cu.blind_index("30123456"))
        self.assertEqual(sha_idx, cu.blind_index("SHA-8899"))
        # Wrong key must not reveal plaintext
        self.assertEqual(cu.decrypt_field(enc, key="wrong-key-value"), "[encrypted]")

    def test_encrypted_backup_verify_restore_and_tamper(self):
        db_path = self._fresh_schema_db("live.db")
        con = cdb.get_connection(db_path)
        con.execute("INSERT INTO settings(key, value) VALUES ('facility_name', 'St Jude Pilot') ON CONFLICT(key) DO UPDATE SET value=excluded.value")
        con.commit()
        con.close()

        bdir = os.path.join(self.tmp, "backups")
        bak = cu.create_encrypted_backup(db_path, bdir, "BackupKey#99", label="pilot")
        self.assertTrue(os.path.isfile(bak))
        info = cu.verify_backup_file(bak, "BackupKey#99")
        self.assertTrue(info["ok"])

        with self.assertRaises(ValueError):
            cu.verify_backup_file(bak, "WrongKey#99")

        # Tamper byte inside ciphertext/mac
        with open(bak, "rb") as f:
            raw = bytearray(f.read())
        raw[-10] ^= 0xFF
        tampered = os.path.join(self.tmp, "tampered.hmsbak")
        with open(tampered, "wb") as f:
            f.write(bytes(raw))
        with self.assertRaises(ValueError):
            cu.verify_backup_file(tampered, "BackupKey#99")

        # Restore into new target
        restored = os.path.join(self.tmp, "restored.db")
        cu.restore_encrypted_backup(bak, restored, "BackupKey#99")
        rcon = cdb.get_connection(restored)
        self.assertEqual(cdb.get_facility_settings(rcon)["facility_name"], "St Jude Pilot")
        rcon.close()

        # Path traversal block
        with self.assertRaises(ValueError):
            cu.safe_path_inside(bdir, "../evil.hmsbak")

    def test_audit_hash_chain_and_tamper_detection(self):
        db_path = self._fresh_schema_db("audit.db")
        con = cdb.get_connection(db_path)
        uid = con.execute("INSERT INTO users(name, username, role) VALUES ('Doc','doc1','doctor')").lastrowid
        cdb.audit(con, uid, "view_patient", "patients", 1, category="clinical_view", ip="192.168.1.10")
        cdb.audit(con, uid, "edit_patient", "patients", 1, old="A", new="B", category="clinical_edit", ip="192.168.1.10")
        con.commit()

        ok, count, broken = cdb.verify_audit_chain(con)
        self.assertTrue(ok)
        self.assertEqual(count, 2)
        self.assertIsNone(broken)

        # Simulate silent SQL tampering on historical audit row
        con.execute("UPDATE audit_log SET new_value='TAMPERED' WHERE id=2")
        con.commit()
        ok2, _, broken2 = cdb.verify_audit_chain(con)
        self.assertFalse(ok2)
        self.assertEqual(broken2, 2)
        con.close()

    def test_legacy_slice3_migration_is_idempotent(self):
        legacy_db = os.path.join(self.tmp, "legacy.db")
        con = sqlite3.connect(legacy_db)
        con.row_factory = sqlite3.Row
        con.executescript("""
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL, username TEXT NOT NULL UNIQUE, password_hash TEXT, role TEXT NOT NULL, shift TEXT, active INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE login_log (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, action TEXT NOT NULL, at TEXT NOT NULL DEFAULT (datetime('now','localtime')));
            CREATE TABLE patients (id INTEGER PRIMARY KEY, opd_no TEXT UNIQUE, card_no TEXT, full_name TEXT NOT NULL, dob TEXT, age_years INTEGER, sex TEXT, county_subcounty TEXT, village_landmark TEXT, phone TEXT, id_number TEXT, caregiver_name TEXT, caregiver_id_number TEXT, allergies TEXT, is_unknown INTEGER DEFAULT 0, from_old_file INTEGER DEFAULT 0, created_at TEXT);
            CREATE TABLE visits (id INTEGER PRIMARY KEY, patient_id INTEGER NOT NULL, visit_date TEXT, visit_type TEXT, purpose TEXT DEFAULT 'consultation', referred_from TEXT DEFAULT 'none', reason TEXT, payer TEXT DEFAULT 'cash', brought_by_name TEXT, brought_by_phone TEXT, brought_by_relation TEXT, current_station TEXT DEFAULT 'triage', outcome TEXT, next_checkup_date TEXT, created_by INTEGER, created_at TEXT, closed_at TEXT);
            CREATE TABLE diagnoses (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, code TEXT);
            CREATE TABLE lab_tests (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, price REAL NOT NULL, turnaround_mins INTEGER, result_type TEXT DEFAULT 'posneg', active INTEGER DEFAULT 1);
            CREATE TABLE receipts (id INTEGER PRIMARY KEY, receipt_no INTEGER NOT NULL UNIQUE, bill_id INTEGER NOT NULL, received_from TEXT NOT NULL, amount REAL NOT NULL, amount_in_words TEXT, being_payment_of TEXT, card_no TEXT, method TEXT NOT NULL, mpesa_ref TEXT, cheque_no TEXT, received_by INTEGER, paid_at TEXT);
            CREATE TABLE audit_log (id INTEGER PRIMARY KEY, user_id INTEGER, action TEXT NOT NULL, table_name TEXT, record_id INTEGER, old_value TEXT, new_value TEXT, at TEXT NOT NULL DEFAULT (datetime('now','localtime')));
            CREATE TABLE drugs (id INTEGER PRIMARY KEY, name TEXT NOT NULL, strength TEXT, form TEXT, unit TEXT NOT NULL, pack_size INTEGER, price_per_unit REAL NOT NULL, is_free INTEGER NOT NULL DEFAULT 0, reorder_level INTEGER NOT NULL DEFAULT 0, category TEXT, group_name TEXT, active INTEGER NOT NULL DEFAULT 1);
            CREATE TABLE drug_batches (id INTEGER PRIMARY KEY, drug_id INTEGER NOT NULL, batch_no TEXT, expiry_date TEXT, qty_received INTEGER NOT NULL, qty_remaining INTEGER NOT NULL, source TEXT NOT NULL, received_by INTEGER, received_at TEXT NOT NULL DEFAULT (datetime('now','localtime')));
            CREATE TABLE stock_movements (id INTEGER PRIMARY KEY, drug_id INTEGER NOT NULL, batch_id INTEGER, change_units INTEGER NOT NULL, reason TEXT NOT NULL, visit_id INTEGER, user_id INTEGER, at TEXT NOT NULL DEFAULT (datetime('now','localtime')));
            INSERT INTO settings(key, value) VALUES ('facility_name', 'Legacy Clinic');
            INSERT INTO users(name, username, role) VALUES ('Admin', 'admin', 'admin');
            INSERT INTO patients(opd_no, full_name, id_number) VALUES ('OPD1', 'Jane Legacy', '22334455');
            INSERT INTO diagnoses(name, code) VALUES ('Malaria', 'B54');
            INSERT INTO audit_log(user_id, action, table_name, record_id) VALUES (1, 'legacy_action', 'patients', 1);
            INSERT INTO drugs(name, strength, form, unit, price_per_unit) VALUES ('Paracetamol', '500mg', 'tablet', 'tablet', 5);
            INSERT INTO drug_batches(drug_id, batch_no, qty_received, qty_remaining, source) VALUES (1, 'LEG-1', 100, 100, 'purchase');
        """)
        con.commit()
        cdb.migrate_db(con)
        cdb.migrate_db(con)  # second run must succeed cleanly

        roles = [r["role"] for r in con.execute("SELECT role FROM user_roles WHERE user_id=1")]
        self.assertEqual(roles, ["admin"])
        pat = _row(con, "SELECT id_number_hash FROM patients WHERE id=1")
        self.assertEqual(pat["id_number_hash"], cu.blind_index("22334455"))
        dx = _row(con, "SELECT icd11_code, icd10_code, is_notifiable FROM diagnoses WHERE name='Malaria'")
        self.assertEqual(dx["icd11_code"], "1F40")
        self.assertEqual(dx["icd10_code"], "B54")
        self.assertEqual(dx["is_notifiable"], 1)
        ok, cnt, _ = cdb.verify_audit_chain(con)
        self.assertTrue(ok)
        self.assertEqual(cnt, 1)
        # Verify Phase B1 Store tables, auto-linked drug -> store_items, and May backdated view support
        for tbl in ("store_items", "store_batches", "store_movements", "issue_requisitions", "purchase_requisitions", "equipment_register"):
            self.assertTrue(cdb._has_table(con, tbl), f"Missing table {tbl}")
        linked = con.execute("SELECT id, name FROM store_items WHERE drug_id=1").fetchone()
        self.assertIsNotNone(linked)
        con.execute("INSERT INTO stock_movements(drug_id, change_units, reason, transaction_date) VALUES (1,200,'receive','2026-05-01')")
        con.execute("INSERT INTO stock_movements(drug_id, change_units, reason, transaction_date) VALUES (1,-20,'dispense','2026-05-05')")
        may_bal = _row(con, "SELECT closing FROM v_stock_daily WHERE drug_id=1 AND day='2026-05-05'")
        self.assertEqual(may_bal["closing"], 180)
        con.close()

    def test_fhir_r4_bundle_and_outbox_and_ssrf(self):
        # SSRF checks
        self.assertFalse(ds.validate_outbound_url("http://169.254.169.254/latest/meta-data")[0])
        self.assertFalse(ds.validate_outbound_url("https://127.0.0.1:8000/fhir", allow_lan=False)[0])
        self.assertTrue(ds.validate_outbound_url("http://192.168.1.50:9000/webhook", allow_lan=True)[0])
        self.assertTrue(ds.validate_outbound_url("https://api-uat.dha.go.ke/fhir/r4")[0])

        db_path = self._fresh_schema_db("fhir.db")
        con = cdb.get_connection(db_path)
        con.execute("INSERT INTO settings(key, value) VALUES ('facility_name','Test Facility'),('mfl_code','99901'),('sha_provider_code','SHA-99') ON CONFLICT(key) DO UPDATE SET value=excluded.value")
        doc_id = con.execute("INSERT INTO users(name, username, role, reg_no) VALUES ('Dr Test','drtest','doctor','KMPDC-999')").lastrowid
        id_enc, id_h, sha_enc, sha_h = cdb.store_patient_pii("44556677", "SHA-7788")
        pid = con.execute(
            "INSERT INTO patients(opd_no, full_name, age_years, sex, id_number, id_number_hash, sha_number, sha_number_hash, nupi, hie_consent)"
            " VALUES ('OPD10','Amina Yusuf',32,'F',?,?,?,?,?,1)",
            (id_enc, id_h, sha_enc, sha_h, "NUPI-7788"),
        ).lastrowid
        vid = con.execute(
            "INSERT INTO visits(patient_id, payer, reason, current_station, sha_preauth_code, sha_case_code, outcome, closed_at)"
            " VALUES (?,'sha','Fever','done','PA-123','OP-OUT-01','treated',datetime('now','localtime'))",
            (pid,),
        ).lastrowid
        assert vid is not None
        con.execute("INSERT INTO vitals(visit_id, weight_kg, height_cm, bmi, temp_c, bp_sys, bp_dia, pulse, taken_by) VALUES (?,62,165,22.8,38.2,120,80,88,?)", (vid, doc_id))
        dx_id = con.execute("INSERT INTO diagnoses(name, code, icd11_code, icd10_code, is_notifiable) VALUES ('Malaria','1F40','1F40','B54',1)").lastrowid
        cid = con.execute("INSERT INTO consultations(visit_id, doctor_id, complaint) VALUES (?,?,'Fever')", (vid, doc_id)).lastrowid
        con.execute("INSERT INTO consultation_diagnoses(consultation_id, diagnosis_id) VALUES (?,?)", (cid, dx_id))
        lt_id = con.execute("INSERT INTO lab_tests(name, loinc_code, price) VALUES ('BS for malaria','51587-4',200)").lastrowid
        lr_id = con.execute("INSERT INTO lab_requests(visit_id, test_id, status) VALUES (?,?,'done')", (vid, lt_id)).lastrowid
        con.execute("INSERT INTO lab_results(request_id, result_text, entered_by) VALUES (?,'positive',?)", (lr_id, doc_id))
        dr_id = con.execute("INSERT INTO drugs(name, strength, unit, price_per_unit) VALUES ('AL','20/120mg','course',0)").lastrowid
        con.execute("INSERT INTO prescriptions(visit_id, drug_id, dose, route, frequency, duration_days, qty, status) VALUES (?,?,'1 tab','PO','BD',3,1,'dispensed')", (vid, dr_id))
        bid = con.execute("INSERT INTO bills(visit_id, payer, total, status, cleared_for_pharmacy) VALUES (?,'sha',200,'sha_pending',1)", (vid,)).lastrowid
        con.execute("INSERT INTO bill_items(bill_id, item_type, item_ref_id, description, qty, unit_price, amount) VALUES (?,'lab_test',?,'BS for malaria',1,200,200)", (bid, lt_id))
        con.commit()

        bundle = ds.build_fhir_bundle(con, vid)
        self.assertEqual(bundle["resourceType"], "Bundle")
        rtypes = [e["resource"]["resourceType"] for e in bundle["entry"]]
        for req_type in ("Organization", "Patient", "Coverage", "Encounter", "Observation", "Condition", "DiagnosticReport", "MedicationRequest", "Claim"):
            self.assertIn(req_type, rtypes)
        cond = next(e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == "Condition")
        self.assertEqual(cond["code"]["coding"][0]["code"], "1F40")

        # Outbox idempotency
        id1 = ds.enqueue_outbox(con, "dha_hie", "visit_bundle", vid, bundle, "Bundle", f"fhir-visit:{vid}")
        id2 = ds.enqueue_outbox(con, "dha_hie", "visit_bundle", vid, bundle, "Bundle", f"fhir-visit:{vid}")
        self.assertIsNotNone(id1)
        self.assertIsNone(id2)
        con.close()

    def test_seed_and_init_prod_scripts(self):
        demo_db = os.path.join(self.tmp, "demo_seed.db")
        env = dict(os.environ, HMS_DB=demo_db, HMS_DEMO_PASSWORD="DemoPass99")
        subprocess.run([sys.executable, os.path.join(HMS_DIR, "seed.py")], cwd=HMS_DIR, env=env, check=True)
        con = cdb.get_connection(demo_db)
        self.assertEqual(cdb.get_facility_settings(con)["is_demo"], "1")
        self.assertGreater(int(_scalar(con, "SELECT COUNT(*) FROM patients")), 0)
        self.assertGreater(int(_scalar(con, "SELECT COUNT(*) FROM store_items")), 0)
        self.assertGreater(int(_scalar(con, "SELECT COUNT(*) FROM store_batches WHERE transaction_date LIKE '%-05-%'")), 0)
        self.assertIsNotNone(con.execute("SELECT id FROM users WHERE username='storekeeper'").fetchone())
        self.assertIsNotNone(con.execute("SELECT id FROM users WHERE username='incharge'").fetchone())
        self.assertGreater(int(_scalar(con, "SELECT COUNT(*) FROM user_permissions")), 0)
        self.assertGreater(int(_scalar(con, "SELECT COUNT(*) FROM staff_roster")), 0)
        self.assertGreater(int(_scalar(con, "SELECT COUNT(*) FROM anc_profiles")), 0)
        self.assertGreater(int(_scalar(con, "SELECT COUNT(*) FROM partograph_entries")), 0)
        self.assertGreater(int(_scalar(con, "SELECT COUNT(*) FROM immunisation_records")), 0)
        self.assertGreater(int(_scalar(con, "SELECT COUNT(*) FROM theatre_cases")), 0)
        self.assertGreater(int(_scalar(con, "SELECT COUNT(*) FROM home_visits")), 0)
        con.close()

        wiz_db = os.path.join(self.tmp, "prod_wiz.db")
        env2 = dict(os.environ, HMS_DB=wiz_db)
        subprocess.run([sys.executable, os.path.join(HMS_DIR, "init_prod.py"), "--wizard"], cwd=HMS_DIR, env=env2, check=True)
        wcon = cdb.get_connection(wiz_db)
        self.assertEqual(cdb.get_facility_settings(wcon)["onboarding_complete"], "0")
        self.assertEqual(int(_scalar(wcon, "SELECT COUNT(*) FROM users")), 0)
        wcon.close()

    def test_phase_b2_schema_and_module_presets_offline(self):
        db = os.path.join(self.tmp, "b2_mig.db")
        con = cdb.get_connection(db)
        with open(os.path.join(HMS_DIR, "schema.sql"), encoding="utf-8") as f:
            con.executescript(f.read())
        cdb.migrate_db(con)
        for tbl in ("stock_takes", "stock_take_items", "store_items", "store_batches"):
            ok = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone()
            self.assertIsNotNone(ok, f"Missing table {tbl}")
        fac = cdb.get_facility_settings(con)
        self.assertIn("licensed_modules", fac)
        self.assertIn("next_stock_take_no", fac)
        con.close()

    def test_phase_b4_bed_charges_fhir_and_migration(self):
        db = os.path.join(self.tmp, "b4_unit.db")
        con = cdb.get_connection(db)
        with open(os.path.join(HMS_DIR, "schema.sql"), encoding="utf-8") as f:
            con.executescript(f.read())
        cdb.migrate_db(con)
        cdb.migrate_db(con)  # idempotent second pass

        for tbl in ("wards", "beds", "admissions", "bed_transfers", "ward_rounds",
                    "inpatient_med_admins", "imaging_studies", "imaging_requests", "imaging_reports"):
            self.assertIsNotNone(
                con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)).fetchone(),
                f"Missing table {tbl}",
            )

        doc_id = _insert_id(con, "INSERT INTO users(name, username, role) VALUES ('Dr IPD','dripd','doctor')")
        rad_id = _insert_id(con, "INSERT INTO users(name, username, role) VALUES ('Rad Tech','radtech','radiographer')")
        pid = _insert_id(con, "INSERT INTO patients(opd_no, full_name, sha_number, hie_consent) VALUES ('OPD88','Jane IPD','SHA-88',1)")
        vid = _insert_id(
            con,
            "INSERT INTO visits(patient_id, care_setting, payer, current_station, outcome) VALUES (?,'inpatient','sha','ward','admitted')",
            (pid,),
        )
        w1 = _insert_id(con, "INSERT INTO wards(name, ward_type, default_daily_rate) VALUES ('Male Ward','male',600)")
        w2 = _insert_id(con, "INSERT INTO wards(name, ward_type, default_daily_rate) VALUES ('Private Ward','private',1500)")
        b1 = _insert_id(con, "INSERT INTO beds(ward_id, bed_code, status) VALUES (?,'M-01','occupied')", (w1,))
        b2 = _insert_id(con, "INSERT INTO beds(ward_id, bed_code, status) VALUES (?,'P-01','occupied')", (w2,))

        adm_id = _insert_id(
            con,
            "INSERT INTO admissions(visit_id, ward_id, bed_id, admitting_doctor_id, status, admitted_at)"
            " VALUES (?,?,?,?,'active','2026-05-01 08:00:00')",
            (vid, w2, b2, doc_id),
        )
        # Segment 1: 26 hours -> 2 days @ 600 = 1200; Segment 2: 25 hours -> 2 days @ 1500 = 3000
        con.execute(
            "INSERT INTO bed_transfers(admission_id, from_bed_id, to_bed_id, daily_rate, started_at, ended_at)"
            " VALUES (?,NULL,?,600,'2026-05-01 08:00:00','2026-05-02 10:00:00')",
            (adm_id, b1),
        )
        con.execute(
            "INSERT INTO bed_transfers(admission_id, from_bed_id, to_bed_id, daily_rate, started_at, ended_at)"
            " VALUES (?,?,?,1500,'2026-05-02 10:00:00','2026-05-03 11:00:00')",
            (adm_id, b1, b2),
        )
        segs = cdb.compute_admission_bed_charges(con, vid)
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0]["days"], 2)
        self.assertEqual(segs[0]["amount"], 1200.0)
        self.assertEqual(segs[1]["days"], 2)
        self.assertEqual(segs[1]["amount"], 3000.0)

        # Imaging DiagnosticReport in Kenya Core FHIR R4 bundle
        sid = _insert_id(con, "INSERT INTO imaging_studies(name, modality, loinc_code, price) VALUES ('Chest X-Ray','X-Ray','36643-5',1200)")
        ir_id = _insert_id(con, "INSERT INTO imaging_requests(visit_id, study_id, status, requested_by) VALUES (?,?,'reported',?)", (vid, sid, doc_id))
        con.execute(
            "INSERT INTO imaging_reports(request_id, findings, impression, critical_flag, reported_by) VALUES (?,'Right pneumothorax','Pneumothorax',1,?)",
            (ir_id, rad_id),
        )
        con.commit()

        bundle = ds.build_fhir_bundle(con, vid)
        enc = next(e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == "Encounter")
        self.assertEqual(enc["class"]["code"], "IMP")
        self.assertTrue(enc.get("location"))
        reports = [e["resource"] for e in bundle["entry"] if e["resource"]["resourceType"] == "DiagnosticReport"]
        self.assertTrue(any(r.get("category", [{}])[0].get("coding", [{}])[0].get("code") == "RAD" for r in reports))
        self.assertTrue(any("[CRITICAL]" in (r.get("conclusion") or "") for r in reports))
        con.close()

    def test_phase_c_schema_and_permissions_offline(self):
        self.assertEqual(cdb.HMS_VERSION, "1.5.0")
        self.assertIn("night_pharmacy_incharge", dict(cdb.SUBROLE_PERMS))
        self.assertIn("approve_lpo", dict(cdb.SUBROLE_PERMS))
        self.assertIn("night", dict(cdb.SHIFT_SCOPES))

        db = self._fresh_schema_db("phase_c_mig.db")
        con = cdb.get_connection(db)
        cdb.migrate_db(con)  # second idempotent pass
        phase_c_tables = (
            "user_permissions",
            "staff_roster",
            "anc_profiles",
            "anc_visits",
            "deliveries",
            "partograph_entries",
            "immunisation_records",
            "theatre_cases",
            "theatre_vitals",
            "theatre_consumables",
            "home_visits",
        )
        for tbl in phase_c_tables:
            self.assertTrue(cdb._has_table(con, tbl), f"Missing Phase C table {tbl}")
        self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
        con.close()


@unittest.skipUnless(HAS_FASTAPI, "FastAPI/httpx not installed in this Python runtime (runs in VS Code)")
class FastAPIWorkflowTests(unittest.TestCase):
    def setUp(self):
        assert TestClient is not None
        self.tmp = tempfile.mkdtemp(prefix="hms_http_")
        self.db_path = os.path.join(self.tmp, "http_test.db")
        os.environ["HMS_DB"] = self.db_path
        os.environ["HMS_FIELD_KEY"] = "http-test-field-key-2026"
        os.environ["HMS_SECRET"] = "http-test-session-secret-2026"
        os.environ["HMS_WIFI_CHECK_DISABLE"] = "1"
        ds._PROBE_CACHE.update({"ts": 0.0, "online": False, "detail": "Not checked", "env": "offline"})
        ds._WIFI_CACHE.update({"ts": 0.0, "online": False, "detail": "Not checked"})
        ds._TOKEN_CACHE.update({"token": "", "expires_at": 0.0})
        subprocess.run([sys.executable, os.path.join(HMS_DIR, "init_prod.py"), "--wizard"], cwd=HMS_DIR, env=os.environ, check=True)
        for mod_name in ("slice6", "slice5", "slice4d", "slice4c", "slice4b", "slice4", "slice3", "slice2", "main"):
            sys.modules.pop(mod_name, None)
        import main
        main._RATE_BUCKETS.clear()
        self.main = main
        self.client = TestClient(main.app)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _extract_csrf(html: str) -> str:
        m = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
        return m.group(1) if m else ""

    def test_onboarding_lock_csrf_rbac_void_and_external_api(self):
        # 0. Offline static assets must be bundled and served locally
        self.assertTrue(self.main.LOCAL_ASSETS, "Expected static/tailwind.js and static/htmx.min.js for offline UI")
        self.assertEqual(self.client.get("/static/tailwind.js").status_code, 200)
        self.assertEqual(self.client.get("/static/htmx.min.js").status_code, 200)

        # 1. Onboarding opens when onboarding_complete=0
        r = self.client.get("/onboarding")
        self.assertEqual(r.status_code, 200)
        self.assertIn("/static/tailwind.js", r.text)
        csrf = self._extract_csrf(r.text)
        self.assertTrue(csrf)

        # CSRF must reject missing token
        bad = self.client.post("/onboarding", data={"facility_name": "X", "admin_name": "A", "admin_username": "adm", "admin_password": "AdminPass99"})
        self.assertEqual(bad.status_code, 403)

        # Complete onboarding cleanly
        ok = self.client.post("/onboarding", data={
            "csrf_token": csrf,
            "facility_name": "Amani Medical Centre",
            "facility_subtitle": "Outpatient Clinic",
            "registration_cert_no": "KMPDC-F-999",
            "mfl_code": "19999",
            "sha_provider_code": "SHA-999",
            "opd_prefix": "AMN",
            "next_opd_no": "10",
            "next_receipt_no": "50",
            "billing_mode": "internal",
            "dha_env": "offline",
            "plan_tier": "core_trial",
            "admin_name": "Facility Admin",
            "admin_username": "amani.admin",
            "admin_password": "StrongAdmin99",
        }, follow_redirects=False)
        self.assertEqual(ok.status_code, 303)

        # Onboarding is now permanently locked (404)
        self.assertEqual(self.client.get("/onboarding").status_code, 404)

        # 2. Sign in as admin
        login_pg = self.client.get("/login")
        csrf = self._extract_csrf(login_pg.text)
        res = self.client.post("/login", data={"csrf_token": csrf, "username": "amani.admin", "password": "StrongAdmin99"}, follow_redirects=True)
        self.assertIn("Amani Medical Centre", res.text)
        self.assertNotIn("DEMO ENVIRONMENT", res.text)

        # 2b. Modules overview page must render cleanly
        mod_pg = self.client.get("/admin/modules")
        self.assertEqual(mod_pg.status_code, 200)
        self.assertIn("Patient care", mod_pg.text)

        # 3. Create API client and verify /api/v1 external Rx flow
        ipg = self.client.get("/admin/integrations")
        csrf = self._extract_csrf(ipg.text)
        ires = self.client.post("/admin/integrations/add", data={
            "csrf_token": csrf,
            "name": "External ERP",
            "scopes": "rx:write,billing:read,billing:clear",
        }, follow_redirects=True)
        tok_match = re.search(r'(hms_[A-Za-z0-9_-]{20,})', ires.text)
        assert tok_match is not None
        token = tok_match.group(1)

        # Seed a drug into DB for external Rx test
        con = cdb.get_connection(self.db_path)
        did = con.execute("INSERT INTO drugs(name, strength, form, unit, price_per_unit) VALUES ('Amoxyl','500mg','capsule','capsule',15)").lastrowid
        assert did is not None
        con.commit()
        con.close()

        api_res = self.client.post(
            "/api/v1/external/rx",
            headers={"Authorization": f"Bearer {token}"},
            json={"full_name": "External Patient", "external_ref": "EXT-101", "items": [{"drug_id": int(did), "qty": 10}]},
        )
        self.assertEqual(api_res.status_code, 200)
        vid = api_res.json()["visit_id"]
        chg = self.client.get(f"/api/v1/visits/{vid}/charges", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(chg.status_code, 200)
        self.assertEqual(chg.json()["total"], 150.0)

        # 4. UI Polish: Compact icon left rail + Universal Dark mode toggle + Dual Wi-Fi/DHA badge
        self.assertIn("toggleTheme", mod_pg.text)
        self.assertIn("side-rail", mod_pg.text)
        self.assertIn("Wi-Fi", mod_pg.text)

    def _complete_onboarding_and_staff(self):
        pg = self.client.get("/onboarding")
        csrf = self._extract_csrf(pg.text)
        self.client.post("/onboarding", data={
            "csrf_token": csrf,
            "facility_name": "Munyanza Pilot Clinic",
            "facility_subtitle": "Outpatient Clinic",
            "registration_cert_no": "KMPDC-01",
            "mfl_code": "16045",
            "sha_provider_code": "",
            "opd_prefix": "OPD",
            "next_opd_no": "1",
            "next_receipt_no": "1",
            "billing_mode": "internal",
            "dha_env": "offline",
            "plan_tier": "core_trial",
            "admin_name": "Admin User",
            "admin_username": "admin1",
            "admin_password": "StrongAdmin99",
        }, follow_redirects=False)
        lpg = self.client.get("/login")
        csrf = self._extract_csrf(lpg.text)
        self.client.post("/login", data={"csrf_token": csrf, "username": "admin1", "password": "StrongAdmin99"}, follow_redirects=True)
        # Create staff accounts directly for workflow isolation
        con = cdb.get_connection(self.db_path)
        for nm, un, rl in [
            ("Patrick Store", "store1", "storekeeper"),
            ("Hospital Owner", "owner1", "owner"),
            ("Main Pharm", "pharm1", "pharmacy"),
            ("Shift Incharge", "incharge1", "incharge"),
            ("Clinic Approver", "approver1", "approver"),
        ]:
            uid = con.execute(
                f"INSERT INTO users(name, username, password_hash, role, must_change_password, last_password_change) VALUES (?,?,?,?,0,{cdb.NOW})",
                (nm, un, cu.hash_password("StaffPass99"), rl),
            ).lastrowid
            con.execute("INSERT INTO user_roles(user_id, role) VALUES (?,?)", (uid, rl))
        con.commit()
        con.close()

    def _login_as(self, username: str, password: str = "StaffPass99") -> str:
        self.main._RATE_BUCKETS.clear()
        self.client.get("/logout", follow_redirects=False)
        lpg = self.client.get("/login")
        csrf = self._extract_csrf(lpg.text)
        res = self.client.post("/login", data={"csrf_token": csrf, "username": username, "password": password}, follow_redirects=True)
        self.assertEqual(res.status_code, 200)
        return self._extract_csrf(res.text)

    def test_store_donations_backdate_pharmacy_approval_requisitions_and_lpo(self):
        self._complete_onboarding_and_staff()

        # 1. Owner lands on /store cleanly and does NOT have Handover nav clutter
        csrf = self._login_as("owner1")
        owner_home = self.client.get("/store")
        self.assertEqual(owner_home.status_code, 200)
        self.assertNotIn("/handover", owner_home.text)

        # 2. Owner adds Medicine in Store (syncs to Pharmacy drugs + store_items)
        csrf = self._extract_csrf(owner_home.text)
        r_add = self.client.post("/store/items/add", data={
            "csrf_token": csrf,
            "name": "Ceftriaxone",
            "category": "medicine",
            "unit": "vial",
            "reorder_level": "10",
            "default_unit_cost": "120",
            "strength": "1g",
            "form": "injection",
            "selling_price": "250",
            "group_name": "Injectables",
        }, follow_redirects=True)
        self.assertEqual(r_add.status_code, 200)

        con = cdb.get_connection(self.db_path)
        sitem = _row(con, "SELECT * FROM store_items WHERE name LIKE 'Ceftriaxone%'")
        self.assertIsNotNone(sitem["drug_id"])
        drug_id = int(sitem["drug_id"])
        item_id = int(sitem["id"])
        con.close()

        # 3. Storekeeper receives PRICED DONATION backdated to May (2026-05-02), updates selling price to 300, issues 20 straight to Pharmacy
        self._login_as("store1")
        st_pg = self.client.get("/store")
        csrf = self._extract_csrf(st_pg.text)
        r_recv = self.client.post("/store/receive", data={
            "csrf_token": csrf,
            "item_id": str(item_id),
            "source": "donation",
            "transaction_date": "2026-05-02",
            "qty": "100",
            "unit_cost": "95.50",
            "selling_price": "300",
            "donor_or_supplier": "County Donation",
            "invoice_or_ref": "DON-MAY-02",
            "batch_no": "CEF-501",
            "issue_to_pharmacy": "1",
            "issue_qty": "20",
        }, follow_redirects=True)
        self.assertEqual(r_recv.status_code, 200)

        con = cdb.get_connection(self.db_path)
        sb = _row(con, "SELECT * FROM store_batches WHERE item_id=?", (item_id,))
        self.assertEqual(sb["source"], "donation")
        self.assertEqual(sb["transaction_date"], "2026-05-02")
        self.assertEqual(float(sb["unit_cost"]), 95.5)
        self.assertEqual(int(sb["qty_remaining"]), 80)
        dr = _row(con, "SELECT price_per_unit FROM drugs WHERE id=?", (drug_id,))
        self.assertEqual(float(dr["price_per_unit"]), 300.0)
        ph = _row(con, "SELECT old_price, new_price FROM price_history WHERE item_type='drug' AND item_id=?", (drug_id,))
        self.assertEqual((float(ph["old_price"]), float(ph["new_price"])), (250.0, 300.0))
        dbatch = _row(con, "SELECT * FROM drug_batches WHERE drug_id=? AND store_batch_id=?", (drug_id, sb["id"]))
        self.assertEqual(int(dbatch["qty_remaining"]), 20)
        self.assertEqual(dbatch["approval_status"], "approved")
        con.close()

        # 4. Pharmacist keys a direct purchase -> enters 'pending' queue; Storekeeper approves
        self._login_as("pharm1")
        ph_pg = self.client.get("/pharmacy/drugs")
        csrf = self._extract_csrf(ph_pg.text)
        self.client.post("/pharmacy/stock/receive", data={
            "csrf_token": csrf,
            "drug_id": str(drug_id),
            "source": "purchase",
            "transaction_date": "2026-05-10",
            "qty": "15",
            "unit_cost": "140",
            "donor_or_supplier": "Urgent Chemist",
            "batch_no": "URG-1",
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        pend = _row(con, "SELECT id, approval_status FROM drug_batches WHERE batch_no='URG-1'")
        self.assertEqual(pend["approval_status"], "pending")
        pend_id = int(pend["id"])
        con.close()

        # Storekeeper approves pending purchase
        self._login_as("store1")
        st_pg = self.client.get("/store")
        csrf = self._extract_csrf(st_pg.text)
        self.client.post(f"/store/pharmacy-batch/{pend_id}/decide", data={
            "csrf_token": csrf,
            "decision": "approved",
            "approval_note": "Verified invoice",
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        pend2 = _row(con, "SELECT approval_status FROM drug_batches WHERE id=?", (pend_id,))
        self.assertEqual(pend2["approval_status"], "approved")
        con.close()

        # 5. Department Issue Requisition -> Storekeeper direct issue blocked -> In-Charge Approves -> Storekeeper Issues -> Pharmacy Confirms
        self._login_as("pharm1")
        rq_pg = self.client.get("/store/requisitions")
        csrf = self._extract_csrf(rq_pg.text)
        self.client.post("/store/requisitions/new", data={
            "csrf_token": csrf,
            "department": "pharmacy",
            "item_id": str(item_id),
            "qty_requested": "10",
            "transaction_date": "2026-05-12",
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        req_id = int(_scalar(con, "SELECT id FROM issue_requisitions ORDER BY id DESC LIMIT 1"))
        self.assertEqual(_scalar(con, "SELECT status FROM issue_requisitions WHERE id=?", (req_id,)), "requested")
        con.close()

        # Storekeeper CANNOT issue an unapproved requisition and CANNOT submit self-requisitions
        self._login_as("store1")
        csrf = self._extract_csrf(self.client.get("/store/requisitions").text)
        self.client.post(f"/store/requisitions/{req_id}/issue", data={"csrf_token": csrf, "qty_issued": "10"}, follow_redirects=True)
        self.client.post("/store/requisitions/new", data={
            "csrf_token": csrf, "department": "general", "item_id": str(item_id), "qty_requested": "5",
        }, follow_redirects=False)
        con = cdb.get_connection(self.db_path)
        self.assertEqual(_scalar(con, "SELECT status FROM issue_requisitions WHERE id=?", (req_id,)), "requested")
        con.close()

        # In-Charge approves via /incharge workspace
        self._login_as("incharge1")
        ic_pg = self.client.get("/incharge")
        self.assertEqual(ic_pg.status_code, 200)
        self.assertIn("REQ-", ic_pg.text)
        csrf = self._extract_csrf(ic_pg.text)
        self.client.post(f"/store/requisitions/{req_id}/approve", data={"csrf_token": csrf, "approval_note": "Approved for dispensary"}, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        self.assertEqual(_scalar(con, "SELECT status FROM issue_requisitions WHERE id=?", (req_id,)), "approved")
        con.close()

        # Storekeeper now issues approved requisition -> Pharmacy confirms
        self._login_as("store1")
        csrf = self._extract_csrf(self.client.get("/store/requisitions").text)
        self.client.post(f"/store/requisitions/{req_id}/issue", data={"csrf_token": csrf, "qty_issued": "10"}, follow_redirects=True)

        self._login_as("pharm1")
        csrf = self._extract_csrf(self.client.get("/store/requisitions").text)
        self.client.post(f"/store/requisitions/{req_id}/confirm", data={"csrf_token": csrf, "qty_confirmed": "10"}, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        # Pharmacy total: 20 (direct) + 15 (approved direct purchase) + 10 (confirmed requisition) = 45
        import slice3 as s3
        self.assertEqual(s3.stock_of(con, drug_id), 45)
        con.close()

        # 6. LPO Maker-Checker: Storekeeper creates -> Storekeeper self-approve blocked -> Owner approves -> GRN received
        self._login_as("store1")
        csrf = self._extract_csrf(self.client.get("/store/lpos").text)
        self.client.post("/store/lpos/new", data={
            "csrf_token": csrf,
            "supplier_name": "MEDS Ltd",
            "item_id": str(item_id),
            "qty_ordered": "50",
            "unit_cost": "110",
            "transaction_date": "2026-05-15",
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        lpo_id = int(_scalar(con, "SELECT id FROM purchase_requisitions ORDER BY id DESC LIMIT 1"))
        con.close()

        # Self-approval attempt by Storekeeper must NOT succeed
        csrf = self._extract_csrf(self.client.get("/store/lpos").text)
        self.client.post(f"/store/lpos/{lpo_id}/approve", data={"csrf_token": csrf}, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        self.assertEqual(_scalar(con, "SELECT status FROM purchase_requisitions WHERE id=?", (lpo_id,)), "pending_approval")
        con.close()

        # Owner approves & Storekeeper prints + records GRN
        self._login_as("owner1")
        csrf = self._extract_csrf(self.client.get("/store/lpos").text)
        self.client.post(f"/store/lpos/{lpo_id}/approve", data={"csrf_token": csrf}, follow_redirects=True)
        pr_res = self.client.get(f"/store/lpos/{lpo_id}/print")
        self.assertEqual(pr_res.status_code, 200)
        self.assertIn("LPO-", pr_res.text)

        self._login_as("store1")
        csrf = self._extract_csrf(self.client.get("/store/lpos").text)
        self.client.post(f"/store/lpos/{lpo_id}/receive", data={
            "csrf_token": csrf,
            "delivery_note_no": "DN-778",
            "qty_received": "50",
            "unit_cost": "110",
            "transaction_date": "2026-05-16",
            "batch_no": "MEDS-50",
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        self.assertEqual(_scalar(con, "SELECT status FROM purchase_requisitions WHERE id=?", (lpo_id,)), "received")
        con.close()

        # 7. Equipment Register & Store Ledger check
        csrf = self._extract_csrf(self.client.get("/store/equipment").text)
        self.client.post("/store/equipment/add", data={
            "csrf_token": csrf,
            "asset_tag": "EQ-901",
            "name": "Autoclave Sterilizer",
            "location": "Sterilization Room",
            "unit_cost": "45000",
            "acquired_date": "2026-05-03",
            "source": "donation",
        }, follow_redirects=True)
        led_res = self.client.get("/store/ledger?from_date=2026-05-01")
        self.assertEqual(led_res.status_code, 200)
        self.assertIn("County Donation", led_res.text)

    def test_phase_b2_stock_take_csv_labels_reports_and_module_presets(self):
        self._complete_onboarding_and_staff()

        # 1. Production license lock prevents changing modules without HMS_DEV_KEY
        csrf = self._login_as("admin1", "StrongAdmin99")
        locked_res = self.client.post("/admin/modules/preset", data={"csrf_token": csrf, "preset": "standalone_store"}, follow_redirects=False)
        self.assertEqual(locked_res.status_code, 403)

        # Unlock via HMS_DEV_KEY and switch to standalone_store -> /pharmacy returns 404, /store works
        os.environ["HMS_DEV_KEY"] = "vendor-dev-secret-2026"
        try:
            mpg = self.client.get("/admin/modules")
            csrf = self._extract_csrf(mpg.text)
            self.client.post("/admin/modules/dev-unlock", data={"csrf_token": csrf, "dev_key": "vendor-dev-secret-2026"}, follow_redirects=True)
            csrf = self._extract_csrf(self.client.get("/admin/modules").text)
            self.client.post("/admin/modules/preset", data={"csrf_token": csrf, "preset": "standalone_store"}, follow_redirects=True)
            self.assertEqual(self.client.get("/store").status_code, 200)
            self.assertEqual(self.client.get("/pharmacy").status_code, 404)

            # Switch back to full_hospital for full Phase B2 test
            csrf = self._extract_csrf(self.client.get("/admin/modules").text)
            self.client.post("/admin/modules/preset", data={"csrf_token": csrf, "preset": "full_hospital"}, follow_redirects=True)
        finally:
            os.environ.pop("HMS_DEV_KEY", None)

        # 2. CSV Bulk Import (bad row blocked, valid May opening batch committed)
        self._login_as("store1")
        imp_pg = self.client.get("/store/import")
        self.assertEqual(imp_pg.status_code, 200)
        tmpl = self.client.get("/store/import/template.csv")
        self.assertEqual(tmpl.status_code, 200)
        csrf = self._extract_csrf(imp_pg.text)

        bad_csv = "name,category,unit,qty,unit_cost,source,transaction_date\nBadItem,invalid_cat,box,10,50,opening_balance,2026-05-01"
        bad_prev = self.client.post("/store/import/preview", data={"csrf_token": csrf, "csv_text": bad_csv})
        self.assertIn("Validation Errors", bad_prev.text)

        good_csv = (
            "name,category,unit,strength,form,selling_price,reorder_level,qty,unit_cost,source,transaction_date,batch_no,expiry_date,supplier_or_donor\n"
            "=EvilFormula,non_pharm,box,,, ,5,20,400,opening_balance,2026-05-01,EVL-1,2026-12-15,May Count\n"
            "Azithromycin,medicine,tablet,500mg,tablet,45,20,100,18.50,donation,2026-05-04,AZM-01,2026-12-20,County Donation\n"
        )
        prev_res = self.client.post("/store/import/preview", data={"csrf_token": csrf, "csv_text": good_csv})
        self.assertEqual(prev_res.status_code, 200)
        self.assertIn("Commit Import to Store", prev_res.text)
        csrf = self._extract_csrf(prev_res.text)
        self.client.post("/store/import/commit", data={"csrf_token": csrf, "csv_text": good_csv}, follow_redirects=True)

        con = cdb.get_connection(self.db_path)
        az = _row(con, "SELECT id, drug_id FROM store_items WHERE name LIKE 'Azithromycin%'")
        az_id = int(az["id"])
        con.close()

        # 3. Physical Stock-Take (May 10 reconciliation adjusts Azithromycin from 100 -> 115)
        st_pg = self.client.get("/store/stock-take")
        csrf = self._extract_csrf(st_pg.text)
        start_res = self.client.post("/store/stock-take/start", data={
            "csrf_token": csrf,
            "location": "store",
            "take_date": "2026-05-10",
            "note": "May Physical Verification",
        }, follow_redirects=True)
        self.assertEqual(start_res.status_code, 200)

        con = cdb.get_connection(self.db_path)
        take_id = int(_scalar(con, "SELECT id FROM stock_takes ORDER BY id DESC LIMIT 1"))
        line_id = int(_scalar(con, "SELECT id FROM stock_take_items WHERE stock_take_id=? AND store_item_id=?", (take_id, az_id)))
        con.close()

        csrf = self._extract_csrf(start_res.text)
        save_res = self.client.post(f"/store/stock-take/{take_id}/save", data={
            "csrf_token": csrf,
            f"counted_{line_id}": "115",
            f"reason_{line_id}": "Found extra unopened pack",
        }, follow_redirects=True)
        self.assertIn("+15", save_res.text)

        csrf = self._extract_csrf(save_res.text)
        self.client.post(f"/store/stock-take/{take_id}/post", data={"csrf_token": csrf}, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        tot_az = _scalar(con, "SELECT COALESCE(SUM(qty_remaining), 0) FROM store_batches WHERE item_id=?", (az_id,))
        self.assertEqual(int(tot_az), 115)
        con.close()

        # 4. Plain Printable A4 Shelf & Batch Labels (NO QR codes)
        lbl = self.client.get("/store/labels?location=store")
        self.assertEqual(lbl.status_code, 200)
        self.assertIn("AZM-01", lbl.text)
        self.assertIn("KES 45", lbl.text)
        self.assertNotIn("qrcode", lbl.text.lower())

        # 5. Store Reports & Formula-Safe CSV Export
        rep = self.client.get("/store/reports")
        self.assertEqual(rep.status_code, 200)
        self.assertIn("Main Store Valuation", rep.text)
        csv_exp = self.client.get("/store/reports/export.csv")
        self.assertEqual(csv_exp.status_code, 200)
        self.assertIn("'=EvilFormula", csv_exp.text)

    def test_phase_b3_incharge_owner_chemist_summaries_etims_and_moh(self):
        self._complete_onboarding_and_staff()

        # Seed clinical staff + a drug + store lab reagent + diagnosis + service
        con = cdb.get_connection(self.db_path)
        staff_ids = {}
        for nm, un, rl in [
            ("Dr. Jane", "doc1", "doctor"),
            ("Nurse Mary", "nurse1", "nurse"),
            ("Finance Bob", "fin1", "finance"),
            ("Reception Sue", "rec1", "reception"),
            ("Lab Tech", "lab1", "lab"),
        ]:
            uid = _insert_id(
                con,
                f"INSERT INTO users(name, username, password_hash, role, must_change_password, last_password_change) VALUES (?,?,?,?,0,{cdb.NOW})",
                (nm, un, cu.hash_password("StaffPass99"), rl),
            )
            con.execute("INSERT INTO user_roles(user_id, role) VALUES (?,?)", (uid, rl))
            staff_ids[un] = uid
        admin1_id = int(_scalar(con, "SELECT id FROM users WHERE username='admin1'"))
        drug_id = _insert_id(
            con,
            "INSERT INTO drugs(name, strength, form, unit, price_per_unit) VALUES ('Paracetamol','500mg','tablet','tablet',5)",
        )
        reagent_id = _insert_id(
            con,
            "INSERT INTO store_items(name, category, unit, reorder_level, default_unit_cost) VALUES ('Malaria RDT Kit','lab_reagent','kit',5,80)",
        )
        con.execute(
            "INSERT OR IGNORE INTO diagnoses(name, code, icd11_code, icd10_code, is_notifiable) VALUES ('Malaria','B54','1F40','B54',1)"
        )
        dx_id = int(_scalar(con, "SELECT id FROM diagnoses WHERE name='Malaria'"))
        test_id = _insert_id(
            con,
            "INSERT INTO lab_tests(name, price, result_type) VALUES ('Malaria RDT',250,'posneg')",
        )
        proc_id = _insert_id(
            con,
            "INSERT INTO services(name, category, price) VALUES ('Wound Dressing','procedure',300)",
        )
        con.execute("INSERT OR IGNORE INTO services(name, category, price) VALUES ('Consultation','outpatient',200)")
        con.commit()
        con.close()

        # 1. Standalone /chemist/login portal removed; pharm1 signs in cleanly via /login -> /pharmacy
        self.assertEqual(self.client.get("/chemist/login").status_code, 404)
        lpg = self.client.get("/login")
        csrf = self._extract_csrf(lpg.text)
        ok_pharm = self.client.post("/login", data={"csrf_token": csrf, "username": "pharm1", "password": "StaffPass99"}, follow_redirects=False)
        self.assertEqual(ok_pharm.status_code, 303)
        self.assertEqual(ok_pharm.headers["location"], "/pharmacy")

        # Department scoping: Pharmacy CANNOT requisition a lab_reagent under pharmacy
        csrf = self._extract_csrf(self.client.get("/store/requisitions").text)
        self.client.post("/store/requisitions/new", data={
            "csrf_token": csrf, "department": "pharmacy", "item_id": str(reagent_id), "qty_requested": "5",
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        self.assertEqual(_scalar(con, "SELECT COUNT(*) FROM issue_requisitions"), 0)
        con.close()

        # 2. Owner Dashboard & In-Charge/Approver delegation (plus Admin account protection)
        self._login_as("owner1")
        own_pg = self.client.get("/owner")
        self.assertEqual(own_pg.status_code, 200)
        self.assertIn("Delegate In-Charge", own_pg.text)
        csrf = self._extract_csrf(own_pg.text)

        # Owner delegates incharge + approver to doc1
        self.client.post(f"/owner/staff/{staff_ids['doc1']}/roles", data={
            "csrf_token": csrf, "grant_incharge": "1", "grant_approver": "1",
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        doc_roles = {r[0] for r in con.execute("SELECT role FROM user_roles WHERE user_id=?", (staff_ids["doc1"],)).fetchall()}
        self.assertTrue({"doctor", "incharge", "approver"} <= doc_roles)
        con.close()

        # Owner is strictly forbidden (403) from modifying admin1
        tamper = self.client.post(f"/owner/staff/{admin1_id}/roles", data={"csrf_token": csrf, "grant_incharge": "1"})
        self.assertEqual(tamper.status_code, 403)

        # Approver account lands on /incharge and can view /incharge
        self._login_as("approver1")
        self.assertEqual(self.client.get("/incharge").status_code, 200)

        # 3. Enable optional KRA eTIMS in Admin Settings
        self._login_as("admin1", "StrongAdmin99")
        spg = self.client.get("/admin/settings")
        csrf = self._extract_csrf(spg.text)
        self.client.post("/admin/settings", data={
            "csrf_token": csrf,
            "facility_name": "Munyanza Pilot Clinic",
            "facility_subtitle": "Outpatient Clinic",
            "opd_prefix": "OPD",
            "next_opd_no": "1",
            "receipt_mode": "auto",
            "next_receipt_no": "1",
            "billing_mode": "internal",
            "dha_env": "offline",
            "dha_base_url": "https://api-uat.dha.go.ke",
            "password_max_age_days": "90",
            "idle_timeout_seconds": "600",
            "allow_pharmacy_direct_stock": "1",
            "pharmacy_pending_dispensable": "1",
            "etims_enabled": "1",
            "etims_pin": "P051234567X",
            "etims_bhf_id": "00",
            "etims_api_url": "http://127.0.0.1:8088/etims/saveSales",
        }, follow_redirects=True)

        # 4. Clinical -> Doctor (Pending Lab warning + Urgent Rx + Proofread Summary) -> Nurse Summary -> Finance Summary + eTIMS -> MOH Report
        self._login_as("rec1")
        csrf = self._extract_csrf(self.client.get("/reception").text)
        self.client.post("/reception/register", data={
            "csrf_token": csrf,
            "full_name": "John Otieno",
            "age_years": "32",
            "sex": "M",
            "purpose": "consultation",
            "payer": "cash",
            "reason": "High fever",
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        visit_id = int(_scalar(con, "SELECT id FROM visits ORDER BY id DESC LIMIT 1"))
        con.close()

        self._login_as("fin1")
        csrf = self._extract_csrf(self.client.get("/finance").text)
        self.client.post(f"/finance/check/{visit_id}", data={"csrf_token": csrf, "outcome": "cash"}, follow_redirects=True)

        self._login_as("nurse1")
        csrf = self._extract_csrf(self.client.get("/triage").text)
        self.client.post(f"/triage/save/{visit_id}", data={
            "csrf_token": csrf, "weight_kg": "70", "height_cm": "172", "temp_c": "38.6",
            "bp_sys": "120", "bp_dia": "78", "next": "doctor",
        }, follow_redirects=True)

        # Doctor saves notes, requests lab, sees Pending Lab Warning on consult page while able to prescribe urgent Rx
        self._login_as("doc1")
        csrf = self._extract_csrf(self.client.get(f"/doctor/visit/{visit_id}").text)
        self.client.post(f"/doctor/visit/{visit_id}/notes", data={
            "csrf_token": csrf, "complaint": "Fever x2d", "diagnosis_ids": str(dx_id),
        }, follow_redirects=True)
        self.client.post(f"/doctor/visit/{visit_id}/lab", data={
            "csrf_token": csrf, "test_ids": str(test_id),
        }, follow_redirects=True)
        doc_pg = self.client.get(f"/doctor/visit/{visit_id}")
        self.assertIn("Pending Investigations (1 lab)", doc_pg.text)
        self.assertIn("Proofread Visit Summary", doc_pg.text)
        self.assertIn("toggleTheme", doc_pg.text)

        # Doctor adds urgent Rx and nurse procedure, cancels pending lab to send to Nurse
        self.client.post(f"/doctor/visit/{visit_id}/rx", data={
            "csrf_token": csrf, "drug_id": str(drug_id), "dose": "1g", "route": "PO",
            "frequency": "TDS", "duration_days": "3", "qty": "9",
        }, follow_redirects=True)
        self.client.post(f"/doctor/visit/{visit_id}/order", data={
            "csrf_token": csrf, "service_id": str(proc_id), "qty": "1",
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        lreq_id = int(_scalar(con, "SELECT id FROM lab_requests WHERE visit_id=? LIMIT 1", (visit_id,)))
        ord_id = int(_scalar(con, "SELECT id FROM procedure_orders WHERE visit_id=? LIMIT 1", (visit_id,)))
        con.close()
        self.client.post(f"/doctor/visit/{visit_id}/lab/{lreq_id}/cancel", data={"csrf_token": csrf}, follow_redirects=True)
        self.client.post(f"/doctor/visit/{visit_id}/finish", data={"csrf_token": csrf, "destination": "nurse"}, follow_redirects=True)

        # Nurse sees Completed/Remaining summary, marks procedure done, finishes to Finance
        self._login_as("nurse1")
        np_pg = self.client.get(f"/nurse/visit/{visit_id}")
        self.assertIn("Procedures Remaining", np_pg.text)
        csrf = self._extract_csrf(np_pg.text)
        self.client.post(f"/nurse/visit/{visit_id}/order/{ord_id}/done", data={"csrf_token": csrf}, follow_redirects=True)
        self.client.post(f"/nurse/visit/{visit_id}/finish", data={"csrf_token": csrf}, follow_redirects=True)

        # Finance sees Clinical Care Summary on bill page, receives payment -> queues kra_etims outbox entry
        self._login_as("fin1")
        bill_pg = self.client.get(f"/billing/visit/{visit_id}")
        self.assertIn("Clinical Care Summary", bill_pg.text)
        self.assertIn("Wound Dressing", bill_pg.text)
        con = cdb.get_connection(self.db_path)
        total = float(_scalar(con, "SELECT total FROM bills WHERE visit_id=?", (visit_id,)))
        con.close()
        csrf = self._extract_csrf(bill_pg.text)
        self.client.post(f"/billing/visit/{visit_id}/pay", data={
            "csrf_token": csrf, "method": "cash", "amount": str(total),
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        etims_cnt = int(_scalar(con, "SELECT COUNT(*) FROM sync_outbox WHERE target='kra_etims'"))
        self.assertEqual(etims_cnt, 1)
        con.close()

        # 5. MOH 204B & SHA Report + CSV export
        moh_pg = self.client.get("/reports/moh-sha")
        self.assertEqual(moh_pg.status_code, 200)
        self.assertIn("Malaria", moh_pg.text)
        self.assertIn("NOTIFIABLE", moh_pg.text)
        moh_csv = self.client.get("/reports/moh-sha/export.csv")
        self.assertEqual(moh_csv.status_code, 200)
        self.assertIn("Malaria", moh_csv.text)

    def test_phase_b4_inpatient_wards_and_radiology(self):
        self._complete_onboarding_and_staff()

        # Setup clinical + radiographer staff and baseline catalog items
        con = cdb.get_connection(self.db_path)
        for nm, un, rl in [
            ("Rec B4", "rec_b4", "reception"),
            ("Fin B4", "fin_b4", "finance"),
            ("Nurse B4", "nurse_b4", "nurse"),
            ("Dr B4", "doc_b4", "doctor"),
            ("Rad B4", "rad_b4", "radiographer"),
        ]:
            u_id = _insert_id(
                con,
                f"INSERT INTO users(name, username, password_hash, role, reg_no, must_change_password, last_password_change) VALUES (?,?,?,?,?,0,{cdb.NOW})",
                (nm, un, cu.hash_password("StaffPass99"), rl, f"REG-{un.upper()}"),
            )
            con.execute("INSERT INTO user_roles(user_id, role) VALUES (?,?)", (u_id, rl))
        con.execute("INSERT OR IGNORE INTO diagnoses(name, code, icd11_code) VALUES ('Pneumonia','CA40','CA40')")
        dx_id = int(_scalar(con, "SELECT id FROM diagnoses WHERE name='Pneumonia'"))
        drug_id = _insert_id(con, "INSERT INTO drugs(name, strength, form, unit, price_per_unit) VALUES ('Ceftriaxone','1g','injection','vial',300)")
        con.execute("INSERT INTO drug_batches(drug_id, batch_no, qty_received, qty_remaining, source, approval_status) VALUES (?,'CEF-1',30,30,'purchase','approved')", (drug_id,))
        con.execute("INSERT OR IGNORE INTO services(name, category, price) VALUES ('Consultation','outpatient',200)")
        test_id = _insert_id(con, "INSERT INTO lab_tests(name, price, result_type) VALUES ('HB level',300,'value')")
        proc_id = _insert_id(con, "INSERT INTO services(name, category, price) VALUES ('IV Cannulation','procedure',150)")
        con.commit()
        con.close()

        # 1. Admin configures Wards, Beds & Imaging Catalog (and verifies RBAC)
        csrf = self._login_as("rec_b4")
        self.assertEqual(self.client.get("/wards").status_code, 403)
        self.assertEqual(self.client.get("/imaging").status_code, 403)

        self._login_as("rad_b4")
        cat_pg = self.client.get("/imaging/catalog")
        self.assertEqual(cat_pg.status_code, 200)
        csrf = self._extract_csrf(cat_pg.text)
        self.client.post("/imaging/catalog/add", data={
            "csrf_token": csrf, "name": "Chest X-Ray (PA)", "modality": "X-Ray",
            "body_part": "Chest", "loinc_code": "36643-5", "price": "1200",
        }, follow_redirects=True)

        self._login_as("nurse_b4")
        wpg = self.client.get("/wards")
        self.assertEqual(wpg.status_code, 200)
        csrf = self._extract_csrf(wpg.text)
        self.client.post("/wards/create", data={"csrf_token": csrf, "name": "Male Ward", "ward_type": "male", "default_daily_rate": "600"}, follow_redirects=True)
        self.client.post("/wards/create", data={"csrf_token": csrf, "name": "Private Ward", "ward_type": "private", "default_daily_rate": "1500"}, follow_redirects=True)

        con = cdb.get_connection(self.db_path)
        w_male = int(_scalar(con, "SELECT id FROM wards WHERE name='Male Ward'"))
        w_priv = int(_scalar(con, "SELECT id FROM wards WHERE name='Private Ward'"))
        study_id = int(_scalar(con, "SELECT id FROM imaging_studies WHERE name='Chest X-Ray (PA)'"))
        con.close()

        csrf = self._extract_csrf(self.client.get("/wards").text)
        self.client.post(f"/wards/{w_male}/beds/add", data={"csrf_token": csrf, "bed_code": "M-01"}, follow_redirects=True)
        self.client.post(f"/wards/{w_priv}/beds/add", data={"csrf_token": csrf, "bed_code": "P-01"}, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        b_m01 = int(_scalar(con, "SELECT id FROM beds WHERE bed_code='M-01'"))
        b_p01 = int(_scalar(con, "SELECT id FROM beds WHERE bed_code='P-01'"))
        con.close()

        # 2. Reception -> Finance -> Triage -> Doctor orders Imaging
        self._login_as("rec_b4")
        csrf = self._extract_csrf(self.client.get("/reception").text)
        self.client.post("/reception/register", data={
            "csrf_token": csrf, "full_name": "James Mwenda", "age_years": "45", "sex": "M",
            "purpose": "consultation", "payer": "cash", "reason": "Chest pain and fever",
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        vid = int(_scalar(con, "SELECT id FROM visits ORDER BY id DESC LIMIT 1"))
        con.close()

        self._login_as("fin_b4")
        csrf = self._extract_csrf(self.client.get("/finance").text)
        self.client.post(f"/finance/check/{vid}", data={"csrf_token": csrf, "outcome": "cash"}, follow_redirects=True)

        self._login_as("nurse_b4")
        csrf = self._extract_csrf(self.client.get("/triage").text)
        self.client.post(f"/triage/save/{vid}", data={
            "csrf_token": csrf, "weight_kg": "68", "height_cm": "175", "temp_c": "39.0",
            "bp_sys": "116", "bp_dia": "74", "next": "doctor",
        }, follow_redirects=True)

        self._login_as("doc_b4")
        csrf = self._extract_csrf(self.client.get(f"/doctor/visit/{vid}").text)
        self.client.post(f"/doctor/visit/{vid}/notes", data={
            "csrf_token": csrf, "complaint": "Fever and cough", "diagnosis_ids": str(dx_id),
        }, follow_redirects=True)
        self.client.post(f"/doctor/visit/{vid}/imaging", data={
            "csrf_token": csrf, "study_id": str(study_id), "urgency": "urgent", "clinical_indication": "R/O pneumonia",
        }, follow_redirects=True)
        self.client.post(f"/doctor/visit/{vid}/finish", data={"csrf_token": csrf, "destination": "imaging"}, follow_redirects=True)

        con = cdb.get_connection(self.db_path)
        self.assertEqual(_scalar(con, "SELECT current_station FROM visits WHERE id=?", (vid,)), "imaging")
        ireq_id = int(_scalar(con, "SELECT id FROM imaging_requests WHERE visit_id=?", (vid,)))
        con.close()

        # 3. Radiographer starts scan, uploads scan PNG, flags critical, saves report, returns visit to Doctor
        self._login_as("rad_b4")
        img_pg = self.client.get(f"/imaging/request/{ireq_id}")
        self.assertEqual(img_pg.status_code, 200)
        csrf = self._extract_csrf(img_pg.text)
        self.client.post(f"/imaging/request/{ireq_id}/start", data={"csrf_token": csrf}, follow_redirects=True)
        rep_res = self.client.post(
            f"/imaging/request/{ireq_id}/report",
            data={"csrf_token": csrf, "findings": "Right lower lobe consolidation", "impression": "Lobar pneumonia", "critical_flag": "1"},
            files={"scan_file": ("cxr.png", b"\x89PNG\r\n\x1a\nFAKEPNGDATA", "image/png")},
            follow_redirects=True,
        )
        self.assertEqual(rep_res.status_code, 200)
        self.assertIn("CRITICAL", rep_res.text)
        self.assertEqual(self.client.get(f"/imaging/attachment/{ireq_id}").status_code, 200)
        self.assertEqual(self.client.get(f"/imaging/request/{ireq_id}/print").status_code, 200)

        self.client.post(f"/imaging/visit/{vid}/finish", data={"csrf_token": csrf}, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        self.assertEqual(_scalar(con, "SELECT current_station FROM visits WHERE id=?", (vid,)), "doctor")
        con.close()

        # 4. Doctor sees critical report on consult page and admits patient to Ward Intake
        self._login_as("doc_b4")
        doc_pg = self.client.get(f"/doctor/visit/{vid}")
        self.assertIn("Lobar pneumonia", doc_pg.text)
        self.assertIn("CRITICAL", doc_pg.text)
        csrf = self._extract_csrf(doc_pg.text)
        self.client.post(f"/doctor/visit/{vid}/finish", data={
            "csrf_token": csrf, "destination": "admit", "preferred_ward_id": str(w_male), "admission_note": "IV Abx & O2",
        }, follow_redirects=True)

        # 5. Nurse admits patient to M-01, logs vitals, transfers to P-01, Doctor adds Round/MAR/Lab/Proc and discharges
        self._login_as("nurse_b4")
        wboard = self.client.get("/wards")
        self.assertIn("James Mwenda", wboard.text)
        csrf = self._extract_csrf(wboard.text)
        self.client.post(f"/wards/admit/{vid}", data={"csrf_token": csrf, "bed_id": str(b_m01)}, follow_redirects=True)

        con = cdb.get_connection(self.db_path)
        adm_id = int(_scalar(con, "SELECT id FROM admissions WHERE visit_id=?", (vid,)))
        self.assertEqual(_scalar(con, "SELECT status FROM beds WHERE id=?", (b_m01,)), "occupied")
        con.close()

        csrf = self._extract_csrf(self.client.get(f"/wards/admission/{adm_id}").text)
        self.client.post(f"/wards/admission/{adm_id}/vitals", data={
            "csrf_token": csrf, "temp_c": "38.2", "bp_sys": "118", "bp_dia": "76", "pulse": "92",
        }, follow_redirects=True)

        self._login_as("doc_b4")
        csrf = self._extract_csrf(self.client.get(f"/wards/admission/{adm_id}").text)
        self.client.post(f"/wards/admission/{adm_id}/round", data={
            "csrf_token": csrf, "round_type": "doctor_round",
            "subjective_objective": "Fever reducing", "assessment": "Responding", "plan_note": "Continue IV Ceftriaxone",
        }, follow_redirects=True)
        self.client.post(f"/wards/admission/{adm_id}/rx", data={
            "csrf_token": csrf, "drug_id": str(drug_id), "dose": "1g", "route": "IV",
            "frequency": "BD", "duration_days": "2",
        }, follow_redirects=True)
        self.client.post(f"/wards/admission/{adm_id}/lab", data={"csrf_token": csrf, "test_id": str(test_id)}, follow_redirects=True)
        self.client.post(f"/wards/admission/{adm_id}/order", data={"csrf_token": csrf, "service_id": str(proc_id), "qty": "1"}, follow_redirects=True)

        con = cdb.get_connection(self.db_path)
        rx_id = int(_scalar(con, "SELECT id FROM prescriptions WHERE visit_id=? ORDER BY id DESC LIMIT 1", (vid,)))
        ord_id = int(_scalar(con, "SELECT id FROM procedure_orders WHERE visit_id=? ORDER BY id DESC LIMIT 1", (vid,)))
        con.close()

        self._login_as("nurse_b4")
        csrf = self._extract_csrf(self.client.get(f"/wards/admission/{adm_id}").text)
        self.client.post(f"/wards/admission/{adm_id}/mar/{rx_id}/give", data={"csrf_token": csrf, "note": "Given IV"}, follow_redirects=True)
        self.client.post(f"/wards/admission/{adm_id}/order/{ord_id}/done", data={"csrf_token": csrf}, follow_redirects=True)
        self.client.post(f"/wards/admission/{adm_id}/transfer", data={"csrf_token": csrf, "to_bed_id": str(b_p01), "reason": "Quiet room"}, follow_redirects=True)

        con = cdb.get_connection(self.db_path)
        self.assertEqual(_scalar(con, "SELECT status FROM beds WHERE id=?", (b_m01,)), "cleaning")
        self.assertEqual(_scalar(con, "SELECT status FROM beds WHERE id=?", (b_p01,)), "occupied")
        con.close()

        # Mark M-01 ready again
        csrf = self._extract_csrf(self.client.get("/wards").text)
        self.client.post(f"/wards/beds/{b_m01}/status", data={"csrf_token": csrf, "new_status": "available"}, follow_redirects=True)

        # Nurse cannot discharge; Doctor discharges
        self.assertEqual(self.client.post(f"/wards/admission/{adm_id}/discharge", data={
            "csrf_token": csrf, "discharge_outcome": "treated", "discharge_summary": "Recovered",
        }).status_code, 403)

        self._login_as("doc_b4")
        csrf = self._extract_csrf(self.client.get(f"/wards/admission/{adm_id}").text)
        ds_res = self.client.post(f"/wards/admission/{adm_id}/discharge", data={
            "csrf_token": csrf, "discharge_outcome": "treated",
            "discharge_summary": "Afebrile x48h, chest clear.", "discharge_instructions": "Complete oral course",
        }, follow_redirects=True)
        self.assertEqual(ds_res.status_code, 200)
        self.assertIn("Inpatient Discharge Summary", ds_res.text)

        con = cdb.get_connection(self.db_path)
        self.assertEqual(_scalar(con, "SELECT status FROM beds WHERE id=?", (b_p01,)), "cleaning")
        self.assertEqual(_scalar(con, "SELECT current_station FROM visits WHERE id=?", (vid,)), "finance_billing")
        con.close()

        # 6. Finance settles bill including imaging + bed_day items; Owner & MOH/SHA reports reflect metrics
        self._login_as("fin_b4")
        bpg = self.client.get(f"/billing/visit/{vid}")
        self.assertIn("Chest X-Ray (PA)", bpg.text)
        self.assertIn("Ward Bed:", bpg.text)
        con = cdb.get_connection(self.db_path)
        tot = float(_scalar(con, "SELECT total FROM bills WHERE visit_id=?", (vid,)))
        con.close()
        csrf = self._extract_csrf(bpg.text)
        self.client.post(f"/billing/visit/{vid}/pay", data={"csrf_token": csrf, "method": "cash", "amount": str(tot)}, follow_redirects=True)

        self._login_as("owner1")
        own = self.client.get("/owner")
        self.assertEqual(own.status_code, 200)
        self.assertIn("Ward Bed Occupancy", own.text)
        self.assertIn("Radiology", own.text)

        moh = self.client.get("/reports/moh-sha")
        self.assertEqual(moh.status_code, 200)
        self.assertIn("Inpatient &amp; Imaging", moh.text)
        self.assertIn("1 Adm / 1 Dis", moh.text)
        moh_csv = self.client.get("/reports/moh-sha/export.csv")
        self.assertEqual(moh_csv.status_code, 200)
        self.assertIn("Inpatient Admissions", moh_csv.text)

        # Owner sees software version + Update Center & changelog, while reception is blocked (403)
        self.assertIn(f"v{cdb.HMS_VERSION}", own.text)
        upd_own = self.client.get("/admin/updates")
        self.assertEqual(upd_own.status_code, 200)
        self.assertIn("Phase B4", upd_own.text)
        self.assertIn("3-Month Launch Support Included", upd_own.text)

        self._login_as("rec_b4")
        upd_rec = self.client.get("/admin/updates")
        self.assertEqual(upd_rec.status_code, 403)

        # Admin cannot alter commercial update policy without HMS_DEV_KEY, and SSRF URLs are blocked once unlocked
        self._login_as("admin1", "StrongAdmin99")
        csrf = self._extract_csrf(self.client.get("/admin/updates").text)
        pol_locked = self.client.post("/admin/updates/policy", data={"csrf_token": csrf, "support_plan": "active_sla"}, follow_redirects=False)
        self.assertEqual(pol_locked.status_code, 403)

        os.environ["HMS_DEV_KEY"] = "test-dev-unlock-key"
        try:
            csrf = self._extract_csrf(self.client.get("/admin/modules").text)
            self.client.post("/admin/modules/dev-unlock", data={"csrf_token": csrf, "dev_key": "test-dev-unlock-key"}, follow_redirects=True)
            csrf = self._extract_csrf(self.client.get("/admin/updates").text)
            ssrf_res = self.client.post("/admin/updates/policy", data={
                "csrf_token": csrf, "support_plan": "expired_call",
                "update_manifest_url": "http://127.0.0.1:9000/releases.json",
            }, follow_redirects=True)
            self.assertIn("Invalid update manifest URL", ssrf_res.text)
            ok_pol = self.client.post("/admin/updates/policy", data={
                "csrf_token": csrf, "support_plan": "expired_call",
                "developer_contact": "+254 711 222 333",
                "update_manifest_url": "https://example.com/releases.json",
            }, follow_redirects=True)
            self.assertEqual(ok_pol.status_code, 200)
            self.assertIn("Support Window Ended", ok_pol.text)
            self.assertIn("+254 711 222 333", ok_pol.text)
        finally:
            os.environ.pop("HMS_DEV_KEY", None)

    def test_phase_c_maternity_theatre_outreach_roster_subroles(self):
        self._complete_onboarding_and_staff()

        con = cdb.get_connection(self.db_path)
        staff_c = {}
        for nm, un, rl in [
            ("Dr. Claire", "doc_c", "doctor"),
            ("Nurse Joy", "nurse_c", "nurse"),
            ("Rec C", "rec_c", "reception"),
            ("Fin C", "fin_c", "finance"),
        ]:
            uid = _insert_id(
                con,
                f"INSERT INTO users(name, username, password_hash, role, must_change_password, last_password_change) VALUES (?,?,?,?,0,{cdb.NOW})",
                (nm, un, cu.hash_password("StaffPass99"), rl),
            )
            con.execute("INSERT INTO user_roles(user_id, role) VALUES (?,?)", (uid, rl))
            staff_c[un] = uid
        gloves_id = _insert_id(
            con,
            "INSERT INTO store_items(name, category, unit, reorder_level, default_unit_cost) VALUES ('Surgical Gloves (Pair)','non_pharm','pair',5,50)",
        )
        con.execute(
            "INSERT INTO store_batches(item_id, batch_no, qty_received, qty_remaining, source, unit_cost, total_value) VALUES (?,'SG-10',20,20,'purchase',50,1000)",
            (gloves_id,),
        )
        today = str(con.execute(f"SELECT {cdb.TODAY}").fetchone()[0])
        con.commit()
        con.close()

        # 1. Admin Hub, Granular Sub-Role Permissions & Duty Roster
        self._login_as("admin1", "StrongAdmin99")
        hub = self.client.get("/admin")
        self.assertEqual(hub.status_code, 200)
        self.assertIn("Duty Roster", hub.text)
        self.assertIn("Modules", hub.text)

        # Nurse normally blocked from /pharmacy (403)
        self._login_as("nurse_c")
        self.assertEqual(self.client.get("/pharmacy").status_code, 403)

        # Grant night_pharmacy_incharge sub-role -> nurse_c can open /pharmacy
        self._login_as("admin1", "StrongAdmin99")
        st_edit = self.client.get(f"/admin/staff/{staff_c['nurse_c']}")
        self.assertEqual(st_edit.status_code, 200)
        csrf = self._extract_csrf(st_edit.text)
        self.client.post(f"/admin/staff/{staff_c['nurse_c']}/permissions", data={
            "csrf_token": csrf,
            "perms": "night_pharmacy_incharge",
            "scope_night_pharmacy_incharge": "all",
        }, follow_redirects=True)

        self._login_as("nurse_c")
        self.assertEqual(self.client.get("/pharmacy").status_code, 200)

        # Roster add, view & delete
        self._login_as("admin1", "StrongAdmin99")
        rpg = self.client.get("/admin/roster")
        self.assertEqual(rpg.status_code, 200)
        csrf = self._extract_csrf(rpg.text)
        self.client.post("/admin/roster/add", data={
            "csrf_token": csrf,
            "roster_date": today,
            "shift_type": "morning",
            "department": "Maternity & ANC",
            "user_id": str(staff_c["nurse_c"]),
            "is_incharge": "1",
            "notes": "Labour cover",
        }, follow_redirects=True)
        self.client.post("/admin/roster/add", data={
            "csrf_token": csrf,
            "roster_date": today,
            "shift_type": "night",
            "department": "Clinical / OPD",
            "user_id": str(staff_c["doc_c"]),
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        self.assertEqual(int(_scalar(con, "SELECT COUNT(*) FROM staff_roster")), 2)
        del_rid = int(_scalar(con, "SELECT id FROM staff_roster WHERE shift_type='night'"))
        con.close()

        self.assertEqual(self.client.get("/admin/roster/print").status_code, 200)
        self.client.post(f"/admin/roster/{del_rid}/delete", data={"csrf_token": csrf}, follow_redirects=True)

        self._login_as("nurse_c")
        rview = self.client.get("/roster")
        self.assertEqual(rview.status_code, 200)
        self.assertIn("Nurse Joy", rview.text)

        # 2. HMS_DEV_KEY Lock & Pharmacy-Only Walk-In Preset (without /chemist/login)
        self._login_as("admin1", "StrongAdmin99")
        csrf = self._extract_csrf(self.client.get("/admin/modules").text)
        self.assertEqual(self.client.post("/admin/modules/preset", data={"csrf_token": csrf, "preset": "pharmacy_only"}, follow_redirects=False).status_code, 403)
        os.environ["HMS_DEV_KEY"] = "phase-c-dev-key"
        try:
            csrf = self._extract_csrf(self.client.get("/admin/modules").text)
            self.client.post("/admin/modules/dev-unlock", data={"csrf_token": csrf, "dev_key": "phase-c-dev-key"}, follow_redirects=True)
            csrf = self._extract_csrf(self.client.get("/admin/modules").text)
            self.client.post("/admin/modules/preset", data={"csrf_token": csrf, "preset": "pharmacy_only"}, follow_redirects=True)
            self.assertEqual(self.client.get("/maternity").status_code, 404)

            self._login_as("pharm1")
            ph_walk = self.client.get("/pharmacy")
            self.assertEqual(ph_walk.status_code, 200)
            self.assertIn("Walk-In", ph_walk.text)

            self._login_as("admin1", "StrongAdmin99")
            csrf = self._extract_csrf(self.client.get("/admin/modules").text)
            self.client.post("/admin/modules/preset", data={"csrf_token": csrf, "preset": "full_hospital"}, follow_redirects=True)
        finally:
            os.environ.pop("HMS_DEV_KEY", None)

        # Register mother, child, and elderly outreach patients directly for clinical flows
        con = cdb.get_connection(self.db_path)
        mom_id = _insert_id(con, "INSERT INTO patients(opd_no, full_name, age_years, sex, phone) VALUES ('OPD-M1','Grace Wanjiru',26,'F','0711000111')")
        baby_id = _insert_id(con, "INSERT INTO patients(opd_no, full_name, age_years, sex, phone) VALUES ('OPD-B1','Baby Leo',1,'M','0711000112')")
        elder_id = _insert_id(con, "INSERT INTO patients(opd_no, full_name, age_years, sex, village_landmark, phone) VALUES ('OPD-E1','Mzee Juma',72,'M','Khwisero Market','0711000113')")
        con.commit()
        con.close()

        # 3. Maternity: ANC Booking -> ANC Visit -> Labour & SVG Partograph -> Delivery & PNC -> MOH 510 Immunisation
        self._login_as("nurse_c")
        mat_pg = self.client.get("/maternity")
        self.assertEqual(mat_pg.status_code, 200)
        csrf = self._extract_csrf(mat_pg.text)
        self.client.post("/maternity/anc/new", data={
            "csrf_token": csrf,
            "patient_id": str(mom_id),
            "lmp_date": "2026-04-01",
            "gravida": "2",
            "parity": "1+0",
            "blood_group": "O",
            "rhesus": "+",
            "hiv_status": "negative",
            "risk_level": "normal",
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        anc_row = _row(con, "SELECT * FROM anc_profiles WHERE patient_id=?", (mom_id,))
        self.assertEqual(anc_row["edd_date"], "2027-01-06")
        anc_id = int(anc_row["id"])
        con.close()

        csrf = self._extract_csrf(self.client.get(f"/maternity/anc/{anc_id}").text)
        self.client.post(f"/maternity/anc/{anc_id}/visit", data={
            "csrf_token": csrf,
            "gestation_weeks": "28",
            "weight_kg": "66.5",
            "bp_sys": "116",
            "bp_dia": "74",
            "fundal_height_cm": "28",
            "fhr_bpm": "142",
            "iptp_given": "1",
            "ifas_given": "1",
        }, follow_redirects=True)

        self.client.post("/maternity/labour/admit", data={
            "csrf_token": csrf, "patient_id": str(mom_id), "anc_profile_id": str(anc_id), "membrane_status": "intact",
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        deliv_id = int(_scalar(con, "SELECT id FROM deliveries WHERE patient_id=?", (mom_id,)))
        con.close()

        csrf = self._extract_csrf(self.client.get(f"/maternity/labour/{deliv_id}").text)
        self.client.post(f"/maternity/labour/{deliv_id}/partograph", data={
            "csrf_token": csrf, "hours_since_active": "0", "cervical_dilation_cm": "4", "fhr_bpm": "140",
        }, follow_redirects=True)
        self.client.post(f"/maternity/labour/{deliv_id}/partograph", data={
            "csrf_token": csrf, "hours_since_active": "2", "cervical_dilation_cm": "7", "fhr_bpm": "136",
        }, follow_redirects=True)
        lab_pg = self.client.get(f"/maternity/labour/{deliv_id}")
        self.assertIn("<svg", lab_pg.text)
        self.assertIn("Alert line", lab_pg.text)

        self.client.post(f"/maternity/labour/{deliv_id}/deliver", data={
            "csrf_token": csrf, "delivery_mode": "SVD", "outcome": "live_birth", "newborn_sex": "F",
            "birth_weight_g": "3250", "apgar_1": "9", "apgar_5": "10", "oxytocin_10iu": "1", "placenta_complete": "1",
        }, follow_redirects=True)
        self.client.post(f"/maternity/labour/{deliv_id}/pnc", data={
            "csrf_token": csrf, "pnc_notes": "Uterus contracted, breastfeeding initiated.",
        }, follow_redirects=True)
        self.assertEqual(self.client.get(f"/maternity/labour/{deliv_id}/birth-record").status_code, 200)

        # KEPI Immunisation + formula-safe CSV
        imm_pg = self.client.get("/maternity/immunisation")
        self.assertEqual(imm_pg.status_code, 200)
        csrf = self._extract_csrf(imm_pg.text)
        self.client.post("/maternity/immunisation/add", data={
            "csrf_token": csrf, "patient_id": str(baby_id), "vaccine_name": "BCG",
            "dose_label": "At Birth", "batch_no": "=BAD01",
        }, follow_redirects=True)
        imm_csv = self.client.get("/maternity/immunisation/export.csv")
        self.assertEqual(imm_csv.status_code, 200)
        self.assertIn("'=BAD01", imm_csv.text)

        # 4. Operating Theatre: WHO Safety Checklist Gates + Intra-Op Vitals + Store FEFO Consumables + Billing
        self._login_as("doc_c")
        th_pg = self.client.get("/theatre")
        self.assertEqual(th_pg.status_code, 200)
        csrf = self._extract_csrf(th_pg.text)
        self.client.post("/theatre/schedule", data={
            "csrf_token": csrf,
            "patient_id": str(mom_id),
            "theatre_room": "Theatre 1",
            "procedure_name": "Appendicectomy",
            "urgency": "emergency",
            "scheduled_at": f"{today}T10:30",
            "surgeon_id": str(staff_c["doc_c"]),
            "anaesthesia_type": "General",
            "procedure_fee": "8500",
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        case_id = int(_scalar(con, "SELECT id FROM theatre_cases ORDER BY id DESC LIMIT 1"))
        con.close()

        # WHO Gate 1: cannot move to in_theatre before Sign In & Time Out
        csrf = self._extract_csrf(self.client.get(f"/theatre/case/{case_id}").text)
        self.client.post(f"/theatre/case/{case_id}/status", data={"csrf_token": csrf, "new_status": "in_theatre"}, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        self.assertEqual(_scalar(con, "SELECT status FROM theatre_cases WHERE id=?", (case_id,)), "scheduled")
        con.close()

        self.client.post(f"/theatre/case/{case_id}/checklist", data={"csrf_token": csrf, "stage": "sign_in"}, follow_redirects=True)
        self.client.post(f"/theatre/case/{case_id}/checklist", data={"csrf_token": csrf, "stage": "time_out"}, follow_redirects=True)
        self.client.post(f"/theatre/case/{case_id}/status", data={"csrf_token": csrf, "new_status": "in_theatre"}, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        self.assertEqual(_scalar(con, "SELECT status FROM theatre_cases WHERE id=?", (case_id,)), "in_theatre")
        con.close()

        # Intra-op vitals + Store consumable FEFO deduction + Operative notes
        self.client.post(f"/theatre/case/{case_id}/vitals", data={
            "csrf_token": csrf, "phase": "intra_op", "bp_sys": "114", "bp_dia": "70", "pulse": "82", "spo2": "99",
        }, follow_redirects=True)
        self.client.post(f"/theatre/case/{case_id}/consumable", data={
            "csrf_token": csrf, "store_item_id": str(gloves_id), "qty": "4", "selling_charge": "100",
        }, follow_redirects=True)
        self.client.post(f"/theatre/case/{case_id}/notes", data={
            "csrf_token": csrf, "operative_findings": "Inflamed appendix removed cleanly", "ebl_ml": "60", "post_op_orders": "IV fluids 6h",
        }, follow_redirects=True)

        # WHO Gate 2: cannot complete without Sign Out
        self.client.post(f"/theatre/case/{case_id}/status", data={"csrf_token": csrf, "new_status": "completed"}, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        self.assertEqual(_scalar(con, "SELECT status FROM theatre_cases WHERE id=?", (case_id,)), "in_theatre")
        con.close()

        self.client.post(f"/theatre/case/{case_id}/checklist", data={"csrf_token": csrf, "stage": "sign_out"}, follow_redirects=True)
        self.client.post(f"/theatre/case/{case_id}/status", data={"csrf_token": csrf, "new_status": "completed"}, follow_redirects=True)
        self.client.post(f"/theatre/case/{case_id}/bill", data={"csrf_token": csrf}, follow_redirects=True)

        con = cdb.get_connection(self.db_path)
        self.assertEqual(_scalar(con, "SELECT status FROM theatre_cases WHERE id=?", (case_id,)), "completed")
        self.assertEqual(_scalar(con, "SELECT billed FROM theatre_cases WHERE id=?", (case_id,)), 1)
        self.assertEqual(int(_scalar(con, "SELECT qty_remaining FROM store_batches WHERE item_id=?", (gloves_id,))), 16)
        self.assertEqual(int(_scalar(con, "SELECT COUNT(*) FROM bill_items WHERE description LIKE 'Theatre: Appendicectomy%'")), 1)
        con.close()
        self.assertEqual(self.client.get(f"/theatre/case/{case_id}/print").status_code, 200)

        # 5. Elderly & Chronic Home Care Outreach tied to patient chart & optional fee
        self._login_as("nurse_c")
        out_pg = self.client.get("/outreach")
        self.assertEqual(out_pg.status_code, 200)
        csrf = self._extract_csrf(out_pg.text)
        self.client.post("/outreach/schedule", data={
            "csrf_token": csrf,
            "patient_id": str(elder_id),
            "scheduled_date": today,
            "assigned_to": str(staff_c["nurse_c"]),
            "mobility_status": "Ambulatory with support",
            "reason": "Elderly BP & diabetes check",
            "visit_fee": "600",
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        hv_id = int(_scalar(con, "SELECT id FROM home_visits WHERE patient_id=?", (elder_id,)))
        con.close()

        self.client.post(f"/outreach/visit/{hv_id}/chart", data={
            "csrf_token": csrf,
            "bp_sys": "138",
            "bp_dia": "86",
            "pulse": "74",
            "temp_c": "36.6",
            "spo2": "97",
            "rbs_mmol": "6.8",
            "assessment_notes": "Patient stable, compliant with Metformin and Amlodipine.",
            "meds_reviewed": "Metformin 500mg BD",
            "attach_to_bill": "1",
        }, follow_redirects=True)
        con = cdb.get_connection(self.db_path)
        hv_row = _row(con, "SELECT * FROM home_visits WHERE id=?", (hv_id,))
        self.assertEqual(hv_row["status"], "completed")
        self.assertEqual(hv_row["billed"], 1)
        self.assertIsNotNone(hv_row["visit_id"])
        self.assertEqual(int(_scalar(con, "SELECT COUNT(*) FROM vitals WHERE visit_id=?", (hv_row["visit_id"],))), 1)
        self.assertEqual(float(_scalar(con, "SELECT total FROM bills WHERE visit_id=?", (hv_row["visit_id"],))), 600.0)
        con.close()
        self.assertEqual(self.client.get("/outreach/print").status_code, 200)


if __name__ == "__main__":
    unittest.main()
