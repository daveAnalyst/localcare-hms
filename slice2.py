"""
Slice 2: Doctor consultation (ICD-11/ICD-10 + IDSR flags), nurse procedures,
billing, non-destructive receipts (with voiding + eTIMS hook), and prices.
Multi-hospital dynamic headers and DHA sync_outbox integration included.
"""
import json
import re
import sqlite3
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

m = sys.modules.get("main") or sys.modules["__main__"]
import core_db as cdb  # noqa: E402
import dha_sync as ds  # noqa: E402

get_db, require, render, go, flash, move, audit = m.get_db, m.require, m.render, m.go, m.flash, m.move, m.audit
NOW, TODAY = m.NOW, m.TODAY
router = APIRouter()

ROUTES = ["PO", "IM", "IV", "SC", "topical", "other"]
FREQ_PER_DAY = {"OD": 1, "BD": 2, "TDS": 3, "QID": 4, "nocte": 1, "stat": 1, "PRN": None}
DESTINATIONS = {
    "lab": "Lab for tests, then back to me",
    "imaging": "Imaging / X-Ray, then back to me",
    "nurse": "Nurse (injection or dressing), then Finance",
    "finance": "Finance for billing (treated)",
    "admit": "Admit to Inpatient Ward (bed intake)",
    "refer": "Refer out, then Finance",
}
OUTCOME_FOR = {"lab": None, "imaging": None, "nurse": None, "finance": "treated", "admit": "admitted", "refer": "referred_out"}
REFERRAL_TO = [
    ("other_facility", "Another health facility"),
    ("community_unit", "Community unit"),
    ("within", "Within this facility"),
]
PAY_METHODS = ["cash", "mpesa", "cheque"]


# ------------------------------------------------------------------ Helpers
def money(x):
    try:
        return f"{float(x):,.2f}".rstrip("0").rstrip(".")
    except (TypeError, ValueError):
        return x


_ONES = [
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
    "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen",
]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]


