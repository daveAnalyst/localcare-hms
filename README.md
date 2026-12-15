# LocalCare HMS

**Offline-first Hospital, Clinic & Pharmacy Management System** built for local clinic LANs/Wi-Fi with FastAPI, SQLite WAL, encrypted patient PII, tamper-evident audit logging, and Kenya DHA / SHA / MOH interoperability.

- **Version:** `1.5.0`
- **Website & Release Feed:** [localcare-hms.vercel.app](https://localcare-hms.vercel.app)
- **Author & Facility Deployments:** David Angaya (`davidomungala3@gmail.com` · `+254 717 143 031`)

---

## Core Architecture & Safeguards

- **100% Offline Local LAN Server:** Runs on FastAPI + Jinja2 + HTMX + SQLite (`WAL` mode) over clinic Wi-Fi with zero cloud dependency.
- **Non-Destructive Cash & Billing Control:** Sequential numbered receipts; receipt voids require a written reason and approval sub-role (`approve_void`) while preserving all historical lines.
- **Tamper-Evident Audit Chain:** Every sensitive view, edit, billing, void, and stock event is SHA-256 hash-chained (`audit_log.prev_hash` → `entry_hash`) and verifiable from `/admin/compliance`.
- **ODPC Data Protection & Encrypted Backups:** National IDs and SHA numbers use authenticated Fernet encryption + HMAC-SHA256 blind indexes (`HMS_FIELD_KEY`), plus AES/HMAC-verified `.hmsbak` snapshots.
- **Role-Based Access Control (RBAC) & Shift Sub-Roles:** Multi-role accounts plus granular shift-scoped permissions (`night_pharmacy_incharge`, `approve_lpo`, `approve_requisition`, `approve_pharmacy_batch`, `approve_void`, `manage_roster`).
- **Kenya Interoperability:** ICD-11 / ICD-10 / IDSR coded diagnoses, LOINC lab & imaging tests, Kenya Core FHIR R4 bundle builder & idempotent outbox, MOH 204B/SHA/MOH 510 CSV exports, KRA eTIMS outbox hook, and Bearer-token `/api/v1` bridge.

---

## Included Clinical & Operational Modules

- **Outpatient Clinical Core (`clinical`, `billing`, `lab`):** Reception, Triage vitals & alerts, Doctor Consultation, Procedure Orders, Nurse Observation, Handover, and Lab worklist.
- **Pharmacy & Walk-In Counter (`pharmacy`):** Prescription queue, FEFO batch dispensing, stock sheets, direct purchases, and standalone Walk-In Chemist mode (`pharmacy_only` preset).
- **Main Store & Procurement (`store`):** Priced donations, opening balance backdating, two-stage department requisitions, Maker-Checker LPOs/GRNs, physical stock-take reconciliation, CSV import, printable A4 shelf labels, and equipment register.
- **Inpatient Wards & Radiology (`inpatient`, `imaging`):** Ward & bed transfers, doctor/nurse rounds, MAR dosing, pro-rata bed-day billing, formal discharge summaries, X-Ray/Ultrasound/ECG/CT worklists, scan uploads, and critical finding flags.
- **Maternity, ANC, Partograph & Immunisation (`maternity`):** ANC profile & EDD tracking, antenatal visits, active labour SVG WHO Partograph charting, delivery & APGAR birth register, PNC review, and MOH 510 KEPI immunisation tracking.
- **Operating Theatre & Anaesthesia (`theatre`):** Theatre room scheduling, mandatory WHO 3-Stage Surgical Safety Checklist gates (`Sign In`, `Time Out`, `Sign Out`), intra-op anaesthesia vitals, Main Store FEFO consumable deduction, and Theatre billing.
- **Elderly & Chronic Home Care Outreach (`/outreach`):** Nurse and clinician house visits tied directly to patient charts, vitals, and optional billing.
- **Owner, In-Charge & Duty Roster:** Executive KPIs, rotating role delegation, Staff Duty Roster (`/roster`, `/admin/roster`), categorized `/admin` Control Hub, and `/admin/updates`.

---

## Quick Start (Local Development / Demo)

### 1. Create a virtual environment & install dependencies

**Windows (PowerShell):**
```powershell
cd hms
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

**Linux / macOS:**
```bash
cd hms
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Seed synthetic demo data & start the server

**Windows (PowerShell):**
```powershell
$env:HMS_DEMO_PASSWORD="pass"
python seed.py
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

**Linux / macOS:**
```bash
HMS_DEMO_PASSWORD=pass python seed.py
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

Open **`http://127.0.0.1:8000`** in your browser. Demo accounts include `admin`, `owner`, `incharge`, `approver`, `dr.a`, `dr.b`, `nurse1`, `nurse2`, `lab`, `radiographer`, `pharmacy`, `storekeeper`, `geri`, and `reception`.

### 3. Production Facility Setup (Wizard Mode)

```bash
copy .env.example .env   # Linux/macOS: cp .env.example .env
# Edit .env and set strong HMS_SECRET, HMS_FIELD_KEY, and HMS_DEV_KEY values
python init_prod.py --wizard
uvicorn main:app --host 0.0.0.0 --port 8000
```

Open `http://<server-lan-ip>:8000/onboarding` once to configure the facility and create the first Admin account (the wizard locks automatically afterward).

---

## Running Automated Tests

```bash
python -m unittest discover -s tests -v
```

---

## Licensing

The LocalCare HMS software in this repository is licensed under the **Apache License, Version 2.0** (see [`LICENSE`](LICENSE)).

Commercial turnkey facility deployments—on-site LAN installation, tariff & formulary import, hardware setup, staff training, custom integrations, and ongoing support SLAs—are available separately. Contact **David Angaya** (`davidomungala3@gmail.com` · `+254 717 143 031`).
