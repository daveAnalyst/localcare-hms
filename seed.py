"""
Build a fresh DEMO hospital.db from schema.sql + core_db.migrate_db and fill it with SYNTHETIC demo data.
Run:  python seed.py

Security:
- Never hardcode one shared production password.
- By default each demo user gets a unique random temporary password written to `demo_passwords.txt`
  with `must_change_password=1`.
- For automated local testing, set `HMS_DEMO_PASSWORD=<strong-pass>` in environment before running.
"""
import os
import random
import secrets
from datetime import datetime, timedelta

import core_db as cdb
import crypto_utils as cu

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("HMS_DB", os.path.join(HERE, "hospital.db"))
PW_FILE = os.path.join(HERE, "demo_passwords.txt")


def _temp_password() -> str:
    chars = [secrets.choice("abcdefghjkmnpqrstuvwxyz") for _ in range(7)] + [secrets.choice("23456789") for _ in range(3)]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def ts(days_ago: int = 0, hour: int = 9, minute: int = 0) -> str:
    d = datetime.now() - timedelta(days=days_ago)
    return d.replace(hour=hour, minute=minute, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")


def main():
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(DB + suffix):
            os.remove(DB + suffix)

    con = cdb.get_connection(DB)
    with open(os.path.join(HERE, "schema.sql"), encoding="utf-8") as f:
        con.executescript(f.read())
    cdb.migrate_db(con)
    cur = con.cursor()
    random.seed(11)

    # ---------- Facility Settings (Demo Hospital) ----------
    demo_settings = {
        "facility_name": "Munyanza Community Health Centre (DEMO)",
        "facility_subtitle": "Level 3A Outpatient & Clinical Demo",
        "mfl_code": "16045",
        "sha_provider_code": "SHA-DEMO-16045",
        "facility_address": "Khwisero, Kakamega",
        "facility_phone": "0700-000-000",
        "opd_prefix": "OPD",
        "next_opd_no": "1001",
        "next_receipt_no": "1702",
        "receipt_mode": "auto",
        "billing_mode": "internal",
        "dha_env": "sandbox",
        "dha_base_url": "https://api-uat.dha.go.ke",
        "plan_tier": "core_trial",
        "onboarding_complete": "1",
        "is_demo": "1",
    }
    for k, v in demo_settings.items():
        cur.execute("INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))

    # ---------- Staff (Synthetic) ----------
    env_pw = os.environ.get("HMS_DEMO_PASSWORD", "").strip()
    users = [
        ("Reception Desk", "reception", "reception", "day", None),
        ("Finance Officer", "geri", "finance", "day", None),
        ("Nurse One", "nurse1", "nurse", "day", "NCK-DEMO-001"),
        ("Nurse Two", "nurse2", "nurse", "night", "NCK-DEMO-002"),
        ("Dr. A", "dr.a", "doctor", "both", "KMPDC-DEMO-101"),
        ("Dr. B", "dr.b", "doctor", "both", "KMPDC-DEMO-102"),
        ("Lab Tech", "lab", "lab", "day", "KMLTTB-DEMO-01"),
        ("Radiographer", "radiographer", "radiographer", "day", "KMLTTB-RAD-01"),
        ("Pharmacist", "pharmacy", "pharmacy", "day", "PPB-DEMO-001"),
        ("Patrick (Storekeeper)", "storekeeper", "storekeeper", "day", None),
        ("Dr. Moses (In-charge)", "incharge", "incharge", "both", "KMPDC-DEMO-103"),
        ("Facility Approver", "approver", "approver", "day", None),
        ("Facility Owner", "owner", "owner", None, None),
        ("System Admin", "admin", "admin", None, None),
    ]
    pw_lines = [
        f"LocalCare HMS Synthetic Demo Accounts ({datetime.now().strftime('%Y-%m-%d %H:%M')})",
        "DO NOT enter real patient records in demo mode.",
        "-" * 60,
    ]
    uid = {}
    for name, uname, role, shift, reg_no in users:
        raw_pw = env_pw if env_pw else _temp_password()
        must_chg = 0 if env_pw else 1
        row_id = cur.execute(
            f"""INSERT INTO users(name, username, password_hash, role, shift, reg_no, must_change_password, last_password_change)
                VALUES (?,?,?,?,?,?,?,{cdb.NOW})""",
            (name, uname, cu.hash_password(raw_pw), role, shift, reg_no, must_chg),
        ).lastrowid
        cur.execute("INSERT INTO user_roles(user_id, role) VALUES (?,?)", (row_id, role))
        uid[uname] = row_id
        pw_lines.append(f"{uname:<14} ({role:<10})  password: {raw_pw}")
    # Dr. B serves as duty In-charge alongside doctor role
    cur.execute("INSERT OR IGNORE INTO user_roles(user_id, role) VALUES (?, 'incharge')", (uid["dr.b"],))

    if not env_pw:
        with open(PW_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(pw_lines) + "\n")

    # ---------- Services ----------
    cur.executemany("INSERT INTO services(name, category, price) VALUES (?,?,?)", [
        ("Consultation", "outpatient", 200),
        ("Bed per day", "inpatient", 600),
        ("Water per day", "inpatient", 200),
        ("Injection (administration)", "procedure", 50),
        ("Dressing", "procedure", 150),
        ("Stitching", "procedure", 500),
        ("Circumcision", "procedure", 1500),
        ("Removal of foreign body", "procedure", 300),
        ("Incision and drainage", "procedure", 500),
        ("Ear syringing", "procedure", 250),
        ("Gauze pack", "consumable", 50),
        ("Bandage", "consumable", 80),
        ("Plaster", "consumable", 30),
    ])

    # ---------- Lab Tests (with LOINC codes) ----------
    cur.executemany("INSERT INTO lab_tests(name, loinc_code, price, turnaround_mins, result_type) VALUES (?,?,?,?,?)", [
        ("Salmonella", "22587-0", 800, 45, "posneg"),
        ("H. pylori", "17780-8", 800, 45, "posneg"),
        ("Brucella", "20726-6", 300, 45, "posneg"),
        ("Rheumatoid factor", "11572-5", 500, 45, "posneg"),
        ("RBS/FBS (blood sugar)", "2345-7", 200, 10, "value"),
        ("Blood grouping", "882-1", 200, 20, "text"),
        ("BS for malaria", "51587-4", 200, 45, "posneg"),
        ("Urinalysis", "24356-8", 200, 30, "text"),
        ("VDRL", "5292-8", 300, 45, "posneg"),
        ("Hepatitis B", "5195-3", 500, 45, "posneg"),
        ("Stool for O/C", "10701-1", 200, 45, "text"),
        ("HB level", "718-7", 300, 30, "value"),
        ("HCG (pregnancy)", "2106-3", 200, 20, "posneg"),
        ("HIV", "75622-1", 0, 30, "posneg"),
        ("Widal test", "22493-1", 200, 30, "posneg"),
        ("ANC profile", "24360-0", 1000, 30, "text"),
    ])

    # ---------- Diagnoses (ICD-11 primary + ICD-10 + IDSR flag) ----------
    cur.executemany("INSERT INTO diagnoses(name, code, icd11_code, icd10_code, is_notifiable) VALUES (?,?,?,?,?)", [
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
    ])

    # ---------- Wards, Beds & Imaging Studies (Phase B4) ----------
    cur.executemany("INSERT INTO wards(name, ward_type, default_daily_rate, active) VALUES (?,?,?,1)", [
        ("General Male Ward", "male", 600),
        ("General Female Ward", "female", 600),
        ("Paediatric Ward", "paediatric", 700),
        ("Private / Maternity", "private", 1500),
    ])
    ward_ids = {r[1]: r[0] for r in cur.execute("SELECT id, name FROM wards").fetchall()}
    bed_defs = [
        (ward_ids["General Male Ward"], "M-01", None),
        (ward_ids["General Male Ward"], "M-02", None),
        (ward_ids["General Male Ward"], "M-03", None),
        (ward_ids["General Male Ward"], "M-04", None),
        (ward_ids["General Female Ward"], "F-01", None),
        (ward_ids["General Female Ward"], "F-02", None),
        (ward_ids["General Female Ward"], "F-03", None),
        (ward_ids["General Female Ward"], "F-04", None),
        (ward_ids["Paediatric Ward"], "P-01", None),
        (ward_ids["Paediatric Ward"], "P-02", None),
        (ward_ids["Private / Maternity"], "PRV-01", 1800),
        (ward_ids["Private / Maternity"], "PRV-02", 1800),
    ]
    cur.executemany("INSERT INTO beds(ward_id, bed_code, status, daily_rate, active) VALUES (?,?,'available',?,1)", bed_defs)
    cur.executemany(
        "INSERT INTO imaging_studies(name, modality, body_part, loinc_code, price, turnaround_mins, active) VALUES (?,?,?,?,?,?,1)",
        [
            ("Chest X-Ray (PA)", "X-Ray", "Chest", "36643-5", 1200, 30),
            ("Extremity X-Ray", "X-Ray", "Limb", "36554-4", 1000, 25),
            ("Abdominal Ultrasound", "Ultrasound", "Abdomen", "24558-9", 2000, 30),
            ("Obstetric Ultrasound", "Ultrasound", "Pelvis", "24532-4", 1800, 30),
            ("12-Lead ECG", "ECG", "Heart", "11524-6", 800, 15),
            ("CT Head (Non-Contrast)", "CT", "Head", "24725-4", 6500, 60),
        ],
    )

    # ---------- Drugs ----------
    drugs = [
        ("Paracetamol", "500mg", "tablet", "tablet", 100, 5, 0, 100, "Analgesics", "Orals"),
        ("Amoxyl", "500mg", "capsule", "capsule", 100, 15, 0, 60, "Antibiotics", "Orals"),
        ("Meloxicam", "7.5mg", "tablet", "tablet", 30, 20, 0, 30, "Analgesics", "Orals"),
        ("Nifedipine", "20mg", "tablet", "tablet", 30, 12, 0, 30, "Cardiovascular", "Orals"),
        ("Diclofenac", "75mg/3ml", "injection", "ampoule", 10, 100, 0, 10, "Analgesics", "Injectables"),
        ("AL (24)", "20/120mg x24", "tablet", "course", 1, 0, 1, 15, "Anti-malarials", "Orals"),
        ("ORS", "sachet", "sachet", "sachet", 50, 30, 0, 20, "Other", "Orals"),
        ("Cetirizine", "10mg", "tablet", "tablet", 100, 7, 0, 40, "Other", "Orals"),
        ("Omeprazole", "20mg", "capsule", "capsule", 30, 12, 0, 40, "Other", "Orals"),
        ("Metformin", "500mg", "tablet", "tablet", 100, 6, 0, 80, "Other", "Orals"),
        ("AL (12)", "20/120mg x12", "tablet", "course", 1, 0, 1, 15, "Anti-malarials", "Orals"),
        ("P-Alaxin", "", "tablet", "course", 1, 150, 0, 10, "Anti-malarials", "Orals"),
        ("Artesunate", "60mg", "injection", "vial", 1, 250, 0, 10, "Anti-malarials", "Injectables"),
        ("Ceftriaxone", "1g", "injection", "vial", 1, 300, 0, 10, "Antibiotics", "Injectables"),
        ("Normal saline (NS)", "500ml", "infusion", "bottle", 1, 200, 0, 10, "IV fluids", "Injectables"),
        ("Flagyl", "400mg", "tablet", "tablet", 100, 6, 0, 60, "Antibiotics", "Orals"),
    ]
    for d in drugs:
        cur.execute(
            "INSERT INTO drugs(name, strength, form, unit, pack_size, price_per_unit, is_free, reorder_level,"
            " category, group_name) VALUES (?,?,?,?,?,?,?,?,?,?)", d
        )
    stock = {1: 500, 2: 300, 3: 120, 4: 150, 5: 40, 6: 8, 7: 80, 8: 150, 9: 180, 10: 400}
    batch_of = {}
    for drug_id in range(1, len(drugs) + 1):
        d_row = drugs[drug_id - 1]
        sname = f"{d_row[0]} {d_row[1]}".strip() if d_row[1] else d_row[0]
        cur.execute(
            "INSERT OR IGNORE INTO store_items(name, category, unit, reorder_level, default_unit_cost, drug_id) VALUES (?,'medicine',?,?,?,?)",
            (sname, d_row[3], d_row[7], round(max(2.0, d_row[5] * 0.55), 2), drug_id),
        )
        qty = stock.get(drug_id, 60)
        expiry = (datetime.now() + timedelta(days=random.choice([40, 200, 400, 700]))).strftime("%Y-%m-%d")
        src = "donation" if d_row[6] else "purchase"
        ucost = round(max(2.0, d_row[5] * 0.55), 2)
        b = cur.execute(
            "INSERT INTO drug_batches(drug_id, batch_no, expiry_date, qty_received, qty_remaining, source, unit_cost, donor_or_supplier, transaction_date, approval_status, approved_by, approved_at, received_by)"
            " VALUES (?,?,?,?,?,?,?,?,?,'approved',?,?,?)",
            (drug_id, f"B{drug_id:03d}", expiry, qty, qty, src, ucost, "KEMSA / County" if d_row[6] else "MEDS", ts(25, 9)[:10], uid["storekeeper"], ts(25, 9), uid["pharmacy"]),
        )
        batch_of[drug_id] = b.lastrowid
        cur.execute(
            "INSERT INTO stock_movements(drug_id, batch_id, change_units, reason, transaction_date, user_id, at) VALUES (?,?,?,?,?,?,?)",
            (drug_id, b.lastrowid, qty, "receive", ts(25, 9)[:10], uid["pharmacy"], ts(25, 9)),
        )

    # One pending Pharmacy direct purchase awaiting Storekeeper / Owner verification
    pending_bid = cur.execute(
        "INSERT INTO drug_batches(drug_id, batch_no, expiry_date, qty_received, qty_remaining, source, unit_cost, donor_or_supplier, transaction_date, approval_status, received_by)"
        " VALUES (2, 'URG-202', ?, 50, 50, 'purchase', 8.50, 'Khwisero Chemist (Urgent)', ?, 'pending', ?)",
        ((datetime.now() + timedelta(days=365)).strftime("%Y-%m-%d"), ts(0, 8)[:10], uid["pharmacy"]),
    ).lastrowid
    cur.execute(
        "INSERT INTO stock_movements(drug_id, batch_id, change_units, reason, transaction_date, note, user_id, at) VALUES (2,?,50,'receive',?,?,?,?)",
        (pending_bid, ts(0, 8)[:10], "Direct purchase pending approval", uid["pharmacy"], ts(0, 8)),
    )

    # ---------- Main Store Catalog, May Backdated Stock & Priced Donations ----------
    may_year = datetime.now().year
    may_open_date = f"{may_year}-05-01"
    may_don_date = f"{may_year}-05-15"
    extra_store = [
        ("Examination Gloves (Box 100)", "non_pharm", "box", 10, 650.0, None),
        ("Syringes 5ml", "non_pharm", "piece", 100, 8.0, None),
        ("Malaria RDT Kit (25 tests)", "lab_reagent", "kit", 5, 1800.0, None),
        ("Urinalysis Strips (100)", "lab_reagent", "bottle", 3, 950.0, None),
    ]
    for sname, cat, unit, reord, cost, did in extra_store:
        cur.execute(
            "INSERT INTO store_items(name, category, unit, reorder_level, default_unit_cost, drug_id) VALUES (?,?,?,?,?,?)",
            (sname, cat, unit, reord, cost, did),
        )
    # Seed May opening balance and priced donation batches into store_batches
    store_samples = [
        (1, "MAY-OPEN-01", 2000, "opening_balance", 2.50, "May Physical Stock-Take", "OPEN-MAY", may_open_date),
        (6, "DON-KEMSA-01", 100, "donation", 85.00, "Ministry of Health / KEMSA", "DON-2026-05", may_don_date),
        (17, "GLV-05", 40, "purchase", 650.00, "MedSupply Ltd", "INV-441", may_open_date),
        (19, "RDT-05", 15, "donation", 1800.00, "County Malaria Control", "DON-RDT-1", may_don_date),
    ]
    for item_id, bno, qty, src, ucost, sup, ref, tx_d in store_samples:
        sb = cur.execute(
            "INSERT INTO store_batches(item_id, batch_no, qty_received, qty_remaining, source, unit_cost, total_value, donor_or_supplier, invoice_or_ref, transaction_date, received_by)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (item_id, bno, qty, qty, src, ucost, round(qty * ucost, 2), sup, ref, tx_d, uid["storekeeper"]),
        ).lastrowid
        cur.execute(
            "INSERT INTO store_movements(item_id, batch_id, change_units, reason, transaction_date, note, user_id, at) VALUES (?,?,?,?,?,?,?,?)",
            (item_id, sb, qty, "opening" if src == "opening_balance" else "receive", tx_d, f"{src} {sup}", uid["storekeeper"], ts(10, 9)),
        )

    # Sample approved LPO & sample open Issue Requisition
    lpo_id = cur.execute(
        "INSERT INTO purchase_requisitions(lpo_no, supplier_name, status, transaction_date, total_cost, requested_by, approved_by, approved_at, note)"
        " VALUES (?, 'MEDS Kenya', 'approved', ?, 15000.0, ?, ?, ?, 'Monthly restock')",
        (f"LPO-{may_year}-0100", ts(2, 10)[:10], uid["storekeeper"], uid["owner"], ts(1, 14)),
    ).lastrowid
    cur.execute(
        "INSERT INTO purchase_requisition_items(purchase_id, item_id, qty_ordered, unit_cost) VALUES (?, 2, 1000, 15.0)",
        (lpo_id,),
    )
    req_id = cur.execute(
        "INSERT INTO issue_requisitions(req_no, department, status, transaction_date, requested_by, note)"
        " VALUES ('REQ-1000', 'lab', 'requested', ?, ?, 'Need RDT kits for OPD')",
        (ts(0, 8)[:10], uid["lab"]),
    ).lastrowid
    cur.execute(
        "INSERT INTO issue_requisition_items(requisition_id, item_id, qty_requested) VALUES (?, 19, 3)",
        (req_id,),
    )
    cur.executemany(
        "INSERT INTO equipment_register(asset_tag, name, category, location, condition, serial_no, unit_cost, acquired_date, source, recorded_by) VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            ("EQ-001", "Olympus Binocular Microscope", "Lab", "Laboratory", "good", "OLY-88412", 95000.0, may_open_date, "purchase", uid["storekeeper"]),
            ("EQ-002", "Omron Digital BP Monitor", "Triage", "Triage Room", "good", "OMR-2219", 12500.0, may_don_date, "donation", uid["owner"]),
        ],
    )

    def dispense(rx_id, drug_id, qty, visit_id, when):
        cur.execute("UPDATE drug_batches SET qty_remaining = qty_remaining - ? WHERE id=?", (qty, batch_of[drug_id]))
        cur.execute(
            "INSERT INTO stock_movements(drug_id, batch_id, change_units, reason, visit_id, user_id, at) VALUES (?,?,?,?,?,?,?)",
            (drug_id, batch_of[drug_id], -qty, "dispense", visit_id, uid["pharmacy"], when),
        )
        cur.execute(
            "UPDATE prescriptions SET status='dispensed', qty_dispensed=?, dispensed_by=?, dispensed_at=? WHERE id=?",
            (qty, uid["pharmacy"], when, rx_id),
        )

    # ---------- Synthetic Patients ----------
    patients = [
        ("Mary Atieno Odhiambo", "1988-03-14", 38, "F", "Zone A", "0700000001", "30000001", "SHA-900001", "NUPI-0001", "Penicillin"),
        ("John Kiptoo Mwangi", "1975-11-02", 50, "M", "Zone B", "0700000002", "30000002", "SHA-900002", "NUPI-0002", None),
        ("Faith Muthoni Wanjiku", "1999-07-21", 27, "F", "Zone C", "0700000003", "30000003", None, None, None),
        ("Peter Omondi Otieno", "1962-01-30", 64, "M", "Zone D", "0700000004", "30000004", "SHA-900004", "NUPI-0004", "Sulfa drugs"),
        ("Esther Chebet Kiplagat", "2015-05-09", 11, "F", "Zone A", "0700000005", None, None, None, None),
        ("Samuel Mutua Kioko", "1990-09-17", 36, "M", "Zone B", "0700000006", "30000006", "SHA-900006", None, None),
        ("Lucy Wambui Njeri", "1983-12-25", 42, "F", "Zone C", "0700000007", "30000007", None, None, "Aspirin"),
        ("David Njoroge Kamau", "1971-04-04", 55, "M", "Zone D", "0700000008", "30000008", "SHA-900008", None, None),
    ]
    for i, (name, dob, age, sex, village, phone, idn, sha_no, nupi, allergy) in enumerate(patients, 1):
        id_enc, id_hash, sha_enc, sha_hash = cdb.store_patient_pii(idn or "", sha_no or "")
        cur.execute(
            """INSERT INTO patients(opd_no, card_no, full_name, dob, age_years, sex, county_subcounty,
               village_landmark, phone, id_number, id_number_hash, sha_number, sha_number_hash, nupi,
               hie_consent, hie_consent_at, caregiver_name, allergies)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?)""",
            (f"OPD{i:04d}", f"C{i:04d}", name, dob, age, sex, "Kakamega/Khwisero", village, phone,
             id_enc, id_hash, sha_enc, sha_hash, nupi, ts(10, 9),
             "Caregiver (guardian)" if age < 18 else None, allergy),
        )

    def next_receipt():
        n = int(cur.execute("SELECT value FROM settings WHERE key='next_receipt_no'").fetchone()[0])
        cur.execute("UPDATE settings SET value=? WHERE key='next_receipt_no'", (str(n + 1),))
        return n

    def move(visit_id, frm, to, by, when):
        cur.execute(
            "INSERT INTO visit_events(visit_id, from_station, to_station, by_user_id, at) VALUES (?,?,?,?,?)",
            (visit_id, frm, to, by, when),
        )

    def new_visit(patient_id, payer, station, days_ago=0, hour=9, reason="Fever and headache"):
        when = ts(days_ago, hour)
        vtype = "revisit" if days_ago > 0 else "new"
        v = cur.execute(
            "INSERT INTO visits(patient_id, visit_date, visit_type, reason, payer, current_station, created_by, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (patient_id, when[:10], vtype, reason, payer, station, uid["reception"], when),
        ).lastrowid
        move(v, None, "finance_eligibility", uid["reception"], when)
        return v, when

    def add_sha_check(v, patient_id, when, eligible=1):
        cur.execute(
            "INSERT INTO sha_checks(visit_id, id_number_checked, eligible, checked_by, checked_at) VALUES (?,?,?,?,?)",
            (v, f"DEMO-ID-{patient_id}", eligible, uid["geri"], when),
        )
        move(v, "finance_eligibility", "triage", uid["geri"], when)

    def add_vitals(v, when, temp=36.8, sys_=118, dia=76):
        w, h = random.randint(50, 85), random.randint(150, 180)
        cur.execute(
            "INSERT INTO vitals(visit_id, weight_kg, height_cm, bmi, temp_c, bp_sys, bp_dia, pulse, tb_screening,"
            " malaria_status, taken_by, taken_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (v, w, h, round(w / ((h / 100) ** 2), 1), temp, sys_, dia, random.randint(62, 98),
             "no_signs", "symptoms_not_tested", uid["nurse1"], when),
        )
        move(v, "triage", "doctor", uid["nurse1"], when)

    def consult(v, when, diag_id):
        c = cur.execute(
            "INSERT INTO consultations(visit_id, doctor_id, complaint, examination, created_at) VALUES (?,?,?,?,?)",
            (v, uid["dr.a"], "Fever and headache", "No acute distress", when),
        ).lastrowid
        cur.execute("INSERT INTO consultation_diagnoses(consultation_id, diagnosis_id) VALUES (?,?)", (c, diag_id))
        return c

    def prescribe(v, drug_id, qty, dose, route, freq, days, stat=0):
        return cur.execute(
            "INSERT INTO prescriptions(visit_id, drug_id, dose, route, frequency, duration_days, qty, given_in_clinic,"
            " prescribed_by) VALUES (?,?,?,?,?,?,?,?,?)",
            (v, drug_id, dose, route, freq, days, qty, stat, uid["dr.a"]),
        ).lastrowid

    def make_bill(v, payer, when, lines, paid=True):
        total = sum(q * p for _, _, _, q, p in lines)
        b = cur.execute(
            "INSERT INTO bills(visit_id, payer, total, status, cleared_for_pharmacy, created_by, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (v, payer, total, ("sha_pending" if payer == "sha" else "paid") if paid else "open", 1 if paid else 0, uid["geri"], when),
        ).lastrowid
        for item_type, ref, desc, q, p in lines:
            cur.execute(
                "INSERT INTO bill_items(bill_id, item_type, item_ref_id, description, qty, unit_price, amount)"
                " VALUES (?,?,?,?,?,?,?)",
                (b, item_type, ref, desc, q, p, q * p),
            )
        if paid and payer == "cash":
            method = random.choice(["cash", "cash", "mpesa"])
            cur.execute(
                "INSERT INTO receipts(receipt_no, bill_id, received_from, amount, being_payment_of, method, mpesa_ref,"
                " received_by, paid_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (next_receipt(), b, "Patient", total, "Treatment", method,
                 "QK" + str(random.randint(10**7, 10**8 - 1)) if method == "mpesa" else None, uid["geri"], when),
            )
        return b

    # ---------- Past Closed Visits ----------
    for _ in range(14):
        pid = random.randint(1, len(patients))
        days = random.randint(1, 20)
        payer = random.choice(["cash", "sha"])
        v, when = new_visit(pid, payer, "done", days, random.choice([8, 10, 13, 15]))
        add_sha_check(v, pid, when)
        add_vitals(v, when, temp=round(random.uniform(36.2, 38.4), 1), sys_=random.randint(105, 150), dia=random.randint(65, 95))
        consult(v, when, random.randint(1, 10))
        rx = prescribe(v, 1, 12, "500mg", "PO", "TDS", 4)
        make_bill(v, payer, when, [("service", 1, "Consultation", 1, 200), ("drug", 1, "Paracetamol 500mg", 12, 5)])
        cur.execute("UPDATE visits SET outcome='treated', disposition='treated', closed_at=? WHERE id=?", (when, v))
        dispense(rx, 1, 12, v, when)

    # ---------- Live Visits Today Across Stations ----------
    new_visit(1, "sha", "finance_eligibility", 0, 8)
    v2, w2 = new_visit(2, "sha", "triage", 0, 8, "Headache and dizziness")
    add_sha_check(v2, 2, w2)
    v3, w3 = new_visit(3, "cash", "doctor", 0, 9, "Cough and fever")
    add_vitals(v3, w3, temp=38.1, sys_=148, dia=94)
    v4, w4 = new_visit(4, "sha", "lab", 0, 9, "Fever for 3 days")
    add_sha_check(v4, 4, w4)
    add_vitals(v4, w4, temp=37.9)
    consult(v4, w4, 1)
    cur.execute("INSERT INTO lab_requests(visit_id, test_id, requested_by) VALUES (?,?,?)", (v4, 7, uid["dr.a"]))
    move(v4, "doctor", "lab", uid["dr.a"], w4)
    v5, w5 = new_visit(5, "cash", "pharmacy", 0, 10, "Stomach pain")
    add_vitals(v5, w5)
    consult(v5, w5, 6)
    prescribe(v5, 7, 6, "1 sachet", "PO", "TDS", 2)
    prescribe(v5, 9, 14, "20mg", "PO", "OD", 14)
    make_bill(v5, "cash", w5, [
        ("service", 1, "Consultation", 1, 200),
        ("drug", 7, "ORS sachet", 6, 30),
        ("drug", 9, "Omeprazole 20mg", 14, 12),
    ])
    move(v5, "finance_billing", "pharmacy", uid["geri"], w5)

    # Active Inpatient Admission (Bed M-01) with Ward Round, MAR & Reported Chest X-Ray
    v6, w6 = new_visit(6, "sha", "ward", 1, 10, "Severe pneumonia / high fever")
    add_sha_check(v6, 6, w6)
    add_vitals(v6, w6, temp=38.9, sys_=132, dia=84)
    consult(v6, w6, 2)
    cur.execute("UPDATE visits SET care_setting='inpatient', outcome='admitted', disposition='admitted' WHERE id=?", (v6,))
    move(v6, "doctor", "ward", uid["dr.a"], w6)
    m01_id = cur.execute("SELECT id FROM beds WHERE bed_code='M-01'").fetchone()[0]
    cur.execute("UPDATE beds SET status='occupied' WHERE id=?", (m01_id,))
    adm_id = cur.execute(
        "INSERT INTO admissions(visit_id, ward_id, bed_id, admitting_doctor_id, admitted_by, admission_reason, status, admitted_at)"
        " VALUES (?,?,?,?,?,?,'active',?)",
        (v6, ward_ids["General Male Ward"], m01_id, uid["dr.a"], uid["nurse1"], "Community-acquired pneumonia for IV antibiotics", w6),
    ).lastrowid
    cur.execute(
        "INSERT INTO bed_transfers(admission_id, from_bed_id, to_bed_id, daily_rate, started_at, reason, by_user_id)"
        " VALUES (?,NULL,?,600,?,'Initial admission',?)",
        (adm_id, m01_id, w6, uid["nurse1"]),
    )
    cur.execute(
        "INSERT INTO ward_rounds(admission_id, visit_id, round_type, subjective_objective, assessment, plan_note, recorded_by, recorded_at)"
        " VALUES (?,?,'doctor_round','Temp settling, mild productive cough','Improving on IV Ceftriaxone','Continue IV meds 48h, review CXR',?,?)",
        (adm_id, v6, uid["dr.a"], ts(0, 8)),
    )
    ipd_rx = cur.execute(
        "INSERT INTO prescriptions(visit_id, drug_id, dose, route, frequency, duration_days, qty, given_in_clinic, doses_total, doses_given, prescribed_by)"
        " VALUES (?,14,'1g','IV','BD',3,6,1,6,1,?)",
        (v6, uid["dr.a"]),
    ).lastrowid
    cur.execute(
        "INSERT INTO inpatient_med_admins(visit_id, prescription_id, dose_number, note, given_by, given_at)"
        " VALUES (?,?,1,'IV line patent',?,?)",
        (v6, ipd_rx, uid["nurse1"], ts(1, 12)),
    )
    cxr_id = cur.execute("SELECT id FROM imaging_studies WHERE name='Chest X-Ray (PA)'").fetchone()[0]
    img_rep_req = cur.execute(
        "INSERT INTO imaging_requests(visit_id, study_id, urgency, clinical_indication, status, requested_by, requested_at)"
        " VALUES (?,?,'urgent','Suspected right lower zone consolidation','reported',?,?)",
        (v6, cxr_id, uid["dr.a"], w6),
    ).lastrowid
    cur.execute(
        "INSERT INTO imaging_reports(request_id, findings, impression, critical_flag, reported_by, reported_at)"
        " VALUES (?,'Patchy opacity in the right lower lung zone; costophrenic angles clear; normal cardiac silhouette.','Right lower lobe pneumonia',0,?,?)",
        (img_rep_req, uid["radiographer"], ts(1, 11)),
    )

    # Pending Radiology Queue Visit Today
    v7, w7 = new_visit(7, "cash", "imaging", 0, 10, "Right upper quadrant abdominal pain")
    add_vitals(v7, w7, temp=37.4)
    consult(v7, w7, 8)
    us_id = cur.execute("SELECT id FROM imaging_studies WHERE name='Abdominal Ultrasound'").fetchone()[0]
    cur.execute(
        "INSERT INTO imaging_requests(visit_id, study_id, urgency, clinical_indication, status, requested_by, requested_at)"
        " VALUES (?,?,'routine','Evaluate gallbladder and liver','pending',?,?)",
        (v7, us_id, uid["dr.a"], w7),
    )
    move(v7, "doctor", "imaging", uid["dr.a"], w7)

    # ---------- Phase C Demo Data: Sub-Roles, Duty Roster, Maternity/ANC/KEPI, Theatre, Home Outreach ----------
    today_d = ts(0, 9)[:10]
    tomorrow_d = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    lmp_d = ts(180, 9)[:10]
    edd_d = (datetime.now() + timedelta(days=100)).strftime("%Y-%m-%d")
    next_anc_d = (datetime.now() + timedelta(days=28)).strftime("%Y-%m-%d")
    due_soon_d = (datetime.now() + timedelta(days=5)).strftime("%Y-%m-%d")

    cur.executemany(
        "INSERT OR IGNORE INTO user_permissions(user_id, perm_key, shift_scope, granted_by) VALUES (?,?,?,?)",
        [
            (uid["nurse2"], "night_pharmacy_incharge", "night", uid["owner"]),
            (uid["approver"], "approve_lpo", "all", uid["owner"]),
        ],
    )
    cur.executemany(
        "INSERT OR IGNORE INTO staff_roster(roster_date, shift_type, department, user_id, is_incharge, notes, created_by) VALUES (?,?,?,?,?,?,?)",
        [
            (today_d, "morning", "Clinical / OPD", uid["dr.a"], 1, "OPD lead", uid["admin"]),
            (today_d, "morning", "Maternity & ANC", uid["nurse1"], 0, "ANC & labour room", uid["admin"]),
            (today_d, "night", "Pharmacy", uid["nurse2"], 1, "Night pharmacy cover", uid["admin"]),
            (today_d, "on_call", "Operating Theatre", uid["dr.b"], 0, "Emergency surgical call", uid["admin"]),
        ],
    )

    # ANC Profile + Visit (Mary Atieno Odhiambo, patient 1)
    anc_id = cur.execute(
        """INSERT INTO anc_profiles(patient_id, anc_no, lmp_date, edd_date, gravida, parity, blood_group,
           rhesus, hiv_status, syphilis_vdrl, hb_gdl, risk_level, risk_notes, status, created_by, created_at)
           VALUES (1,'ANC-2026-001',?,?,2,'1+0','O','+','negative','non_reactive',11.8,'normal','Routine ANC booking','active',?,?)""",
        (lmp_d, edd_d, uid["nurse1"], ts(30, 10)),
    ).lastrowid
    cur.execute(
        """INSERT INTO anc_visits(anc_profile_id, visit_date, visit_number, gestation_weeks, weight_kg,
           bp_sys, bp_dia, fundal_height_cm, fhr_bpm, presentation, urine_protein, iptp_given, ttv_given, ifas_given,
           clinical_notes, next_anc_date, recorded_by, recorded_at)
           VALUES (?,?,1,25,64.5,114,72,25.0,144,'Cephalic','nil',1,1,1,'Foetal movements active, IFAS issued',?,?,?)""",
        (anc_id, ts(7, 10)[:10], next_anc_d, uid["nurse1"], ts(7, 10)),
    )

    # Active Labour & Partograph (Faith Muthoni Wanjiku, patient 3)
    deliv_id = cur.execute(
        """INSERT INTO deliveries(patient_id, labour_started_at, membrane_status, status)
           VALUES (3,?,'intact','in_labour')""",
        (ts(0, 6),),
    ).lastrowid
    cur.executemany(
        """INSERT INTO partograph_entries(delivery_id, hours_since_active, cervical_dilation_cm, descent_fifths,
           contractions_per_10m, fhr_bpm, liquor, moulding, bp_sys, bp_dia, pulse, temp_c, oxytocin_mu, notes, recorded_by, recorded_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [
            (deliv_id, 0.0, 4.0, 4, 3, 142, "Clear", "0", 118, 76, 82, 36.7, 0, "Active phase onset", uid["nurse1"], ts(0, 6)),
            (deliv_id, 2.0, 6.0, 3, 4, 138, "Clear", "0", 120, 78, 84, 36.8, 0, "Good progress along alert line", uid["nurse1"], ts(0, 8)),
        ],
    )

    # MOH 510 Immunisation Register (Esther Chebet Kiplagat, patient 5)
    cur.executemany(
        """INSERT INTO immunisation_records(patient_id, vaccine_name, dose_label, given_date, batch_no,
           expiry_date, site, vvm_status, next_due_date, given_by)
           VALUES (5,?,?,?,?,?,?,?,?,?)""",
        [
            ("BCG", "At Birth", ts(30, 9)[:10], "BCG-2601", f"{may_year + 1}-06-30", "Left forearm", "Stage 1 (Good)", None, uid["nurse1"]),
            ("Penta-1", "6 Weeks", ts(10, 9)[:10], "PNT-8812", f"{may_year + 1}-09-30", "Left thigh", "Stage 1 (Good)", due_soon_d, uid["nurse1"]),
        ],
    )

    # Scheduled Operating Theatre Case (John Kiptoo Mwangi, patient 2)
    tcase_id = cur.execute(
        """INSERT INTO theatre_cases(patient_id, visit_id, theatre_room, procedure_name, urgency, scheduled_at,
           surgeon_id, anaesthetist_id, scrub_nurse_id, asa_grade, anaesthesia_type, indication, procedure_fee, created_by)
           VALUES (2,?,'Theatre 1','Inguinal Herniorrhaphy','elective',?,?,?,?,'ASA II','Spinal','Right inguinal hernia repair',12000.0,?)""",
        (v2, f"{tomorrow_d} 09:00:00", uid["dr.a"], uid["dr.b"], uid["nurse1"], uid["dr.a"]),
    ).lastrowid
    cur.execute(
        """INSERT INTO theatre_vitals(case_id, phase, bp_sys, bp_dia, pulse, spo2, rr, temp_c, notes, recorded_by)
           VALUES (?,'pre_op',128,80,76,99,16,36.7,'Pre-op anaesthesia review fit for spinal',?)""",
        (tcase_id, uid["dr.b"]),
    )

    # Elderly Home Care Outreach Visit (Peter Omondi Otieno, patient 4)
    cur.execute(
        """INSERT INTO home_visits(patient_id, scheduled_date, assigned_to, address_landmark, caregiver_contact,
           mobility_status, reason, visit_fee, created_by)
           VALUES (4,?,?,'Zone D near Primary School','0700-000-004','Ambulatory with support','Elderly hypertension & diabetes home follow-up',500.0,?)""",
        (today_d, uid["nurse1"], uid["nurse1"]),
    )

    cdb.audit(con, uid["admin"], "seed_demo_database", "settings", None, new="Synthetic demo database initialized", category="admin")
    con.commit()

    assert cur.execute("PRAGMA foreign_key_check").fetchall() == [], "foreign key problem"
    con.close()
    print(f"Created synthetic demo database at {DB}")
    print("Demo usernames (username -> role):")
    print("  " + ", ".join(f"{uname} ({role})" for _, uname, role, _, _ in users))
    if env_pw:
        print("All demo accounts seeded with your HMS_DEMO_PASSWORD (no forced reset).")
    else:
        print(f"Per-user random demo passwords written to {PW_FILE}")


if __name__ == "__main__":
    main()
