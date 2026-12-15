"""
Slice 5: Phase B4 — Inpatient Wards & Bed Management + Radiology & Imaging.
Includes:
- Radiology / Imaging worklist, walk-in scans, scan start & reporting, critical alerts,
  safe scan attachment upload/download, printable radiology report, study catalog.
- Inpatient Wards & Bed board, Pending Bed Intake, bed assignment, Ward Rounds & Nurse Notes,
  Inpatient Vitals, Inpatient MAR (medication administration record), concurrent lab/imaging/procedure
  orders, bed transfers, automatic bed-day billing accrual, and printable Discharge Summary.
"""
import os
import secrets
import sqlite3
import sys
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse

m = sys.modules.get("main") or sys.modules["__main__"]
import core_db as cdb  # noqa: E402
import crypto_utils as cu  # noqa: E402
import dha_sync as ds  # noqa: E402
import slice2 as s2  # noqa: E402

get_db, require, render, go, flash, move, audit = m.get_db, m.require, m.render, m.go, m.flash, m.move, m.audit
NOW, TODAY = m.NOW, m.TODAY
router = APIRouter()

IMAGING_UPLOAD_DIR = os.path.join(m.HERE, "uploads", "imaging")
ALLOWED_IMG_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".pdf"}
MAX_UPLOAD_BYTES = 5 * 1024 * 1024

IMG_MODALITIES = ("X-Ray", "Ultrasound", "CT", "MRI", "ECG", "Echo", "Other")
WARD_TYPES = ("general", "male", "female", "paediatric", "maternity", "icu", "isolation", "private")
DISCHARGE_OUTCOMES = [
    ("treated", "Discharged home (improved)"),
    ("referred_out", "Referred to higher facility"),
    ("left", "Discharged against medical advice"),
    ("deceased", "Deceased"),
]


# ------------------------------------------------------------------ Helpers
def _visit_clinical_context(con: sqlite3.Connection, visit_id: int) -> dict:
    v = con.execute(
        """SELECT v.*, p.opd_no, p.card_no, p.full_name, p.age_years, p.sex, p.phone,
                  p.allergies, p.village_landmark, p.nupi, p.sha_number, p.hie_consent
           FROM visits v JOIN patients p ON p.id = v.patient_id WHERE v.id=?""",
        (visit_id,),
    ).fetchone()
    if not v:
        raise HTTPException(status_code=404, detail="Visit not found.")
    return dict(v)


