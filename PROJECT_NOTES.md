# LocalCare HMS — Project Notes & Deployment Guide

## Overview
**LocalCare HMS** is a modular, local-first Hospital Management System designed for Kenyan outpatient clinics and hospitals, aligned with **Kenya Digital Health Agency (DHA)**, **ODPC (Data Protection Act 2019)**, and **AfyaConnect / SHA** technical requirements.

- **One installation = one hospital = one SQLite (WAL) database** running on an on-premise clinic PC/server with LAN access (`http://<server-ip>:8000`).
- **Zero hardcoded hospital branding**: facility name, registration certificate number, MFL code, SHA provider code, OPD prefix, billing mode, and DHA environment live in the `settings` table and `modules.json`.
- **Works offline first**: daily clinical, lab, pharmacy, and cash billing work with zero internet. When Wi-Fi/internet returns, the header status badge switches to **Online** and the store-and-forward `sync_outbox` dispatches queued FHIR R4 bundles to DHA AfyaConnect (`api-uat.dha.go.ke` in Sandbox or production) or signed webhooks to integrated systems.

---

## Files (Phase A Core — Verified)
| File | Responsibility |
|---|---|
| `schema.sql` | Schema v3 (multi-role RBAC, encrypted PII + blind hashes, ODPC `hie_consent`, ICD-11 primary + ICD-10 + IDSR flags, LOINC, non-destructive `receipts` voiding, hash-chained `audit_log`, `sync_outbox`, `api_clients`, hooks for `care_setting='inpatient'` & `external_ref`). |
| `crypto_utils.py` | PBKDF2-HMAC-SHA256 password hashing (120k rounds), authenticated field PII encryption (`enc:v1:...`), HMAC blind indexing, path confinement, and encrypted `.hmsbak` online WAL snapshot create/verify/restore. |
| `core_db.py` | SQLite WAL (plus optional `sqlcipher3`) connection factory, non-destructive `migrate_db()` upgrader from Slice 1–3 DBs, SHA-256 hash-chained `audit()` & `verify_audit_chain()`, facility context loader. |
| `dha_sync.py` | SSRF-guarded outbound URL check, 30s-cached Online/Offline probe, Kenya Core FHIR R4 `Bundle` builder, store-and-forward `sync_outbox` dispatcher, AfyaConnect OAuth2 + Client Registry sandbox diagnostics. |
| `main.py` | FastAPI gateway, module gating (`ENABLED`), rate limits, security headers & CSP, per-session CSRF token middleware/dependency, `require()` RBAC + idle lock + password expiry, first-run `/onboarding` wizard, `/sync/*`, and `/api/v1/external/*` bridge. |
| `slice2.py` | Doctor consultation (ICD-11/ICD-10, IDSR alert badge, `clinical_view` audit, SHA case code, FHIR queueing, external billing routing), nurse procedures, internal billing & voidable receipts (with `etims_ref`), unpaid/daily/prices. |
| `slice3.py` | Reception (dynamic OPD prefix, ODPC consent, SHA/NUPI, blind-index duplicate detection, patient edit/merge), triage routing, lab, pharmacy (including `/pharmacy/walkin` & external Rx support), observation, handover, settings, tamper-evident audit viewer. |
| `slice4.py` | Multi-role staff accounts (with practitioner `reg_no`), password expiry/reset, `/admin/modules`, `/admin/compliance` (audit verifier, FHIR export, `.hmsbak` backups, DHA Sandbox diagnostics), `/admin/integrations` (`/api/v1` tokens & webhooks). |
| `slice4b.py` | **Phase B1 Main Store**: Store hub (`/store`), priced donations & purchase valuation, May backdated opening balances (`transaction_date`), selling-price sync, direct Pharmacy issue, Pending Pharmacy counter purchase approval queue, internal requisitions (`/store/requisitions`), Maker-Checker LPOs & GRN (`/store/lpos`), Equipment register (`/store/equipment`), Valuation ledger (`/store/ledger`). |
| `slice4c.py` | **Phase B2 Store Inventory**: Physical stock-take (`/store/stock-take`, `/pharmacy/stock-take`) with May backdating and variance reconciliation, CSV bulk import (`/store/import`), plain printable A4 shelf & batch labels (`/store/labels`, `/pharmacy/labels` without QR codes), and valuation/expiry/low-stock reports (`/store/reports`, `/store/reports/export.csv`). |
| `slice4d.py` | **Phase B3 Workflows & Executive Controls**: Dedicated In-Charge & Approver workspace (`/incharge`) for two-stage requisition approval, LPOs, and Pharmacy counter purchases; Owner executive KPI dashboard & role delegation (`/owner`); MOH 204B / IDSR morbidity & SHA claims reports (`/reports/moh-sha`, CSV export). |
| `seed.py` | Creates synthetic demo database (`is_demo='1'`) including `storekeeper`, `incharge`, `approver`, and `owner` accounts, May backdated batches, priced donations, pending Pharmacy purchase, sample LPO, and equipment. |
| `init_prod.py` | Creates an empty production DB in either `--wizard` mode (`/onboarding` browser setup) or CLI `"Facility Name"` mode. |
| `migrate.py` | CLI tool to upgrade an existing `hospital.db` cleanly to Schema v3.1+. |
| `backup.py` | CLI tool for scheduled nightly Windows Task Scheduler encrypted `.hmsbak` backups. |
| `tests/test_hms.py` | Automated `unittest` / `pytest` verification suite covering crypto, migrations, audit chain, FHIR R4, RBAC, CSRF, receipt voiding, external APIs, Vendor/Dev module presets, Phase B1/B2 Store, and Phase B3 In-Charge/Owner/Chemist/eTIMS/MOH reports. |