def _words(n: int) -> str:
    if n < 20:
        return _ONES[n]
    if n < 100:
        return _TENS[n // 10] + ("-" + _ONES[n % 10] if n % 10 else "")
    if n < 1000:
        return _ONES[n // 100] + " hundred" + (" and " + _words(n % 100) if n % 100 else "")
    for size, name in ((1_000_000_000, "billion"), (1_000_000, "million"), (1000, "thousand")):
        if n >= size:
            rest = n % size
            return _words(n // size) + " " + name + ((" and " if rest < 100 else " ") + _words(rest) if rest else "")
    return str(n)


def amount_in_words(amount: float) -> str:
    shillings = int(amount)
    cents = int(round((amount - shillings) * 100))
    text = _words(shillings).capitalize() + " shillings"
    if cents:
        text += f" and {_words(cents)} cents"
    return text + " only"


def _dispensable_statuses(con) -> str:
    row = con.execute("SELECT value FROM settings WHERE key='pharmacy_pending_dispensable'").fetchone()
    if row and row[0] == "0":
        return "('approved')"
    return "('pending','approved')"


def take_stock(con, drug_id, qty, visit_id, user_id):
    """Take units from the batches that expire first (excluding rejected batches). Never blocks care: a shortfall is logged without a batch."""
    left = qty
    statuses = _dispensable_statuses(con)
    batches = con.execute(
        f"""SELECT id, qty_remaining FROM drug_batches WHERE drug_id=? AND qty_remaining > 0
            AND approval_status IN {statuses}
            AND (expiry_date IS NULL OR expiry_date >= {TODAY})
            ORDER BY (expiry_date IS NULL), expiry_date, id""",
        (drug_id,),
    ).fetchall()
    for b in batches:
        if left <= 0:
            break
        take = min(left, b["qty_remaining"])
        con.execute("UPDATE drug_batches SET qty_remaining = qty_remaining - ? WHERE id=?", (take, b["id"]))
        con.execute(
            f"INSERT INTO stock_movements(drug_id, batch_id, change_units, reason, visit_id, user_id, at)"
            f" VALUES (?,?,?,'dispense',?,?,{NOW})",
            (drug_id, b["id"], -take, visit_id, user_id),
        )
        left -= take
    if left > 0:
        con.execute(
            f"INSERT INTO stock_movements(drug_id, batch_id, change_units, reason, visit_id, user_id, at)"
            f" VALUES (?,NULL,?,'dispense',?,?,{NOW})",
            (drug_id, -left, visit_id, user_id),
        )


def visit_at(con, visit_id, station):
    return con.execute(
        """SELECT v.*, p.opd_no, p.card_no, p.full_name, p.age_years, p.sex, p.phone, p.allergies,
                  p.village_landmark, p.hie_consent, p.sha_number, p.nupi
           FROM visits v JOIN patients p ON p.id = v.patient_id WHERE v.id=? AND v.current_station=?""",
        (visit_id, station),
    ).fetchone()


def vitals_for(con, visit_id):
    vit = con.execute(
        """SELECT vt.*, u.name AS nurse_name FROM vitals vt LEFT JOIN users u ON u.id = vt.taken_by
           WHERE vt.visit_id=? ORDER BY vt.id DESC LIMIT 1""",
        (visit_id,),
    ).fetchone()
    if not vit:
        return None
    vit = dict(vit)
    vit["temp_flag"] = m.temp_abnormal(vit["temp_c"])
    vit["bp_flag"] = m.bp_abnormal(vit["bp_sys"], vit["bp_dia"])
    return vit


def valid_date(text: str) -> bool:
    try:
        datetime.strptime(text, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _queue_visit_fhir_if_eligible(con, visit_id: int, event_tag: str):
    """Queue a Kenya Core FHIR R4 bundle in sync_outbox if SHA payer or patient consented to HIE sharing."""
    v = con.execute(
        "SELECT v.payer, p.hie_consent FROM visits v JOIN patients p ON p.id = v.patient_id WHERE v.id=?",
        (visit_id,),
    ).fetchone()
    if not v:
        return
    if v["payer"] == "sha" or v["hie_consent"]:
        bundle = ds.build_fhir_bundle(con, visit_id)
        ds.enqueue_outbox(
            con,
            "dha_hie",
            "visit_bundle",
            visit_id,
            bundle,
            fhir_resource_type="Bundle",
            idempotency_key=f"fhir:{visit_id}:{event_tag}",
        )


# ------------------------------------------------------------------ Doctor: Consultation
@router.get("/doctor/visit/{visit_id}", response_class=HTMLResponse)
def consult_page(
    request: Request,
    visit_id: int,
    user=Depends(require("doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    v = visit_at(con, visit_id, "doctor")
    if not v:
        flash(request, "That patient is no longer in the doctor queue.", "err")
        return go("/doctor")
    audit(con, user["id"], "view_consultation", "visits", visit_id, category="clinical_view", ip=m.client_ip(request))
    con.commit()

    cons = con.execute("SELECT * FROM consultations WHERE visit_id=? ORDER BY id DESC LIMIT 1", (visit_id,)).fetchone()
    chosen = set()
    if cons:
        chosen = {r[0] for r in con.execute("SELECT diagnosis_id FROM consultation_diagnoses WHERE consultation_id=?", (cons["id"],))}

    labs_rows = con.execute(
        """SELECT lr.id, lr.status, lt.name, r.result_text, r.unit, r.comment FROM lab_requests lr
           JOIN lab_tests lt ON lt.id = lr.test_id LEFT JOIN lab_results r ON r.request_id = lr.id
           WHERE lr.visit_id=? AND lr.status != 'cancelled' ORDER BY lr.id""",
        (visit_id,),
    ).fetchall()
    pending_labs = sum(1 for l in labs_rows if l["status"] == "pending")

    imaging_rows = con.execute(
        """SELECT ir.id, ir.status, ir.urgency, ir.clinical_indication, st.name, st.modality,
                  rp.findings, rp.impression, rp.critical_flag, rp.attachment_path
           FROM imaging_requests ir
           JOIN imaging_studies st ON st.id = ir.study_id
           LEFT JOIN imaging_reports rp ON rp.request_id = ir.id
           WHERE ir.visit_id=? AND ir.status != 'cancelled' ORDER BY ir.id""",
        (visit_id,),
    ).fetchall()
    pending_imaging = sum(1 for im in imaging_rows if im["status"] in ("pending", "in_progress"))
    imaging_studies = con.execute(
        "SELECT id, name, modality, price FROM imaging_studies WHERE active=1 ORDER BY modality, name"
    ).fetchall()
    wards = con.execute("SELECT id, name, ward_type, default_daily_rate FROM wards WHERE active=1 ORDER BY name").fetchall()

    dests = {}
    for k, val in DESTINATIONS.items():
        if k == "lab" and "lab" not in m.ENABLED:
            continue
        if k == "imaging" and "imaging" not in m.ENABLED:
            continue
        if k == "admit" and "inpatient" not in m.ENABLED:
            dests[k] = "Admit (bed charges added at Finance), then Finance"
            continue
        dests[k] = val
    return render(
        request, "consult.html", user, v=v, cons=cons, chosen=chosen, vit=vitals_for(con, visit_id),
        past=con.execute(
            """SELECT visit_date, reason, outcome FROM visits WHERE patient_id=? AND id != ?
               ORDER BY visit_date DESC, id DESC LIMIT 5""",
            (v["patient_id"], visit_id),
        ).fetchall(),
        trend=con.execute(
            """SELECT vi.visit_date, vt.bp_sys, vt.bp_dia, vt.weight_kg, vt.temp_c FROM vitals vt
               JOIN visits vi ON vi.id = vt.visit_id WHERE vi.patient_id=? AND vi.id != ?
               ORDER BY vt.id DESC LIMIT 4""",
            (v["patient_id"], visit_id),
        ).fetchall(),
        obs=con.execute(
            """SELECT nr.detail, nr.done_at, u.name AS nurse_name FROM nurse_records nr
               LEFT JOIN users u ON u.id = nr.done_by WHERE nr.visit_id=? AND nr.record_type='observation'
               ORDER BY nr.id""",
            (visit_id,),
        ).fetchall(),
        diagnoses=con.execute("SELECT id, name, code, icd11_code, icd10_code, is_notifiable FROM diagnoses ORDER BY name").fetchall(),
        rx=con.execute(
            """SELECT pr.*, d.name AS drug_name, d.strength, d.unit FROM prescriptions pr
               JOIN drugs d ON d.id = pr.drug_id WHERE pr.visit_id=? AND pr.status != 'cancelled'
               ORDER BY pr.id""",
            (visit_id,),
        ).fetchall(),
        drugs=con.execute(
            f"""SELECT d.id, d.name, d.strength, d.form, d.unit,
                 COALESCE((SELECT SUM(qty_remaining) FROM drug_batches b WHERE b.drug_id = d.id
                           AND b.approval_status IN {_dispensable_statuses(con)}
                           AND (b.expiry_date IS NULL OR b.expiry_date >= {TODAY})), 0) AS stock
               FROM drugs d WHERE d.active=1 ORDER BY d.name, d.strength"""
        ).fetchall(),
        labs=labs_rows, pending_labs=pending_labs,
        lab_tests=con.execute("SELECT id, name FROM lab_tests WHERE active=1 ORDER BY name").fetchall(),
        imaging=imaging_rows, pending_imaging=pending_imaging, imaging_studies=imaging_studies,
        wards=wards,
        orders=con.execute(
            """SELECT po.*, s.name FROM procedure_orders po JOIN services s ON s.id = po.service_id
               WHERE po.visit_id=? AND po.status != 'cancelled' ORDER BY po.id""",
            (visit_id,),
        ).fetchall(),
        proc_services=con.execute("SELECT id, name FROM services WHERE active=1 AND category='procedure' ORDER BY name").fetchall(),
        routes=ROUTES, freqs=list(FREQ_PER_DAY), destinations=dests, referral_to=REFERRAL_TO,
        freq_json={k: v_ for k, v_ in FREQ_PER_DAY.items() if v_},
    )


@router.post("/doctor/visit/{visit_id}/notes")
def consult_notes(
    request: Request, visit_id: int,
    complaint: str = Form(""), history: str = Form(""), examination: str = Form(""),
    nutrition_intervention: str = Form(""), remarks: str = Form(""), next_checkup_date: str = Form(""),
    sha_case_code: str = Form(""),
    diagnosis_ids: List[int] = Form([]), other_diagnosis: str = Form(""),
    other_icd11: str = Form(""), other_code: str = Form(""), other_notifiable: Optional[str] = Form(None),
    user=Depends(require("doctor")), con: sqlite3.Connection = Depends(get_db),
):
    back = f"/doctor/visit/{visit_id}"
    if not visit_at(con, visit_id, "doctor"):
        flash(request, "That patient is no longer in the doctor queue.", "err")
        return go("/doctor")
    next_checkup_date = next_checkup_date.strip()
    if next_checkup_date and not valid_date(next_checkup_date):
        flash(request, "The return date is not a valid date.", "err")
        return go(back)
    i11 = other_icd11.strip().upper()
    if i11 and not re.match(r"^[A-Z0-9]{3,6}(\.[A-Z0-9]{1,4})?$", i11):
        flash(request, "The ICD-11 code looks wrong. Examples: 1F40, BA00, ME84.2.", "err")
        return go(back)
    i10 = other_code.strip().upper()
    if i10 and not re.match(r"^[A-Z][0-9]{2}(\.[0-9A-Z]{1,4})?$", i10):
        flash(request, "The ICD-10 code looks wrong. Examples: B54, I10, M54.5.", "err")
        return go(back)

    ids = {i for i in diagnosis_ids if con.execute("SELECT 1 FROM diagnoses WHERE id=?", (i,)).fetchone()}
    extra = other_diagnosis.strip()[:120]
    if extra:
        primary_code = i11 or i10 or None
        con.execute(
            "INSERT OR IGNORE INTO diagnoses(name, code, icd11_code, icd10_code, is_notifiable) VALUES (?,?,?,?,?)",
            (extra, primary_code, i11 or None, i10 or None, 1 if other_notifiable else 0),
        )
        if i11:
            con.execute("UPDATE diagnoses SET icd11_code=? WHERE name=? AND icd11_code IS NULL", (i11, extra))
        if i10:
            con.execute("UPDATE diagnoses SET icd10_code=? WHERE name=? AND icd10_code IS NULL", (i10, extra))
        ids.add(con.execute("SELECT id FROM diagnoses WHERE name=?", (extra,)).fetchone()[0])

    row = con.execute("SELECT * FROM consultations WHERE visit_id=? ORDER BY id DESC LIMIT 1", (visit_id,)).fetchone()
    fields = ("complaint", "history", "examination", "nutrition_intervention", "remarks")
    new: Dict[str, Optional[str]] = {
        "complaint": complaint.strip() or None,
        "history": history.strip() or None,
        "examination": examination.strip() or None,
        "nutrition_intervention": nutrition_intervention.strip() or None,
        "remarks": remarks.strip() or None,
    }
    ip = m.client_ip(request)
    if row:
        cid = row["id"]
        old: Dict[str, Any] = {k: row[k] for k in fields}
        con.execute(
            """UPDATE consultations SET doctor_id=?, complaint=?, history=?, examination=?,
               nutrition_intervention=?, remarks=? WHERE id=?""",
            (user["id"],) + tuple(new.values()) + (cid,),
        )
        changed = [k for k in fields if old[k] != new[k]]
        if changed:
            audit(con, user["id"], "edit_consultation", "consultations", cid,
                  old=json.dumps({k: old[k] for k in changed}), new=json.dumps({k: new[k] for k in changed}),
                  category="clinical_edit", ip=ip)
    else:
        cid = con.execute(
            f"""INSERT INTO consultations(visit_id, doctor_id, complaint, history, examination,
                nutrition_intervention, remarks, created_at) VALUES (?,?,?,?,?,?,?,{NOW})""",
            (visit_id, user["id"]) + tuple(new.values()),
        ).lastrowid
    con.execute("DELETE FROM consultation_diagnoses WHERE consultation_id=?", (cid,))
    for i in ids:
        con.execute("INSERT INTO consultation_diagnoses(consultation_id, diagnosis_id) VALUES (?,?)", (cid, i))
    con.execute(
        "UPDATE visits SET next_checkup_date=?, sha_case_code=COALESCE(NULLIF(?,''), sha_case_code) WHERE id=?",
        (next_checkup_date or None, sha_case_code.strip(), visit_id),
    )
    audit(con, user["id"], "save_consultation", "consultations", cid, category="clinical_edit", ip=ip)
    con.commit()
    flash(request, "Notes saved.")
    return go(back)


@router.post("/doctor/visit/{visit_id}/rx")
def add_prescription(
    request: Request, visit_id: int, drug_id: int = Form(...), dose: str = Form(""), route: str = Form("PO"),
    frequency: str = Form(""), duration_days: Optional[int] = Form(None), qty: Optional[int] = Form(None),
    instructions: str = Form(""), given_in_clinic: Optional[str] = Form(None),
    doses: Optional[int] = Form(None), units_per_dose: Optional[int] = Form(None),
    user=Depends(require("doctor")), con: sqlite3.Connection = Depends(get_db),
):
    back = f"/doctor/visit/{visit_id}"
    if not visit_at(con, visit_id, "doctor"):
        flash(request, "That patient is no longer in the doctor queue.", "err")
        return go("/doctor")
    drug = con.execute("SELECT id FROM drugs WHERE id=? AND active=1", (drug_id,)).fetchone()
    clinic = bool(given_in_clinic)
    if clinic:
        doses, units_per_dose = doses or 1, units_per_dose or 1
        good_qty = 1 <= doses <= 60 and 1 <= units_per_dose <= 50
        qty = doses * units_per_dose if good_qty else None
    else:
        doses, good_qty = 1, qty is not None and 1 <= qty <= 1000
    if (
        not drug or route not in ROUTES or (frequency and frequency not in FREQ_PER_DAY)
        or not good_qty or (duration_days is not None and not 1 <= duration_days <= 365)
    ):
        flash(request, "Please check the prescription: drug, route, frequency, days and quantity.", "err")
        return go(back)
    pid = con.execute(
        """INSERT INTO prescriptions(visit_id, drug_id, dose, route, frequency, duration_days, qty, instructions,
           given_in_clinic, doses_total, prescribed_by) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (visit_id, drug_id, dose.strip() or None, route, frequency or None, duration_days, qty,
         instructions.strip() or None, 1 if clinic else 0, doses, user["id"]),
    ).lastrowid
    audit(con, user["id"], "prescribe", "prescriptions", pid, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, "Prescription added.")
    return go(back)


@router.post("/doctor/visit/{visit_id}/rx/{rx_id}/cancel")
def cancel_prescription(
    request: Request, visit_id: int, rx_id: int,
    user=Depends(require("doctor")), con: sqlite3.Connection = Depends(get_db),
):
    if visit_at(con, visit_id, "doctor"):
        n = con.execute("UPDATE prescriptions SET status='cancelled' WHERE id=? AND visit_id=? AND status='pending'",
                        (rx_id, visit_id)).rowcount
        if n:
            audit(con, user["id"], "cancel_prescription", "prescriptions", rx_id, category="clinical_edit", ip=m.client_ip(request))
        con.commit()
    return go(f"/doctor/visit/{visit_id}")


@router.post("/doctor/visit/{visit_id}/finish")
def finish_consultation(
    request: Request, visit_id: int, destination: str = Form(...),
    referral_to: str = Form("other_facility"), referral_facility: str = Form(""),
    preferred_ward_id: Optional[int] = Form(None), admission_note: str = Form(""),
    user=Depends(require("doctor")), con: sqlite3.Connection = Depends(get_db),
):
    back = f"/doctor/visit/{visit_id}"
    if (
        destination not in DESTINATIONS
        or (destination == "lab" and "lab" not in m.ENABLED)
        or (destination == "imaging" and "imaging" not in m.ENABLED)
    ):
        raise HTTPException(status_code=400, detail="Unknown or disabled destination.")
    if not visit_at(con, visit_id, "doctor"):
        flash(request, "That patient is no longer in the doctor queue.", "err")
        return go("/doctor")
    cons = con.execute("SELECT id FROM consultations WHERE visit_id=? ORDER BY id DESC LIMIT 1", (visit_id,)).fetchone()
    has_dx = cons and con.execute("SELECT 1 FROM consultation_diagnoses WHERE consultation_id=?", (cons["id"],)).fetchone()
    if not has_dx:
        flash(request, "Save the notes with at least one diagnosis before sending the patient on.", "err")
        return go(back)
    pending_labs = con.execute("SELECT COUNT(*) FROM lab_requests WHERE visit_id=? AND status='pending'", (visit_id,)).fetchone()[0]
    pending_img = con.execute("SELECT COUNT(*) FROM imaging_requests WHERE visit_id=? AND status IN ('pending','in_progress')", (visit_id,)).fetchone()[0]
    admitting_ipd = (destination == "admit" and "inpatient" in m.ENABLED)

    if destination == "lab" and not pending_labs:
        flash(request, "Request at least one lab test first.", "err")
        return go(back)
    if destination == "imaging" and not pending_img:
        flash(request, "Request at least one imaging study first.", "err")
        return go(back)
    if not admitting_ipd and destination != "lab" and pending_labs:
        flash(request, "There are lab tests not done yet: send the patient to the Lab, or cancel them.", "err")
        return go(back)
    if not admitting_ipd and destination not in ("imaging", "lab") and pending_img:
        flash(request, "There are imaging studies not reported yet: send the patient to Imaging, or cancel them.", "err")
        return go(back)
    if destination == "refer":
        if referral_to not in dict(REFERRAL_TO) or not referral_facility.strip():
            flash(request, "Choose where the patient is referred and write the facility name.", "err")
            return go(back)
        con.execute("UPDATE consultations SET referral_to=?, referral_facility=? WHERE id=?",
                    (referral_to, referral_facility.strip(), cons["id"]))

    stat_pending = con.execute(
        "SELECT COUNT(*) FROM prescriptions WHERE visit_id=? AND given_in_clinic=1 AND status='pending' AND doses_given=0",
        (visit_id,),
    ).fetchone()[0]
    order_pending = con.execute(
        "SELECT COUNT(*) FROM procedure_orders WHERE visit_id=? AND status='pending'", (visit_id,)
    ).fetchone()[0]

    fac = m.get_facility_settings(con)
    billing_off = ("billing" not in m.ENABLED) or (fac.get("billing_mode") == "external")

    if destination == "lab":
        nxt = "lab"
    elif destination == "imaging":
        nxt = "imaging"
    elif admitting_ipd:
        nxt = "ward"
    elif destination == "nurse" or stat_pending or order_pending:
        nxt = "nurse"
    elif billing_off:
        disp = con.execute("SELECT COUNT(*) FROM prescriptions WHERE visit_id=? AND status='pending' AND given_in_clinic=0",
                           (visit_id,)).fetchone()[0]
        nxt = "pharmacy" if (disp and "pharmacy" in m.ENABLED) else "done"
    else:
        nxt = "finance_billing"

    outcome = OUTCOME_FOR[destination]
    pref_wid = preferred_ward_id if (admitting_ipd and preferred_ward_id and con.execute("SELECT 1 FROM wards WHERE id=? AND active=1", (preferred_ward_id,)).fetchone()) else None
    adm_note = admission_note.strip()[:250] or None if admitting_ipd else None
    moved = con.execute(
        f"""UPDATE visits SET current_station=?,
            care_setting=CASE WHEN ?='ward' THEN 'inpatient' ELSE care_setting END,
            outcome=COALESCE(?, outcome),
            disposition=COALESCE(disposition, ?),
            preferred_ward_id=COALESCE(?, preferred_ward_id),
            admission_note=COALESCE(?, admission_note),
            closed_at=CASE WHEN ?='done' THEN {NOW} ELSE closed_at END
            WHERE id=? AND current_station='doctor'""",
        (nxt, nxt, outcome, outcome, pref_wid, adm_note, nxt, visit_id),
    ).rowcount
    if moved == 0:
        con.rollback()
        flash(request, "That patient has already been moved on.", "err")
        return go("/doctor")

    if billing_off and destination not in ("lab", "imaging") and not admitting_ipd:
        build_bill(con, visit_id, user["id"], rebuild=True)
        bill, items, _, _ = bill_summary(con, visit_id)
        if fac.get("billing_mode") == "external" and bill and bill["total"] > 0:
            ds.enqueue_outbox(
                con, "external_webhook", "visit_charges", visit_id,
                {"event": "charge.created", "visit_id": visit_id, "total": bill["total"],
                 "items": [dict(i) for i in items]},
                idempotency_key=f"doc-charge:{visit_id}",
            )

    if destination not in ("lab", "imaging"):
        _queue_visit_fhir_if_eligible(con, visit_id, "admission" if admitting_ipd else "consultation")

    move(con, visit_id, "doctor", nxt, user["id"], f"Doctor: {DESTINATIONS[destination]}")
    audit(con, user["id"], "finish_consultation", "visits", visit_id, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, {
        "lab": "Patient sent to the lab.",
        "imaging": "Patient sent to Radiology / Imaging.",
        "ward": "Patient admitted to Inpatient Ward intake (assign bed).",
        "nurse": "Patient sent to the nurse.",
        "pharmacy": "Patient sent to Pharmacy.",
        "done": "Consultation completed.",
    }.get(nxt, "Patient sent to Finance for billing."))
    return go("/doctor")


@router.get("/doctor/referral/{visit_id}", response_class=HTMLResponse)
def referral_letter(request: Request, visit_id: int, user=Depends(require("doctor")), con: sqlite3.Connection = Depends(get_db)):
    v = con.execute(
        """SELECT v.*, p.opd_no, p.full_name, p.age_years, p.sex, p.phone, p.allergies
           FROM visits v JOIN patients p ON p.id = v.patient_id WHERE v.id=? AND v.outcome='referred_out'""",
        (visit_id,),
    ).fetchone()
    if not v:
        raise HTTPException(status_code=404, detail="No referral recorded for this visit.")
    cons = con.execute(
        """SELECT c.*, u.name AS doctor_name, u.reg_no AS doctor_reg FROM consultations c
           LEFT JOIN users u ON u.id = c.doctor_id WHERE c.visit_id=? ORDER BY c.id DESC LIMIT 1""",
        (visit_id,),
    ).fetchone()
    dx = con.execute(
        """SELECT d.name, d.icd11_code FROM consultation_diagnoses cd JOIN diagnoses d ON d.id = cd.diagnosis_id
           WHERE cd.consultation_id=?""",
        (cons["id"],),
    ).fetchall() if cons else []
    rx = con.execute(
        """SELECT d.name, d.strength, pr.dose, pr.route, pr.frequency, pr.duration_days FROM prescriptions pr
           JOIN drugs d ON d.id = pr.drug_id WHERE pr.visit_id=? AND pr.status != 'cancelled'""",
        (visit_id,),
    ).fetchall()
    today = con.execute(f"SELECT {TODAY}").fetchone()[0]
    return render(request, "referral.html", user, v=v, cons=cons, dx=dx, rx=rx, vit=vitals_for(con, visit_id), today=today)


# ------------------------------------------------------------------ Nurse: Procedures
@router.get("/nurse", response_class=HTMLResponse)
def nurse_queue(request: Request, user=Depends(require("nurse")), con: sqlite3.Connection = Depends(get_db)):
    queue = con.execute(
        """SELECT v.id AS visit_id, v.reason, p.opd_no, p.full_name, p.allergies,
                  (SELECT COUNT(*) FROM prescriptions pr WHERE pr.visit_id = v.id AND pr.given_in_clinic=1
                   AND pr.status='pending') AS stat_count
           FROM visits v JOIN patients p ON p.id = v.patient_id WHERE v.current_station='nurse' ORDER BY v.id"""
    ).fetchall()
    return render(request, "nurse_queue.html", user, queue=queue)


@router.get("/nurse/visit/{visit_id}", response_class=HTMLResponse)
def nurse_visit(request: Request, visit_id: int, user=Depends(require("nurse")), con: sqlite3.Connection = Depends(get_db)):
    v = visit_at(con, visit_id, "nurse")
    if not v:
        flash(request, "That patient is not waiting at the nurse station.", "err")
        return go("/nurse")
    stat = []
    for r in con.execute(
        f"""SELECT pr.*, d.name AS drug_name, d.strength,
            (SELECT COUNT(*) FROM nurse_records nr WHERE nr.prescription_id = pr.id AND date(nr.done_at) = {TODAY}) AS today_n
            FROM prescriptions pr JOIN drugs d ON d.id = pr.drug_id JOIN visits pv ON pv.id = pr.visit_id
            LEFT JOIN bills b ON b.visit_id = pr.visit_id
            WHERE pr.given_in_clinic=1 AND pv.patient_id=? AND pr.status IN ('pending','given')
              AND (pr.visit_id=? OR (pr.doses_given < pr.doses_total AND b.status IN ('paid','sha_pending','sha_paid','external_cleared')))
            ORDER BY pr.id""",
        (v["patient_id"], visit_id),
    ).fetchall():
        r = dict(r)
        r["can_give"] = r["status"] == "pending" and r["today_n"] < (FREQ_PER_DAY.get(r["frequency"]) or 1)
        stat.append(r)
    done = con.execute(
        """SELECT nr.*, u.name AS nurse_name, s.name AS service_name FROM nurse_records nr
           LEFT JOIN users u ON u.id = nr.done_by LEFT JOIN services s ON s.id = nr.service_id
           WHERE nr.visit_id=? ORDER BY nr.id""",
        (visit_id,),
    ).fetchall()
    orders = con.execute(
        """SELECT po.*, s.name FROM procedure_orders po JOIN services s ON s.id = po.service_id
           WHERE po.visit_id=? AND po.status != 'cancelled' ORDER BY po.id""",
        (visit_id,),
    ).fetchall()
    services = con.execute(
        "SELECT id, name, price, category FROM services WHERE active=1 AND category IN ('procedure','consumable') ORDER BY category, name"
    ).fetchall()
    inj_remaining = sum(1 for r in stat if r["status"] == "pending" and r["can_give"])
    inj_done = len(stat) - inj_remaining
    proc_done = sum(1 for o in orders if o["status"] == "done")
    proc_remaining = len(orders) - proc_done
    nurse_summary = {
        "inj_total": len(stat),
        "inj_done": inj_done,
        "inj_remaining": inj_remaining,
        "proc_total": len(orders),
        "proc_done": proc_done,
        "proc_remaining": proc_remaining,
        "recorded": len(done),
    }
    return render(
        request, "nurse_visit.html", user, v=v, stat=stat, done=done, orders=orders,
        services=services, vit=vitals_for(con, visit_id), nurse_summary=nurse_summary,
    )


@router.post("/nurse/visit/{visit_id}/give/{rx_id}")
def nurse_give(request: Request, visit_id: int, rx_id: int, user=Depends(require("nurse")), con: sqlite3.Connection = Depends(get_db)):
    back = f"/nurse/visit/{visit_id}"
    v = visit_at(con, visit_id, "nurse")
    if not v:
        return go("/nurse")
    rx = con.execute(
        """SELECT pr.*, d.name AS drug_name, pv.patient_id, b.status AS bill_status FROM prescriptions pr
           JOIN drugs d ON d.id = pr.drug_id JOIN visits pv ON pv.id = pr.visit_id
           LEFT JOIN bills b ON b.visit_id = pr.visit_id WHERE pr.id=? AND pr.given_in_clinic=1""",
        (rx_id,),
    ).fetchone()
    if not rx or rx["patient_id"] != v["patient_id"]:
        raise HTTPException(status_code=404, detail="Prescription not found.")
    if rx["visit_id"] != visit_id and rx["bill_status"] not in ("paid", "sha_pending", "sha_paid", "external_cleared"):
        flash(request, "This course has not been paid for, so no dose can be given.", "err")
        return go(back)
    today_n = con.execute(f"SELECT COUNT(*) FROM nurse_records WHERE prescription_id=? AND date(done_at)={TODAY}", (rx_id,)).fetchone()[0]
    if today_n >= (FREQ_PER_DAY.get(rx["frequency"]) or 1):
        flash(request, "The dose for today has already been given.", "err")
        return go(back)
    base = rx["qty"] // rx["doses_total"]
    last = rx["doses_given"] + 1 >= rx["doses_total"]
    units = rx["qty"] - base * (rx["doses_total"] - 1) if last else base
    done = con.execute(
        f"""UPDATE prescriptions SET doses_given = doses_given + 1,
            status = CASE WHEN doses_given + 1 >= doses_total THEN 'given' ELSE 'pending' END,
            dispensed_by=?, dispensed_at={NOW} WHERE id=? AND status='pending' AND doses_given < doses_total""",
        (user["id"], rx_id),
    ).rowcount
    if done == 0:
        con.rollback()
        flash(request, "That course is already complete.", "err")
        return go(back)
    take_stock(con, rx["drug_id"], units, visit_id, user["id"])
    detail = f"{rx['drug_name']} {rx['dose'] or ''} {rx['route']} (dose {rx['doses_given'] + 1} of {rx['doses_total']})".replace("  ", " ")
    con.execute(
        f"INSERT INTO nurse_records(visit_id, record_type, detail, prescription_id, done_by, done_at) VALUES (?,'injection',?,?,?,{NOW})",
        (visit_id, detail, rx_id, user["id"]),
    )
    audit(con, user["id"], "give_in_clinic", "prescriptions", rx_id, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Recorded: {detail}.")
    return go(back)


@router.post("/nurse/visit/{visit_id}/order/{order_id}/done")
def nurse_order_done(request: Request, visit_id: int, order_id: int, user=Depends(require("nurse")), con: sqlite3.Connection = Depends(get_db)):
    if not visit_at(con, visit_id, "nurse"):
        return go("/nurse")
    n = con.execute(
        f"UPDATE procedure_orders SET status='done', done_by=?, done_at={NOW} WHERE id=? AND visit_id=? AND status='pending'",
        (user["id"], order_id, visit_id),
    ).rowcount
    if n:
        audit(con, user["id"], "procedure_done", "procedure_orders", order_id, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, "Marked done." if n else "That order was already handled.", "ok" if n else "err")
    return go(f"/nurse/visit/{visit_id}")


@router.post("/nurse/visit/{visit_id}/record")
def nurse_record(
    request: Request, visit_id: int, record_type: str = Form(...), detail: str = Form(""),
    service_id: Optional[int] = Form(None), qty: float = Form(1),
    user=Depends(require("nurse")), con: sqlite3.Connection = Depends(get_db),
):
    back = f"/nurse/visit/{visit_id}"
    if not visit_at(con, visit_id, "nurse"):
        return go("/nurse")
    if record_type not in ("injection", "dressing", "observation", "other") or (not detail.strip() and not service_id) or not 0 < qty <= 100:
        flash(request, "Choose a type, write what was done, and check the quantity.", "err")
        return go(back)
    if service_id and not con.execute("SELECT 1 FROM services WHERE id=? AND active=1", (service_id,)).fetchone():
        flash(request, "That service does not exist.", "err")
        return go(back)
    rid = con.execute(
        f"INSERT INTO nurse_records(visit_id, record_type, detail, service_id, qty, done_by, done_at) VALUES (?,?,?,?,?,?,{NOW})",
        (visit_id, record_type, detail.strip() or None, service_id, qty, user["id"]),
    ).lastrowid
    audit(con, user["id"], "nurse_record", "nurse_records", rid, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, "Recorded.")
    return go(back)


@router.post("/nurse/visit/{visit_id}/observe")
def nurse_observe(request: Request, visit_id: int, note: str = Form(""), user=Depends(require("nurse")), con: sqlite3.Connection = Depends(get_db)):
    moved = con.execute(
        "UPDATE visits SET current_station='observation', care_setting='observation' WHERE id=? AND current_station='nurse'",
        (visit_id,),
    ).rowcount
    if not moved:
        return go("/nurse")
    if note.strip():
        con.execute(f"INSERT INTO nurse_records(visit_id, record_type, detail, done_by, done_at) VALUES (?,'observation',?,?,{NOW})",
                    (visit_id, note.strip(), user["id"]))
    move(con, visit_id, "nurse", "observation", user["id"], "Kept for observation")
    audit(con, user["id"], "observe", "visits", visit_id, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, "Patient kept for observation. The doctor will review.")
    return go("/nurse")


@router.post("/nurse/visit/{visit_id}/finish")
def nurse_finish(request: Request, visit_id: int, user=Depends(require("nurse")), con: sqlite3.Connection = Depends(get_db)):
    v = visit_at(con, visit_id, "nurse")
    if not v:
        return go("/nurse")
    back = f"/nurse/visit/{visit_id}"
    first_doses = con.execute(
        "SELECT COUNT(*) FROM prescriptions WHERE visit_id=? AND given_in_clinic=1 AND status='pending' AND doses_given=0",
        (visit_id,),
    ).fetchone()[0]
    orders = con.execute("SELECT COUNT(*) FROM procedure_orders WHERE visit_id=? AND status='pending'", (visit_id,)).fetchone()[0]
    if first_doses or orders:
        flash(request, f"Still to do: {first_doses} injection(s) and {orders} procedure(s). Mark each as given or done first.", "err")
        return go(back)
    billable = con.execute(
        """SELECT (SELECT COUNT(*) FROM nurse_records WHERE visit_id=? AND service_id IS NOT NULL)
           + (SELECT COUNT(*) FROM procedure_orders WHERE visit_id=? AND status='done')""",
        (visit_id, visit_id),
    ).fetchone()[0]
    fac = m.get_facility_settings(con)
    billing_off = ("billing" not in m.ENABLED) or (fac.get("billing_mode") == "external")

    if v["purpose"] == "course_dose" and not billable:
        nxt = "done"
    elif billing_off:
        disp = con.execute("SELECT COUNT(*) FROM prescriptions WHERE visit_id=? AND status='pending' AND given_in_clinic=0", (visit_id,)).fetchone()[0]
        nxt = "pharmacy" if (disp and "pharmacy" in m.ENABLED) else "done"
    else:
        nxt = "finance_billing"

    moved = con.execute(
        f"""UPDATE visits SET current_station=?, outcome=COALESCE(outcome,'treated'),
            closed_at = CASE WHEN ?='done' THEN {NOW} ELSE closed_at END
            WHERE id=? AND current_station='nurse'""",
        (nxt, nxt, visit_id),
    ).rowcount
    if moved:
        if billing_off and nxt != "done" or (billing_off and billable):
            build_bill(con, visit_id, user["id"], rebuild=True)
            bill, items, _, _ = bill_summary(con, visit_id)
            if fac.get("billing_mode") == "external" and bill and bill["total"] > 0:
                ds.enqueue_outbox(
                    con, "external_webhook", "visit_charges", visit_id,
                    {"event": "charge.created", "visit_id": visit_id, "total": bill["total"], "items": [dict(i) for i in items]},
                    idempotency_key=f"nurse-charge:{visit_id}",
                )
        move(con, visit_id, "nurse", nxt, user["id"], "Nurse finished")
        audit(con, user["id"], "nurse_finish", "visits", visit_id, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, "Done." if nxt == "done" else ("Sent to Pharmacy." if nxt == "pharmacy" else "Patient sent to Finance for billing."))
    return go("/nurse")


# ------------------------------------------------------------------ Billing & Non-Destructive Receipts
def build_bill(con, visit_id, user_id, rebuild=False):
    bill = con.execute("SELECT * FROM bills WHERE visit_id=?", (visit_id,)).fetchone()
    v = con.execute("SELECT payer, purpose, care_setting FROM visits WHERE id=?", (visit_id,)).fetchone()
    if not bill:
        bid = con.execute(
            f"INSERT INTO bills(visit_id, payer, total, status, created_by, created_at) VALUES (?,?,0,'open',?,{NOW})",
            (visit_id, v["payer"], user_id),
        ).lastrowid
        rebuild = True
    else:
        bid = bill["id"]
        allow_ipd_reopen = (v["care_setting"] == "inpatient" and bill["status"] in ("open", "owing"))
        if bill["status"] != "open" and not allow_ipd_reopen:
            return bid
        if v["care_setting"] == "inpatient" and bill["status"] in ("open", "owing"):
            rebuild = True
    if not rebuild:
        return bid

    def add(item_type, ref, desc, qty, price):
        con.execute(
            "INSERT INTO bill_items(bill_id, item_type, item_ref_id, description, qty, unit_price, amount, is_auto)"
            " VALUES (?,?,?,?,?,?,?,1)",
            (bid, item_type, ref, desc, qty, price, round(qty * price, 2)),
        )

    con.execute("DELETE FROM bill_items WHERE bill_id=? AND is_auto=1", (bid,))
    if v["purpose"] == "consultation":
        svc = con.execute("SELECT id, name, price FROM services WHERE name='Consultation' AND active=1").fetchone()
        if svc:
            add("service", svc["id"], svc["name"], 1, svc["price"])
    for r in con.execute(
        """SELECT lt.id, lt.name, lt.price FROM lab_requests lr JOIN lab_tests lt ON lt.id = lr.test_id
           WHERE lr.visit_id=? AND lr.status != 'cancelled'""",
        (visit_id,),
    ):
        add("lab_test", r["id"], r["name"] + " (lab)", 1, r["price"])
    for r in con.execute(
        """SELECT st.id, st.name, st.modality, st.price FROM imaging_requests ir
           JOIN imaging_studies st ON st.id = ir.study_id
           WHERE ir.visit_id=? AND ir.status != 'cancelled'""",
        (visit_id,),
    ):
        add("imaging", r["id"], f"{r['name']} ({r['modality']})", 1, r["price"])
    for r in con.execute(
        """SELECT pr.qty, d.id, d.name, d.strength, d.price_per_unit, d.is_free FROM prescriptions pr
           JOIN drugs d ON d.id = pr.drug_id WHERE pr.visit_id=? AND pr.status != 'cancelled'""",
        (visit_id,),
    ):
        label = (r["name"] + " " + (r["strength"] or "")).strip() + (" (free)" if r["is_free"] else "")
        add("drug", r["id"], label, r["qty"], 0 if r["is_free"] else r["price_per_unit"])
    for r in con.execute(
        """SELECT s.id, s.name, s.price, po.qty, po.note FROM procedure_orders po
           JOIN services s ON s.id = po.service_id WHERE po.visit_id=? AND po.status='done'""",
        (visit_id,),
    ):
        add("service", r["id"], r["name"] + (f" ({r['note']})" if r["note"] else ""), r["qty"], r["price"])
    for r in con.execute(
        """SELECT s.id, s.name, s.price, nr.qty FROM nurse_records nr JOIN services s ON s.id = nr.service_id
           WHERE nr.visit_id=?""",
        (visit_id,),
    ):
        add("service", r["id"], r["name"], r["qty"], r["price"])
    for seg in cdb.compute_admission_bed_charges(con, visit_id):
        add("bed_day", seg["bed_id"], f"Ward Bed: {seg['ward_name']} / {seg['bed_code']} ({seg['days']}d)", seg["days"], seg["daily_rate"])
    recalc(con, bid)
    if bill and bill["status"] == "owing":
        tot = float(con.execute("SELECT total FROM bills WHERE id=?", (bid,)).fetchone()[0] or 0)
        paid = float(con.execute("SELECT COALESCE(SUM(amount),0) FROM receipts WHERE bill_id=? AND status='valid'", (bid,)).fetchone()[0] or 0)
        new_st = "paid" if round(paid, 2) >= round(tot, 2) else "owing"
        con.execute("UPDATE bills SET status=? WHERE id=?", (new_st, bid))
    return bid


def recalc(con, bill_id):
    con.execute("UPDATE bills SET total = COALESCE((SELECT SUM(amount) FROM bill_items WHERE bill_id=?), 0) WHERE id=?", (bill_id, bill_id))


def bill_summary(con, visit_id):
    bill = con.execute("SELECT * FROM bills WHERE visit_id=?", (visit_id,)).fetchone()
    if not bill:
        return None, [], 0, 0
    items = con.execute("SELECT * FROM bill_items WHERE bill_id=? ORDER BY id", (bill["id"],)).fetchall()
    paid = con.execute("SELECT COALESCE(SUM(amount),0) FROM receipts WHERE bill_id=? AND status='valid'", (bill["id"],)).fetchone()[0]
    return bill, items, paid, round(bill["total"] - paid, 2)


def leave_billing(con, visit_id, user_id, note):
    disp = con.execute(
        "SELECT COUNT(*) FROM prescriptions WHERE visit_id=? AND status='pending' AND given_in_clinic=0",
        (visit_id,),
    ).fetchone()[0]
    nxt = "pharmacy" if (disp and "pharmacy" in m.ENABLED) else "done"
    moved = con.execute(
        f"""UPDATE visits SET current_station=?, outcome=COALESCE(outcome,'treated'),
            closed_at = CASE WHEN ?='done' THEN {NOW} ELSE closed_at END
            WHERE id=? AND current_station='finance_billing'""",
        (nxt, nxt, visit_id),
    ).rowcount
    if moved:
        move(con, visit_id, "finance_billing", nxt, user_id, note)


@router.get("/billing", response_class=HTMLResponse)
def billing_queue(request: Request, user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db)):
    queue = con.execute(
        """SELECT v.id AS visit_id, v.payer, v.outcome, p.opd_no, p.full_name, b.total
           FROM visits v JOIN patients p ON p.id = v.patient_id LEFT JOIN bills b ON b.visit_id = v.id
           WHERE v.current_station='finance_billing' ORDER BY v.id"""
    ).fetchall()
    return render(request, "billing_queue.html", user, queue=queue)


@router.get("/billing/visit/{visit_id}", response_class=HTMLResponse)
def bill_page(request: Request, visit_id: int, user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db)):
    v = con.execute(
        """SELECT v.*, p.opd_no, p.card_no, p.full_name, p.age_years, p.sex, p.phone, p.id_number
           FROM visits v JOIN patients p ON p.id = v.patient_id WHERE v.id=?""",
        (visit_id,),
    ).fetchone()
    if not v:
        raise HTTPException(status_code=404, detail="Visit not found.")
    if v["current_station"] not in ("finance_billing", "pharmacy", "done", "ward"):
        flash(request, "That patient has not reached billing yet.", "err")
        return go("/billing")
    build_bill(con, visit_id, user["id"])
    con.commit()
    bill, items, paid, balance = bill_summary(con, visit_id)
    receipts = con.execute("SELECT receipt_no, amount, method, status, void_reason, paid_at FROM receipts WHERE bill_id=? ORDER BY id", (bill["id"],)).fetchall() if bill else []
    services = con.execute("SELECT id, name, category, price FROM services WHERE active=1 ORDER BY category, name").fetchall()
    mode = con.execute("SELECT value FROM settings WHERE key='receipt_mode'").fetchone()

    cons = con.execute(
        """SELECT c.*, u.name AS doctor_name FROM consultations c
           LEFT JOIN users u ON u.id = c.doctor_id WHERE c.visit_id=? ORDER BY c.id DESC LIMIT 1""",
        (visit_id,),
    ).fetchone()
    dx_list = con.execute(
        """SELECT d.name, d.icd11_code FROM consultation_diagnoses cd
           JOIN diagnoses d ON d.id = cd.diagnosis_id WHERE cd.consultation_id=?""",
        (cons["id"],),
    ).fetchall() if cons else []
    labs_done = con.execute(
        """SELECT lt.name, lr.status, r.result_text FROM lab_requests lr
           JOIN lab_tests lt ON lt.id = lr.test_id LEFT JOIN lab_results r ON r.request_id = lr.id
           WHERE lr.visit_id=? AND lr.status != 'cancelled' ORDER BY lr.id""",
        (visit_id,),
    ).fetchall()
    imaging_done = con.execute(
        """SELECT st.name, st.modality, ir.status, rp.impression FROM imaging_requests ir
           JOIN imaging_studies st ON st.id = ir.study_id LEFT JOIN imaging_reports rp ON rp.request_id = ir.id
           WHERE ir.visit_id=? AND ir.status != 'cancelled' ORDER BY ir.id""",
        (visit_id,),
    ).fetchall()
    adm = con.execute(
        """SELECT a.*, w.name AS ward_name, b.bed_code FROM admissions a
           JOIN wards w ON w.id = a.ward_id JOIN beds b ON b.id = a.bed_id WHERE a.visit_id=?""",
        (visit_id,),
    ).fetchone()
    procs_done = con.execute(
        """SELECT s.name, po.qty, po.status FROM procedure_orders po
           JOIN services s ON s.id = po.service_id WHERE po.visit_id=? AND po.status != 'cancelled' ORDER BY po.id""",
        (visit_id,),
    ).fetchall()
    nurse_recs = con.execute(
        """SELECT nr.record_type, nr.detail, nr.qty, s.name AS service_name FROM nurse_records nr
           LEFT JOIN services s ON s.id = nr.service_id WHERE nr.visit_id=? ORDER BY nr.id""",
        (visit_id,),
    ).fetchall()
    rx_list = con.execute(
        """SELECT d.name, d.strength, pr.qty, pr.dose, pr.given_in_clinic FROM prescriptions pr
           JOIN drugs d ON d.id = pr.drug_id WHERE pr.visit_id=? AND pr.status != 'cancelled' ORDER BY pr.id""",
        (visit_id,),
    ).fetchall()
    clinical_summary = {
        "cons": cons,
        "dx": dx_list,
        "labs": labs_done,
        "imaging": imaging_done,
        "adm": adm,
        "procs": procs_done,
        "nurse": nurse_recs,
        "rx": rx_list,
    }
    return render(
        request, "bill.html", user, v=v, bill=bill, items=items, paid=paid, balance=balance,
        receipts=receipts, services=services, methods=PAY_METHODS,
        receipt_mode=mode["value"] if mode else "auto",
        clinical_summary=clinical_summary,
    )


def _open_bill(con, visit_id):
    bill = con.execute("SELECT * FROM bills WHERE visit_id=?", (visit_id,)).fetchone()
    return bill if bill and bill["status"] == "open" else None


@router.post("/billing/visit/{visit_id}/service")
def bill_add_service(request: Request, visit_id: int, service_id: int = Form(...), qty: float = Form(1),
                     user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db)):
    bill, svc = _open_bill(con, visit_id), con.execute("SELECT * FROM services WHERE id=? AND active=1", (service_id,)).fetchone()
    if not bill or not svc or not 0 < qty <= 1000:
        flash(request, "Could not add that line.", "err")
    else:
        con.execute(
            "INSERT INTO bill_items(bill_id, item_type, item_ref_id, description, qty, unit_price, amount, is_auto)"
            " VALUES (?,'service',?,?,?,?,?,0)",
            (bill["id"], svc["id"], svc["name"], qty, svc["price"], round(qty * svc["price"], 2)),
        )
        recalc(con, bill["id"])
        audit(con, user["id"], "bill_add_service", "bills", bill["id"], category="billing", ip=m.client_ip(request))
        con.commit()
    return go(f"/billing/visit/{visit_id}")


@router.post("/billing/visit/{visit_id}/other")
def bill_add_other(request: Request, visit_id: int, description: str = Form(...), amount: float = Form(...),
                   user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db)):
    bill = _open_bill(con, visit_id)
    if not bill or not description.strip() or not 0 < amount <= 1_000_000:
        flash(request, "Could not add that charge.", "err")
    else:
        con.execute(
            "INSERT INTO bill_items(bill_id, item_type, description, qty, unit_price, amount, is_auto) VALUES (?,'other',?,1,?,?,0)",
            (bill["id"], description.strip()[:120], amount, amount),
        )
        recalc(con, bill["id"])
        audit(con, user["id"], "bill_add_other", "bills", bill["id"], category="billing", ip=m.client_ip(request))
        con.commit()
    return go(f"/billing/visit/{visit_id}")


@router.post("/billing/visit/{visit_id}/remove/{item_id}")
def bill_remove(request: Request, visit_id: int, item_id: int, user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db)):
    bill = _open_bill(con, visit_id)
    if bill:
        con.execute("DELETE FROM bill_items WHERE id=? AND bill_id=?", (item_id, bill["id"]))
        recalc(con, bill["id"])
        audit(con, user["id"], "bill_remove_line", "bills", bill["id"], category="billing", ip=m.client_ip(request))
        con.commit()
    return go(f"/billing/visit/{visit_id}")


@router.post("/billing/visit/{visit_id}/rebuild")
def bill_rebuild(request: Request, visit_id: int, user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db)):
    if _open_bill(con, visit_id):
        build_bill(con, visit_id, user["id"], rebuild=True)
        con.commit()
        flash(request, "Bill rebuilt from the clinical records. Lines you added by hand were kept.")
    return go(f"/billing/visit/{visit_id}")


@router.post("/billing/visit/{visit_id}/price/{item_id}")
def bill_edit_price(
    request: Request, visit_id: int, item_id: int, unit_price: float = Form(...), reason: str = Form(""),
    user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db),
):
    bill = _open_bill(con, visit_id)
    item = con.execute("SELECT * FROM bill_items WHERE id=? AND bill_id=?", (item_id, bill["id"])).fetchone() if bill else None
    if not bill or not item or not reason.strip() or not 0 <= unit_price <= 1_000_000:
        flash(request, "Enter a valid price and the reason for the change.", "err")
        return go(f"/billing/visit/{visit_id}")
    con.execute("UPDATE bill_items SET unit_price=?, amount=?, is_auto=0 WHERE id=?", (unit_price, round(item["qty"] * unit_price, 2), item_id))
    recalc(con, bill["id"])
    audit(con, user["id"], f"edit_line_price: {reason.strip()[:100]}", "bill_items", item_id,
          old=item["unit_price"], new=unit_price, category="billing", ip=m.client_ip(request))
    con.commit()
    flash(request, "Price changed and logged.")
    return go(f"/billing/visit/{visit_id}")


@router.post("/billing/visit/{visit_id}/pay")
def bill_pay(
    request: Request, visit_id: int, method: str = Form(...), amount: float = Form(...),
    mpesa_ref: str = Form(""), cheque_no: str = Form(""), etims_ref: str = Form(""),
    manual_receipt_no: Optional[int] = Form(None),
    user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db),
):
    back = f"/billing/visit/{visit_id}"
    mpesa_ref, cheque_no, etims_ref = mpesa_ref.strip(), cheque_no.strip(), etims_ref.strip()
    if method not in PAY_METHODS or amount <= 0 or (method == "mpesa" and not mpesa_ref) or (method == "cheque" and not cheque_no):
        flash(request, "Check the amount and method (M-Pesa needs the reference, cheque needs the number).", "err")
        return go(back)
    con.execute("BEGIN IMMEDIATE")
    bill, _, paid, balance = bill_summary(con, visit_id)
    if not bill or bill["payer"] != "cash" or bill["status"] not in ("open", "owing") or amount > balance + 0.001:
        con.rollback()
        flash(request, "This bill cannot take that payment.", "err")
        return go(back)
    mode = con.execute("SELECT value FROM settings WHERE key='receipt_mode'").fetchone()
    if mode and mode["value"] == "manual":
        receipt_no = manual_receipt_no
        if not receipt_no or receipt_no <= 0 or con.execute("SELECT 1 FROM receipts WHERE receipt_no=?", (receipt_no,)).fetchone():
            con.rollback()
            flash(request, "Type the number from the paper receipt book. It must be new.", "err")
            return go(back)
    else:
        nxt_no = int(con.execute("SELECT value FROM settings WHERE key='next_receipt_no'").fetchone()[0])
        top = con.execute("SELECT MAX(receipt_no) FROM receipts").fetchone()[0]
        receipt_no = max(nxt_no, (top or 0) + 1)
        con.execute("UPDATE settings SET value=? WHERE key='next_receipt_no'", (str(receipt_no + 1),))

    p = con.execute("SELECT p.full_name, p.card_no FROM visits v JOIN patients p ON p.id = v.patient_id WHERE v.id=?", (visit_id,)).fetchone()
    con.execute(
        f"""INSERT INTO receipts(receipt_no, bill_id, received_from, amount, amount_in_words, being_payment_of,
            card_no, method, mpesa_ref, cheque_no, etims_ref, status, received_by, paid_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,'valid',?,{NOW})""",
        (receipt_no, bill["id"], p["full_name"], amount, amount_in_words(amount), "Treatment",
         p["card_no"], method, mpesa_ref or None, cheque_no or None, etims_ref or None, user["id"]),
    )
    fully = round(paid + amount, 2) >= round(bill["total"], 2)
    con.execute("UPDATE bills SET status=?, cleared_for_pharmacy=? WHERE id=?", ("paid" if fully else "owing", 1 if fully else 0, bill["id"]))
    if fully:
        leave_billing(con, visit_id, user["id"], f"Paid, receipt {receipt_no}")
    fac = m.get_facility_settings(con)
    if fac.get("etims_enabled") == "1":
        etims_payload = ds.build_etims_payload(con, receipt_no)
        ds.enqueue_outbox(
            con, "kra_etims", "receipt", receipt_no, etims_payload,
            idempotency_key=f"etims:{receipt_no}",
        )
    audit(con, user["id"], "receive_payment", "receipts", receipt_no, new=f"{amount} ({method})", category="billing", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Receipt {receipt_no} issued." + ("" if fully else " Balance still owing."))
    return go(f"/billing/receipt/{receipt_no}")


@router.post("/billing/receipt/{receipt_no}/void")
def void_receipt(
    request: Request, receipt_no: int, reason: str = Form(...),
    user=Depends(require("finance", "owner", perms=("approve_void",))), con: sqlite3.Connection = Depends(get_db),
):
    """Non-destructive receipt voiding (credit reversal); preserves the receipt row permanently for audits."""
    r = con.execute("SELECT * FROM receipts WHERE receipt_no=?", (receipt_no,)).fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Receipt not found.")
    if r["status"] == "voided":
        flash(request, "This receipt is already voided.", "err")
        return go(f"/billing/receipt/{receipt_no}")
    if len(reason.strip()) < 4:
        flash(request, "Provide a clear reason (at least 4 characters) to void a receipt.", "err")
        return go(f"/billing/receipt/{receipt_no}")

    con.execute("BEGIN IMMEDIATE")
    con.execute(
        f"UPDATE receipts SET status='voided', void_reason=?, voided_by=?, voided_at={NOW} WHERE id=?",
        (reason.strip()[:200], user["id"], r["id"]),
    )
    bill = con.execute("SELECT * FROM bills WHERE id=?", (r["bill_id"],)).fetchone()
    valid_paid = con.execute("SELECT COALESCE(SUM(amount),0) FROM receipts WHERE bill_id=? AND status='valid'", (bill["id"],)).fetchone()[0]
    new_status = "paid" if round(valid_paid, 2) >= round(bill["total"], 2) else ("owing" if valid_paid > 0 else "open")
    con.execute("UPDATE bills SET status=?, cleared_for_pharmacy=? WHERE id=?", (new_status, 1 if new_status == "paid" else 0, bill["id"]))
    audit(con, user["id"], "void_receipt", "receipts", receipt_no, old=f"valid {r['amount']}", new=f"voided: {reason.strip()[:120]}",
          category="billing", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Receipt #{receipt_no} voided and bill balance recalculated.")
    return go(f"/billing/visit/{bill['visit_id']}")


@router.post("/billing/visit/{visit_id}/release")
def bill_release(request: Request, visit_id: int, user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db)):
    bill, _, _, balance = bill_summary(con, visit_id)
    if not bill or bill["payer"] != "cash" or bill["status"] not in ("open", "owing"):
        flash(request, "This bill cannot be released.", "err")
        return go(f"/billing/visit/{visit_id}")
    status = "paid" if balance <= 0 else "owing"
    con.execute("UPDATE bills SET status=?, cleared_for_pharmacy=1 WHERE id=?", (status, bill["id"]))
    leave_billing(con, visit_id, user["id"], "Released" + ("" if status == "paid" else f", {money(balance)} owing"))
    audit(con, user["id"], "release_bill", "bills", bill["id"], category="billing", ip=m.client_ip(request))
    con.commit()
    flash(request, "Patient released." + ("" if status == "paid" else " The balance is on the unpaid list."))
    return go("/billing")


@router.post("/billing/visit/{visit_id}/sha")
def bill_sha(request: Request, visit_id: int, user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db)):
    bill = _open_bill(con, visit_id)
    if not bill or bill["payer"] != "sha":
        flash(request, "This is not an open SHA bill.", "err")
        return go(f"/billing/visit/{visit_id}")
    con.execute("UPDATE bills SET status='sha_pending', cleared_for_pharmacy=1 WHERE id=?", (bill["id"],))
    leave_billing(con, visit_id, user["id"], "Billed to SHA")
    _queue_visit_fhir_if_eligible(con, visit_id, "sha-claim")
    audit(con, user["id"], "bill_sha", "bills", bill["id"], category="billing", ip=m.client_ip(request))
    con.commit()
    flash(request, "Bill recorded for SHA and queued for AfyaConnect sync.")
    return go("/billing")


@router.get("/billing/receipt/{receipt_no}", response_class=HTMLResponse)
def receipt_page(request: Request, receipt_no: int, user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db)):
    r = con.execute(
        """SELECT r.*, b.visit_id, u.name AS cashier, vu.name AS voided_by_name, v.next_checkup_date
           FROM receipts r JOIN bills b ON b.id = r.bill_id JOIN visits v ON v.id = b.visit_id
           LEFT JOIN users u ON u.id = r.received_by LEFT JOIN users vu ON vu.id = r.voided_by
           WHERE r.receipt_no=?""",
        (receipt_no,),
    ).fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Receipt not found.")
    return render(request, "receipt.html", user, r=r)


@router.get("/billing/unpaid", response_class=HTMLResponse)
def unpaid_page(request: Request, user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db)):
    rows = con.execute(
        """SELECT b.visit_id, b.total, b.created_at, p.opd_no, p.full_name, p.phone,
                  COALESCE((SELECT SUM(amount) FROM receipts r WHERE r.bill_id = b.id AND r.status='valid'), 0) AS paid
           FROM bills b JOIN visits v ON v.id = b.visit_id JOIN patients p ON p.id = v.patient_id
           WHERE b.status='owing' ORDER BY b.created_at"""
    ).fetchall()
    total_owed = sum(r["total"] - r["paid"] for r in rows)
    return render(request, "unpaid.html", user, rows=rows, total_owed=total_owed)


@router.get("/billing/daily", response_class=HTMLResponse)
def daily_page(request: Request, day: str = "", user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db)):
    if not valid_date(day):
        day = con.execute(f"SELECT {TODAY}").fetchone()[0]
    by_method = con.execute(
        "SELECT method, COUNT(*) AS n, SUM(amount) AS total FROM receipts WHERE date(paid_at)=? AND status='valid' GROUP BY method",
        (day,),
    ).fetchall()
    receipts = con.execute(
        "SELECT receipt_no, received_from, amount, method, mpesa_ref, status, void_reason FROM receipts WHERE date(paid_at)=? ORDER BY receipt_no",
        (day,),
    ).fetchall()
    sha = con.execute(
        """SELECT COUNT(*) AS n, COALESCE(SUM(b.total),0) AS total FROM bills b JOIN visits v ON v.id=b.visit_id
           WHERE b.status='sha_pending' AND v.visit_date=?""",
        (day,),
    ).fetchone()
    owing = con.execute(
        """SELECT COUNT(*) AS n, COALESCE(SUM(b.total),0) AS total FROM bills b JOIN visits v ON v.id=b.visit_id
           WHERE b.status='owing' AND v.visit_date=?""",
        (day,),
    ).fetchone()
    grand = sum(r["total"] for r in by_method)
    return render(request, "daily.html", user, day=day, by_method=by_method, receipts=receipts, sha=sha, owing=owing, grand=grand)


# ------------------------------------------------------------------ Prices
@router.get("/prices", response_class=HTMLResponse)
def prices_page(request: Request, user=Depends(require("finance", "owner")), con: sqlite3.Connection = Depends(get_db)):
    return render(
        request, "prices.html", user,
        services=con.execute("SELECT * FROM services WHERE active=1 ORDER BY category, name").fetchall(),
        tests=con.execute("SELECT * FROM lab_tests WHERE active=1 ORDER BY name").fetchall(),
        studies=con.execute("SELECT * FROM imaging_studies WHERE active=1 ORDER BY modality, name").fetchall(),
        drugs=con.execute("SELECT * FROM drugs WHERE active=1 ORDER BY name, strength").fetchall(),
    )


@router.post("/prices/update")
def prices_update(
    request: Request, item_type: str = Form(...), item_id: int = Form(...), price: float = Form(...),
    is_free: Optional[str] = Form(None), user=Depends(require("finance", "owner")), con: sqlite3.Connection = Depends(get_db),
):
    table = {
        "service": ("services", "price"),
        "lab_test": ("lab_tests", "price"),
        "imaging_study": ("imaging_studies", "price"),
        "drug": ("drugs", "price_per_unit"),
    }.get(item_type)
    if not table or price < 0 or price > 1_000_000:
        flash(request, "Please enter a valid price.", "err")
        return go("/prices")
    t, col = table
    row = con.execute(f"SELECT {col} AS p FROM {t} WHERE id=?", (item_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Item not found.")
    if row["p"] != price:
        con.execute(
            f"INSERT INTO price_history(item_type, item_id, old_price, new_price, changed_by, at) VALUES (?,?,?,?,?,{NOW})",
            (item_type, item_id, row["p"], price, user["id"]),
        )
        con.execute(f"UPDATE {t} SET {col}=? WHERE id=?", (price, item_id))
    if item_type == "drug":
        con.execute("UPDATE drugs SET is_free=? WHERE id=?", (1 if is_free else 0, item_id))
    audit(con, user["id"], "update_price", t, item_id, old=row["p"], new=price, category="billing", ip=m.client_ip(request))
    con.commit()
    flash(request, "Price saved.")
    return go("/prices")


@router.post("/prices/service")
def prices_add_service(
    request: Request, name: str = Form(...), category: str = Form("procedure"), price: float = Form(0),
    user=Depends(require("finance", "owner")), con: sqlite3.Connection = Depends(get_db),
):
    if not name.strip() or category not in ("procedure", "consumable", "outpatient", "inpatient", "other") or not 0 <= price <= 1_000_000:
        flash(request, "Please check the name, category and price.", "err")
        return go("/prices")
    try:
        sid = con.execute("INSERT INTO services(name, category, price) VALUES (?,?,?)", (name.strip()[:80], category, price)).lastrowid
    except sqlite3.IntegrityError:
        flash(request, "A service with that name already exists.", "err")
        return go("/prices")
    audit(con, user["id"], "add_service", "services", sid, category="billing", ip=m.client_ip(request))
    con.commit()
    flash(request, "Service added.")
    return go("/prices")


# ------------------------------------------------------------------ Templates & Wiring
TEMPLATES2 = {
"consult.html": """{% extends "base.html" %}{% block content %}
<a href="/doctor" class="text-sm text-emerald-700 font-bold">&larr; Back to queue</a>
<div class="mt-2 mb-4 flex flex-wrap items-start justify-between gap-3">
  <div><span class="font-mono text-xs font-bold bg-slate-100 px-2.5 py-1 rounded">{{ v.opd_no }}</span>
    <h2 class="text-2xl font-black mt-1">{{ v.full_name }}</h2>
    <p class="text-sm text-slate-500">{{ v.sex or '-' }}, {{ v.age_years if v.age_years is not none else '-' }} yrs &middot; {{ v.phone or 'no phone' }} &middot; {{ v.village_landmark or 'village not recorded' }}</p>
    <p class="text-sm mt-1"><b>Reason:</b> {{ v.reason or 'not recorded' }}</p></div>
  <div class="flex flex-col items-end gap-1">
    <span class="text-xs font-black uppercase px-3 py-1 rounded-full {% if v.payer == 'sha' %}bg-purple-100 text-purple-800{% else %}bg-amber-100 text-amber-800{% endif %}">{{ v.payer }}</span>
    <a href="/admin/compliance/fhir/{{ v.id }}" class="text-xs text-slate-500 underline">Preview FHIR R4 JSON</a>
  </div>
</div>
{% if v.allergies %}<div class="mb-4 p-3 bg-red-100 border border-red-300 text-red-800 rounded-xl text-sm font-bold">ALLERGIES: {{ v.allergies }}. Check before prescribing.</div>{% endif %}
{% if vit %}<div class="mb-4 grid grid-cols-2 md:grid-cols-5 gap-2 text-center text-xs">
  <div class="p-2 rounded-lg border {% if vit.temp_flag %}border-red-500 bg-red-50 text-red-700 font-bold{% else %}bg-white{% endif %}"><span class="block text-[10px] uppercase text-slate-400">Temp</span><span class="text-sm font-black">{{ vit.temp_c if vit.temp_c is not none else '-' }}&deg;C</span></div>
  <div class="p-2 rounded-lg border {% if vit.bp_flag %}border-red-500 bg-red-50 text-red-700 font-bold{% else %}bg-white{% endif %}"><span class="block text-[10px] uppercase text-slate-400">BP</span><span class="text-sm font-black">{{ vit.bp_sys if vit.bp_sys is not none else '-' }}/{{ vit.bp_dia if vit.bp_dia is not none else '-' }}</span></div>
  <div class="p-2 rounded-lg border bg-white"><span class="block text-[10px] uppercase text-slate-400">Pulse</span><span class="text-sm font-black">{{ vit.pulse or '-' }}</span></div>
  <div class="p-2 rounded-lg border bg-white"><span class="block text-[10px] uppercase text-slate-400">Weight</span><span class="text-sm font-black">{{ vit.weight_kg if vit.weight_kg is not none else '-' }} kg</span></div>
  <div class="p-2 rounded-lg border bg-white"><span class="block text-[10px] uppercase text-slate-400">BMI</span><span class="text-sm font-black">{{ vit.bmi or '-' }}</span></div>
</div>{% if vit.notes %}<p class="mb-4 text-xs text-slate-600 italic">Nurse note: {{ vit.notes }}</p>{% endif %}{% endif %}
{% if obs %}<div class="mb-4 bg-amber-50 border border-amber-200 rounded-2xl p-4"><h3 class="text-xs font-bold uppercase text-amber-800 mb-2">Overnight observation notes</h3>
  {% for o in obs %}<p class="text-sm py-1 border-b border-amber-100 last:border-0">{{ o.detail }} <span class="text-xs text-slate-500">{{ o.nurse_name or '' }} {{ o.done_at[5:16] }}</span></p>{% endfor %}</div>{% endif %}
{% if trend %}<div class="mb-4 bg-white rounded-2xl border p-4"><h3 class="text-xs font-bold uppercase text-slate-500 mb-2">Previous readings</h3>
  {% for t in trend %}<div class="flex justify-between text-xs py-1 border-b last:border-0"><span>{{ t.visit_date }}</span><span>BP {{ t.bp_sys if t.bp_sys is not none else '-' }}/{{ t.bp_dia if t.bp_dia is not none else '-' }} &middot; {{ t.weight_kg if t.weight_kg is not none else '-' }} kg &middot; {{ t.temp_c if t.temp_c is not none else '-' }}&deg;C</span></div>{% endfor %}</div>{% endif %}
{% if past %}<div class="mb-4 bg-white rounded-2xl border p-4"><h3 class="text-xs font-bold uppercase text-slate-500 mb-2">Previous visits</h3>
  {% for pv in past %}<div class="flex justify-between text-xs py-1 border-b last:border-0"><span>{{ pv.visit_date }} &middot; {{ pv.reason or 'visit' }}</span><span class="font-bold text-slate-500 uppercase">{{ pv.outcome or '' }}</span></div>{% endfor %}</div>{% endif %}

<form method="POST" action="/doctor/visit/{{ v.id }}/notes" class="bg-white rounded-2xl shadow border p-6 space-y-4 mb-6">
  <h3 class="text-lg font-black">1. Consultation notes</h3>
  <div><label class="block text-xs font-bold mb-1">Complaint</label><input name="complaint" value="{{ cons.complaint if cons and cons.complaint else (v.reason or '') }}" class="w-full h-12 px-3 rounded-xl border"></div>
  <div><label class="block text-xs font-bold mb-1">History</label><textarea name="history" rows="2" class="w-full px-3 py-2 rounded-xl border">{{ cons.history if cons and cons.history else '' }}</textarea></div>
  <div><label class="block text-xs font-bold mb-1">Examination</label><textarea name="examination" rows="2" class="w-full px-3 py-2 rounded-xl border">{{ cons.examination if cons and cons.examination else '' }}</textarea></div>
  <div><label class="block text-xs font-bold mb-1">Diagnosis (ICD-11 primary for DHA/SHA)</label>
    <input placeholder="Search the list..." oninput="var q=this.value.toLowerCase();document.querySelectorAll('.dg').forEach(function(e){e.style.display=e.textContent.toLowerCase().indexOf(q)>-1?'':'none'})" class="w-full h-11 px-3 rounded-xl border mb-2">
    <div class="max-h-56 overflow-y-auto border rounded-xl p-2 grid md:grid-cols-2 gap-1">{% for d in diagnoses %}<label class="dg flex items-center gap-2 text-sm py-1"><input type="checkbox" name="diagnosis_ids" value="{{ d.id }}" {% if d.id in chosen %}checked{% endif %} class="w-5 h-5"> <span>{{ d.name }}{% if d.icd11_code %} <span class="text-xs font-mono text-emerald-700">[ICD-11: {{ d.icd11_code }}]</span>{% elif d.code %} <span class="text-xs text-slate-400">({{ d.code }})</span>{% endif %}{% if d.is_notifiable %} <span class="text-[10px] bg-red-100 text-red-700 px-1 rounded font-bold">IDSR</span>{% endif %}</span></label>{% endfor %}</div>
    <div class="grid md:grid-cols-4 gap-2 mt-2">
      <input name="other_diagnosis" placeholder="Diagnosis not on list" class="md:col-span-2 h-11 px-3 rounded-xl border">
      <input name="other_icd11" placeholder="ICD-11 (e.g. 1F40)" class="h-11 px-3 rounded-xl border font-mono">
      <input name="other_code" placeholder="ICD-10 (e.g. B54)" class="h-11 px-3 rounded-xl border font-mono">
    </div>
    <label class="inline-flex items-center gap-2 text-xs font-semibold mt-2"><input type="checkbox" name="other_notifiable" value="1" class="w-4 h-4"> Notifiable IDSR condition</label>
  </div>
  <div class="grid md:grid-cols-3 gap-4">
    <div><label class="block text-xs font-bold mb-1">Nutrition intervention</label><input name="nutrition_intervention" value="{{ cons.nutrition_intervention if cons and cons.nutrition_intervention else '' }}" class="w-full h-12 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Return date (next checkup)</label><input type="date" name="next_checkup_date" value="{{ v.next_checkup_date or '' }}" class="w-full h-12 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">SHA Case Code (if SHA)</label><input name="sha_case_code" value="{{ v.sha_case_code or '' }}" placeholder="Optional" class="w-full h-12 px-3 rounded-xl border font-mono"></div>
  </div>
  <div><label class="block text-xs font-bold mb-1">Remarks</label><input name="remarks" value="{{ cons.remarks if cons and cons.remarks else '' }}" class="w-full h-12 px-3 rounded-xl border"></div>
  <button class="w-full md:w-auto px-8 h-12 bg-slate-800 hover:bg-black text-white font-bold rounded-xl">Save notes</button>
</form>

{% if 'lab' in enabled %}
<div class="bg-white rounded-2xl shadow border p-6 mb-6">
  <h3 class="text-lg font-black mb-3">2. Lab tests</h3>
  {% for l in labs %}<div class="flex items-center justify-between gap-2 p-3 mb-2 rounded-xl border text-sm {% if l.result_text %}bg-emerald-50{% else %}bg-slate-50{% endif %}">
    <div><b>{{ l.name }}</b>{% if l.result_text %}: <b class="text-emerald-800">{{ l.result_text }}</b> {{ l.unit or '' }}{% if l.comment %} <span class="text-slate-500">({{ l.comment }})</span>{% endif %}{% else %} <span class="text-xs text-slate-500">waiting for the lab</span>{% endif %}</div>
    {% if l.status == 'pending' %}<form method="POST" action="/doctor/visit/{{ v.id }}/lab/{{ l.id }}/cancel"><button class="text-xs text-red-600 font-bold px-2">Cancel</button></form>{% endif %}</div>
  {% else %}<p class="text-sm text-slate-400 mb-2">No tests requested.</p>{% endfor %}
  <form method="POST" action="/doctor/visit/{{ v.id }}/lab" class="mt-3"><div class="grid md:grid-cols-3 gap-1 border rounded-xl p-2 max-h-40 overflow-y-auto">
    {% for t in lab_tests %}<label class="flex items-center gap-2 text-sm py-1"><input type="checkbox" name="test_ids" value="{{ t.id }}" class="w-5 h-5"> {{ t.name }}</label>{% endfor %}</div>
    <button class="mt-2 px-6 h-11 bg-slate-800 text-white font-bold rounded-xl">Request selected tests</button></form>
</div>
{% endif %}

{% if 'imaging' in enabled %}
<div class="bg-white rounded-2xl shadow border p-6 mb-6">
  <h3 class="text-lg font-black mb-3">2b. Radiology &amp; Imaging</h3>
  {% for im in imaging %}
  <div class="flex flex-wrap items-start justify-between gap-2 p-3 mb-2 rounded-xl border text-sm {% if im.critical_flag %}border-red-400 bg-red-50{% elif im.status == 'reported' %}bg-emerald-50{% else %}bg-slate-50{% endif %}">
    <div>
      <b>{{ im.name }}</b> <span class="text-xs font-mono px-1.5 py-0.5 rounded bg-slate-200 text-slate-700">{{ im.modality }}</span>
      {% if im.urgency == 'urgent' %}<span class="text-[10px] font-bold uppercase px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 ml-1">URGENT</span>{% endif %}
      {% if im.critical_flag %}<span class="text-[10px] font-bold uppercase px-1.5 py-0.5 rounded bg-red-600 text-white ml-1">CRITICAL</span>{% endif %}
      {% if im.clinical_indication %}<div class="text-xs text-slate-500 mt-0.5">Indication: {{ im.clinical_indication }}</div>{% endif %}
      {% if im.status == 'reported' %}
      <div class="text-xs mt-1 text-emerald-900"><b>Impression:</b> {{ im.impression }}</div>
      {% if im.findings %}<div class="text-xs text-slate-600"><b>Findings:</b> {{ im.findings }}</div>{% endif %}
      {% else %}
      <span class="text-xs text-slate-500 ml-1">({{ im.status | replace('_', ' ') }})</span>
      {% endif %}
    </div>
    <div class="flex items-center gap-2 shrink-0">
      {% if im.status == 'reported' %}
      <a href="/imaging/request/{{ im.id }}/print" target="_blank" class="text-xs font-bold text-emerald-700 underline">Print report</a>
      {% elif im.status == 'pending' %}
      <form method="POST" action="/doctor/visit/{{ v.id }}/imaging/{{ im.id }}/cancel"><button class="text-xs text-red-600 font-bold px-2">Cancel</button></form>
      {% endif %}
    </div>
  </div>
  {% else %}<p class="text-sm text-slate-400 mb-2">No imaging studies requested.</p>{% endfor %}
  <form method="POST" action="/doctor/visit/{{ v.id }}/imaging" class="grid md:grid-cols-4 gap-3 mt-3">
    <select name="study_id" required class="md:col-span-2 h-12 px-3 rounded-xl border">
      {% for st in imaging_studies %}<option value="{{ st.id }}">[{{ st.modality }}] {{ st.name }} (KES {{ '%.0f' | format(st.price) }})</option>{% endfor %}
    </select>
    <select name="urgency" class="h-12 px-3 rounded-xl border">
      <option value="routine">Routine</option>
      <option value="urgent">Urgent / STAT</option>
    </select>
    <input name="clinical_indication" placeholder="Clinical indication (e.g. cough x2w)" class="h-12 px-3 rounded-xl border">
    <button class="md:col-span-4 h-11 bg-slate-800 hover:bg-black text-white font-bold rounded-xl">Request imaging study</button>
  </form>
</div>
{% endif %}

<div class="bg-white rounded-2xl shadow border p-6 mb-6">
  <h3 class="text-lg font-black mb-3">3. Procedures and materials for the nurse</h3>
  {% for o in orders %}<div class="flex items-center justify-between gap-2 p-3 mb-2 rounded-xl border text-sm bg-slate-50"><div><b>{{ o.name }}</b> x {{ o.qty }}{% if o.note %} &middot; {{ o.note }}{% endif %} <span class="text-xs font-bold {% if o.status == 'done' %}text-emerald-700{% else %}text-slate-500{% endif %}">{{ o.status | upper }}</span></div>
    {% if o.status == 'pending' %}<form method="POST" action="/doctor/visit/{{ v.id }}/order/{{ o.id }}/cancel"><button class="text-xs text-red-600 font-bold px-2">Cancel</button></form>{% endif %}</div>
  {% else %}<p class="text-sm text-slate-400 mb-2">None ordered.</p>{% endfor %}
  <form method="POST" action="/doctor/visit/{{ v.id }}/order" class="grid md:grid-cols-4 gap-3 mt-3">
    <select name="service_id" class="h-12 px-3 rounded-xl border">{% for s in proc_services %}<option value="{{ s.id }}">{{ s.name }}</option>{% endfor %}</select>
    <input name="qty" type="number" step="0.5" min="0.5" value="1" class="h-12 px-3 rounded-xl border">
    <input name="note" placeholder="Details (size, materials)" class="md:col-span-2 h-12 px-3 rounded-xl border">
    <button class="md:col-span-4 h-11 bg-slate-800 text-white font-bold rounded-xl">Order for the nurse</button></form>
</div>

<div class="bg-white rounded-2xl shadow border p-6 mb-6">
  <h3 class="text-lg font-black mb-3">4. Prescription</h3>
  {% if pending_labs or pending_imaging %}
  <div class="mb-4 p-3 bg-amber-50 border border-amber-300 text-amber-900 rounded-xl text-sm">
    <b>Pending Investigations ({% if pending_labs %}{{ pending_labs }} lab{% endif %}{% if pending_labs and pending_imaging %}, {% endif %}{% if pending_imaging %}{{ pending_imaging }} imaging{% endif %}):</b> Results have not come back yet. You may still prescribe urgent/stat medication below, or send the patient for investigations first.
  </div>
  {% endif %}
  {% if rx %}<div class="mb-4 space-y-2">{% for r in rx %}<div class="flex items-center justify-between gap-2 p-3 bg-slate-50 rounded-xl border text-sm">
    <div><b>{{ r.drug_name }} {{ r.strength or '' }}</b> &middot; {{ r.dose or '' }} {{ r.route }} {{ r.frequency or '' }}{% if r.duration_days %} x {{ r.duration_days }}/7{% endif %} &middot; qty {{ r.qty }} {{ r.unit }}
      {% if r.given_in_clinic %}<span class="ml-1 text-[10px] bg-blue-100 text-blue-800 px-1.5 py-0.5 rounded font-bold">GIVE IN CLINIC: {{ r.doses_total }} dose(s), paid upfront</span>{% endif %}</div>
    {% if r.status == 'pending' and r.doses_given == 0 %}<form method="POST" action="/doctor/visit/{{ v.id }}/rx/{{ r.id }}/cancel"><button class="text-xs text-red-600 font-bold px-2 py-1">Cancel</button></form>{% endif %}</div>{% endfor %}</div>
  {% else %}<p class="text-sm text-slate-400 mb-4">Nothing prescribed yet.</p>{% endif %}
  <form method="POST" action="/doctor/visit/{{ v.id }}/rx" class="grid grid-cols-2 md:grid-cols-6 gap-3 items-end">
    <div class="col-span-2 md:col-span-3"><label class="block text-xs font-bold mb-1">Drug</label>
      <select name="drug_id" required class="w-full h-12 px-3 rounded-xl border">{% for d in drugs %}<option value="{{ d.id }}">{{ d.name }} {{ d.strength or '' }} ({{ d.form }}) - stock {{ d.stock }}</option>{% endfor %}</select></div>
    <div class="col-span-2 md:col-span-3"><label class="block text-xs font-bold mb-1">Dose</label><input name="dose" placeholder="e.g. 500mg" class="w-full h-12 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Route</label><select name="route" class="w-full h-12 px-3 rounded-xl border">{% for r in routes %}<option>{{ r }}</option>{% endfor %}</select></div>
    <div><label class="block text-xs font-bold mb-1">Frequency</label><select name="frequency" id="rxfreq" onchange="calcQty()" class="w-full h-12 px-3 rounded-xl border"><option value=""></option>{% for f in freqs %}<option>{{ f }}</option>{% endfor %}</select></div>
    <div><label class="block text-xs font-bold mb-1">Days</label><input type="number" min="1" max="365" name="duration_days" id="rxdays" oninput="calcQty()" class="w-full h-12 px-3 rounded-xl border"></div>
    <div id="qtywrap"><label class="block text-xs font-bold mb-1">Quantity to take home</label><input type="number" min="1" max="1000" name="qty" id="rxqty" class="w-full h-12 px-3 rounded-xl border"></div>
    <div class="col-span-2"><label class="block text-xs font-bold mb-1">Instructions</label><input name="instructions" class="w-full h-12 px-3 rounded-xl border"></div>
    <label class="col-span-2 flex items-center gap-2 text-sm font-semibold"><input type="checkbox" id="clinicbox" name="given_in_clinic" value="1" onchange="toggleClinic()" class="w-5 h-5"> Give in clinic (nurse gives it)</label>
    <div id="clinicfields" class="col-span-2 md:col-span-4 grid grid-cols-2 gap-3" style="display:none">
      <div><label class="block text-xs font-bold mb-1">Number of doses (billed upfront)</label><input type="number" min="1" max="60" name="doses" id="rxdoses" value="1" class="w-full h-12 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Units per dose</label><input type="number" min="1" max="50" name="units_per_dose" value="1" class="w-full h-12 px-3 rounded-xl border"></div></div>
    <button class="col-span-2 md:col-span-2 h-12 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Add drug</button>
  </form>
</div>
<script>var perDay={{ freq_json | tojson }};
function calcQty(){var f=document.getElementById('rxfreq').value,d=parseInt(document.getElementById('rxdays').value);
 if(perDay[f]&&d>0){document.getElementById('rxqty').value=perDay[f]*d;document.getElementById('rxdoses').value=perDay[f]*d}}
function toggleClinic(){var c=document.getElementById('clinicbox').checked;document.getElementById('clinicfields').style.display=c?'grid':'none';document.getElementById('qtywrap').style.display=c?'none':'block'}</script>

<form method="POST" action="/doctor/visit/{{ v.id }}/finish" class="bg-white rounded-2xl shadow border p-6 space-y-3 mb-6">
  <h3 class="text-lg font-black">5. Finish and send the patient</h3>
  <div class="bg-slate-50 border rounded-xl p-4 text-xs space-y-1.5">
    <div class="font-bold uppercase text-slate-500">Proofread Visit Summary</div>
    <div><b>Complaint:</b> {{ cons.complaint if cons and cons.complaint else (v.reason or 'Not saved yet') }}</div>
    <div><b>Diagnoses:</b> {% set dx_ns = namespace(any=false) %}{% for d in diagnoses if d.id in chosen %}{% if dx_ns.any %}, {% endif %}{{ d.name }}{% set dx_ns.any = true %}{% endfor %}{% if not dx_ns.any %}<span class="text-red-600 font-bold">None selected (save Step 1 first)</span>{% endif %}</div>
    <div><b>Lab orders:</b> {{ labs|length }} total{% if pending_labs %} ({{ pending_labs }} pending){% endif %} &middot; {% if 'imaging' in enabled %}<b>Imaging:</b> {{ imaging|length }} total{% if pending_imaging %} ({{ pending_imaging }} pending){% endif %} &middot; {% endif %}<b>Nurse procedures:</b> {{ orders|length }} &middot; <b>Prescriptions:</b> {{ rx|length }}</div>
    {% if rx %}<div><b>Rx list:</b> {% for r in rx %}{{ r.drug_name }} {{ r.strength or '' }} (x{{ r.qty }}){% if not loop.last %}; {% endif %}{% endfor %}</div>{% endif %}
  </div>
  {% for k, label in destinations.items() %}<label class="flex items-center gap-3 p-3 border rounded-xl text-sm font-semibold"><input type="radio" name="destination" value="{{ k }}" required {% if k == 'finance' %}checked{% endif %} class="w-5 h-5"> {{ label }}</label>{% endfor %}
  {% if 'inpatient' in enabled and wards %}
  <div class="grid md:grid-cols-2 gap-3 p-3 bg-slate-50 rounded-xl border">
    <p class="md:col-span-2 text-xs text-slate-500">Only if admitting to Inpatient Ward:</p>
    <select name="preferred_ward_id" class="h-12 px-3 rounded-xl border">
      <option value="">Any suitable ward</option>
      {% for w in wards %}<option value="{{ w.id }}">{{ w.name }} ({{ w.ward_type }}, KES {{ '%.0f' | format(w.default_daily_rate) }}/day)</option>{% endfor %}
    </select>
    <input name="admission_note" placeholder="Admission orders / ward note" class="h-12 px-3 rounded-xl border">
  </div>
  {% endif %}
  <div class="grid md:grid-cols-2 gap-3 p-3 bg-slate-50 rounded-xl border"><p class="md:col-span-2 text-xs text-slate-500">Only if referring out:</p>
    <select name="referral_to" class="h-12 px-3 rounded-xl border">{% for k, label in referral_to %}<option value="{{ k }}">{{ label }}</option>{% endfor %}</select>
    <input name="referral_facility" placeholder="Facility name" class="h-12 px-3 rounded-xl border"></div>
  <p class="text-xs text-slate-500">Injections to give and procedures ordered always go to the nurse first.</p>
  <button class="w-full h-14 bg-emerald-600 hover:bg-emerald-700 text-white font-bold text-lg rounded-xl">Finish and send &rarr;</button>
</form>{% endblock %}""",

"referral.html": """{% extends "base.html" %}{% block content %}
<div class="max-w-2xl mx-auto bg-white p-8 border rounded-2xl">
  <div class="text-center border-b pb-3 mb-4">
    <h2 class="text-xl font-black">{{ fac.facility_name }}</h2>
    {% if fac.mfl_code or fac.facility_phone %}<p class="text-xs text-slate-500">MFL {{ fac.mfl_code or '-' }}{% if fac.facility_phone %} &middot; {{ fac.facility_phone }}{% endif %}</p>{% endif %}
    <p class="text-sm font-bold mt-1">REFERRAL LETTER</p>
  </div>
  <p class="text-sm mb-3">Date: {{ today }}<br>To: <b>{{ cons.referral_facility if cons else '' }}</b></p>
  <p class="text-sm mb-3">Patient: <b>{{ v.full_name }}</b> ({{ v.opd_no }}), {{ v.sex or '-' }}, {{ v.age_years if v.age_years is not none else '-' }} years{% if v.phone %}, phone {{ v.phone }}{% endif %}</p>
  {% if v.allergies %}<p class="text-sm mb-3"><b>Allergies:</b> {{ v.allergies }}</p>{% endif %}
  {% if cons %}<p class="text-sm mb-2"><b>Complaint:</b> {{ cons.complaint or '-' }}</p>
  <p class="text-sm mb-2"><b>Examination:</b> {{ cons.examination or '-' }}</p>{% endif %}
  {% if vit %}<p class="text-sm mb-2"><b>Vitals:</b> Temp {{ vit.temp_c }}&deg;C, BP {{ vit.bp_sys }}/{{ vit.bp_dia }}, pulse {{ vit.pulse or '-' }}, weight {{ vit.weight_kg }} kg</p>{% endif %}
  <p class="text-sm mb-2"><b>Diagnosis:</b> {% for d in dx %}{{ d.name }}{% if d.icd11_code %} [{{ d.icd11_code }}]{% endif %}{% if not loop.last %}, {% endif %}{% else %}-{% endfor %}</p>
  {% if rx %}<p class="text-sm mb-2"><b>Treatment given or prescribed:</b></p><ul class="text-sm list-disc ml-6 mb-2">{% for r in rx %}<li>{{ r.name }} {{ r.strength or '' }} {{ r.dose or '' }} {{ r.route }} {{ r.frequency or '' }}</li>{% endfor %}</ul>{% endif %}
  {% if cons and cons.remarks %}<p class="text-sm mb-2"><b>Remarks:</b> {{ cons.remarks }}</p>{% endif %}
  <p class="text-sm mt-8">Clinician: {{ cons.doctor_name if cons else '' }}{% if cons and cons.doctor_reg %} (Reg {{ cons.doctor_reg }}){% endif %} &nbsp; Signature: ____________________</p>
  <button onclick="window.print()" class="mt-6 px-6 py-3 bg-emerald-600 text-white font-bold rounded-xl print:hidden">Print</button>
</div>{% endblock %}""",

"nurse_queue.html": """{% extends "base.html" %}{% block content %}
<div class="mb-6 flex justify-between items-center"><div><h2 class="text-2xl font-black">Nurse: injections and procedures</h2><p class="text-sm text-slate-500">Patients sent by the doctor</p></div>
  <div class="bg-blue-100 text-blue-800 font-bold px-4 py-2 rounded-xl text-sm">Waiting: {{ queue|length }}</div></div>
{% if not queue %}<div class="bg-white rounded-2xl p-12 text-center shadow border"><p class="text-lg font-bold text-slate-600">Nobody waiting.</p></div>
{% else %}<div class="space-y-3">{% for q in queue %}<a href="/nurse/visit/{{ q.visit_id }}" class="block bg-white rounded-2xl shadow border p-5 hover:bg-slate-50">
  <span class="font-mono text-xs bg-slate-100 px-2 py-1 rounded">{{ q.opd_no }}</span> <b class="text-lg ml-2">{{ q.full_name }}</b>
  {% if q.stat_count %}<span class="ml-2 text-xs bg-blue-100 text-blue-800 px-2 py-1 rounded font-bold">{{ q.stat_count }} to give</span>{% endif %}
  {% if q.allergies %}<span class="ml-2 text-xs bg-red-100 text-red-700 px-2 py-1 rounded font-bold">ALLERGY: {{ q.allergies }}</span>{% endif %}
  <p class="text-xs text-slate-500 mt-1">{{ q.reason or '' }}</p></a>{% endfor %}</div>{% endif %}{% endblock %}""",

"nurse_visit.html": """{% extends "base.html" %}{% block content %}
<a href="/nurse" class="text-sm text-emerald-700 font-bold">&larr; Back</a>
<div class="mt-2 mb-4 flex flex-wrap justify-between gap-2"><div><span class="font-mono text-xs font-bold bg-slate-100 px-2.5 py-1 rounded">{{ v.opd_no }}</span>
  <h2 class="text-2xl font-black mt-1">{{ v.full_name }}</h2><p class="text-sm text-slate-500">{{ v.sex or '-' }}, {{ v.age_years if v.age_years is not none else '-' }} yrs</p></div>
  {% if v.purpose == 'course_dose' %}<span class="h-8 text-xs bg-blue-100 text-blue-800 px-3 py-1 rounded-full font-bold">COURSE DOSE (already paid)</span>{% endif %}</div>
{% if v.allergies %}<div class="mb-4 p-3 bg-red-100 border border-red-300 text-red-800 rounded-xl text-sm font-bold">ALLERGIES: {{ v.allergies }}</div>{% endif %}
<div class="grid grid-cols-2 md:grid-cols-4 gap-3 mb-6">
  <div class="bg-white rounded-2xl border p-4"><div class="text-[11px] uppercase font-bold text-slate-500">Injections Done</div><div class="text-xl font-black text-emerald-700 tabular-nums">{{ nurse_summary.inj_done }} / {{ nurse_summary.inj_total }}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-[11px] uppercase font-bold text-slate-500">Injections Remaining</div><div class="text-xl font-black {% if nurse_summary.inj_remaining %}text-amber-700{% else %}text-slate-700{% endif %} tabular-nums">{{ nurse_summary.inj_remaining }}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-[11px] uppercase font-bold text-slate-500">Procedures Done</div><div class="text-xl font-black text-emerald-700 tabular-nums">{{ nurse_summary.proc_done }} / {{ nurse_summary.proc_total }}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-[11px] uppercase font-bold text-slate-500">Procedures Remaining</div><div class="text-xl font-black {% if nurse_summary.proc_remaining %}text-amber-700{% else %}text-slate-700{% endif %} tabular-nums">{{ nurse_summary.proc_remaining }}</div></div>
</div>
<div class="bg-white rounded-2xl shadow border p-6 mb-6"><h3 class="text-lg font-black mb-3">Injections and courses</h3>
  {% for r in stat %}<div class="flex items-center justify-between gap-2 p-3 mb-2 rounded-xl border {% if r.status == 'given' %}bg-emerald-50{% else %}bg-slate-50{% endif %}">
    <div class="text-sm"><b>{{ r.drug_name }} {{ r.strength or '' }}</b> &middot; {{ r.dose or '' }} {{ r.route }} {{ r.frequency or '' }}<br><span class="text-xs text-slate-500">Dose {{ r.doses_given }} of {{ r.doses_total }} given{% if r.visit_id != v.id %} (ordered on an earlier visit){% endif %}</span></div>
    {% if r.status == 'pending' and r.can_give %}<form method="POST" action="/nurse/visit/{{ v.id }}/give/{{ r.id }}"><button class="h-11 px-5 bg-emerald-600 text-white font-bold rounded-xl">Give dose {{ r.doses_given + 1 }}</button></form>
    {% elif r.status == 'given' %}<span class="text-xs font-bold text-emerald-700">COURSE COMPLETE</span>
    {% else %}<span class="text-xs font-bold text-amber-700">today's dose given</span>{% endif %}</div>
  {% else %}<p class="text-sm text-slate-400">No injections ordered.</p>{% endfor %}
</div>
<div class="bg-white rounded-2xl shadow border p-6 mb-6"><h3 class="text-lg font-black mb-3">Procedures ordered by the doctor</h3>
  {% for o in orders %}<div class="flex items-center justify-between gap-2 p-3 mb-2 rounded-xl border {% if o.status == 'done' %}bg-emerald-50{% else %}bg-slate-50{% endif %}">
    <div class="text-sm"><b>{{ o.name }}</b> x {{ o.qty }}{% if o.note %} &middot; {{ o.note }}{% endif %}</div>
    {% if o.status == 'pending' %}<form method="POST" action="/nurse/visit/{{ v.id }}/order/{{ o.id }}/done"><button class="h-11 px-5 bg-emerald-600 text-white font-bold rounded-xl">Mark done</button></form>{% else %}<span class="text-xs font-bold text-emerald-700">DONE</span>{% endif %}</div>
  {% else %}<p class="text-sm text-slate-400">None.</p>{% endfor %}
</div>
<div class="bg-white rounded-2xl shadow border p-6 mb-6"><h3 class="text-lg font-black mb-3">Record procedures, materials and observations</h3>
  {% for d in done %}<div class="text-sm py-1 border-b last:border-0"><b>{{ d.record_type }}</b>: {{ d.detail or d.service_name or '' }}{% if d.service_name and d.detail %} ({{ d.service_name }} x {{ d.qty }}){% elif d.service_name %} x {{ d.qty }}{% endif %} <span class="text-xs text-slate-400">{{ d.nurse_name or '' }} {{ d.done_at[11:16] }}</span></div>
  {% else %}<p class="text-sm text-slate-400 mb-2">Nothing recorded yet.</p>{% endfor %}
  <form method="POST" action="/nurse/visit/{{ v.id }}/record" class="grid md:grid-cols-5 gap-3 mt-4">
    <select name="record_type" class="h-12 px-3 rounded-xl border"><option value="dressing">Dressing</option><option value="injection">Injection</option><option value="observation">Observation</option><option value="other">Other</option></select>
    <input name="detail" placeholder="What was done" class="md:col-span-2 h-12 px-3 rounded-xl border">
    <select name="service_id" class="h-12 px-3 rounded-xl border"><option value="">No charge</option>{% for s in services %}<option value="{{ s.id }}">{{ s.name }}{% if s.category == 'consumable' %} (material){% endif %}</option>{% endfor %}</select>
    <input name="qty" type="number" step="0.5" min="0.5" value="1" class="h-12 px-3 rounded-xl border">
    <button class="md:col-span-5 h-12 bg-slate-800 text-white font-bold rounded-xl">Add record</button></form>
</div>
<form method="POST" action="/nurse/visit/{{ v.id }}/finish" class="mb-4"><button class="w-full h-14 bg-emerald-600 hover:bg-emerald-700 text-white font-bold text-lg rounded-xl">Finished &rarr;</button></form>
<form method="POST" action="/nurse/visit/{{ v.id }}/observe" class="bg-amber-50 border border-amber-200 rounded-2xl p-4 flex flex-wrap gap-2"><input name="note" placeholder="Observation note for the doctor" class="flex-1 min-w-[10rem] h-11 px-3 rounded-xl border"><button class="px-5 h-11 bg-amber-500 text-white font-bold rounded-xl">Keep for observation</button></form>{% endblock %}""",

"billing_queue.html": """{% extends "base.html" %}{% block content %}
<div class="mb-6 flex justify-between items-center"><div><h2 class="text-2xl font-black">Billing</h2><p class="text-sm text-slate-500">Patients who finished with the doctor or nurse</p></div>
  <div class="bg-blue-100 text-blue-800 font-bold px-4 py-2 rounded-xl text-sm">Waiting: {{ queue|length }}</div></div>
{% if not queue %}<div class="bg-white rounded-2xl p-12 text-center shadow border"><p class="text-lg font-bold text-slate-600">Nobody waiting for a bill.</p></div>
{% else %}<div class="space-y-3">{% for q in queue %}<a href="/billing/visit/{{ q.visit_id }}" class="flex items-center justify-between bg-white rounded-2xl shadow border p-5 hover:bg-slate-50">
  <div><span class="font-mono text-xs bg-slate-100 px-2 py-1 rounded">{{ q.opd_no }}</span> <b class="text-lg ml-2">{{ q.full_name }}</b>
    {% if q.outcome == 'admitted' %}<span class="ml-2 text-xs bg-amber-100 text-amber-800 px-2 py-1 rounded font-bold">ADMITTED</span>{% endif %}
    {% if q.outcome == 'referred_out' %}<span class="ml-2 text-xs bg-slate-200 px-2 py-1 rounded font-bold">REFERRED</span>{% endif %}</div>
  <span class="text-xs font-black uppercase px-3 py-1 rounded-full {% if q.payer == 'sha' %}bg-purple-100 text-purple-800{% else %}bg-amber-100 text-amber-800{% endif %}">{{ q.payer }}</span></a>{% endfor %}</div>{% endif %}{% endblock %}""",

"bill.html": """{% extends "base.html" %}{% block content %}
<a href="/billing" class="text-sm text-emerald-700 font-bold">&larr; Back</a>
<div class="mt-2 mb-4 flex flex-wrap justify-between gap-3"><div><span class="font-mono text-xs font-bold bg-slate-100 px-2.5 py-1 rounded">{{ v.opd_no }}</span>
  <h2 class="text-2xl font-black mt-1">{{ v.full_name }}</h2><p class="text-sm text-slate-500">{{ v.phone or 'no phone' }} &middot; card {{ v.card_no or '-' }}</p></div>
  <div class="text-right"><span class="text-xs font-black uppercase px-3 py-1 rounded-full {% if bill.payer == 'sha' %}bg-purple-100 text-purple-800{% else %}bg-amber-100 text-amber-800{% endif %}">{{ bill.payer }}</span>
    <p class="mt-2 text-xs font-bold uppercase text-slate-500">Status: {{ bill.status }}</p></div></div>
{% if clinical_summary %}
<div class="bg-slate-50 rounded-2xl border p-4 mb-6 text-xs space-y-1.5">
  <div class="font-bold uppercase text-slate-500">Clinical Care Summary (For Billing Verification)</div>
  {% if clinical_summary.adm %}<div><b>Inpatient Admission:</b> {{ clinical_summary.adm.ward_name }} / Bed {{ clinical_summary.adm.bed_code }} ({{ clinical_summary.adm.status | upper }}, admitted {{ clinical_summary.adm.admitted_at[:16] }})</div>{% endif %}
  {% if clinical_summary.cons %}<div><b>Clinician:</b> {{ clinical_summary.cons.doctor_name or '-' }} &middot; <b>Complaint:</b> {{ clinical_summary.cons.complaint or '-' }}</div>{% endif %}
  {% if clinical_summary.dx %}<div><b>Diagnosis:</b> {% for d in clinical_summary.dx %}{{ d.name }}{% if d.icd11_code %} [{{ d.icd11_code }}]{% endif %}{% if not loop.last %}, {% endif %}{% endfor %}</div>{% endif %}
  {% if clinical_summary.labs %}<div><b>Lab Tests:</b> {% for l in clinical_summary.labs %}{{ l.name }} ({{ l.result_text or l.status }}){% if not loop.last %}, {% endif %}{% endfor %}</div>{% endif %}
  {% if clinical_summary.imaging %}<div><b>Imaging Studies:</b> {% for im in clinical_summary.imaging %}{{ im.name }} [{{ im.modality }}] ({{ im.impression or im.status }}){% if not loop.last %}, {% endif %}{% endfor %}</div>{% endif %}
  {% if clinical_summary.procs or clinical_summary.nurse %}<div><b>Procedures / Nurse Care:</b> {% for p in clinical_summary.procs %}{{ p.name }} x{{ p.qty }} [{{ p.status }}]{% if not loop.last %}, {% endif %}{% endfor %}{% if clinical_summary.procs and clinical_summary.nurse %}; {% endif %}{% for n in clinical_summary.nurse %}{{ n.service_name or n.detail or n.record_type }} x{{ n.qty or 1 }}{% if not loop.last %}, {% endif %}{% endfor %}</div>{% endif %}
  {% if clinical_summary.rx %}<div><b>Prescriptions:</b> {% for r in clinical_summary.rx %}{{ r.name }} {{ r.strength or '' }} x{{ r.qty }}{% if r.given_in_clinic %} (clinic){% endif %}{% if not loop.last %}, {% endif %}{% endfor %}</div>{% endif %}
</div>
{% endif %}
<div class="bg-white rounded-2xl shadow border p-6 mb-6">
  <table class="w-full text-sm"><thead><tr class="text-left text-xs uppercase text-slate-500 border-b"><th class="py-2">Item</th><th>Qty</th><th class="text-right">Price</th><th class="text-right">Amount</th><th></th></tr></thead><tbody>
  {% for i in items %}<tr class="border-b"><td class="py-2">{{ i.description }}{% if i.unit_price == 0 and i.item_type == 'service' %} <span class="text-[10px] bg-amber-100 text-amber-800 px-1.5 py-0.5 rounded font-bold">PRICE NOT SET</span>{% endif %}</td><td>{{ i.qty | money }}</td><td class="text-right">{{ i.unit_price | money }}</td><td class="text-right font-semibold">{{ i.amount | money }}</td>
    <td class="text-right">{% if bill.status == 'open' %}<form method="POST" action="/billing/visit/{{ v.id }}/remove/{{ i.id }}" class="inline"><button class="text-xs text-red-600 font-bold">Remove</button></form>
      <details class="inline-block text-left ml-2"><summary class="text-xs text-slate-600 font-bold cursor-pointer">Price</summary>
        <form method="POST" action="/billing/visit/{{ v.id }}/price/{{ i.id }}" class="flex gap-1 mt-1"><input name="unit_price" type="number" step="0.5" min="0" value="{{ i.unit_price }}" class="w-20 h-9 px-2 rounded border"><input name="reason" required placeholder="Why" class="w-28 h-9 px-2 rounded border text-xs"><button class="px-2 bg-slate-800 text-white text-xs font-bold rounded">Save</button></form></details>{% endif %}</td></tr>
  {% else %}<tr><td colspan="5" class="py-4 text-center text-slate-400">No items.</td></tr>{% endfor %}</tbody>
  <tfoot><tr><td colspan="3" class="pt-3 text-right font-bold">Total ({{ fac.currency_code }})</td><td class="pt-3 text-right text-lg font-black">{{ bill.total | money }}</td><td></td></tr>
  {% if paid %}<tr><td colspan="3" class="text-right">Paid (valid receipts)</td><td class="text-right">{{ paid | money }}</td><td></td></tr><tr><td colspan="3" class="text-right font-bold">Balance</td><td class="text-right font-bold">{{ balance | money }}</td><td></td></tr>{% endif %}</tfoot></table>
  {% if bill.status == 'open' %}<div class="mt-4 grid md:grid-cols-2 gap-4">
    <form method="POST" action="/billing/visit/{{ v.id }}/service" class="flex gap-2"><select name="service_id" class="flex-1 h-11 px-2 rounded-lg border text-sm">{% for s in services %}<option value="{{ s.id }}">{{ s.name }} ({{ s.price | money }})</option>{% endfor %}</select><input name="qty" type="number" step="0.5" value="1" min="0.5" class="w-20 h-11 px-2 rounded-lg border"><button class="px-3 bg-slate-800 text-white text-sm font-bold rounded-lg">Add</button></form>
    <form method="POST" action="/billing/visit/{{ v.id }}/other" class="flex gap-2"><input name="description" placeholder="Other charge" class="flex-1 h-11 px-2 rounded-lg border text-sm"><input name="amount" type="number" step="0.5" min="1" placeholder="{{ fac.currency_code }}" class="w-24 h-11 px-2 rounded-lg border"><button class="px-3 bg-slate-800 text-white text-sm font-bold rounded-lg">Add</button></form>
  </div><form method="POST" action="/billing/visit/{{ v.id }}/rebuild" class="mt-2"><button class="text-xs text-slate-500 underline">Rebuild from clinical records</button></form>{% endif %}
</div>
{% if receipts %}<div class="mb-6 bg-white rounded-2xl border p-4 text-sm"><b>Receipts:</b> {% for r in receipts %}<a class="underline ml-2 {% if r.status == 'voided' %}line-through text-red-600{% else %}text-emerald-700{% endif %}" href="/billing/receipt/{{ r.receipt_no }}">#{{ r.receipt_no }} ({{ r.amount | money }}, {{ r.method }}{% if r.status == 'voided' %} VOIDED{% endif %})</a>{% endfor %}</div>{% endif %}
{% if bill.payer == 'sha' and bill.status == 'open' %}
<form method="POST" action="/billing/visit/{{ v.id }}/sha"><button class="w-full h-14 bg-purple-600 hover:bg-purple-700 text-white font-bold text-lg rounded-xl">Record as billed to SHA and send on &rarr;</button></form>
{% elif bill.payer == 'cash' and bill.status in ('open', 'owing') %}
<form method="POST" action="/billing/visit/{{ v.id }}/pay" class="bg-white rounded-2xl shadow border p-6 space-y-3 mb-4"><h3 class="text-lg font-black">Receive payment</h3>
  <div class="grid md:grid-cols-5 gap-3">
    <select name="method" class="h-12 px-3 rounded-xl border">{% for mth in methods %}<option value="{{ mth }}">{{ mth }}</option>{% endfor %}</select>
    <input name="amount" type="number" step="0.5" min="1" value="{{ balance }}" class="h-12 px-3 rounded-xl border">
    <input name="mpesa_ref" placeholder="M-Pesa reference" class="h-12 px-3 rounded-xl border">
    <input name="cheque_no" placeholder="Cheque number" class="h-12 px-3 rounded-xl border">
    <input name="etims_ref" placeholder="eTIMS ref (optional)" class="h-12 px-3 rounded-xl border font-mono text-sm">
    {% if receipt_mode == 'manual' %}<input name="manual_receipt_no" type="number" required placeholder="Number from paper receipt book" class="md:col-span-5 h-12 px-3 rounded-xl border">{% endif %}</div>
  <button class="w-full h-14 bg-emerald-600 hover:bg-emerald-700 text-white font-bold text-lg rounded-xl">Receive payment and print receipt</button></form>
<form method="POST" action="/billing/visit/{{ v.id }}/release"><button class="w-full h-12 bg-white border-2 border-amber-400 text-amber-800 font-bold rounded-xl">Release to pharmacy without full payment (balance stays owing)</button></form>
{% endif %}{% endblock %}""",

"receipt.html": """{% extends "base.html" %}{% block content %}
<div class="max-w-xl mx-auto bg-white border-2 border-blue-700 rounded-xl p-6 text-blue-900 relative">
  {% if r.status == 'voided' %}<div class="mb-3 p-2 bg-red-100 border border-red-400 text-red-800 text-xs font-black rounded text-center">VOIDED RECEIPT &mdash; {{ r.void_reason }} ({{ r.voided_by_name or '' }} {{ r.voided_at }})</div>{% endif %}
  <div class="text-center border-b-2 border-blue-700 pb-2 mb-3">
    <h2 class="text-xl font-black uppercase">{{ fac.facility_name }}</h2>
    <p class="text-xs">OFFICIAL RECEIPT &middot; {{ fac.hours_label }}{% if fac.mfl_code %} &middot; MFL {{ fac.mfl_code }}{% endif %}</p>
    {% if fac.facility_address or fac.facility_phone %}<p class="text-[11px]">{{ fac.facility_address }} {{ fac.facility_phone }}</p>{% endif %}
  </div>
  <div class="flex justify-between text-sm mb-3"><span>R/No. <b class="text-red-600 text-lg">{{ r.receipt_no }}</b></span><span>Date: {{ r.paid_at[:10] }}</span></div>
  <p class="text-sm mb-2">Received from: <b>{{ r.received_from }}</b></p>
  <p class="text-sm mb-2">The sum of: <b>{{ r.amount_in_words }}</b></p>
  <p class="text-sm mb-2">Being payment of: <b>{{ r.being_payment_of or '' }}</b></p>
  <p class="text-sm mb-2">Card No.: {{ r.card_no or '' }}</p>
  <p class="text-sm mb-2">Method: <b>{{ r.method | upper }}</b>{% if r.mpesa_ref %} &middot; ref {{ r.mpesa_ref }}{% endif %}{% if r.cheque_no %} &middot; cheque {{ r.cheque_no }}{% endif %}{% if r.etims_ref %} &middot; eTIMS {{ r.etims_ref }}{% endif %}</p>
  {% if r.next_checkup_date %}<p class="text-sm mb-2">Next visit: <b>{{ r.next_checkup_date }}</b></p>{% endif %}
  <div class="flex justify-between items-end mt-4"><p class="text-lg">{{ fac.currency_code }} <b>{{ r.amount | money }}</b></p><p class="text-xs">Received by {{ r.cashier or '' }}<br>For: {{ fac.facility_name }}</p></div>
</div>
<div class="max-w-xl mx-auto mt-4 flex flex-wrap gap-3 print:hidden">
  <button onclick="window.print()" class="px-6 py-3 bg-emerald-600 text-white font-bold rounded-xl">Print</button>
  <a href="/billing/visit/{{ r.visit_id }}" class="px-6 py-3 bg-white border font-bold rounded-xl">Back to bill</a>
</div>
{% if r.status == 'valid' %}
<form method="POST" action="/billing/receipt/{{ r.receipt_no }}/void" class="max-w-xl mx-auto mt-6 bg-red-50 border border-red-200 rounded-xl p-4 flex flex-wrap gap-2 print:hidden">
  <input name="reason" required minlength="4" placeholder="Reason to void receipt (audited, never deleted)" class="flex-1 min-w-[12rem] h-10 px-3 rounded-lg border text-sm">
  <button class="px-4 h-10 bg-red-600 text-white text-xs font-bold rounded-lg">Void receipt</button>
</form>
{% endif %}{% endblock %}""",

"unpaid.html": """{% extends "base.html" %}{% block content %}
<div class="mb-6 flex justify-between items-center"><h2 class="text-2xl font-black">Unpaid bills</h2><div class="bg-amber-100 text-amber-800 font-bold px-4 py-2 rounded-xl text-sm">Owed: {{ fac.currency_code }} {{ total_owed | money }}</div></div>
{% if not rows %}<div class="bg-white rounded-2xl p-12 text-center shadow border"><p class="text-lg font-bold text-slate-600">No unpaid bills.</p></div>
{% else %}<div class="space-y-3">{% for r in rows %}<a href="/billing/visit/{{ r.visit_id }}" class="flex justify-between items-center bg-white rounded-2xl shadow border p-5 hover:bg-slate-50">
  <div><b>{{ r.full_name }}</b> <span class="text-xs text-slate-400">{{ r.opd_no }} &middot; {{ r.phone or 'no phone' }} &middot; {{ r.created_at[:10] }}</span></div>
  <span class="font-black">{{ (r.total - r.paid) | money }}</span></a>{% endfor %}</div>{% endif %}{% endblock %}""",

"daily.html": """{% extends "base.html" %}{% block content %}
<div class="mb-6 flex flex-wrap justify-between items-center gap-3"><h2 class="text-2xl font-black">Daily summary: {{ day }}</h2>
  <form method="GET" class="flex gap-2"><input type="date" name="day" value="{{ day }}" class="h-11 px-3 rounded-xl border"><button class="px-4 bg-slate-800 text-white font-bold rounded-xl">Show</button></form></div>
<div class="grid md:grid-cols-3 gap-4 mb-6">
  <div class="bg-white rounded-2xl border p-5"><p class="text-xs uppercase text-slate-500">Collected today</p><p class="text-3xl font-black text-emerald-700">{{ grand | money }}</p>
    {% for b in by_method %}<p class="text-sm">{{ b.method }}: {{ b.total | money }} ({{ b.n }})</p>{% endfor %}</div>
  <div class="bg-white rounded-2xl border p-5"><p class="text-xs uppercase text-slate-500">Billed to SHA (pending)</p><p class="text-3xl font-black text-purple-700">{{ sha.total | money }}</p><p class="text-sm">{{ sha.n }} bills</p></div>
  <div class="bg-white rounded-2xl border p-5"><p class="text-xs uppercase text-slate-500">Owing from today</p><p class="text-3xl font-black text-amber-700">{{ owing.total | money }}</p><p class="text-sm">{{ owing.n }} bills</p></div>
</div>
<div class="bg-white rounded-2xl border p-5"><h3 class="font-bold mb-2">Receipts</h3>
  {% for r in receipts %}<div class="flex justify-between text-sm py-1 border-b last:border-0 {% if r.status == 'voided' %}line-through text-red-500{% endif %}"><span>#{{ r.receipt_no }} {{ r.received_from }}{% if r.status == 'voided' %} (VOIDED: {{ r.void_reason }}){% endif %}</span><span>{{ r.amount | money }} {{ r.method }}{% if r.mpesa_ref %} {{ r.mpesa_ref }}{% endif %}</span></div>
  {% else %}<p class="text-sm text-slate-400">No receipts on this day.</p>{% endfor %}</div>{% endblock %}""",

"prices.html": """{% extends "base.html" %}{% block content %}
<h2 class="text-2xl font-black mb-1">Prices</h2><p class="text-sm text-slate-500 mb-6">Every change is logged with who made it and when.</p>
{% macro rows(items, kind, col) %}{% for i in items %}<form method="POST" action="/prices/update" class="flex flex-wrap items-center gap-2 py-2 border-b last:border-0">
  <input type="hidden" name="item_type" value="{{ kind }}"><input type="hidden" name="item_id" value="{{ i.id }}">
  <span class="flex-1 min-w-[10rem] text-sm font-semibold">{{ i.name }}{% if i.strength %} {{ i.strength }}{% endif %}</span>
  <input type="number" step="0.5" min="0" name="price" value="{{ i[col] }}" class="w-28 h-10 px-2 rounded-lg border">
  {% if kind == 'drug' %}<label class="text-xs flex items-center gap-1"><input type="checkbox" name="is_free" value="1" {% if i.is_free %}checked{% endif %}> free</label>{% endif %}
  <button class="h-10 px-4 bg-slate-800 text-white text-sm font-bold rounded-lg">Save</button></form>{% endfor %}{% endmacro %}
<div class="bg-white rounded-2xl border p-5 mb-6"><h3 class="font-black mb-2">Services and fees</h3>{{ rows(services, 'service', 'price') }}
  <form method="POST" action="/prices/service" class="mt-4 grid md:grid-cols-4 gap-2"><input name="name" required placeholder="New service name" class="md:col-span-2 h-11 px-3 rounded-lg border">
    <select name="category" class="h-11 px-2 rounded-lg border"><option>procedure</option><option>consumable</option><option>outpatient</option><option>inpatient</option><option>other</option></select>
    <input name="price" type="number" step="0.5" min="0" value="0" class="h-11 px-2 rounded-lg border"><button class="md:col-span-4 h-11 bg-emerald-600 text-white font-bold rounded-lg">Add service</button></form></div>
<div class="bg-white rounded-2xl border p-5 mb-6"><h3 class="font-black mb-2">Lab tests</h3>{{ rows(tests, 'lab_test', 'price') }}</div>
<div class="bg-white rounded-2xl border p-5 mb-6"><h3 class="font-black mb-2">Radiology &amp; Imaging studies</h3>{{ rows(studies, 'imaging_study', 'price') }}</div>
<div class="bg-white rounded-2xl border p-5"><h3 class="font-black mb-2">Drugs (price per unit)</h3>{{ rows(drugs, 'drug', 'price_per_unit') }}</div>{% endblock %}""",
}

m.env.filters["money"] = money
m.NAV.extend([
    ("nurse", "/nurse", "Procedures"),
    ("finance", "/billing", "3. Billing"),
    ("finance", "/billing/unpaid", "Unpaid"),
    ("finance", "/billing/daily", "Daily summary"),
    ("finance", "/prices", "Prices"),
    ("owner", "/prices", "Prices"),
])