def _admission_row(con: sqlite3.Connection, adm_id: int) -> dict:
    row = con.execute(
        """SELECT a.*, w.name AS ward_name, w.ward_type, w.default_daily_rate,
                  b.bed_code, b.daily_rate AS bed_daily_rate,
                  doc.name AS admitting_doctor_name, doc.reg_no AS admitting_doctor_reg,
                  ddoc.name AS discharged_by_name, ddoc.reg_no AS discharged_by_reg,
                  v.opd_no_unused, v.visit_date, v.payer, v.current_station, v.care_setting,
                  v.outcome, v.sha_case_code, v.admission_note,
                  p.id AS patient_id, p.opd_no, p.full_name, p.age_years, p.sex, p.phone,
                  p.allergies, p.village_landmark, p.nupi
           FROM (SELECT *, '' AS opd_no_unused FROM visits) v
           JOIN admissions a ON a.visit_id = v.id
           JOIN patients p ON p.id = v.patient_id
           JOIN wards w ON w.id = a.ward_id
           JOIN beds b ON b.id = a.bed_id
           LEFT JOIN users doc ON doc.id = a.admitting_doctor_id
           LEFT JOIN users ddoc ON ddoc.id = a.discharged_by
           WHERE a.id=?""",
        (adm_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Admission record not found.")
    return dict(row)


def _save_imaging_attachment(req_id: int, scan_file: Optional[UploadFile]) -> Optional[str]:
    if not scan_file or not scan_file.filename:
        return None
    ext = os.path.splitext(scan_file.filename)[1].lower()
    if ext not in ALLOWED_IMG_EXTS:
        raise ValueError("Allowed scan attachment formats: PNG, JPG, JPEG, WEBP, PDF.")
    raw = scan_file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError("Attachment exceeds maximum 5 MB size.")
    if not raw:
        return None
    os.makedirs(IMAGING_UPLOAD_DIR, exist_ok=True)
    fname = f"req_{req_id}_{secrets.token_hex(6)}{ext}"
    dest = cu.safe_path_inside(IMAGING_UPLOAD_DIR, fname)
    with open(dest, "wb") as f:
        f.write(raw)
    return fname


# ------------------------------------------------------------------ Doctor Consultation Imaging Orders
@router.post("/doctor/visit/{visit_id}/imaging")
def doctor_order_imaging(
    request: Request,
    visit_id: int,
    study_id: int = Form(...),
    urgency: str = Form("routine"),
    clinical_indication: str = Form(""),
    user=Depends(require("doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    if "imaging" not in m.ENABLED:
        raise HTTPException(status_code=404, detail="Imaging module is disabled.")
    back = f"/doctor/visit/{visit_id}"
    if not s2.visit_at(con, visit_id, "doctor"):
        flash(request, "That patient is no longer in the doctor queue.", "err")
        return go("/doctor")
    study = con.execute("SELECT id, name FROM imaging_studies WHERE id=? AND active=1", (study_id,)).fetchone()
    if not study or urgency not in ("routine", "urgent"):
        flash(request, "Choose a valid imaging study and urgency.", "err")
        return go(back)
    rid = con.execute(
        f"""INSERT INTO imaging_requests(visit_id, study_id, urgency, clinical_indication, status, requested_by, requested_at)
            VALUES (?,?,?,?,'pending',?,{NOW})""",
        (visit_id, study_id, urgency, clinical_indication.strip()[:250] or None, user["id"]),
    ).lastrowid
    audit(con, user["id"], "order_imaging", "imaging_requests", rid, new=study["name"], category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Imaging requested: {study['name']}.")
    return go(back)


@router.post("/doctor/visit/{visit_id}/imaging/{req_id}/cancel")
def doctor_cancel_imaging(
    request: Request,
    visit_id: int,
    req_id: int,
    user=Depends(require("doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    if s2.visit_at(con, visit_id, "doctor"):
        n = con.execute(
            "UPDATE imaging_requests SET status='cancelled' WHERE id=? AND visit_id=? AND status='pending'",
            (req_id, visit_id),
        ).rowcount
        if n:
            audit(con, user["id"], "cancel_imaging", "imaging_requests", req_id, category="clinical_edit", ip=m.client_ip(request))
        con.commit()
    return go(f"/doctor/visit/{visit_id}")


# ------------------------------------------------------------------ Radiology & Imaging Worklist
@router.get("/imaging", response_class=HTMLResponse)
def imaging_worklist(
    request: Request,
    status: str = "open",
    modality: str = "all",
    q: str = "",
    user=Depends(require("radiographer", "doctor", "lab")),
    con: sqlite3.Connection = Depends(get_db),
):
    if status not in ("open", "pending", "in_progress", "reported", "all"):
        status = "open"
    where = ["ir.status != 'cancelled'"]
    params: List[object] = []
    if status == "open":
        where.append("ir.status IN ('pending','in_progress')")
    elif status != "all":
        where.append("ir.status = ?")
        params.append(status)
    if modality != "all" and modality in IMG_MODALITIES:
        where.append("st.modality = ?")
        params.append(modality)
    if q.strip():
        term = f"%{q.strip()}%"
        where.append("(p.full_name LIKE ? OR p.opd_no LIKE ? OR st.name LIKE ?)")
        params.extend([term, term, term])

    requests_list = con.execute(
        f"""SELECT ir.*, st.name AS study_name, st.modality, st.body_part, st.price,
                   v.current_station, v.care_setting, v.purpose, v.payer,
                   p.opd_no, p.full_name, p.age_years, p.sex,
                   req_u.name AS requested_by_name,
                   rp.impression, rp.critical_flag, rp.reported_at,
                   a.id AS admission_id, w.name AS ward_name, b.bed_code
            FROM imaging_requests ir
            JOIN imaging_studies st ON st.id = ir.study_id
            JOIN visits v ON v.id = ir.visit_id
            JOIN patients p ON p.id = v.patient_id
            LEFT JOIN users req_u ON req_u.id = ir.requested_by
            LEFT JOIN imaging_reports rp ON rp.request_id = ir.id
            LEFT JOIN admissions a ON a.visit_id = v.id AND a.status = 'active'
            LEFT JOIN wards w ON w.id = a.ward_id
            LEFT JOIN beds b ON b.id = a.bed_id
            WHERE {' AND '.join(where)}
            ORDER BY CASE ir.urgency WHEN 'urgent' THEN 0 ELSE 1 END,
                     CASE ir.status WHEN 'pending' THEN 0 WHEN 'in_progress' THEN 1 ELSE 2 END,
                     ir.id DESC
            LIMIT 80""",
        params,
    ).fetchall()

    counts = {
        "pending": con.execute("SELECT COUNT(*) FROM imaging_requests WHERE status='pending'").fetchone()[0],
        "in_progress": con.execute("SELECT COUNT(*) FROM imaging_requests WHERE status='in_progress'").fetchone()[0],
        "reported_today": con.execute(
            f"SELECT COUNT(*) FROM imaging_reports WHERE date(reported_at)={TODAY}"
        ).fetchone()[0],
        "critical_today": con.execute(
            f"SELECT COUNT(*) FROM imaging_reports WHERE critical_flag=1 AND date(reported_at)={TODAY}"
        ).fetchone()[0],
    }

    outpatient_returns = con.execute(
        """SELECT v.id AS visit_id, v.purpose, p.opd_no, p.full_name,
                  (SELECT COUNT(*) FROM imaging_requests ir WHERE ir.visit_id = v.id AND ir.status='reported') AS reported_n
           FROM visits v
           JOIN patients p ON p.id = v.patient_id
           WHERE v.current_station='imaging'
             AND NOT EXISTS (
                 SELECT 1 FROM imaging_requests ir
                 WHERE ir.visit_id = v.id AND ir.status IN ('pending','in_progress')
             )
           ORDER BY v.id""",
    ).fetchall()

    studies = con.execute("SELECT id, name, modality, price FROM imaging_studies WHERE active=1 ORDER BY modality, name").fetchall()
    return render(
        request, "imaging_worklist.html", user,
        requests_list=requests_list, counts=counts, outpatient_returns=outpatient_returns,
        studies=studies, modalities=IMG_MODALITIES, status_filter=status, modality_filter=modality, q=q,
    )


@router.post("/imaging/walkin")
def imaging_walkin(
    request: Request,
    full_name: str = Form(...),
    age_years: Optional[int] = Form(None),
    sex: str = Form(""),
    phone: str = Form(""),
    study_id: int = Form(...),
    urgency: str = Form("routine"),
    clinical_indication: str = Form(""),
    user=Depends(require("radiographer", "doctor", "lab")),
    con: sqlite3.Connection = Depends(get_db),
):
    full_name = full_name.strip()
    study = con.execute("SELECT id, name, price FROM imaging_studies WHERE id=? AND active=1", (study_id,)).fetchone()
    if not full_name or not study or urgency not in ("routine", "urgent") or (sex and sex not in ("M", "F")):
        flash(request, "Provide patient name and a valid imaging study.", "err")
        return go("/imaging")

    fac = m.get_facility_settings(con)
    prefix = fac.get("opd_prefix") or "OPD"
    con.execute("BEGIN IMMEDIATE")
    n = int(con.execute("SELECT value FROM settings WHERE key='next_opd_no'").fetchone()[0])
    opd_no = f"{prefix}{n}"
    con.execute("UPDATE settings SET value=? WHERE key='next_opd_no'", (str(n + 1),))
    pid = con.execute(
        f"INSERT INTO patients(opd_no, full_name, age_years, sex, phone, created_at) VALUES (?,?,?,?,?,{NOW})",
        (opd_no, full_name[:120], age_years, sex or None, phone.strip() or None),
    ).lastrowid
    payer = "external" if fac.get("billing_mode") == "external" else "cash"
    vid = con.execute(
        f"""INSERT INTO visits(patient_id, visit_date, visit_type, purpose, reason, payer, current_station, created_by, created_at)
            VALUES (?,{TODAY},'new','checkup',?,?,?,'imaging',?,{NOW})""",
        (pid, f"Walk-in Imaging: {study['name']}", payer, user["id"]),
    ).lastrowid
    req_id = con.execute(
        f"""INSERT INTO imaging_requests(visit_id, study_id, urgency, clinical_indication, status, requested_by, requested_at)
            VALUES (?,?,?,?,'pending',?,{NOW})""",
        (vid, study_id, urgency, clinical_indication.strip()[:250] or "Walk-in scan", user["id"]),
    ).lastrowid
    move(con, vid, None, "imaging", user["id"], f"Walk-in imaging ({study['name']})")
    audit(con, user["id"], "imaging_walkin", "imaging_requests", req_id, new=f"{full_name} ({study['name']})", category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Registered walk-in scan for {full_name} ({opd_no}).")
    return go(f"/imaging/request/{req_id}")


@router.get("/imaging/catalog", response_class=HTMLResponse)
def imaging_catalog(
    request: Request,
    user=Depends(require("radiographer", "doctor", "lab", "finance", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    studies = con.execute("SELECT * FROM imaging_studies ORDER BY modality, name").fetchall()
    return render(request, "imaging_catalog.html", user, studies=studies, modalities=IMG_MODALITIES)


@router.post("/imaging/catalog/add")
def imaging_catalog_add(
    request: Request,
    name: str = Form(...),
    modality: str = Form("X-Ray"),
    body_part: str = Form(""),
    loinc_code: str = Form(""),
    price: float = Form(0),
    turnaround_mins: Optional[int] = Form(None),
    user=Depends(require("radiographer", "finance", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    name = name.strip()[:100]
    if not name or modality not in IMG_MODALITIES or not 0 <= price <= 1_000_000:
        flash(request, "Check the study name, modality, and price.", "err")
        return go("/imaging/catalog")
    try:
        sid = con.execute(
            "INSERT INTO imaging_studies(name, modality, body_part, loinc_code, price, turnaround_mins, active) VALUES (?,?,?,?,?,?,1)",
            (name, modality, body_part.strip()[:60] or None, loinc_code.strip()[:30] or None, price, turnaround_mins),
        ).lastrowid
    except sqlite3.IntegrityError:
        flash(request, "An imaging study with that name already exists.", "err")
        return go("/imaging/catalog")
    audit(con, user["id"], "add_imaging_study", "imaging_studies", sid, new=name, category="admin", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Added imaging study: {name}.")
    return go("/imaging/catalog")


@router.post("/imaging/request/{req_id}/start")
def imaging_start(
    request: Request,
    req_id: int,
    user=Depends(require("radiographer", "lab")),
    con: sqlite3.Connection = Depends(get_db),
):
    n = con.execute(
        "UPDATE imaging_requests SET status='in_progress' WHERE id=? AND status='pending'",
        (req_id,),
    ).rowcount
    if n:
        audit(con, user["id"], "start_imaging", "imaging_requests", req_id, category="clinical_edit", ip=m.client_ip(request))
        con.commit()
        flash(request, "Scan marked In Progress.")
    return go(f"/imaging/request/{req_id}")


@router.get("/imaging/request/{req_id}", response_class=HTMLResponse)
def imaging_request_detail(
    request: Request,
    req_id: int,
    user=Depends(require("radiographer", "doctor", "lab", "nurse")),
    con: sqlite3.Connection = Depends(get_db),
):
    req = con.execute(
        """SELECT ir.*, st.name AS study_name, st.modality, st.body_part, st.loinc_code, st.price,
                  req_u.name AS requested_by_name,
                  rp.id AS report_id, rp.findings, rp.impression, rp.critical_flag, rp.attachment_path,
                  rp.reported_at, rep_u.name AS reported_by_name,
                  a.id AS admission_id, w.name AS ward_name, b.bed_code
           FROM imaging_requests ir
           JOIN imaging_studies st ON st.id = ir.study_id
           LEFT JOIN users req_u ON req_u.id = ir.requested_by
           LEFT JOIN imaging_reports rp ON rp.request_id = ir.id
           LEFT JOIN users rep_u ON rep_u.id = rp.reported_by
           LEFT JOIN admissions a ON a.visit_id = ir.visit_id AND a.status='active'
           LEFT JOIN wards w ON w.id = a.ward_id
           LEFT JOIN beds b ON b.id = a.bed_id
           WHERE ir.id=?""",
        (req_id,),
    ).fetchone()
    if not req:
        raise HTTPException(status_code=404, detail="Imaging request not found.")
    v = _visit_clinical_context(con, req["visit_id"])
    vit = s2.vitals_for(con, req["visit_id"])
    open_for_visit = con.execute(
        "SELECT COUNT(*) FROM imaging_requests WHERE visit_id=? AND status IN ('pending','in_progress')",
        (req["visit_id"],),
    ).fetchone()[0]
    return render(
        request, "imaging_report.html", user,
        req=dict(req), v=v, vit=vit, open_for_visit=open_for_visit,
    )


@router.post("/imaging/request/{req_id}/report")
def imaging_save_report(
    request: Request,
    req_id: int,
    findings: str = Form(...),
    impression: str = Form(...),
    critical_flag: Optional[str] = Form(None),
    scan_file: Optional[UploadFile] = File(None),
    user=Depends(require("radiographer", "doctor", "lab")),
    con: sqlite3.Connection = Depends(get_db),
):
    back = f"/imaging/request/{req_id}"
    req = con.execute(
        "SELECT ir.*, st.name AS study_name FROM imaging_requests ir JOIN imaging_studies st ON st.id = ir.study_id WHERE ir.id=?",
        (req_id,),
    ).fetchone()
    if not req or req["status"] == "cancelled":
        raise HTTPException(status_code=404, detail="Active imaging request not found.")
    findings_s = findings.strip()
    impression_s = impression.strip()
    if not findings_s or not impression_s:
        flash(request, "Findings and Impression are required.", "err")
        return go(back)

    old_rep = con.execute("SELECT id, attachment_path FROM imaging_reports WHERE request_id=?", (req_id,)).fetchone()
    try:
        new_att = _save_imaging_attachment(req_id, scan_file)
    except ValueError as exc:
        flash(request, str(exc), "err")
        return go(back)
    att_path = new_att if new_att else (old_rep["attachment_path"] if old_rep else None)
    crit = 1 if critical_flag else 0

    if old_rep:
        con.execute(
            f"""UPDATE imaging_reports
                SET findings=?, impression=?, critical_flag=?, attachment_path=?, reported_by=?, reported_at={NOW}
                WHERE request_id=?""",
            (findings_s[:4000], impression_s[:1000], crit, att_path, user["id"], req_id),
        )
    else:
        con.execute(
            f"""INSERT INTO imaging_reports(request_id, findings, impression, critical_flag, attachment_path, reported_by, reported_at)
                VALUES (?,?,?,?,?,?,{NOW})""",
            (req_id, findings_s[:4000], impression_s[:1000], crit, att_path, user["id"]),
        )
    con.execute("UPDATE imaging_requests SET status='reported' WHERE id=?", (req_id,))
    s2._queue_visit_fhir_if_eligible(con, req["visit_id"], f"imaging:{req_id}")
    audit(
        con, user["id"], "report_imaging", "imaging_requests", req_id,
        new=f"{req['study_name']}: {impression_s[:120]}" + (" [CRITICAL]" if crit else ""),
        category="clinical_edit", ip=m.client_ip(request),
    )
    con.commit()
    flash(request, "Radiology report saved." + (" CRITICAL finding flagged!" if crit else ""))
    return go(back)


@router.post("/imaging/visit/{visit_id}/finish")
def imaging_visit_finish(
    request: Request,
    visit_id: int,
    user=Depends(require("radiographer", "lab")),
    con: sqlite3.Connection = Depends(get_db),
):
    v = s2.visit_at(con, visit_id, "imaging")
    if not v:
        flash(request, "That patient is not waiting at Imaging.", "err")
        return go("/imaging")
    pending = con.execute(
        "SELECT COUNT(*) FROM imaging_requests WHERE visit_id=? AND status IN ('pending','in_progress')",
        (visit_id,),
    ).fetchone()[0]
    if pending:
        flash(request, "Complete and report all imaging requests for this visit before returning the patient.", "err")
        return go("/imaging")

    fac = m.get_facility_settings(con)
    billing_off = ("billing" not in m.ENABLED) or (fac.get("billing_mode") == "external")
    if v["purpose"] == "consultation":
        nxt = "doctor"
    elif billing_off:
        nxt = "done"
    else:
        nxt = "finance_billing"

    moved = con.execute(
        f"""UPDATE visits SET current_station=?,
            outcome=CASE WHEN ? IN ('finance_billing','done') THEN COALESCE(outcome,'treated') ELSE outcome END,
            closed_at=CASE WHEN ?='done' THEN {NOW} ELSE closed_at END
            WHERE id=? AND current_station='imaging'""",
        (nxt, nxt, nxt, visit_id),
    ).rowcount
    if moved:
        if billing_off and v["purpose"] != "consultation":
            s2.build_bill(con, visit_id, user["id"], rebuild=True)
            bill, items, _, _ = s2.bill_summary(con, visit_id)
            if fac.get("billing_mode") == "external" and bill and bill["total"] > 0:
                ds.enqueue_outbox(
                    con, "external_webhook", "visit_charges", visit_id,
                    {"event": "charge.created", "visit_id": visit_id, "total": bill["total"], "items": [dict(i) for i in items]},
                    idempotency_key=f"img-charge:{visit_id}",
                )
        move(con, visit_id, "imaging", nxt, user["id"], "Imaging reports ready")
        audit(con, user["id"], "imaging_finish", "visits", visit_id, new=nxt, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, "Imaging reports sent back to the doctor." if nxt == "doctor" else "Patient sent onward.")
    return go("/imaging")


@router.get("/imaging/attachment/{req_id}")
def imaging_download_attachment(
    req_id: int,
    user=Depends(require("radiographer", "doctor", "lab", "nurse", "finance", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    rep = con.execute("SELECT attachment_path FROM imaging_reports WHERE request_id=?", (req_id,)).fetchone()
    if not rep or not rep["attachment_path"]:
        raise HTTPException(status_code=404, detail="No attachment found for this study.")
    try:
        full_path = cu.safe_path_inside(IMAGING_UPLOAD_DIR, os.path.basename(rep["attachment_path"]))
    except ValueError:
        raise HTTPException(status_code=403, detail="Invalid attachment path.")
    if not os.path.exists(full_path):
        raise HTTPException(status_code=404, detail="Attachment file missing on disk.")
    return FileResponse(full_path, filename=os.path.basename(full_path))


@router.get("/imaging/request/{req_id}/print", response_class=HTMLResponse)
def imaging_print_report(
    request: Request,
    req_id: int,
    user=Depends(require("radiographer", "doctor", "lab", "nurse")),
    con: sqlite3.Connection = Depends(get_db),
):
    req = con.execute(
        """SELECT ir.*, st.name AS study_name, st.modality, st.body_part, st.loinc_code,
                  req_u.name AS requested_by_name,
                  rp.findings, rp.impression, rp.critical_flag, rp.reported_at,
                  rep_u.name AS reported_by_name, rep_u.reg_no AS reported_by_reg
           FROM imaging_requests ir
           JOIN imaging_studies st ON st.id = ir.study_id
           JOIN imaging_reports rp ON rp.request_id = ir.id
           LEFT JOIN users req_u ON req_u.id = ir.requested_by
           LEFT JOIN users rep_u ON rep_u.id = rp.reported_by
           WHERE ir.id=?""",
        (req_id,),
    ).fetchone()
    if not req:
        raise HTTPException(status_code=404, detail="Radiology report not found.")
    v = _visit_clinical_context(con, req["visit_id"])
    return render(request, "imaging_print.html", user, req=dict(req), v=v)


# ------------------------------------------------------------------ Inpatient Wards & Bed Management
@router.get("/wards", response_class=HTMLResponse)
def wards_board(
    request: Request,
    ward_id: Optional[int] = None,
    status: str = "all",
    user=Depends(require("nurse", "doctor", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    if status not in ("all", "available", "occupied", "cleaning", "maintenance"):
        status = "all"

    wards_rows = con.execute("SELECT * FROM wards WHERE active=1 ORDER BY name").fetchall()
    bed_rows = con.execute(
        """SELECT b.*, w.name AS ward_name, w.ward_type, w.default_daily_rate,
                  a.id AS admission_id, a.visit_id, a.admitted_at, a.admission_reason,
                  p.opd_no, p.full_name, p.age_years, p.sex, p.allergies, v.payer,
                  (SELECT COUNT(*) FROM imaging_requests ir JOIN imaging_reports rp ON rp.request_id = ir.id
                   WHERE ir.visit_id = a.visit_id AND rp.critical_flag = 1) AS critical_img,
                  (SELECT COUNT(*) FROM lab_requests lr WHERE lr.visit_id = a.visit_id AND lr.status='pending') AS pending_labs
           FROM beds b
           JOIN wards w ON w.id = b.ward_id
           LEFT JOIN admissions a ON a.bed_id = b.id AND a.status='active'
           LEFT JOIN visits v ON v.id = a.visit_id
           LEFT JOIN patients p ON p.id = v.patient_id
           WHERE b.active=1 AND w.active=1
           ORDER BY w.name, b.bed_code"""
    ).fetchall()

    now_str = con.execute(f"SELECT {NOW}").fetchone()[0]
    all_beds = [dict(r) for r in bed_rows]
    total_beds = len(all_beds)
    occupied_beds = sum(1 for b in all_beds if b["status"] == "occupied")
    available_beds_n = sum(1 for b in all_beds if b["status"] == "available")
    cleaning_beds = sum(1 for b in all_beds if b["status"] in ("cleaning", "maintenance"))
    occ_pct = round((occupied_beds / total_beds) * 100) if total_beds else 0

    wards_map = {w["id"]: dict(w, beds=[]) for w in wards_rows}
    for b in all_beds:
        if ward_id and b["ward_id"] != ward_id:
            continue
        if status != "all" and b["status"] != status:
            continue
        b["effective_rate"] = b["daily_rate"] if b["daily_rate"] is not None else b["default_daily_rate"]
        b["los_days"] = 0
        if b["admitted_at"]:
            try:
                from datetime import datetime
                d0 = datetime.strptime(b["admitted_at"][:19], "%Y-%m-%d %H:%M:%S")
                d1 = datetime.strptime(now_str[:19], "%Y-%m-%d %H:%M:%S")
                b["los_days"] = max(1, int(((d1 - d0).total_seconds() + 86399) // 86400))
            except Exception:
                b["los_days"] = 1
        if b["ward_id"] in wards_map:
            wards_map[b["ward_id"]]["beds"].append(b)

    grouped_wards = [w for w in wards_map.values() if (not ward_id or w["id"] == ward_id)]

    intake = con.execute(
        """SELECT v.id AS visit_id, v.payer, v.reason, v.preferred_ward_id, v.admission_note, v.created_at,
                  p.opd_no, p.full_name, p.age_years, p.sex, p.allergies,
                  pw.name AS preferred_ward_name
           FROM visits v
           JOIN patients p ON p.id = v.patient_id
           LEFT JOIN admissions a ON a.visit_id = v.id
           LEFT JOIN wards pw ON pw.id = v.preferred_ward_id
           WHERE v.current_station='ward' AND a.id IS NULL
           ORDER BY v.id"""
    ).fetchall()

    avail_bed_choices = [b for b in all_beds if b["status"] == "available"]

    return render(
        request, "wards_board.html", user,
        grouped_wards=grouped_wards, all_wards=wards_rows, intake=intake,
        avail_bed_choices=avail_bed_choices, ward_types=WARD_TYPES,
        ward_filter=ward_id, status_filter=status,
        kpis={
            "total": total_beds, "occupied": occupied_beds, "available": available_beds_n,
            "cleaning": cleaning_beds, "intake": len(intake), "occ_pct": occ_pct,
        },
    )


@router.post("/wards/create")
def ward_create(
    request: Request,
    name: str = Form(...),
    ward_type: str = Form("general"),
    default_daily_rate: float = Form(600),
    user=Depends(require("nurse", "doctor", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    name = name.strip()[:80]
    if not name or ward_type not in WARD_TYPES or not 0 <= default_daily_rate <= 200_000:
        flash(request, "Provide a valid ward name, type, and daily bed rate.", "err")
        return go("/wards")
    try:
        wid = con.execute(
            "INSERT INTO wards(name, ward_type, default_daily_rate, active) VALUES (?,?,?,1)",
            (name, ward_type, default_daily_rate),
        ).lastrowid
    except sqlite3.IntegrityError:
        flash(request, "A ward with that name already exists.", "err")
        return go("/wards")
    audit(con, user["id"], "create_ward", "wards", wid, new=f"{name} ({ward_type}, {default_daily_rate})", category="admin", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Ward '{name}' added.")
    return go("/wards")


@router.post("/wards/{ward_id}/beds/add")
def bed_add(
    request: Request,
    ward_id: int,
    bed_code: str = Form(...),
    daily_rate: Optional[float] = Form(None),
    user=Depends(require("nurse", "doctor", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    ward = con.execute("SELECT id, name FROM wards WHERE id=? AND active=1", (ward_id,)).fetchone()
    code = bed_code.strip().upper()[:24]
    if not ward or not code or (daily_rate is not None and not 0 <= daily_rate <= 200_000):
        flash(request, "Provide a valid bed code and optional daily rate.", "err")
        return go("/wards")
    try:
        bid = con.execute(
            "INSERT INTO beds(ward_id, bed_code, status, daily_rate, active) VALUES (?,?,'available',?,1)",
            (ward_id, code, daily_rate),
        ).lastrowid
    except sqlite3.IntegrityError:
        flash(request, f"Bed {code} already exists in {ward['name']}.", "err")
        return go("/wards")
    audit(con, user["id"], "add_bed", "beds", bid, new=f"{ward['name']}: {code}", category="admin", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Added bed {code} to {ward['name']}.")
    return go("/wards")


@router.post("/wards/beds/{bed_id}/status")
def bed_change_status(
    request: Request,
    bed_id: int,
    new_status: str = Form(...),
    user=Depends(require("nurse", "doctor", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    if new_status not in ("available", "cleaning", "maintenance"):
        flash(request, "Invalid bed status.", "err")
        return go("/wards")
    bed = con.execute("SELECT id, bed_code, status FROM beds WHERE id=? AND active=1", (bed_id,)).fetchone()
    if not bed:
        raise HTTPException(status_code=404, detail="Bed not found.")
    if bed["status"] == "occupied":
        flash(request, "Cannot change status while a patient occupies this bed. Transfer or discharge first.", "err")
        return go("/wards")
    con.execute("UPDATE beds SET status=? WHERE id=?", (new_status, bed_id))
    audit(con, user["id"], "bed_status", "beds", bed_id, old=bed["status"], new=new_status, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Bed {bed['bed_code']} marked {new_status}.")
    return go("/wards")


@router.post("/wards/admit/{visit_id}")
def ward_admit_patient(
    request: Request,
    visit_id: int,
    bed_id: int = Form(...),
    admission_reason: str = Form(""),
    user=Depends(require("nurse", "doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    v = s2.visit_at(con, visit_id, "ward")
    if not v:
        flash(request, "That patient is not waiting for ward admission.", "err")
        return go("/wards")
    if con.execute("SELECT id FROM admissions WHERE visit_id=?", (visit_id,)).fetchone():
        flash(request, "Patient is already admitted to a bed.", "err")
        return go("/wards")

    con.execute("BEGIN IMMEDIATE")
    bed = con.execute(
        """SELECT b.id, b.ward_id, b.bed_code, b.status, b.daily_rate, w.name AS ward_name, w.default_daily_rate
           FROM beds b JOIN wards w ON w.id = b.ward_id WHERE b.id=? AND b.active=1 AND w.active=1""",
        (bed_id,),
    ).fetchone()
    if not bed or bed["status"] != "available":
        con.rollback()
        flash(request, "Selected bed is no longer available.", "err")
        return go("/wards")

    cons = con.execute("SELECT doctor_id FROM consultations WHERE visit_id=? ORDER BY id DESC LIMIT 1", (visit_id,)).fetchone()
    doc_id = cons["doctor_id"] if cons and cons["doctor_id"] else user["id"]
    rate = float(bed["daily_rate"] if bed["daily_rate"] is not None else bed["default_daily_rate"])
    reason = admission_reason.strip()[:250] or v["admission_note"] or v["reason"]

    con.execute("UPDATE beds SET status='occupied' WHERE id=?", (bed_id,))
    con.execute("UPDATE visits SET care_setting='inpatient' WHERE id=?", (visit_id,))
    adm_id = con.execute(
        f"""INSERT INTO admissions(visit_id, ward_id, bed_id, admitting_doctor_id, admitted_by, admission_reason, status, admitted_at)
            VALUES (?,?,?,?,?,?,'active',{NOW})""",
        (visit_id, bed["ward_id"], bed_id, doc_id, user["id"], reason),
    ).lastrowid
    con.execute(
        f"""INSERT INTO bed_transfers(admission_id, from_bed_id, to_bed_id, daily_rate, started_at, reason, by_user_id)
            VALUES (?,NULL,?,?,{NOW},'Initial admission',?)""",
        (adm_id, bed_id, rate, user["id"]),
    )
    move(con, visit_id, "ward", "ward", user["id"], f"Admitted to {bed['ward_name']} / {bed['bed_code']}")
    audit(con, user["id"], "admit_to_bed", "admissions", adm_id, new=f"{bed['ward_name']} {bed['bed_code']}", category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Patient admitted to {bed['ward_name']} — Bed {bed['bed_code']}.")
    return go(f"/wards/admission/{adm_id}")


@router.get("/wards/admission/{adm_id}", response_class=HTMLResponse)
def admission_chart(
    request: Request,
    adm_id: int,
    user=Depends(require("nurse", "doctor", "finance", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    adm = _admission_row(con, adm_id)
    vid = adm["visit_id"]

    cons = con.execute(
        """SELECT c.*, u.name AS doctor_name FROM consultations c
           LEFT JOIN users u ON u.id = c.doctor_id WHERE c.visit_id=? ORDER BY c.id DESC LIMIT 1""",
        (vid,),
    ).fetchone()
    dx = con.execute(
        """SELECT d.name, d.icd11_code FROM consultation_diagnoses cd
           JOIN diagnoses d ON d.id = cd.diagnosis_id WHERE cd.consultation_id=?""",
        (cons["id"],),
    ).fetchall() if cons else []

    rounds = con.execute(
        """SELECT wr.*, u.name AS recorded_by_name, u.role AS recorded_by_role
           FROM ward_rounds wr LEFT JOIN users u ON u.id = wr.recorded_by
           WHERE wr.admission_id=? ORDER BY wr.id DESC""",
        (adm_id,),
    ).fetchall()

    vitals_list = []
    for r in con.execute(
        """SELECT vt.*, u.name AS nurse_name FROM vitals vt LEFT JOIN users u ON u.id = vt.taken_by
           WHERE vt.visit_id=? ORDER BY vt.id DESC LIMIT 15""",
        (vid,),
    ).fetchall():
        d = dict(r)
        d["temp_flag"] = m.temp_abnormal(d["temp_c"])
        d["bp_flag"] = m.bp_abnormal(d["bp_sys"], d["bp_dia"])
        vitals_list.append(d)

    mar_rx = con.execute(
        """SELECT pr.*, d.name AS drug_name, d.strength, d.unit, d.form
           FROM prescriptions pr JOIN drugs d ON d.id = pr.drug_id
           WHERE pr.visit_id=? AND pr.status != 'cancelled' ORDER BY pr.id DESC""",
        (vid,),
    ).fetchall()
    mar_logs = con.execute(
        """SELECT ima.*, d.name AS drug_name, d.strength, pr.dose, pr.route, u.name AS nurse_name
           FROM inpatient_med_admins ima
           JOIN prescriptions pr ON pr.id = ima.prescription_id
           JOIN drugs d ON d.id = pr.drug_id
           LEFT JOIN users u ON u.id = ima.given_by
           WHERE ima.visit_id=? ORDER BY ima.id DESC LIMIT 40""",
        (vid,),
    ).fetchall()

    labs = con.execute(
        """SELECT lr.id, lr.status, lr.requested_at, lt.name, lt.price, r.result_text, r.unit, r.comment
           FROM lab_requests lr JOIN lab_tests lt ON lt.id = lr.test_id
           LEFT JOIN lab_results r ON r.request_id = lr.id
           WHERE lr.visit_id=? AND lr.status != 'cancelled' ORDER BY lr.id DESC""",
        (vid,),
    ).fetchall()
    imaging = con.execute(
        """SELECT ir.id, ir.status, ir.urgency, ir.clinical_indication, ir.requested_at,
                  st.name, st.modality, st.price, rp.findings, rp.impression, rp.critical_flag
           FROM imaging_requests ir JOIN imaging_studies st ON st.id = ir.study_id
           LEFT JOIN imaging_reports rp ON rp.request_id = ir.id
           WHERE ir.visit_id=? AND ir.status != 'cancelled' ORDER BY ir.id DESC""",
        (vid,),
    ).fetchall()
    orders = con.execute(
        """SELECT po.*, s.name, s.price FROM procedure_orders po
           JOIN services s ON s.id = po.service_id
           WHERE po.visit_id=? AND po.status != 'cancelled' ORDER BY po.id DESC""",
        (vid,),
    ).fetchall()

    transfers = con.execute(
        """SELECT bt.*, fb.bed_code AS from_bed, fw.name AS from_ward,
                  tb.bed_code AS to_bed, tw.name AS to_ward, u.name AS by_name
           FROM bed_transfers bt
           JOIN beds tb ON tb.id = bt.to_bed_id JOIN wards tw ON tw.id = tb.ward_id
           LEFT JOIN beds fb ON fb.id = bt.from_bed_id LEFT JOIN wards fw ON fw.id = fb.ward_id
           LEFT JOIN users u ON u.id = bt.by_user_id
           WHERE bt.admission_id=? ORDER BY bt.id""",
        (adm_id,),
    ).fetchall()
    available_beds = con.execute(
        """SELECT b.id, b.bed_code, b.daily_rate, w.name AS ward_name, w.default_daily_rate
           FROM beds b JOIN wards w ON w.id = b.ward_id
           WHERE b.status='available' AND b.active=1 AND w.active=1 AND b.id != ?
           ORDER BY w.name, b.bed_code""",
        (adm["bed_id"],),
    ).fetchall()

    bed_segments = cdb.compute_admission_bed_charges(con, vid)
    bed_total = round(sum(s["amount"] for s in bed_segments), 2)
    bill, _, paid, balance = s2.bill_summary(con, vid)
    if bill:
        est_total = bill["total"]
    else:
        consult_svc = con.execute("SELECT price FROM services WHERE name='Consultation' AND active=1").fetchone()
        est_total = (
            (float(consult_svc["price"]) if consult_svc else 0.0)
            + sum(float(l["price"]) for l in labs)
            + sum(float(im["price"]) for im in imaging)
            + sum(float(o["qty"]) * float(o["price"]) for o in orders if o["status"] == "done")
            + bed_total
        )

    drugs = con.execute(
        f"""SELECT d.id, d.name, d.strength, d.form, d.unit,
                   COALESCE((SELECT SUM(qty_remaining) FROM drug_batches b WHERE b.drug_id = d.id
                             AND b.approval_status IN {s2._dispensable_statuses(con)}
                             AND (b.expiry_date IS NULL OR b.expiry_date >= {TODAY})), 0) AS stock
            FROM drugs d WHERE d.active=1 ORDER BY d.name, d.strength"""
    ).fetchall()
    lab_tests = con.execute("SELECT id, name FROM lab_tests WHERE active=1 ORDER BY name").fetchall()
    imaging_studies = con.execute("SELECT id, name, modality, price FROM imaging_studies WHERE active=1 ORDER BY modality, name").fetchall()
    proc_services = con.execute("SELECT id, name FROM services WHERE active=1 AND category='procedure' ORDER BY name").fetchall()

    return render(
        request, "admission_chart.html", user,
        adm=adm, cons=cons, dx=dx, rounds=rounds, vitals_list=vitals_list,
        mar_rx=mar_rx, mar_logs=mar_logs, labs=labs, imaging=imaging, orders=orders,
        transfers=transfers, available_beds=available_beds,
        bed_segments=bed_segments, bed_total=bed_total, bill=bill, paid=paid, balance=balance, est_total=round(est_total, 2),
        drugs=drugs, lab_tests=lab_tests, imaging_studies=imaging_studies, proc_services=proc_services,
        routes=s2.ROUTES, freqs=list(s2.FREQ_PER_DAY), discharge_outcomes=DISCHARGE_OUTCOMES,
        tb_options=m.TB_OPTIONS,
    )


@router.post("/wards/admission/{adm_id}/round")
def admission_add_round(
    request: Request,
    adm_id: int,
    round_type: str = Form("doctor_round"),
    subjective_objective: str = Form(""),
    assessment: str = Form(""),
    plan_note: str = Form(""),
    user=Depends(require("nurse", "doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    adm = _admission_row(con, adm_id)
    back = f"/wards/admission/{adm_id}"
    if adm["status"] != "active":
        flash(request, "Admission is already discharged.", "err")
        return go(back)
    if round_type not in ("doctor_round", "nurse_note", "handoff"):
        round_type = "nurse_note"
    rset = set(user.get("roles") or [user["role"]])
    if round_type == "doctor_round" and "doctor" not in rset and "admin" not in rset:
        round_type = "nurse_note"
    so, ass, pl = subjective_objective.strip(), assessment.strip(), plan_note.strip()
    if not (so or ass or pl):
        flash(request, "Enter clinical notes, assessment, or care plan.", "err")
        return go(back)
    rid = con.execute(
        f"""INSERT INTO ward_rounds(admission_id, visit_id, round_type, subjective_objective, assessment, plan_note, recorded_by, recorded_at)
            VALUES (?,?,?,?,?,?,?,{NOW})""",
        (adm_id, adm["visit_id"], round_type, so[:2000] or None, ass[:1000] or None, pl[:1000] or None, user["id"]),
    ).lastrowid
    audit(con, user["id"], f"ward_{round_type}", "ward_rounds", rid, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, "Ward note saved.")
    return go(back)


@router.post("/wards/admission/{adm_id}/vitals")
def admission_add_vitals(
    request: Request,
    adm_id: int,
    temp_c: Optional[float] = Form(None),
    bp_sys: Optional[int] = Form(None),
    bp_dia: Optional[int] = Form(None),
    pulse: Optional[int] = Form(None),
    weight_kg: Optional[float] = Form(None),
    notes: str = Form(""),
    user=Depends(require("nurse", "doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    adm = _admission_row(con, adm_id)
    back = f"/wards/admission/{adm_id}"
    if adm["status"] != "active":
        flash(request, "Admission is already discharged.", "err")
        return go(back)
    if temp_c is None and bp_sys is None and pulse is None and weight_kg is None:
        flash(request, "Enter at least one vital sign reading.", "err")
        return go(back)
    vid_r = con.execute(
        f"""INSERT INTO vitals(visit_id, weight_kg, temp_c, bp_sys, bp_dia, pulse, notes, taken_by, taken_at)
            VALUES (?,?,?,?,?,?,?,?,{NOW})""",
        (adm["visit_id"], weight_kg, temp_c, bp_sys, bp_dia, pulse, notes.strip()[:250] or None, user["id"]),
    ).lastrowid
    audit(con, user["id"], "inpatient_vitals", "vitals", vid_r, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, "Inpatient vitals recorded.")
    return go(back)


@router.post("/wards/admission/{adm_id}/rx")
def admission_prescribe(
    request: Request,
    adm_id: int,
    drug_id: int = Form(...),
    dose: str = Form(""),
    route: str = Form("PO"),
    frequency: str = Form("BD"),
    duration_days: int = Form(1),
    doses: Optional[int] = Form(None),
    instructions: str = Form(""),
    user=Depends(require("doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    adm = _admission_row(con, adm_id)
    back = f"/wards/admission/{adm_id}"
    if adm["status"] != "active":
        flash(request, "Admission is already discharged.", "err")
        return go(back)
    drug = con.execute("SELECT id, name FROM drugs WHERE id=? AND active=1", (drug_id,)).fetchone()
    if not drug or route not in s2.ROUTES or (frequency and frequency not in s2.FREQ_PER_DAY) or not 1 <= duration_days <= 90:
        flash(request, "Check drug, route, frequency, and days.", "err")
        return go(back)
    per_day = s2.FREQ_PER_DAY.get(frequency) or 1
    doses_total = doses if (doses and 1 <= doses <= 120) else max(1, per_day * duration_days)
    qty = doses_total
    pid = con.execute(
        """INSERT INTO prescriptions(visit_id, drug_id, dose, route, frequency, duration_days, qty, instructions,
           given_in_clinic, doses_total, prescribed_by)
           VALUES (?,?,?,?,?,?,?,?,1,?,?)""",
        (adm["visit_id"], drug_id, dose.strip() or None, route, frequency or None, duration_days, qty,
         instructions.strip() or None, doses_total, user["id"]),
    ).lastrowid
    audit(con, user["id"], "inpatient_prescribe", "prescriptions", pid, new=f"{drug['name']} x{doses_total}", category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Added to MAR: {drug['name']} ({doses_total} doses).")
    return go(back)


@router.post("/wards/admission/{adm_id}/mar/{rx_id}/give")
def admission_mar_give(
    request: Request,
    adm_id: int,
    rx_id: int,
    note: str = Form(""),
    user=Depends(require("nurse", "doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    adm = _admission_row(con, adm_id)
    back = f"/wards/admission/{adm_id}"
    if adm["status"] != "active":
        flash(request, "Admission is already discharged.", "err")
        return go(back)
    rx = con.execute(
        """SELECT pr.*, d.name AS drug_name FROM prescriptions pr JOIN drugs d ON d.id = pr.drug_id
           WHERE pr.id=? AND pr.visit_id=?""",
        (rx_id, adm["visit_id"]),
    ).fetchone()
    if not rx or rx["status"] != "pending" or rx["doses_given"] >= rx["doses_total"]:
        flash(request, "This medication course is already complete or cancelled.", "err")
        return go(back)

    base = max(1, rx["qty"] // max(1, rx["doses_total"]))
    last = (rx["doses_given"] + 1) >= rx["doses_total"]
    units = max(1, rx["qty"] - base * (rx["doses_total"] - 1)) if (last and rx["qty"] >= rx["doses_total"]) else base
    next_dose = rx["doses_given"] + 1

    done = con.execute(
        f"""UPDATE prescriptions SET doses_given = doses_given + 1,
            status = CASE WHEN doses_given + 1 >= doses_total THEN 'given' ELSE 'pending' END,
            dispensed_by=?, dispensed_at={NOW}
            WHERE id=? AND status='pending' AND doses_given < doses_total""",
        (user["id"], rx_id),
    ).rowcount
    if not done:
        flash(request, "Dose already recorded.", "err")
        return go(back)

    s2.take_stock(con, rx["drug_id"], units, adm["visit_id"], user["id"])
    mid = con.execute(
        f"INSERT INTO inpatient_med_admins(visit_id, prescription_id, dose_number, note, given_by, given_at) VALUES (?,?,?,?,?,{NOW})",
        (adm["visit_id"], rx_id, next_dose, note.strip()[:200] or None, user["id"]),
    ).lastrowid
    audit(
        con, user["id"], "inpatient_mar_give", "inpatient_med_admins", mid,
        new=f"{rx['drug_name']} dose {next_dose}/{rx['doses_total']}", category="clinical_edit", ip=m.client_ip(request),
    )
    con.commit()
    flash(request, f"MAR recorded: {rx['drug_name']} dose {next_dose} of {rx['doses_total']}.")
    return go(back)


@router.post("/wards/admission/{adm_id}/lab")
def admission_order_lab(
    request: Request,
    adm_id: int,
    test_id: int = Form(...),
    user=Depends(require("doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    adm = _admission_row(con, adm_id)
    back = f"/wards/admission/{adm_id}"
    if adm["status"] != "active":
        return go(back)
    test = con.execute("SELECT id, name FROM lab_tests WHERE id=? AND active=1", (test_id,)).fetchone()
    if not test:
        flash(request, "Invalid lab test.", "err")
        return go(back)
    lid = con.execute(
        f"INSERT INTO lab_requests(visit_id, test_id, status, requested_by, requested_at) VALUES (?,?,'pending',?,{NOW})",
        (adm["visit_id"], test_id, user["id"]),
    ).lastrowid
    audit(con, user["id"], "inpatient_lab_order", "lab_requests", lid, new=test["name"], category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Lab requested: {test['name']}.")
    return go(back)


@router.post("/wards/admission/{adm_id}/imaging")
def admission_order_imaging(
    request: Request,
    adm_id: int,
    study_id: int = Form(...),
    urgency: str = Form("routine"),
    clinical_indication: str = Form(""),
    user=Depends(require("doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    if "imaging" not in m.ENABLED:
        raise HTTPException(status_code=404, detail="Imaging module disabled.")
    adm = _admission_row(con, adm_id)
    back = f"/wards/admission/{adm_id}"
    if adm["status"] != "active":
        return go(back)
    study = con.execute("SELECT id, name FROM imaging_studies WHERE id=? AND active=1", (study_id,)).fetchone()
    if not study or urgency not in ("routine", "urgent"):
        flash(request, "Choose a valid imaging study.", "err")
        return go(back)
    rid = con.execute(
        f"""INSERT INTO imaging_requests(visit_id, study_id, urgency, clinical_indication, status, requested_by, requested_at)
            VALUES (?,?,?,?,'pending',?,{NOW})""",
        (adm["visit_id"], study_id, urgency, clinical_indication.strip()[:250] or None, user["id"]),
    ).lastrowid
    audit(con, user["id"], "inpatient_imaging_order", "imaging_requests", rid, new=study["name"], category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Imaging requested: {study['name']}.")
    return go(back)


@router.post("/wards/admission/{adm_id}/order")
def admission_order_procedure(
    request: Request,
    adm_id: int,
    service_id: int = Form(...),
    qty: float = Form(1),
    note: str = Form(""),
    user=Depends(require("doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    adm = _admission_row(con, adm_id)
    back = f"/wards/admission/{adm_id}"
    if adm["status"] != "active":
        return go(back)
    svc = con.execute("SELECT id, name FROM services WHERE id=? AND active=1 AND category='procedure'", (service_id,)).fetchone()
    if not svc or not 0 < qty <= 100:
        flash(request, "Choose a valid procedure and quantity.", "err")
        return go(back)
    oid = con.execute(
        f"INSERT INTO procedure_orders(visit_id, service_id, qty, note, status, ordered_by, ordered_at) VALUES (?,?,?,?,'pending',?,{NOW})",
        (adm["visit_id"], service_id, qty, note.strip()[:200] or None, user["id"]),
    ).lastrowid
    audit(con, user["id"], "inpatient_procedure_order", "procedure_orders", oid, new=svc["name"], category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Ordered procedure: {svc['name']}.")
    return go(back)


@router.post("/wards/admission/{adm_id}/order/{order_id}/done")
def admission_procedure_done(
    request: Request,
    adm_id: int,
    order_id: int,
    user=Depends(require("nurse", "doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    adm = _admission_row(con, adm_id)
    n = con.execute(
        f"UPDATE procedure_orders SET status='done', done_by=?, done_at={NOW} WHERE id=? AND visit_id=? AND status='pending'",
        (user["id"], order_id, adm["visit_id"]),
    ).rowcount
    if n:
        audit(con, user["id"], "inpatient_procedure_done", "procedure_orders", order_id, category="clinical_edit", ip=m.client_ip(request))
        con.commit()
        flash(request, "Procedure marked done.")
    return go(f"/wards/admission/{adm_id}")


@router.post("/wards/admission/{adm_id}/transfer")
def admission_transfer_bed(
    request: Request,
    adm_id: int,
    to_bed_id: int = Form(...),
    reason: str = Form(""),
    user=Depends(require("nurse", "doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    adm = _admission_row(con, adm_id)
    back = f"/wards/admission/{adm_id}"
    if adm["status"] != "active":
        flash(request, "Cannot transfer a discharged admission.", "err")
        return go(back)
    if to_bed_id == adm["bed_id"]:
        flash(request, "Patient is already in that bed.", "err")
        return go(back)

    con.execute("BEGIN IMMEDIATE")
    nb = con.execute(
        """SELECT b.id, b.ward_id, b.bed_code, b.status, b.daily_rate, w.name AS ward_name, w.default_daily_rate
           FROM beds b JOIN wards w ON w.id = b.ward_id WHERE b.id=? AND b.active=1 AND w.active=1""",
        (to_bed_id,),
    ).fetchone()
    if not nb or nb["status"] != "available":
        con.rollback()
        flash(request, "Destination bed is not available.", "err")
        return go(back)

    rate = float(nb["daily_rate"] if nb["daily_rate"] is not None else nb["default_daily_rate"])
    con.execute(f"UPDATE bed_transfers SET ended_at={NOW} WHERE admission_id=? AND ended_at IS NULL", (adm_id,))
    con.execute("UPDATE beds SET status='cleaning' WHERE id=?", (adm["bed_id"],))
    con.execute("UPDATE beds SET status='occupied' WHERE id=?", (to_bed_id,))
    con.execute("UPDATE admissions SET ward_id=?, bed_id=? WHERE id=?", (nb["ward_id"], to_bed_id, adm_id))
    con.execute(
        f"""INSERT INTO bed_transfers(admission_id, from_bed_id, to_bed_id, daily_rate, started_at, reason, by_user_id)
            VALUES (?,?,?,?,{NOW},?,?)""",
        (adm_id, adm["bed_id"], to_bed_id, rate, reason.strip()[:200] or "Ward/bed transfer", user["id"]),
    )
    audit(
        con, user["id"], "transfer_bed", "admissions", adm_id,
        old=f"{adm['ward_name']} {adm['bed_code']}", new=f"{nb['ward_name']} {nb['bed_code']}",
        category="clinical_edit", ip=m.client_ip(request),
    )
    con.commit()
    flash(request, f"Transferred to {nb['ward_name']} — Bed {nb['bed_code']}. Previous bed marked for cleaning.")
    return go(back)


@router.post("/wards/admission/{adm_id}/discharge")
def admission_discharge(
    request: Request,
    adm_id: int,
    discharge_outcome: str = Form("treated"),
    discharge_summary: str = Form(...),
    discharge_instructions: str = Form(""),
    follow_up_date: str = Form(""),
    user=Depends(require("doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    adm = _admission_row(con, adm_id)
    back = f"/wards/admission/{adm_id}"
    if adm["status"] != "active":
        flash(request, "This patient has already been discharged.", "err")
        return go(f"/wards/admission/{adm_id}/discharge-summary")
    if discharge_outcome not in dict(DISCHARGE_OUTCOMES) or not discharge_summary.strip():
        flash(request, "Select a discharge outcome and enter the discharge summary.", "err")
        return go(back)
    fdate = follow_up_date.strip()
    if fdate and not s2.valid_date(fdate):
        flash(request, "Follow-up date must be YYYY-MM-DD.", "err")
        return go(back)

    vid = adm["visit_id"]
    fac = m.get_facility_settings(con)
    billing_off = ("billing" not in m.ENABLED) or (fac.get("billing_mode") == "external")

    con.execute("BEGIN IMMEDIATE")
    con.execute(f"UPDATE bed_transfers SET ended_at={NOW} WHERE admission_id=? AND ended_at IS NULL", (adm_id,))
    con.execute("UPDATE beds SET status='cleaning' WHERE id=?", (adm["bed_id"],))
    con.execute(
        f"""UPDATE admissions
            SET status='discharged', discharged_at={NOW}, discharged_by=?,
                discharge_outcome=?, discharge_summary=?, discharge_instructions=?, follow_up_date=?
            WHERE id=? AND status='active'""",
        (user["id"], discharge_outcome, discharge_summary.strip()[:3000],
         discharge_instructions.strip()[:1500] or None, fdate or None, adm_id),
    )

    s2.build_bill(con, vid, user["id"], rebuild=True)

    if billing_off:
        disp = con.execute(
            "SELECT COUNT(*) FROM prescriptions WHERE visit_id=? AND status='pending' AND given_in_clinic=0",
            (vid,),
        ).fetchone()[0]
        nxt = "pharmacy" if (disp and "pharmacy" in m.ENABLED) else "done"
    else:
        nxt = "finance_billing"

    con.execute(
        f"""UPDATE visits
            SET current_station=?, outcome=?, disposition=?,
                next_checkup_date=COALESCE(NULLIF(?,''), next_checkup_date),
                closed_at=CASE WHEN ?='done' THEN {NOW} ELSE closed_at END
            WHERE id=?""",
        (nxt, discharge_outcome, discharge_outcome, fdate, nxt, vid),
    )

    if fac.get("billing_mode") == "external":
        bill, items, _, _ = s2.bill_summary(con, vid)
        if bill and bill["total"] > 0:
            ds.enqueue_outbox(
                con, "external_webhook", "visit_charges", vid,
                {"event": "charge.created", "visit_id": vid, "total": bill["total"], "items": [dict(i) for i in items]},
                idempotency_key=f"ipd-discharge:{vid}",
            )
    s2._queue_visit_fhir_if_eligible(con, vid, "discharge")
    move(con, vid, "ward", nxt, user["id"], f"Discharged from {adm['ward_name']} / {adm['bed_code']}")
    audit(con, user["id"], "discharge_inpatient", "admissions", adm_id, new=discharge_outcome, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, "Patient discharged and bed marked for cleaning." + (" Sent to Finance for settlement." if nxt == "finance_billing" else ""))
    return go(f"/wards/admission/{adm_id}/discharge-summary")


@router.get("/wards/admission/{adm_id}/discharge-summary", response_class=HTMLResponse)
def discharge_summary_page(
    request: Request,
    adm_id: int,
    user=Depends(require("doctor", "nurse", "finance", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    adm = _admission_row(con, adm_id)
    vid = adm["visit_id"]
    cons = con.execute("SELECT * FROM consultations WHERE visit_id=? ORDER BY id DESC LIMIT 1", (vid,)).fetchone()
    dx = con.execute(
        """SELECT d.name, d.icd11_code FROM consultation_diagnoses cd
           JOIN diagnoses d ON d.id = cd.diagnosis_id WHERE cd.consultation_id=?""",
        (cons["id"],),
    ).fetchall() if cons else []
    labs = con.execute(
        """SELECT lt.name, lr.status, r.result_text, r.unit FROM lab_requests lr
           JOIN lab_tests lt ON lt.id = lr.test_id LEFT JOIN lab_results r ON r.request_id = lr.id
           WHERE lr.visit_id=? AND lr.status != 'cancelled' ORDER BY lr.id""",
        (vid,),
    ).fetchall()
    imaging = con.execute(
        """SELECT st.name, st.modality, ir.status, rp.impression, rp.critical_flag
           FROM imaging_requests ir JOIN imaging_studies st ON st.id = ir.study_id
           LEFT JOIN imaging_reports rp ON rp.request_id = ir.id
           WHERE ir.visit_id=? AND ir.status != 'cancelled' ORDER BY ir.id""",
        (vid,),
    ).fetchall()
    procs = con.execute(
        """SELECT s.name, po.qty, po.status FROM procedure_orders po
           JOIN services s ON s.id = po.service_id WHERE po.visit_id=? AND po.status != 'cancelled'""",
        (vid,),
    ).fetchall()
    rx = con.execute(
        """SELECT d.name, d.strength, pr.dose, pr.route, pr.frequency, pr.duration_days, pr.qty, pr.given_in_clinic
           FROM prescriptions pr JOIN drugs d ON d.id = pr.drug_id
           WHERE pr.visit_id=? AND pr.status != 'cancelled' ORDER BY pr.id""",
        (vid,),
    ).fetchall()
    bed_segments = cdb.compute_admission_bed_charges(con, vid)
    bed_total = round(sum(s["amount"] for s in bed_segments), 2)
    return render(
        request, "discharge_summary.html", user,
        adm=adm, cons=cons, dx=dx, labs=labs, imaging=imaging, procs=procs, rx=rx,
        bed_segments=bed_segments, bed_total=bed_total,
    )


# ------------------------------------------------------------------ Templates
TEMPLATES5 = {
"imaging_worklist.html": """{% extends "base.html" %}{% block content %}
<div class="mb-6 flex flex-wrap items-center justify-between gap-3">
  <div>
    <h2 class="text-2xl font-black tracking-tight">Radiology &amp; Imaging</h2>
    <p class="text-sm text-slate-500">X-Ray, Ultrasound, CT, MRI and ECG orders and reports</p>
  </div>
  <div class="flex items-center gap-2">
    <a href="/imaging/catalog" class="px-4 py-2 rounded-xl border bg-white text-sm font-bold hover:bg-slate-50">Studies &amp; Prices</a>
  </div>
</div>

<div class="grid grid-cols-2 md:grid-cols-4 gap-3 mb-6">
  <div class="bg-white border rounded-xl p-4">
    <div class="text-[11px] font-bold uppercase text-slate-400">Pending Scans</div>
    <div class="text-2xl font-black tabular-nums mt-1 text-amber-700">{{ counts.pending }}</div>
  </div>
  <div class="bg-white border rounded-xl p-4">
    <div class="text-[11px] font-bold uppercase text-slate-400">In Progress</div>
    <div class="text-2xl font-black tabular-nums mt-1 text-blue-700">{{ counts.in_progress }}</div>
  </div>
  <div class="bg-white border rounded-xl p-4">
    <div class="text-[11px] font-bold uppercase text-slate-400">Reported Today</div>
    <div class="text-2xl font-black tabular-nums mt-1 text-emerald-700">{{ counts.reported_today }}</div>
  </div>
  <div class="bg-white border rounded-xl p-4">
    <div class="text-[11px] font-bold uppercase text-slate-400">Critical Findings Today</div>
    <div class="text-2xl font-black tabular-nums mt-1 {% if counts.critical_today %}text-red-600{% else %}text-slate-700{% endif %}">{{ counts.critical_today }}</div>
  </div>
</div>

{% if outpatient_returns %}
<div class="mb-6 bg-emerald-50 border border-emerald-300 rounded-2xl p-4">
  <div class="text-xs font-bold uppercase text-emerald-800 mb-2">Ready to Return / Forward ({{ outpatient_returns|length }})</div>
  <div class="space-y-2">
    {% for r in outpatient_returns %}
    <div class="flex flex-wrap items-center justify-between gap-2 bg-white border rounded-xl px-4 py-2.5 text-sm">
      <div><span class="font-mono font-bold text-slate-600 mr-2">{{ r.opd_no }}</span><b>{{ r.full_name }}</b> <span class="text-xs text-slate-500">({{ r.reported_n }} reported)</span></div>
      <form method="POST" action="/imaging/visit/{{ r.visit_id }}/finish">
        <button class="px-4 py-1.5 bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-bold rounded-lg">Finish &amp; Return &rarr;</button>
      </form>
    </div>
    {% endfor %}
  </div>
</div>
{% endif %}

<div class="bg-white border rounded-2xl p-4 mb-6">
  <form method="GET" action="/imaging" class="flex flex-wrap items-center gap-2">
    <select name="status" class="h-10 px-3 rounded-xl border text-sm">
      <option value="open" {% if status_filter == 'open' %}selected{% endif %}>Open (Pending + In Progress)</option>
      <option value="pending" {% if status_filter == 'pending' %}selected{% endif %}>Pending</option>
      <option value="in_progress" {% if status_filter == 'in_progress' %}selected{% endif %}>In Progress</option>
      <option value="reported" {% if status_filter == 'reported' %}selected{% endif %}>Reported</option>
      <option value="all" {% if status_filter == 'all' %}selected{% endif %}>All</option>
    </select>
    <select name="modality" class="h-10 px-3 rounded-xl border text-sm">
      <option value="all">All Modalities</option>
      {% for mod in modalities %}<option value="{{ mod }}" {% if modality_filter == mod %}selected{% endif %}>{{ mod }}</option>{% endfor %}
    </select>
    <input name="q" value="{{ q }}" placeholder="Search OPD, patient, study..." class="flex-1 min-w-[180px] h-10 px-3 rounded-xl border text-sm">
    <button class="h-10 px-5 bg-slate-800 text-white text-sm font-bold rounded-xl">Filter</button>
  </form>
</div>

<div class="bg-white border rounded-2xl overflow-hidden mb-6">
  <table class="w-full text-sm">
    <thead class="bg-slate-50 border-b text-xs uppercase text-slate-500">
      <tr>
        <th class="text-left px-4 py-2.5">Patient</th>
        <th class="text-left px-4 py-2.5">Study</th>
        <th class="text-left px-4 py-2.5">Origin / Indication</th>
        <th class="text-left px-4 py-2.5">Status</th>
        <th class="text-right px-4 py-2.5">Action</th>
      </tr>
    </thead>
    <tbody>
      {% for r in requests_list %}
      <tr class="border-b last:border-0 {% if r.critical_flag %}bg-red-50{% endif %}">
        <td class="px-4 py-2.5">
          <div class="font-bold">{{ r.full_name }}</div>
          <div class="text-xs font-mono text-slate-500">{{ r.opd_no }} &middot; {{ r.sex or '-' }}, {{ r.age_years if r.age_years is not none else '-' }}y</div>
        </td>
        <td class="px-4 py-2.5">
          <div class="font-semibold">{{ r.study_name }}</div>
          <div class="text-xs text-slate-500 font-mono">{{ r.modality }}{% if r.urgency == 'urgent' %} &middot; <span class="text-amber-700 font-bold">URGENT</span>{% endif %}</div>
        </td>
        <td class="px-4 py-2.5 text-xs">
          {% if r.admission_id %}<div class="font-bold text-blue-700">IPD: {{ r.ward_name }} / {{ r.bed_code }}</div>{% endif %}
          <div>{{ r.clinical_indication or '-' }}</div>
          {% if r.impression %}<div class="text-emerald-800 mt-0.5"><b>Imp:</b> {{ r.impression }}</div>{% endif %}
        </td>
        <td class="px-4 py-2.5">
          <span class="text-xs font-bold uppercase px-2 py-0.5 rounded {% if r.critical_flag %}bg-red-600 text-white{% elif r.status == 'reported' %}bg-emerald-100 text-emerald-800{% elif r.status == 'in_progress' %}bg-blue-100 text-blue-800{% else %}bg-amber-100 text-amber-800{% endif %}">
            {% if r.critical_flag %}CRITICAL{% else %}{{ r.status | replace('_', ' ') }}{% endif %}
          </span>
        </td>
        <td class="px-4 py-2.5 text-right whitespace-nowrap">
          {% if r.status == 'pending' %}
          <form method="POST" action="/imaging/request/{{ r.id }}/start" class="inline mr-1">
            <button class="px-2.5 py-1 bg-blue-600 text-white text-xs font-bold rounded-lg">Start</button>
          </form>
          {% endif %}
          <a href="/imaging/request/{{ r.id }}" class="px-3 py-1 bg-slate-800 text-white text-xs font-bold rounded-lg">
            {% if r.status == 'reported' %}View / Print{% else %}Report{% endif %}
          </a>
        </td>
      </tr>
      {% else %}
      <tr><td colspan="5" class="px-4 py-10 text-center text-slate-400">No imaging requests match the selected filter.</td></tr>
      {% endfor %}
    </tbody>
  </table>
</div>

<div class="bg-white border rounded-2xl p-6">
  <h3 class="text-base font-black mb-3">Register Walk-in / Standalone Scan</h3>
  <form method="POST" action="/imaging/walkin" class="grid md:grid-cols-6 gap-3 items-end">
    <div class="md:col-span-2"><label class="block text-xs font-bold mb-1">Patient Full Name</label><input name="full_name" required class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Age</label><input type="number" min="0" max="120" name="age_years" class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Sex</label><select name="sex" class="w-full h-11 px-3 rounded-xl border"><option value="">-</option><option value="M">M</option><option value="F">F</option></select></div>
    <div class="md:col-span-2"><label class="block text-xs font-bold mb-1">Phone</label><input name="phone" class="w-full h-11 px-3 rounded-xl border"></div>
    <div class="md:col-span-3"><label class="block text-xs font-bold mb-1">Imaging Study</label>
      <select name="study_id" required class="w-full h-11 px-3 rounded-xl border">{% for st in studies %}<option value="{{ st.id }}">[{{ st.modality }}] {{ st.name }} (KES {{ '%.0f' | format(st.price) }})</option>{% endfor %}</select>
    </div>
    <div><label class="block text-xs font-bold mb-1">Urgency</label><select name="urgency" class="w-full h-11 px-3 rounded-xl border"><option value="routine">Routine</option><option value="urgent">Urgent</option></select></div>
    <div class="md:col-span-2"><label class="block text-xs font-bold mb-1">Indication</label><input name="clinical_indication" placeholder="Walk-in request / referral note" class="w-full h-11 px-3 rounded-xl border"></div>
    <button class="md:col-span-6 h-11 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Register Walk-in Scan &rarr;</button>
  </form>
</div>
{% endblock %}""",

"imaging_catalog.html": """{% extends "base.html" %}{% block content %}
<a href="/imaging" class="text-sm text-emerald-700 font-bold">&larr; Back to Radiology Worklist</a>
<div class="mt-2 mb-6"><h2 class="text-2xl font-black">Imaging Studies Catalog</h2><p class="text-sm text-slate-500">Modalities, LOINC codes, turnaround targets, and standard tariffs</p></div>

<div class="bg-white border rounded-2xl overflow-hidden mb-6">
  <table class="w-full text-sm">
    <thead class="bg-slate-50 border-b text-xs uppercase text-slate-500">
      <tr><th class="text-left px-4 py-2.5">Study Name</th><th class="text-left px-4 py-2.5">Modality</th><th class="text-left px-4 py-2.5">Body Part</th><th class="text-left px-4 py-2.5">LOINC</th><th class="text-right px-4 py-2.5">Price (KES)</th></tr>
    </thead>
    <tbody>
      {% for st in studies %}
      <tr class="border-b last:border-0">
        <td class="px-4 py-2.5 font-semibold">{{ st.name }}</td>
        <td class="px-4 py-2.5 font-mono text-xs">{{ st.modality }}</td>
        <td class="px-4 py-2.5 text-slate-500">{{ st.body_part or '-' }}</td>
        <td class="px-4 py-2.5 font-mono text-xs">{{ st.loinc_code or '-' }}</td>
        <td class="px-4 py-2.5 text-right font-mono tabular-nums font-bold">{{ '%.2f' | format(st.price) }}</td>
      </tr>
      {% endfor %}
    </tbody>
  </table>
</div>

{% if 'radiographer' in user.roles or 'finance' in user.roles or 'owner' in user.roles or 'admin' in user.roles %}
<div class="bg-white border rounded-2xl p-6">
  <h3 class="text-base font-black mb-3">Add New Imaging Study</h3>
  <form method="POST" action="/imaging/catalog/add" class="grid md:grid-cols-6 gap-3 items-end">
    <div class="md:col-span-2"><label class="block text-xs font-bold mb-1">Study Name</label><input name="name" required placeholder="e.g. Pelvic Ultrasound" class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Modality</label><select name="modality" class="w-full h-11 px-3 rounded-xl border">{% for mod in modalities %}<option>{{ mod }}</option>{% endfor %}</select></div>
    <div><label class="block text-xs font-bold mb-1">Body Part</label><input name="body_part" placeholder="Pelvis" class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">LOINC Code</label><input name="loinc_code" placeholder="24558-9" class="w-full h-11 px-3 rounded-xl border font-mono"></div>
    <div><label class="block text-xs font-bold mb-1">Price (KES)</label><input type="number" step="1" min="0" name="price" value="1500" required class="w-full h-11 px-3 rounded-xl border"></div>
    <button class="md:col-span-6 h-11 bg-slate-800 hover:bg-black text-white font-bold rounded-xl">Save Study</button>
  </form>
</div>
{% endif %}
{% endblock %}""",

"imaging_report.html": """{% extends "base.html" %}{% block content %}
<a href="/imaging" class="text-sm text-emerald-700 font-bold">&larr; Back to Radiology Worklist</a>
<div class="mt-2 mb-4 flex flex-wrap items-start justify-between gap-3">
  <div>
    <span class="font-mono text-xs font-bold bg-slate-100 px-2.5 py-1 rounded">{{ v.opd_no }}</span>
    <span class="font-mono text-xs font-bold bg-blue-100 text-blue-800 px-2.5 py-1 rounded ml-1">{{ req.modality }}</span>
    {% if req.urgency == 'urgent' %}<span class="text-xs font-bold uppercase px-2 py-1 rounded bg-amber-100 text-amber-800 ml-1">URGENT</span>{% endif %}
    <h2 class="text-2xl font-black mt-1">{{ req.study_name }}</h2>
    <p class="text-sm text-slate-500">Patient: <b>{{ v.full_name }}</b> ({{ v.sex or '-' }}, {{ v.age_years if v.age_years is not none else '-' }}y) &middot; Station: {{ v.current_station }}{% if req.admission_id %} &middot; <a href="/wards/admission/{{ req.admission_id }}" class="underline text-blue-700 font-bold">IPD: {{ req.ward_name }} / {{ req.bed_code }}</a>{% endif %}</p>
  </div>
  <div class="flex items-center gap-2">
    {% if req.status == 'pending' %}
    <form method="POST" action="/imaging/request/{{ req.id }}/start"><button class="px-4 py-2 bg-blue-600 text-white text-sm font-bold rounded-xl">Start Scan</button></form>
    {% endif %}
    {% if req.status == 'reported' %}
    <a href="/imaging/request/{{ req.id }}/print" target="_blank" class="px-4 py-2 bg-slate-800 text-white text-sm font-bold rounded-xl">Print Report</a>
    {% endif %}
    {% if v.current_station == 'imaging' and open_for_visit == 0 %}
    <form method="POST" action="/imaging/visit/{{ v.id }}/finish"><button class="px-4 py-2 bg-emerald-600 text-white text-sm font-bold rounded-xl">Finish &amp; Return Visit &rarr;</button></form>
    {% endif %}
  </div>
</div>

{% if req.clinical_indication %}
<div class="mb-4 p-3 bg-slate-50 border rounded-xl text-sm"><b>Clinical Indication:</b> {{ req.clinical_indication }} <span class="text-xs text-slate-500 ml-2">(Ordered by {{ req.requested_by_name or 'Clinician' }} at {{ req.requested_at[:16] }})</span></div>
{% endif %}

{% if req.critical_flag %}
<div class="mb-4 p-3 bg-red-100 border border-red-300 text-red-900 rounded-xl text-sm font-bold">CRITICAL RADIOLOGY FINDING FLAGGED — Notify attending clinician immediately.</div>
{% endif %}

<form method="POST" action="/imaging/request/{{ req.id }}/report" enctype="multipart/form-data" class="bg-white border rounded-2xl p-6 space-y-4">
  <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
  <h3 class="text-lg font-black">Radiology Findings &amp; Impression</h3>
  <div>
    <label class="block text-xs font-bold mb-1">Findings *</label>
    <textarea name="findings" rows="4" required placeholder="Describe anatomical structures, opacity, measurements, fluid, fractures..." class="w-full px-3 py-2 rounded-xl border">{{ req.findings or '' }}</textarea>
  </div>
  <div>
    <label class="block text-xs font-bold mb-1">Impression / Conclusion *</label>
    <textarea name="impression" rows="2" required placeholder="Summary clinical impression..." class="w-full px-3 py-2 rounded-xl border">{{ req.impression or '' }}</textarea>
  </div>
  <div class="grid md:grid-cols-2 gap-4 items-center">
    <div>
      <label class="block text-xs font-bold mb-1">Attach Scan Image / PDF (optional, max 5 MB)</label>
      <input type="file" name="scan_file" accept=".png,.jpg,.jpeg,.webp,.pdf" class="w-full text-sm">
      {% if req.attachment_path %}
      <div class="mt-2 text-xs"><a href="/imaging/attachment/{{ req.id }}" target="_blank" class="text-emerald-700 font-bold underline">Download existing attachment ({{ req.attachment_path }})</a></div>
      {% endif %}
    </div>
    <label class="flex items-center gap-2 p-3 border rounded-xl text-sm font-bold text-red-700 bg-red-50">
      <input type="checkbox" name="critical_flag" value="1" {% if req.critical_flag %}checked{% endif %} class="w-5 h-5">
      Flag as CRITICAL / Urgent clinical finding
    </label>
  </div>
  <button class="w-full md:w-auto px-8 h-12 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Save Radiology Report</button>
</form>
{% endblock %}""",

"imaging_print.html": """{% extends "base.html" %}{% block content %}
<div class="max-w-2xl mx-auto bg-white p-8 border rounded-2xl">
  <div class="text-center border-b pb-3 mb-4">
    <h2 class="text-xl font-black">{{ fac.facility_name }}</h2>
    {% if fac.mfl_code or fac.facility_phone %}<p class="text-xs text-slate-500">MFL {{ fac.mfl_code or '-' }}{% if fac.facility_phone %} &middot; {{ fac.facility_phone }}{% endif %}</p>{% endif %}
    <p class="text-sm font-bold mt-1 uppercase tracking-wide">Radiology &amp; Imaging Report</p>
  </div>
  <div class="grid grid-cols-2 gap-2 text-sm mb-4 bg-slate-50 p-3 rounded-xl border">
    <div><b>Patient:</b> {{ v.full_name }} ({{ v.opd_no }})</div>
    <div><b>Age / Sex:</b> {{ v.age_years if v.age_years is not none else '-' }} yrs / {{ v.sex or '-' }}</div>
    <div><b>Study:</b> {{ req.study_name }} ({{ req.modality }})</div>
    <div><b>Reported:</b> {{ req.reported_at[:16] if req.reported_at else '-' }}</div>
    {% if req.loinc_code %}<div><b>LOINC:</b> <span class="font-mono">{{ req.loinc_code }}</span></div>{% endif %}
    {% if req.clinical_indication %}<div><b>Indication:</b> {{ req.clinical_indication }}</div>{% endif %}
  </div>
  {% if req.critical_flag %}
  <div class="mb-4 p-2.5 bg-red-100 border border-red-400 text-red-900 rounded-lg text-xs font-black uppercase">Critical Result Flagged</div>
  {% endif %}
  <div class="mb-4"><div class="text-xs font-bold uppercase text-slate-500 mb-1">Findings</div><p class="text-sm whitespace-pre-line">{{ req.findings }}</p></div>
  <div class="mb-6"><div class="text-xs font-bold uppercase text-slate-500 mb-1">Impression</div><p class="text-sm font-semibold whitespace-pre-line">{{ req.impression }}</p></div>
  <p class="text-sm mt-8">Reported by: <b>{{ req.reported_by_name or 'Radiology' }}</b>{% if req.reported_by_reg %} (Reg {{ req.reported_by_reg }}){% endif %} &nbsp;&nbsp; Signature: ___________________</p>
  <button onclick="window.print()" class="mt-6 px-6 py-2.5 bg-emerald-600 text-white font-bold rounded-xl print:hidden">Print Report</button>
</div>
{% endblock %}""",

"wards_board.html": """{% extends "base.html" %}{% block content %}
<div class="mb-6 flex flex-wrap items-center justify-between gap-3">
  <div>
    <h2 class="text-2xl font-black tracking-tight">Inpatient Wards &amp; Bed Board</h2>
    <p class="text-sm text-slate-500">Live occupancy, pending bed intake, ward rounds, MAR and discharge</p>
  </div>
  <form method="GET" action="/wards" class="flex flex-wrap items-center gap-2">
    <select name="ward_id" class="h-10 px-3 rounded-xl border text-sm bg-white">
      <option value="">All Wards</option>
      {% for w in all_wards %}<option value="{{ w.id }}" {% if ward_filter == w.id %}selected{% endif %}>{{ w.name }}</option>{% endfor %}
    </select>
    <select name="status" class="h-10 px-3 rounded-xl border text-sm bg-white">
      <option value="all" {% if status_filter == 'all' %}selected{% endif %}>All Bed States</option>
      <option value="available" {% if status_filter == 'available' %}selected{% endif %}>Available</option>
      <option value="occupied" {% if status_filter == 'occupied' %}selected{% endif %}>Occupied</option>
      <option value="cleaning" {% if status_filter == 'cleaning' %}selected{% endif %}>Cleaning</option>
      <option value="maintenance" {% if status_filter == 'maintenance' %}selected{% endif %}>Maintenance</option>
    </select>
    <button class="h-10 px-4 bg-slate-800 text-white text-sm font-bold rounded-xl">Filter</button>
  </form>
</div>

<div class="grid grid-cols-2 md:grid-cols-5 gap-3 mb-6">
  <div class="bg-white border rounded-xl p-4"><div class="text-[11px] font-bold uppercase text-slate-400">Total Beds</div><div class="text-2xl font-black tabular-nums mt-1">{{ kpis.total }}</div></div>
  <div class="bg-white border rounded-xl p-4"><div class="text-[11px] font-bold uppercase text-slate-400">Occupied</div><div class="text-2xl font-black tabular-nums mt-1 text-blue-700">{{ kpis.occupied }} <span class="text-xs font-mono text-slate-400">({{ kpis.occ_pct }}%)</span></div></div>
  <div class="bg-white border rounded-xl p-4"><div class="text-[11px] font-bold uppercase text-slate-400">Available</div><div class="text-2xl font-black tabular-nums mt-1 text-emerald-700">{{ kpis.available }}</div></div>
  <div class="bg-white border rounded-xl p-4"><div class="text-[11px] font-bold uppercase text-slate-400">Cleaning / Maint</div><div class="text-2xl font-black tabular-nums mt-1 text-amber-700">{{ kpis.cleaning }}</div></div>
  <div class="bg-white border rounded-xl p-4"><div class="text-[11px] font-bold uppercase text-slate-400">Pending Intake</div><div class="text-2xl font-black tabular-nums mt-1 {% if kpis.intake %}text-red-600{% endif %}">{{ kpis.intake }}</div></div>
</div>

{% if intake %}
<div class="mb-6 bg-amber-50 border border-amber-300 rounded-2xl p-5">
  <h3 class="text-sm font-black uppercase text-amber-900 mb-3">Pending Bed Intake ({{ intake|length }}) — Assign a Bed</h3>
  <div class="space-y-3">
    {% for it in intake %}
    <div class="bg-white border rounded-xl p-4 flex flex-wrap items-center justify-between gap-3">
      <div>
        <div class="font-bold text-sm"><span class="font-mono text-xs bg-slate-100 px-2 py-0.5 rounded mr-2">{{ it.opd_no }}</span>{{ it.full_name }} <span class="text-xs text-slate-500">({{ it.sex or '-' }}, {{ it.age_years if it.age_years is not none else '-' }}y &middot; {{ it.payer|upper }})</span></div>
        <div class="text-xs text-slate-600 mt-1">{% if it.preferred_ward_name %}<b>Preferred Ward:</b> {{ it.preferred_ward_name }} &middot; {% endif %}{{ it.admission_note or it.reason or 'Admission ordered' }}</div>
        {% if it.allergies %}<div class="text-xs text-red-700 font-bold mt-0.5">Allergies: {{ it.allergies }}</div>{% endif %}
      </div>
      {% if avail_bed_choices %}
      <form method="POST" action="/wards/admit/{{ it.visit_id }}" class="flex flex-wrap items-center gap-2">
        <select name="bed_id" required class="h-10 px-3 rounded-xl border text-sm">
          {% for b in avail_bed_choices %}
          <option value="{{ b.id }}" {% if it.preferred_ward_id == b.ward_id %}selected{% endif %}>{{ b.ward_name }} &middot; {{ b.bed_code }} (KES {{ '%.0f' | format(b.daily_rate if b.daily_rate is not none else b.default_daily_rate) }}/d)</option>
          {% endfor %}
        </select>
        <input name="admission_reason" placeholder="Admission note" class="h-10 px-3 rounded-xl border text-sm">
        <button class="h-10 px-4 bg-emerald-600 hover:bg-emerald-700 text-white text-sm font-bold rounded-xl">Assign Bed &rarr;</button>
      </form>
      {% else %}
      <span class="text-xs font-bold text-red-600">No beds currently available — clean a bed or add one below.</span>
      {% endif %}
    </div>
    {% endfor %}
  </div>
</div>
{% endif %}

<div class="space-y-6 mb-8">
  {% for w in grouped_wards %}
  <div class="bg-white border rounded-2xl p-5">
    <div class="flex flex-wrap items-center justify-between gap-2 mb-4">
      <div>
        <h3 class="text-lg font-black">{{ w.name }}</h3>
        <p class="text-xs text-slate-500 uppercase font-mono">{{ w.ward_type }} &middot; Base rate KES {{ '%.0f' | format(w.default_daily_rate) }}/day</p>
      </div>
      <form method="POST" action="/wards/{{ w.id }}/beds/add" class="flex items-center gap-2">
        <input name="bed_code" required placeholder="Bed code (e.g. M-05)" class="h-9 px-3 rounded-lg border text-xs w-36">
        <input type="number" step="50" min="0" name="daily_rate" placeholder="Rate override" class="h-9 px-3 rounded-lg border text-xs w-28">
        <button class="h-9 px-3 bg-slate-800 text-white text-xs font-bold rounded-lg">+ Bed</button>
      </form>
    </div>
    <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
      {% for b in w.beds %}
      <div class="border rounded-xl p-3.5 {% if b.status == 'occupied' %}bg-blue-50 border-blue-200{% elif b.status == 'available' %}bg-emerald-50 border-emerald-200{% elif b.status == 'cleaning' %}bg-amber-50 border-amber-200{% else %}bg-slate-100{% endif %}">
        <div class="flex items-center justify-between gap-2 mb-1">
          <span class="font-mono font-black text-sm">{{ b.bed_code }}</span>
          <span class="text-[10px] font-bold uppercase px-1.5 py-0.5 rounded bg-white border">{{ b.status }}</span>
        </div>
        <div class="text-[11px] font-mono text-slate-500 mb-2">KES {{ '%.0f' | format(b.effective_rate) }}/day</div>
        {% if b.status == 'occupied' and b.admission_id %}
          <div class="text-sm font-bold leading-snug">{{ b.full_name }}</div>
          <div class="text-xs font-mono text-slate-600">{{ b.opd_no }} &middot; Day {{ b.los_days }} &middot; {{ b.payer|upper }}</div>
          {% if b.critical_img %}<div class="text-[10px] font-bold text-red-700 mt-1">CRITICAL IMAGING</div>{% endif %}
          {% if b.pending_labs %}<div class="text-[10px] font-bold text-amber-800 mt-0.5">{{ b.pending_labs }} lab pending</div>{% endif %}
          <a href="/wards/admission/{{ b.admission_id }}" class="mt-2.5 block text-center py-1.5 bg-slate-800 hover:bg-black text-white text-xs font-bold rounded-lg">Open Inpatient Chart &rarr;</a>
        {% elif b.status == 'cleaning' %}
          <form method="POST" action="/wards/beds/{{ b.id }}/status">
            <input type="hidden" name="new_status" value="available">
            <button class="w-full py-1.5 bg-emerald-600 text-white text-xs font-bold rounded-lg">Mark Ready (Available)</button>
          </form>
        {% elif b.status == 'available' %}
          <form method="POST" action="/wards/beds/{{ b.id }}/status">
            <input type="hidden" name="new_status" value="maintenance">
            <button class="w-full py-1.5 bg-white border text-slate-600 text-xs font-bold rounded-lg">Set Maintenance</button>
          </form>
        {% else %}
          <form method="POST" action="/wards/beds/{{ b.id }}/status">
            <input type="hidden" name="new_status" value="available">
            <button class="w-full py-1.5 bg-emerald-600 text-white text-xs font-bold rounded-lg">Restore Available</button>
          </form>
        {% endif %}
      </div>
      {% else %}
      <p class="text-xs text-slate-400 col-span-full">No beds match this filter in {{ w.name }}.</p>
      {% endfor %}
    </div>
  </div>
  {% endfor %}
</div>

<div class="bg-white border rounded-2xl p-5">
  <h3 class="text-base font-black mb-3">Create New Ward</h3>
  <form method="POST" action="/wards/create" class="grid md:grid-cols-4 gap-3 items-end">
    <div class="md:col-span-2"><label class="block text-xs font-bold mb-1">Ward Name</label><input name="name" required placeholder="e.g. Surgical Ward" class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Ward Type</label><select name="ward_type" class="w-full h-11 px-3 rounded-xl border">{% for wt in ward_types %}<option value="{{ wt }}">{{ wt|title }}</option>{% endfor %}</select></div>
    <div><label class="block text-xs font-bold mb-1">Default Rate (KES/day)</label><input type="number" step="50" min="0" name="default_daily_rate" value="600" required class="w-full h-11 px-3 rounded-xl border"></div>
    <button class="md:col-span-4 h-11 bg-slate-800 hover:bg-black text-white font-bold rounded-xl">Create Ward</button>
  </form>
</div>
{% endblock %}""",

"admission_chart.html": """{% extends "base.html" %}{% block content %}
<a href="/wards" class="text-sm text-emerald-700 font-bold">&larr; Back to Wards &amp; Bed Board</a>
<div class="mt-2 mb-4 flex flex-wrap items-start justify-between gap-3">
  <div>
    <span class="font-mono text-xs font-bold bg-slate-100 px-2.5 py-1 rounded">{{ adm.opd_no }}</span>
    <span class="font-mono text-xs font-bold bg-blue-100 text-blue-800 px-2.5 py-1 rounded ml-1">{{ adm.ward_name }} / Bed {{ adm.bed_code }}</span>
    <span class="text-xs font-bold uppercase px-2.5 py-1 rounded ml-1 {% if adm.status == 'active' %}bg-emerald-100 text-emerald-800{% else %}bg-slate-200 text-slate-700{% endif %}">{{ adm.status }}</span>
    <h2 class="text-2xl font-black mt-1">{{ adm.full_name }}</h2>
    <p class="text-sm text-slate-500">{{ adm.sex or '-' }}, {{ adm.age_years if adm.age_years is not none else '-' }} yrs &middot; Payer: <b>{{ adm.payer|upper }}</b> &middot; Admitted: <span class="font-mono">{{ adm.admitted_at[:16] }}</span></p>
    {% if adm.admission_reason %}<p class="text-sm mt-1"><b>Admission Reason:</b> {{ adm.admission_reason }}</p>{% endif %}
  </div>
  <div class="flex flex-wrap gap-2">
    {% if 'finance' in user.roles or 'owner' in user.roles or 'admin' in user.roles %}
    <a href="/billing/visit/{{ adm.visit_id }}" class="px-4 py-2 bg-slate-800 text-white text-sm font-bold rounded-xl">Open Billing ({{ '%.0f' | format(est_total) }} KES)</a>
    {% endif %}
    {% if adm.status == 'discharged' %}
    <a href="/wards/admission/{{ adm.id }}/discharge-summary" class="px-4 py-2 bg-emerald-600 text-white text-sm font-bold rounded-xl">Printable Discharge Summary</a>
    {% endif %}
  </div>
</div>

{% if adm.allergies %}<div class="mb-4 p-3 bg-red-100 border border-red-300 text-red-900 rounded-xl text-sm font-bold">ALLERGIES: {{ adm.allergies }}</div>{% endif %}

<div class="grid grid-cols-2 md:grid-cols-4 gap-3 mb-6">
  <div class="bg-white border rounded-xl p-4"><div class="text-[11px] font-bold uppercase text-slate-400">Bed Charges Accrued</div><div class="text-xl font-black font-mono tabular-nums mt-1">KES {{ '%.2f' | format(bed_total) }}</div></div>
  <div class="bg-white border rounded-xl p-4"><div class="text-[11px] font-bold uppercase text-slate-400">Estimated Total Bill</div><div class="text-xl font-black font-mono tabular-nums mt-1">KES {{ '%.2f' | format(est_total) }}</div></div>
  <div class="bg-white border rounded-xl p-4"><div class="text-[11px] font-bold uppercase text-slate-400">Paid So Far</div><div class="text-xl font-black font-mono tabular-nums mt-1 text-emerald-700">KES {{ '%.2f' | format(paid) }}</div></div>
  <div class="bg-white border rounded-xl p-4"><div class="text-[11px] font-bold uppercase text-slate-400">Diagnoses</div><div class="text-xs font-bold mt-1">{% for d in dx %}{{ d.name }}{% if not loop.last %}, {% endif %}{% else %}-{% endfor %}</div></div>
</div>

<div class="grid lg:grid-cols-2 gap-6 mb-6">
  <!-- Ward Rounds & Nursing Notes -->
  <div class="bg-white border rounded-2xl p-5">
    <h3 class="text-base font-black mb-3">1. Ward Rounds &amp; Nursing Progress Notes</h3>
    {% if adm.status == 'active' and ('doctor' in user.roles or 'nurse' in user.roles or 'admin' in user.roles) %}
    <form method="POST" action="/wards/admission/{{ adm.id }}/round" class="space-y-2 mb-4 pb-4 border-b">
      <div class="grid grid-cols-2 gap-2">
        <select name="round_type" class="h-10 px-3 rounded-xl border text-sm">
          {% if 'doctor' in user.roles or 'admin' in user.roles %}<option value="doctor_round">Doctor Ward Round</option>{% endif %}
          <option value="nurse_note">Nursing Note</option>
          <option value="handoff">Shift Handoff</option>
        </select>
        <input name="assessment" placeholder="Assessment / Status" class="h-10 px-3 rounded-xl border text-sm">
      </div>
      <textarea name="subjective_objective" rows="2" placeholder="Subjective / Objective exam notes..." class="w-full px-3 py-2 rounded-xl border text-sm"></textarea>
      <input name="plan_note" placeholder="Care plan / instructions..." class="w-full h-10 px-3 rounded-xl border text-sm">
      <button class="px-5 h-10 bg-slate-800 text-white text-sm font-bold rounded-xl">Save Round Note</button>
    </form>
    {% endif %}
    <div class="space-y-2 max-h-72 overflow-y-auto">
      {% for r in rounds %}
      <div class="p-3 rounded-xl border bg-slate-50 text-xs">
        <div class="flex justify-between font-bold mb-1">
          <span class="uppercase text-emerald-800">{{ r.round_type | replace('_', ' ') }}</span>
          <span class="font-mono text-slate-500">{{ r.recorded_by_name or '' }} &middot; {{ r.recorded_at[:16] }}</span>
        </div>
        {% if r.subjective_objective %}<div><b>Notes:</b> {{ r.subjective_objective }}</div>{% endif %}
        {% if r.assessment %}<div><b>Assessment:</b> {{ r.assessment }}</div>{% endif %}
        {% if r.plan_note %}<div><b>Plan:</b> {{ r.plan_note }}</div>{% endif %}
      </div>
      {% else %}<p class="text-sm text-slate-400">No round notes yet.</p>{% endfor %}
    </div>
  </div>

  <!-- Inpatient Vitals -->
  <div class="bg-white border rounded-2xl p-5">
    <h3 class="text-base font-black mb-3">2. Inpatient Vitals Chart</h3>
    {% if adm.status == 'active' and ('doctor' in user.roles or 'nurse' in user.roles or 'admin' in user.roles) %}
    <form method="POST" action="/wards/admission/{{ adm.id }}/vitals" class="grid grid-cols-3 gap-2 mb-4 pb-4 border-b">
      <input type="number" step="0.1" name="temp_c" placeholder="Temp &deg;C" class="h-10 px-3 rounded-xl border text-sm">
      <input type="number" name="bp_sys" placeholder="BP Sys" class="h-10 px-3 rounded-xl border text-sm">
      <input type="number" name="bp_dia" placeholder="BP Dia" class="h-10 px-3 rounded-xl border text-sm">
      <input type="number" name="pulse" placeholder="Pulse" class="h-10 px-3 rounded-xl border text-sm">
      <input type="number" step="0.1" name="weight_kg" placeholder="Weight kg" class="h-10 px-3 rounded-xl border text-sm">
      <input name="notes" placeholder="Note" class="h-10 px-3 rounded-xl border text-sm">
      <button class="col-span-3 h-10 bg-slate-800 text-white text-sm font-bold rounded-xl">Record Vitals</button>
    </form>
    {% endif %}
    <div class="space-y-1.5 max-h-72 overflow-y-auto text-xs">
      {% for vt in vitals_list %}
      <div class="flex justify-between items-center p-2.5 rounded-lg border {% if vt.temp_flag or vt.bp_flag %}bg-red-50 border-red-200{% else %}bg-slate-50{% endif %}">
        <div>
          <span class="font-mono font-bold">T {{ vt.temp_c if vt.temp_c is not none else '-' }}&deg;C</span> &middot;
          <span class="font-mono">BP {{ vt.bp_sys if vt.bp_sys is not none else '-' }}/{{ vt.bp_dia if vt.bp_dia is not none else '-' }}</span> &middot;
          <span class="font-mono">PR {{ vt.pulse or '-' }}</span>
          {% if vt.notes %}<span class="text-slate-500 ml-1">({{ vt.notes }})</span>{% endif %}
        </div>
        <span class="font-mono text-slate-400">{{ vt.taken_at[5:16] }}</span>
      </div>
      {% else %}<p class="text-sm text-slate-400">No vitals recorded yet.</p>{% endfor %}
    </div>
  </div>
</div>

<!-- MAR -->
<div class="bg-white border rounded-2xl p-5 mb-6">
  <h3 class="text-base font-black mb-3">3. Inpatient Medication Administration Record (MAR)</h3>
  <div class="space-y-2 mb-4">
    {% for r in mar_rx %}
    <div class="flex flex-wrap items-center justify-between gap-2 p-3 rounded-xl border bg-slate-50 text-sm">
      <div>
        <b>{{ r.drug_name }} {{ r.strength or '' }}</b> &middot; {{ r.dose or '' }} {{ r.route }} {{ r.frequency or '' }}
        <span class="ml-2 font-mono text-xs px-2 py-0.5 rounded bg-white border">Doses given: {{ r.doses_given }}/{{ r.doses_total }} ({{ r.status|upper }})</span>
      </div>
      {% if adm.status == 'active' and r.status == 'pending' and r.doses_given < r.doses_total and ('nurse' in user.roles or 'doctor' in user.roles or 'admin' in user.roles) %}
      <form method="POST" action="/wards/admission/{{ adm.id }}/mar/{{ r.id }}/give" class="flex items-center gap-2">
        <input name="note" placeholder="MAR note" class="h-9 px-2.5 rounded-lg border text-xs w-36">
        <button class="h-9 px-3 bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-bold rounded-lg">Give Dose</button>
      </form>
      {% endif %}
    </div>
    {% else %}<p class="text-sm text-slate-400">No active inpatient prescriptions.</p>{% endfor %}
  </div>
  {% if adm.status == 'active' and ('doctor' in user.roles or 'admin' in user.roles) %}
  <form method="POST" action="/wards/admission/{{ adm.id }}/rx" class="grid grid-cols-2 md:grid-cols-6 gap-2 pt-3 border-t items-end">
    <div class="col-span-2"><label class="block text-xs font-bold mb-1">Prescribe Inpatient Drug</label>
      <select name="drug_id" required class="w-full h-10 px-3 rounded-xl border text-sm">{% for d in drugs %}<option value="{{ d.id }}">{{ d.name }} {{ d.strength or '' }} (stk {{ d.stock }})</option>{% endfor %}</select>
    </div>
    <div><label class="block text-xs font-bold mb-1">Dose</label><input name="dose" placeholder="1g" class="w-full h-10 px-3 rounded-xl border text-sm"></div>
    <div><label class="block text-xs font-bold mb-1">Route</label><select name="route" class="w-full h-10 px-3 rounded-xl border text-sm">{% for rt in routes %}<option>{{ rt }}</option>{% endfor %}</select></div>
    <div><label class="block text-xs font-bold mb-1">Freq</label><select name="frequency" class="w-full h-10 px-3 rounded-xl border text-sm">{% for f in freqs %}<option>{{ f }}</option>{% endfor %}</select></div>
    <div><label class="block text-xs font-bold mb-1">Days</label><input type="number" min="1" max="90" name="duration_days" value="3" class="w-full h-10 px-3 rounded-xl border text-sm"></div>
    <input name="instructions" placeholder="Special instructions" class="col-span-2 md:col-span-4 h-10 px-3 rounded-xl border text-sm">
    <button class="col-span-2 h-10 bg-slate-800 text-white text-sm font-bold rounded-xl">Add Inpatient Med</button>
  </form>
  {% endif %}
  {% if mar_logs %}
  <div class="mt-4 pt-3 border-t text-xs space-y-1">
    <div class="font-bold uppercase text-slate-400">Recent Dose Administrations</div>
    {% for l in mar_logs %}
    <div class="flex justify-between text-slate-600">
      <span><b>{{ l.drug_name }} {{ l.strength or '' }}</b> dose #{{ l.dose_number }} ({{ l.route }}){% if l.note %} — {{ l.note }}{% endif %}</span>
      <span class="font-mono">{{ l.nurse_name or '' }} &middot; {{ l.given_at[:16] }}</span>
    </div>
    {% endfor %}
  </div>
  {% endif %}
</div>

<!-- Concurrent Lab, Imaging, Procedures -->
<div class="grid lg:grid-cols-3 gap-5 mb-6">
  <div class="bg-white border rounded-2xl p-5">
    <h3 class="text-sm font-black mb-2">Lab Orders</h3>
    {% for l in labs %}
    <div class="text-xs p-2 mb-1.5 rounded-lg border bg-slate-50"><b>{{ l.name }}</b>: {% if l.result_text %}<span class="text-emerald-700 font-bold">{{ l.result_text }}</span>{% else %}<span class="text-amber-700">Pending</span>{% endif %}</div>
    {% else %}<p class="text-xs text-slate-400 mb-2">None ordered.</p>{% endfor %}
    {% if adm.status == 'active' and ('doctor' in user.roles or 'admin' in user.roles) %}
    <form method="POST" action="/wards/admission/{{ adm.id }}/lab" class="flex gap-2 mt-2">
      <select name="test_id" class="flex-1 h-9 px-2 rounded-lg border text-xs">{% for t in lab_tests %}<option value="{{ t.id }}">{{ t.name }}</option>{% endfor %}</select>
      <button class="h-9 px-3 bg-slate-800 text-white text-xs font-bold rounded-lg">Order</button>
    </form>
    {% endif %}
  </div>

  <div class="bg-white border rounded-2xl p-5">
    <h3 class="text-sm font-black mb-2">Imaging Orders</h3>
    {% for im in imaging %}
    <div class="text-xs p-2 mb-1.5 rounded-lg border {% if im.critical_flag %}bg-red-50 border-red-300{% else %}bg-slate-50{% endif %}">
      <b>{{ im.name }}</b> ({{ im.modality }}):
      {% if im.impression %}<span class="text-emerald-800">{{ im.impression }}</span> <a href="/imaging/request/{{ im.id }}/print" target="_blank" class="underline font-bold ml-1">Print</a>{% else %}<span class="text-amber-700">{{ im.status }}</span>{% endif %}
    </div>
    {% else %}<p class="text-xs text-slate-400 mb-2">None ordered.</p>{% endfor %}
    {% if adm.status == 'active' and 'imaging' in enabled and ('doctor' in user.roles or 'admin' in user.roles) %}
    <form method="POST" action="/wards/admission/{{ adm.id }}/imaging" class="flex gap-2 mt-2">
      <select name="study_id" class="flex-1 h-9 px-2 rounded-lg border text-xs">{% for st in imaging_studies %}<option value="{{ st.id }}">{{ st.name }}</option>{% endfor %}</select>
      <button class="h-9 px-3 bg-slate-800 text-white text-xs font-bold rounded-lg">Order</button>
    </form>
    {% endif %}
  </div>

  <div class="bg-white border rounded-2xl p-5">
    <h3 class="text-sm font-black mb-2">Ward Procedures</h3>
    {% for o in orders %}
    <div class="flex items-center justify-between gap-2 text-xs p-2 mb-1.5 rounded-lg border bg-slate-50">
      <span><b>{{ o.name }}</b> x{{ o.qty }} ({{ o.status }})</span>
      {% if adm.status == 'active' and o.status == 'pending' and ('nurse' in user.roles or 'doctor' in user.roles or 'admin' in user.roles) %}
      <form method="POST" action="/wards/admission/{{ adm.id }}/order/{{ o.id }}/done"><button class="px-2 py-0.5 bg-emerald-600 text-white rounded font-bold">Done</button></form>
      {% endif %}
    </div>
    {% else %}<p class="text-xs text-slate-400 mb-2">None ordered.</p>{% endfor %}
    {% if adm.status == 'active' and ('doctor' in user.roles or 'admin' in user.roles) %}
    <form method="POST" action="/wards/admission/{{ adm.id }}/order" class="flex gap-2 mt-2">
      <select name="service_id" class="flex-1 h-9 px-2 rounded-lg border text-xs">{% for s in proc_services %}<option value="{{ s.id }}">{{ s.name }}</option>{% endfor %}</select>
      <button class="h-9 px-3 bg-slate-800 text-white text-xs font-bold rounded-lg">Order</button>
    </form>
    {% endif %}
  </div>
</div>

<!-- Bed Transfer & Billing Stay History -->
<div class="grid lg:grid-cols-2 gap-6 mb-6">
  <div class="bg-white border rounded-2xl p-5">
    <h3 class="text-base font-black mb-3">4. Bed Stay &amp; Transfer History</h3>
    <div class="space-y-1.5 text-xs mb-4">
      {% for seg in bed_segments %}
      <div class="flex justify-between p-2 rounded-lg border bg-slate-50">
        <span><b>{{ seg.ward_name }} / {{ seg.bed_code }}</b> ({{ seg.days }} day(s) @ KES {{ '%.0f' | format(seg.daily_rate) }})</span>
        <span class="font-mono font-bold">KES {{ '%.2f' | format(seg.amount) }}</span>
      </div>
      {% endfor %}
    </div>
    {% if adm.status == 'active' and available_beds and ('nurse' in user.roles or 'doctor' in user.roles or 'admin' in user.roles) %}
    <form method="POST" action="/wards/admission/{{ adm.id }}/transfer" class="grid grid-cols-3 gap-2 pt-3 border-t">
      <select name="to_bed_id" required class="col-span-2 h-10 px-3 rounded-xl border text-xs">
        {% for ab in available_beds %}<option value="{{ ab.id }}">{{ ab.ward_name }} / {{ ab.bed_code }} (KES {{ '%.0f' | format(ab.daily_rate if ab.daily_rate is not none else ab.default_daily_rate) }}/d)</option>{% endfor %}
      </select>
      <input name="reason" placeholder="Reason" class="h-10 px-3 rounded-xl border text-xs">
      <button class="col-span-3 h-10 bg-amber-600 hover:bg-amber-700 text-white text-xs font-bold rounded-xl">Transfer Patient Bed</button>
    </form>
    {% endif %}
  </div>

  <!-- Formal Discharge -->
  {% if adm.status == 'active' and ('doctor' in user.roles or 'admin' in user.roles) %}
  <div class="bg-white border rounded-2xl p-5">
    <h3 class="text-base font-black mb-3">5. Formal Inpatient Discharge</h3>
    <form method="POST" action="/wards/admission/{{ adm.id }}/discharge" class="space-y-3">
      <div class="grid grid-cols-2 gap-3">
        <div>
          <label class="block text-xs font-bold mb-1">Outcome</label>
          <select name="discharge_outcome" class="w-full h-10 px-3 rounded-xl border text-sm">
            {% for k, lbl in discharge_outcomes %}<option value="{{ k }}">{{ lbl }}</option>{% endfor %}
          </select>
        </div>
        <div>
          <label class="block text-xs font-bold mb-1">Follow-up Date</label>
          <input type="date" name="follow_up_date" class="w-full h-10 px-3 rounded-xl border text-sm">
        </div>
      </div>
      <div>
        <label class="block text-xs font-bold mb-1">Clinical Discharge Summary *</label>
        <textarea name="discharge_summary" rows="3" required placeholder="Hospital course, response to treatment, final status..." class="w-full px-3 py-2 rounded-xl border text-sm"></textarea>
      </div>
      <div>
        <label class="block text-xs font-bold mb-1">Patient Home Instructions</label>
        <input name="discharge_instructions" placeholder="Wound care, warning signs, diet..." class="w-full h-10 px-3 rounded-xl border text-sm">
      </div>
      <button class="w-full h-11 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Discharge Patient &amp; Finalize Bed Bill &rarr;</button>
    </form>
  </div>
  {% endif %}
</div>
{% endblock %}""",

"discharge_summary.html": """{% extends "base.html" %}{% block content %}
<div class="max-w-3xl mx-auto bg-white p-8 border rounded-2xl">
  <div class="text-center border-b pb-3 mb-4">
    <h2 class="text-xl font-black">{{ fac.facility_name }}</h2>
    {% if fac.mfl_code or fac.facility_phone %}<p class="text-xs text-slate-500">MFL {{ fac.mfl_code or '-' }}{% if fac.facility_phone %} &middot; {{ fac.facility_phone }}{% endif %}</p>{% endif %}
    <p class="text-sm font-bold mt-1 uppercase tracking-wide">Inpatient Discharge Summary</p>
  </div>

  <div class="grid grid-cols-2 gap-2 text-sm mb-4 bg-slate-50 p-3 rounded-xl border">
    <div><b>Patient:</b> {{ adm.full_name }} ({{ adm.opd_no }})</div>
    <div><b>Age / Sex:</b> {{ adm.age_years if adm.age_years is not none else '-' }} yrs / {{ adm.sex or '-' }}</div>
    <div><b>Ward / Bed:</b> {{ adm.ward_name }} / {{ adm.bed_code }}</div>
    <div><b>Outcome:</b> <span class="uppercase font-bold">{{ adm.discharge_outcome or adm.status }}</span></div>
    <div><b>Admitted:</b> <span class="font-mono text-xs">{{ adm.admitted_at[:16] }}</span></div>
    <div><b>Discharged:</b> <span class="font-mono text-xs">{{ adm.discharged_at[:16] if adm.discharged_at else 'Active' }}</span></div>
  </div>

  <p class="text-sm mb-2"><b>Diagnoses:</b> {% for d in dx %}{{ d.name }}{% if d.icd11_code %} [{{ d.icd11_code }}]{% endif %}{% if not loop.last %}, {% endif %}{% else %}-{% endfor %}</p>
  {% if adm.discharge_summary %}<div class="mb-3"><div class="text-xs font-bold uppercase text-slate-500">Clinical Summary</div><p class="text-sm whitespace-pre-line">{{ adm.discharge_summary }}</p></div>{% endif %}
  {% if adm.discharge_instructions %}<div class="mb-3"><div class="text-xs font-bold uppercase text-slate-500">Instructions</div><p class="text-sm">{{ adm.discharge_instructions }}</p></div>{% endif %}
  {% if adm.follow_up_date %}<p class="text-sm mb-3"><b>Follow-up Date:</b> {{ adm.follow_up_date }}</p>{% endif %}

  {% if labs %}<div class="mb-3"><div class="text-xs font-bold uppercase text-slate-500">Lab Investigations</div><ul class="text-xs list-disc ml-5">{% for l in labs %}<li>{{ l.name }}: {{ l.result_text or l.status }} {{ l.unit or '' }}</li>{% endfor %}</ul></div>{% endif %}
  {% if imaging %}<div class="mb-3"><div class="text-xs font-bold uppercase text-slate-500">Radiology &amp; Imaging</div><ul class="text-xs list-disc ml-5">{% for im in imaging %}<li>{{ im.name }} ({{ im.modality }}): {{ im.impression or im.status }}</li>{% endfor %}</ul></div>{% endif %}
  {% if rx %}<div class="mb-3"><div class="text-xs font-bold uppercase text-slate-500">Medications</div><ul class="text-xs list-disc ml-5">{% for r in rx %}<li>{{ r.name }} {{ r.strength or '' }} {{ r.dose or '' }} {{ r.route }} {{ r.frequency or '' }} x{{ r.qty }}</li>{% endfor %}</ul></div>{% endif %}

  <div class="mb-4 text-xs bg-slate-50 p-3 rounded-xl border">
    <b>Bed Stay Summary:</b>
    {% for s in bed_segments %}{{ s.ward_name }}/{{ s.bed_code }} ({{ s.days }}d @ {{ '%.0f'|format(s.daily_rate) }}){% if not loop.last %}; {% endif %}{% endfor %}
    &mdash; <b>Total Bed Charges: KES {{ '%.2f'|format(bed_total) }}</b>
  </div>

  <p class="text-sm mt-8">Discharging Clinician: <b>{{ adm.discharged_by_name or adm.admitting_doctor_name or '' }}</b>{% if adm.discharged_by_reg or adm.admitting_doctor_reg %} (Reg {{ adm.discharged_by_reg or adm.admitting_doctor_reg }}){% endif %} &nbsp; Signature: ___________________</p>
  <div class="mt-6 flex gap-3 print:hidden">
    <button onclick="window.print()" class="px-6 py-2.5 bg-emerald-600 text-white font-bold rounded-xl">Print Discharge Summary</button>
    <a href="/billing/visit/{{ adm.visit_id }}" class="px-6 py-2.5 bg-slate-800 text-white font-bold rounded-xl">Go to Billing</a>
  </div>
</div>
{% endblock %}""",
}