---

## Quick Start in VS Code

1. **Create & activate virtual environment**
   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .venv\Scripts\Activate.ps1
   # Linux/Mac:
   source .venv/bin/activate
   ```
2. **Install dependencies**
   ```bash
   pip install -r requirements.txt
   ```
3. **Configure `.env`** (copy `.env.example` to `.env`):
   - Set `HMS_FIELD_KEY` (at least 16+ characters) to encrypt patient National IDs, SHA numbers, and `.hmsbak` backups.
   - Optionally set `HMS_DHA_CLIENT_ID` and `HMS_DHA_CLIENT_SECRET` when testing AfyaConnect UAT Sandbox (`https://api-uat.dha.go.ke`).
4. **Initialize a Database**:
   - **Fresh Demo (sales / training)**:
     ```bash
     python seed.py
     # or with one fixed password for local testing:
     HMS_DEMO_PASSWORD=TestPass123 python seed.py
     ```
   - **Upgrade existing Munyanza Slice 3 DB**:
     ```bash
     python migrate.py --db hospital.db
     ```
   - **Fresh Real Hospital (Field Analyst Browser Wizard)**:
     ```bash
     python init_prod.py --wizard
     ```
5. **Run Automated Tests**
   ```bash
   pytest -v tests/test_hms.py
   # or:
   python -m unittest discover -s tests -v
   ```
6. **Start the Server**
   ```bash
   uvicorn main:app --host 0.0.0.0 --port 8000
   ```

---

## Hybrid Integration Mode (`/api/v1`)
To deploy **Pharmacy + Store** (or **Pharmacy + Lab**) alongside an existing hospital Finance/EMR system:
1. Set `"billing_mode": "external"` on `/admin/settings` (or during `/onboarding`) and narrow active modules via the onboarding preset or `HMS_DEV_KEY` on `/admin/modules` (e.g., `standalone_store`, `pharmacy_only`, `pharmacy_store`).
2. Create an API client on `/admin/integrations` to obtain a one-time Bearer token (`hms_...`) and configure the hospital ERP's outbound webhook URL.
3. Endpoints exposed:
   - `POST /api/v1/external/rx` — push an external prescription into Pharmacy queue.
   - `GET /api/v1/visits/{visit_id}/charges` — fetch itemized charges for external invoicing.
   - `POST /api/v1/external/clear-payment` — mark external receipt settled so Pharmacy can dispense.

---

## Scheduled Nightly Backups (Windows Task Scheduler)
Schedule nightly execution of:
```cmd
python backup.py create --db C:\hms\hospital.db --out D:\hms_offsite_backups
```
Verify any backup anytime via `/admin/compliance` or:
```cmd
python backup.py verify D:\hms_offsite_backups\hms_20261123_020000.hmsbak
```

---

## Roadmap Status
1. **Phase A (Core + Compliance + `/api/v1`)**: Complete.
2. **Phase B1 (`slice4b.py` + UI Polish)**: Complete — Main Store, priced donations, selling-price sync, May backdating, Pharmacy direct purchase approval queue, requisitions, Maker-Checker LPOs & GRN, equipment register, store ledger, and persistent Dark Mode.
3. **Phase B2 (`slice4c.py` + Vendor/Dev Module Presets)**: Complete — Physical stock-take reconciliation, CSV bulk import, plain printable A4 shelf & batch labels (no QR codes), valuation/expiry/low-stock reports + safe CSV export, and Demo/`HMS_DEV_KEY` module presets.
4. **Phase B3 (`slice4d.py` + Two-Stage Approvals + UI Rail)**: Complete — Compact 64px icon-only left rail with tooltips, universal Dark Mode, dual Wi-Fi + DHA status chips, two-stage `In-Charge/Approver -> Storekeeper` requisitions with department item filtering, dedicated `/incharge` workspace, `/chemist/login` portal, `/owner` KPIs + `incharge`/`approver` delegation, Doctor/Nurse/Finance clinical summaries, optional KRA eTIMS outbox integration, and `/reports/moh-sha` + CSV export.
