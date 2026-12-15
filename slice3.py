"""
Slice 3: Reception (day/night + ODPC consent + NUPI/SHA + duplicate merge), triage routing,
lab, pharmacy (including standalone/external-billing walk-in Rx) and stock, observation,
handover, pending SHA checks, credits due, patient edit, activity log, and facility settings.
"""
import json
import sqlite3
import sys
from typing import List, Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

m = sys.modules.get("main") or sys.modules["__main__"]
import core_db as cdb  # noqa: E402
import dha_sync as ds  # noqa: E402
import slice2 as s2  # noqa: E402

get_db, require, render, go, flash, move, audit = m.get_db, m.require, m.render, m.go, m.flash, m.move, m.audit
NOW, TODAY = m.NOW, m.TODAY
router = APIRouter()

PURPOSES = [
    ("consultation", "See a doctor"),
    ("checkup", "Check-up (BP / sugar)"),
    ("nurse_only", "Nurse only (injection / dressing)"),
]
DISPENSERS = ("pharmacy", "nurse", "doctor")
RESULT_WORDS = ("Positive", "Negative", "Inconclusive")


def start_station(user, con=None):
    """Skip finance_eligibility at night or when the SHA module is switched off."""
    if user["role"] == "nurse" or "sha" not in m.ENABLED:
        return "triage"
    return "finance_eligibility"


def active_courses(con, patient_ids):
    if not patient_ids:
        return {}
    marks = ",".join("?" * len(patient_ids))
    rows = con.execute(
        f"""SELECT pr.id, v.patient_id, d.name, d.strength, pr.doses_total, pr.doses_given, pr.frequency,
                   (SELECT COUNT(*) FROM nurse_records nr WHERE nr.prescription_id = pr.id
                    AND date(nr.done_at) = {TODAY}) AS today_n
            FROM prescriptions pr JOIN visits v ON v.id = pr.visit_id JOIN drugs d ON d.id = pr.drug_id
            JOIN bills b ON b.visit_id = v.id
            WHERE pr.given_in_clinic=1 AND pr.status='pending' AND pr.doses_given > 0
              AND pr.doses_given < pr.doses_total AND b.status IN ('paid','sha_pending','sha_paid','external_cleared')
              AND v.patient_id IN ({marks})""",
        list(patient_ids),
    ).fetchall()
    out = {}
    for r in rows:
        r = dict(r)
        r["can_give"] = r["today_n"] < (s2.FREQ_PER_DAY.get(r["frequency"]) or 1)
        out.setdefault(r["patient_id"], []).append(r)
    return out


# ------------------------------------------------------------------ Reception
@router.get("/reception", response_class=HTMLResponse)
def reception_page(request: Request, user=Depends(require("reception", "nurse")), con: sqlite3.Connection = Depends(get_db)):
    fac = m.get_facility_settings(con)
    prefix = fac.get("opd_prefix") or "OPD"
    row = con.execute("SELECT value FROM settings WHERE key='next_opd_no'").fetchone()
    today = con.execute(
        f"""SELECT v.id, v.current_station, v.payer, v.purpose, v.created_at, p.full_name, p.opd_no
            FROM visits v JOIN patients p ON p.id = v.patient_id
            WHERE v.visit_date = {TODAY} ORDER BY v.id DESC LIMIT 40"""
    ).fetchall()
    return render(
        request, "reception.html", user,
        next_opd=f"{prefix}{row['value']}" if row else "?",
        today=today, referred_from=m.REFERRED_FROM, purposes=PURPOSES,
        night=user["role"] == "nurse",
    )


@router.post("/reception/register")
def reception_register(
    request: Request,
    full_name: str = Form(""), is_unknown: Optional[str] = Form(None), age_years: Optional[int] = Form(None),
    sex: Optional[str] = Form(None), payer: str = Form("cash"), purpose: str = Form("consultation"),
    referred_from: str = Form("none"), id_number: str = Form(""), sha_number: str = Form(""),
    nupi: str = Form(""), phone: str = Form(""), village_landmark: str = Form(""), county_subcounty: str = Form(""),
    reason: str = Form(""), allergies: str = Form(""), hie_consent: Optional[str] = Form(None),
    brought_by_name: str = Form(""), brought_by_phone: str = Form(""), brought_by_relation: str = Form(""),
    confirm_duplicate: Optional[str] = Form(None),
    user=Depends(require("reception", "nurse")), con: sqlite3.Connection = Depends(get_db),
):
    unknown = bool(is_unknown)
    full_name = full_name.strip()
    if "sha" not in m.ENABLED and payer == "sha":
        payer = "cash"
    if payer not in ("sha", "cash") or purpose not in dict(PURPOSES) or referred_from not in dict(m.REFERRED_FROM) or (sex and sex not in ("M", "F")):
        flash(request, "Please check the form and try again.", "err")
        return go("/reception")
    if not unknown and (not full_name or age_years is None or not sex):
        flash(request, "Name, age and sex are required (or tick 'Unknown patient').", "err")
        return go("/reception")
    if age_years is not None and not 0 <= age_years <= 120:
        flash(request, "Age must be between 0 and 120.", "err")
        return go("/reception")
    if unknown and not full_name:
        stamp = con.execute("SELECT strftime('%d %b %H:%M','now','localtime')").fetchone()[0]
        full_name = f"Unknown patient {stamp}"
    if not unknown and not confirm_duplicate:
        dups = find_duplicates(con, id_number.strip(), phone.strip(), sha_number.strip())
        if dups:
            form = {
                "full_name": full_name, "age_years": age_years, "sex": sex, "payer": payer, "purpose": purpose,
                "referred_from": referred_from, "id_number": id_number, "sha_number": sha_number, "nupi": nupi,
                "phone": phone, "village_landmark": village_landmark, "county_subcounty": county_subcounty,
                "reason": reason, "allergies": allergies, "hie_consent": "1" if hie_consent else "",
                "brought_by_name": brought_by_name, "brought_by_phone": brought_by_phone,
                "brought_by_relation": brought_by_relation,
            }
            form = {k: ("" if v is None else v) for k, v in form.items()}
            return render(request, "duplicate.html", user, dups=dups, form=form)

    station = start_station(user, con)
    fac = m.get_facility_settings(con)
    prefix = fac.get("opd_prefix") or "OPD"
    id_enc, id_hash, sha_enc, sha_hash = cdb.store_patient_pii(id_number, sha_number)
    consent_flag = 1 if hie_consent else 0

    try:
        con.execute("BEGIN IMMEDIATE")
        n = int(con.execute("SELECT value FROM settings WHERE key='next_opd_no'").fetchone()[0])
        opd_no = f"{prefix}{n}"
        con.execute("UPDATE settings SET value=? WHERE key='next_opd_no'", (str(n + 1),))
        pid = con.execute(
            f"""INSERT INTO patients(opd_no, full_name, age_years, sex, county_subcounty, village_landmark, phone,
                id_number, id_number_hash, sha_number, sha_number_hash, nupi, allergies, hie_consent, hie_consent_at,
                is_unknown, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,CASE WHEN ?=1 THEN {NOW} ELSE NULL END,?,{NOW})""",
            (opd_no, full_name, age_years, sex, county_subcounty.strip() or None, village_landmark.strip() or None,
             phone.strip() or None, id_enc, id_hash, sha_enc, sha_hash, nupi.strip() or None,
             allergies.strip() or None, consent_flag, consent_flag, 1 if unknown else 0),
        ).lastrowid
        vid = con.execute(
            f"""INSERT INTO visits(patient_id, visit_date, visit_type, purpose, referred_from, reason, payer,
                brought_by_name, brought_by_phone, brought_by_relation, current_station, created_by, created_at)
                VALUES (?,{TODAY},'new',?,?,?,?,?,?,?,?,?,{NOW})""",
            (pid, purpose, referred_from, reason.strip() or None, payer, brought_by_name.strip() or None,
             brought_by_phone.strip() or None, brought_by_relation.strip() or None, station, user["id"]),
        ).lastrowid
        move(con, vid, None, station, user["id"],
             "Registered at reception" if station == "finance_eligibility" else "Registered -> Triage")
        audit(con, user["id"], "register_patient", "patients", pid, category="clinical_edit", ip=m.client_ip(request))
        con.commit()
    except sqlite3.Error:
        con.rollback()
        flash(request, "Could not save. Please try again.", "err")
        return go("/reception")
    flash(request, f"Registered {full_name} as {opd_no}." + (" Sent to Finance." if station == "finance_eligibility" else " Sent to Triage."))
    return go("/reception")


@router.get("/reception/search", response_class=HTMLResponse)
def reception_search(request: Request, q: str = "", user=Depends(require("reception", "nurse")), con: sqlite3.Connection = Depends(get_db)):
    q = q.strip()
    patients, courses = [], {}
    if len(q) >= 2:
        term = f"%{q}%"
        qhash = cdb.cu.blind_index(q)
        rows = con.execute(
            """SELECT id, opd_no, full_name, age_years, sex, phone, id_number, sha_number, nupi, from_old_file
               FROM patients
               WHERE merged_into_patient_id IS NULL
                 AND (full_name LIKE ? OR phone LIKE ? OR id_number LIKE ? OR id_number_hash = ?
                      OR sha_number_hash = ? OR opd_no LIKE ? OR nupi LIKE ?)
               ORDER BY id DESC LIMIT 10""",
            (term, term, term, qhash, qhash, term, term),
        ).fetchall()
        patients = [cdb.read_patient_pii(r) for r in rows]
        courses = active_courses(con, [p["id"] for p in patients])
    return render(request, "search_results.html", user, patients=patients, courses=courses, purposes=PURPOSES, short=len(q) < 2)


def find_duplicates(con, id_number, phone, sha_number=""):
    found = {}
    if id_number:
        ih = cdb.cu.blind_index(id_number)
        for r in con.execute(
            "SELECT id, opd_no, full_name, age_years, sex, phone, id_number FROM patients"
            " WHERE merged_into_patient_id IS NULL AND (id_number=? OR id_number_hash=?) LIMIT 5",
            (id_number, ih),
        ):
            found[r["id"]] = dict(cdb.read_patient_pii(r), why="same ID number")
    if sha_number:
        sh = cdb.cu.blind_index(sha_number)
        for r in con.execute(
            "SELECT id, opd_no, full_name, age_years, sex, phone, id_number FROM patients"
            " WHERE merged_into_patient_id IS NULL AND sha_number_hash=? LIMIT 5",
            (sh,),
        ):
            found[r["id"]] = dict(cdb.read_patient_pii(r), why=(found[r["id"]]["why"] + " and SHA no.") if r["id"] in found else "same SHA number")
    if phone:
        for r in con.execute(
            "SELECT id, opd_no, full_name, age_years, sex, phone, id_number FROM patients"
            " WHERE merged_into_patient_id IS NULL AND phone=? LIMIT 5",
            (phone,),
        ):
            found[r["id"]] = dict(cdb.read_patient_pii(r), why=(found[r["id"]]["why"] + " and phone") if r["id"] in found else "same phone number")
    return list(found.values())


def _open_visit(con, patient_id):
    return con.execute("SELECT id FROM visits WHERE patient_id=? AND current_station != 'done'", (patient_id,)).fetchone()


@router.post("/reception/revisit/{patient_id}")
def reception_revisit(
    request: Request, patient_id: int, payer: str = Form("cash"), purpose: str = Form("consultation"),
    reason: str = Form(""), user=Depends(require("reception", "nurse")), con: sqlite3.Connection = Depends(get_db),
):
    if "sha" not in m.ENABLED and payer == "sha":
        payer = "cash"
    if payer not in ("sha", "cash") or purpose not in dict(PURPOSES):
        flash(request, "Please check the form and try again.", "err")
        return go("/reception")
    p = con.execute("SELECT full_name, merged_into_patient_id FROM patients WHERE id=?", (patient_id,)).fetchone()
    if not p or p["merged_into_patient_id"]:
        raise HTTPException(status_code=404, detail="Patient not found or already merged.")
    if _open_visit(con, patient_id):
        flash(request, f"{p['full_name']} already has a visit in progress.", "err")
        return go("/reception")
    station = start_station(user, con)
    vid = con.execute(
        f"""INSERT INTO visits(patient_id, visit_date, visit_type, purpose, reason, payer, current_station, created_by, created_at)
            VALUES (?,{TODAY},'revisit',?,?,?,?,?,{NOW})""",
        (patient_id, purpose, reason.strip() or None, payer, station, user["id"]),
    ).lastrowid
    move(con, vid, None, station, user["id"], "Revisit registered")
    audit(con, user["id"], "create_visit", "visits", vid, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Visit started for {p['full_name']}.")
    return go("/reception")


@router.post("/reception/course/{rx_id}")
def course_start(request: Request, rx_id: int, user=Depends(require("reception", "nurse")), con: sqlite3.Connection = Depends(get_db)):
    rx = con.execute(
        """SELECT pr.id, pr.doses_total, pr.doses_given, v.patient_id, v.payer, d.name AS drug_name,
                  p.full_name FROM prescriptions pr JOIN visits v ON v.id = pr.visit_id
           JOIN drugs d ON d.id = pr.drug_id JOIN patients p ON p.id = v.patient_id
           WHERE pr.id=? AND pr.given_in_clinic=1""",
        (rx_id,),
    ).fetchone()
    if not rx:
        raise HTTPException(status_code=404, detail="Course not found.")
    course = next((c for c in active_courses(con, [rx["patient_id"]]).get(rx["patient_id"], []) if c["id"] == rx_id), None)
    if not course:
        flash(request, "That course is finished, or has not been paid for.", "err")
        return go("/reception")
    if not course["can_give"]:
        flash(request, "Today's dose for this course has already been given.", "err")
        return go("/reception")
    if _open_visit(con, rx["patient_id"]):
        flash(request, f"{rx['full_name']} already has a visit in progress.", "err")
        return go("/reception")
    vid = con.execute(
        f"""INSERT INTO visits(patient_id, visit_date, visit_type, purpose, reason, payer, current_station, created_by, created_at)
            VALUES (?,{TODAY},'revisit','course_dose',?,?,'nurse',?,{NOW})""",
        (rx["patient_id"], f"Course dose {rx['doses_given'] + 1} of {rx['doses_total']}: {rx['drug_name']}", rx["payer"], user["id"]),
    ).lastrowid
    move(con, vid, None, "nurse", user["id"], "Course dose visit (already paid)")
    audit(con, user["id"], "course_visit", "visits", vid, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"{rx['full_name']} sent to the nurse for dose {rx['doses_given'] + 1} of {rx['doses_total']}.")
    return go("/reception")


# ------------------------------------------------------------------ Patient Merge & Edit
@router.get("/reception/patient/{patient_id}/edit", response_class=HTMLResponse)
def patient_edit_page(request: Request, patient_id: int, user=Depends(require("reception", "nurse")), con: sqlite3.Connection = Depends(get_db)):
    row = con.execute("SELECT * FROM patients WHERE id=?", (patient_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Patient not found.")
    p = cdb.read_patient_pii(row)
    others = con.execute(
        "SELECT id, opd_no, full_name, phone FROM patients WHERE id != ? AND merged_into_patient_id IS NULL ORDER BY id DESC LIMIT 50",
        (patient_id,),
    ).fetchall()
    return render(request, "patient_edit.html", user, p=p, others=others)


EDIT_FIELDS = ("full_name", "age_years", "sex", "id_number", "sha_number", "nupi", "phone", "village_landmark", "county_subcounty", "allergies", "hie_consent")


@router.post("/reception/patient/{patient_id}/edit")
def patient_edit_save(
    request: Request, patient_id: int, full_name: str = Form(...), age_years: Optional[int] = Form(None),
    sex: Optional[str] = Form(None), id_number: str = Form(""), sha_number: str = Form(""), nupi: str = Form(""),
    phone: str = Form(""), village_landmark: str = Form(""), county_subcounty: str = Form(""),
    allergies: str = Form(""), hie_consent: Optional[str] = Form(None),
    user=Depends(require("reception", "nurse")), con: sqlite3.Connection = Depends(get_db),
):
    row = con.execute("SELECT * FROM patients WHERE id=?", (patient_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Patient not found.")
    p = cdb.read_patient_pii(row)
    full_name = full_name.strip()
    if not full_name or (age_years is not None and not 0 <= age_years <= 120) or (sex and sex not in ("M", "F")):
        flash(request, "Name is required, age must be 0 to 120, and sex M or F.", "err")
        return go(f"/reception/patient/{patient_id}/edit")
    new = {
        "full_name": full_name, "age_years": age_years, "sex": sex or None,
        "id_number": id_number.strip() or None, "sha_number": sha_number.strip() or None,
        "nupi": nupi.strip() or None, "phone": phone.strip() or None,
        "village_landmark": village_landmark.strip() or None,
        "county_subcounty": county_subcounty.strip() or None, "allergies": allergies.strip() or None,
        "hie_consent": 1 if hie_consent else 0,
    }
    old = {k: p.get(k) for k in EDIT_FIELDS}
    changed = [k for k in EDIT_FIELDS if old[k] != new[k]]
    if not changed:
        flash(request, "Nothing was changed.")
        return go("/reception")

    id_enc, id_hash, sha_enc, sha_hash = cdb.store_patient_pii(id_number, sha_number)
    con.execute(
        f"""UPDATE patients SET full_name=?, age_years=?, sex=?, id_number=?, id_number_hash=?,
            sha_number=?, sha_number_hash=?, nupi=?, phone=?, village_landmark=?, county_subcounty=?,
            allergies=?, hie_consent=?,
            hie_consent_at=CASE WHEN ?=1 AND hie_consent=0 THEN {NOW} ELSE hie_consent_at END,
            is_unknown=CASE WHEN is_unknown=1 AND ? NOT LIKE 'Unknown patient%' THEN 0 ELSE is_unknown END
            WHERE id=?""",
        (new["full_name"], new["age_years"], new["sex"], id_enc, id_hash, sha_enc, sha_hash,
         new["nupi"], new["phone"], new["village_landmark"], new["county_subcounty"],
         new["allergies"], new["hie_consent"], new["hie_consent"], new["full_name"], patient_id),
    )
    audit(con, user["id"], "edit_patient", "patients", patient_id,
          old=json.dumps({k: old[k] for k in changed}), new=json.dumps({k: new[k] for k in changed}),
          category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Details updated for {full_name}.")
    return go("/reception")


@router.post("/reception/patient/{patient_id}/merge")
def patient_merge(
    request: Request, patient_id: int, target_patient_id: int = Form(...),
    user=Depends(require("reception", "admin")), con: sqlite3.Connection = Depends(get_db),
):
    """Safely merge a duplicate patient profile into the surviving target profile (never deletes records)."""
    if patient_id == target_patient_id:
        flash(request, "Cannot merge a patient into themselves.", "err")
        return go(f"/reception/patient/{patient_id}/edit")
    src = con.execute("SELECT id, opd_no, full_name, merged_into_patient_id FROM patients WHERE id=?", (patient_id,)).fetchone()
    dst = con.execute("SELECT id, opd_no, full_name, merged_into_patient_id FROM patients WHERE id=?", (target_patient_id,)).fetchone()
    if not src or not dst or src["merged_into_patient_id"] or dst["merged_into_patient_id"]:
        flash(request, "Invalid source or target patient for merge.", "err")
        return go("/reception")
    con.execute("BEGIN IMMEDIATE")
    moved_visits = con.execute("UPDATE visits SET patient_id=? WHERE patient_id=?", (target_patient_id, patient_id)).rowcount
    con.execute("UPDATE patients SET merged_into_patient_id=? WHERE id=?", (target_patient_id, patient_id))
    audit(con, user["id"], "merge_patient", "patients", patient_id,
          old=f"{src['opd_no']} {src['full_name']}",
          new=f"merged into {dst['opd_no']} {dst['full_name']} ({moved_visits} visits)",
          category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Merged {src['opd_no']} into {dst['opd_no']} ({moved_visits} visits moved).")
    return go("/reception")


# ------------------------------------------------------------------ Triage
TRIAGE_GOTO = {
    "consultation": {"doctor", "observation"},
    "checkup": {"billing", "doctor", "lab", "observation"},
    "nurse_only": {"nurse", "doctor", "observation"},
}
GOTO_STATION = {"doctor": "doctor", "nurse": "nurse", "billing": "finance_billing", "lab": "lab", "observation": "observation"}
GOTO_LABEL = {"doctor": "the doctor", "nurse": "the nurse (procedures)", "billing": "billing", "lab": "the lab", "observation": "observation"}


@router.get("/triage", response_class=HTMLResponse)
def triage_page(request: Request, user=Depends(require("nurse")), con: sqlite3.Connection = Depends(get_db)):
    visits = con.execute(
        """SELECT v.id AS visit_id, v.payer, v.reason, v.purpose, p.id AS patient_id, p.opd_no, p.full_name,
                  p.age_years, p.sex, p.phone, p.allergies,
                  EXISTS(SELECT 1 FROM sha_checks s WHERE s.visit_id = v.id) AS checked
           FROM visits v JOIN patients p ON p.id = v.patient_id
           WHERE v.current_station = 'triage' ORDER BY v.id"""
    ).fetchall()
    last = {
        v["visit_id"]: con.execute(
            """SELECT vi.visit_date, vt.bp_sys, vt.bp_dia, vt.weight_kg, vt.temp_c FROM vitals vt
               JOIN visits vi ON vi.id = vt.visit_id WHERE vi.patient_id=? AND vi.id != ?
               ORDER BY vt.id DESC LIMIT 3""",
            (v["patient_id"], v["visit_id"]),
        ).fetchall()
        for v in visits
    }
    return render(
        request, "triage.html", user, visits=visits, last=last, tb_options=m.TB_OPTIONS,
        malaria_options=m.MALARIA_OPTIONS,
        lab_tests=con.execute("SELECT id, name FROM lab_tests WHERE active=1 ORDER BY name").fetchall(),
    )


@router.post("/triage/save/{visit_id}")
def triage_save(
    request: Request, visit_id: int, go_to: str = Form("doctor", alias="next"),
    weight_kg: Optional[float] = Form(None), height_cm: Optional[float] = Form(None),
    temp_c: Optional[float] = Form(None), bp_sys: Optional[int] = Form(None), bp_dia: Optional[int] = Form(None),
    pulse: Optional[int] = Form(None), visual_acuity_re: str = Form(""), visual_acuity_le: str = Form(""),
    tb_screening: str = Form("not_done"), malaria_status: str = Form(""), notes: str = Form(""),
    lab_test_ids: List[int] = Form([]), user=Depends(require("nurse")), con: sqlite3.Connection = Depends(get_db),
):
    v = con.execute("SELECT purpose FROM visits WHERE id=? AND current_station='triage'", (visit_id,)).fetchone()
    if not v:
        flash(request, "That patient has already been moved on.", "err")
        return go("/triage")
    purpose = v["purpose"]
    tests = [t for t in set(lab_test_ids) if con.execute("SELECT 1 FROM lab_tests WHERE id=? AND active=1", (t,)).fetchone()] if "lab" in m.ENABLED else []
    if tests and purpose == "checkup" and go_to == "billing":
        go_to = "lab"
    required = {"consultation": [weight_kg, height_cm, temp_c, bp_sys, bp_dia], "checkup": [bp_sys, bp_dia]}.get(purpose, [])
    ranges_ok = (
        (weight_kg is None or 0.3 <= weight_kg <= 300) and (height_cm is None or 30 <= height_cm <= 250)
        and (temp_c is None or 30 <= temp_c <= 45) and (bp_sys is None or 50 <= bp_sys <= 300)
        and (bp_dia is None or 30 <= bp_dia <= 200) and (pulse is None or 20 <= pulse <= 250)
    )
    if (
        go_to not in TRIAGE_GOTO.get(purpose, set()) or any(x is None for x in required) or not ranges_ok
        or tb_screening not in dict(m.TB_OPTIONS) or malaria_status not in dict(m.MALARIA_OPTIONS)
        or (go_to == "lab" and not tests)
    ):
        flash(request, "Please check the values and where the patient is going next.", "err")
        return go("/triage")

    fac = m.get_facility_settings(con)
    billing_off = ("billing" not in m.ENABLED) or (fac.get("billing_mode") == "external")
    station = GOTO_STATION[go_to]
    if go_to == "billing" and billing_off:
        station = "done"

    outcome = "treated" if go_to == "billing" else None
    moved = con.execute(
        f"""UPDATE visits SET current_station=?, outcome=COALESCE(?, outcome),
            care_setting=CASE WHEN ?='observation' THEN 'observation' ELSE care_setting END,
            closed_at=CASE WHEN ?='done' THEN {NOW} ELSE closed_at END
            WHERE id=? AND current_station='triage'""",
        (station, outcome, station, station, visit_id),
    ).rowcount
    if moved == 0:
        con.rollback()
        flash(request, "That patient has already been moved on.", "err")
        return go("/triage")
    if any(x is not None for x in (weight_kg, height_cm, temp_c, bp_sys, bp_dia, pulse)):
        bmi = round(weight_kg / ((height_cm / 100.0) ** 2), 1) if weight_kg and height_cm else None
        con.execute(
            f"""INSERT INTO vitals(visit_id, weight_kg, height_cm, bmi, temp_c, bp_sys, bp_dia, pulse, visual_acuity_re,
                visual_acuity_le, tb_screening, malaria_status, notes, taken_by, taken_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,{NOW})""",
            (visit_id, weight_kg, height_cm, bmi, temp_c, bp_sys, bp_dia, pulse, visual_acuity_re.strip() or None,
             visual_acuity_le.strip() or None, tb_screening, malaria_status or None, notes.strip() or None, user["id"]),
        )
    for t in tests:
        con.execute(f"INSERT INTO lab_requests(visit_id, test_id, requested_by, requested_at) VALUES (?,?,?,{NOW})", (visit_id, t, user["id"]))
    flags = []
    if m.temp_abnormal(temp_c):
        flags.append(f"abnormal temp {temp_c}")
    if m.bp_abnormal(bp_sys, bp_dia):
        flags.append(f"high BP {bp_sys}/{bp_dia}")
    move(con, visit_id, "triage", station, user["id"], "Vitals: " + (", ".join(flags) if flags else "normal or not taken") + f" -> {GOTO_LABEL[go_to]}")
    audit(con, user["id"], "triage", "visits", visit_id, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Saved. Patient sent to {GOTO_LABEL[go_to]}.")
    return go("/triage")


# ------------------------------------------------------------------ Doctor: Lab Requests & Procedure Orders
@router.post("/doctor/visit/{visit_id}/lab")
def doctor_lab_request(request: Request, visit_id: int, test_ids: List[int] = Form([]), user=Depends(require("doctor")), con: sqlite3.Connection = Depends(get_db)):
    if "lab" not in m.ENABLED:
        raise HTTPException(status_code=404, detail="Lab module disabled.")
    if not s2.visit_at(con, visit_id, "doctor"):
        return go("/doctor")
    added = 0
    for t in set(test_ids):
        if con.execute("SELECT 1 FROM lab_tests WHERE id=? AND active=1", (t,)).fetchone() and not con.execute(
            "SELECT 1 FROM lab_requests WHERE visit_id=? AND test_id=? AND status != 'cancelled'", (visit_id, t)
        ).fetchone():
            con.execute(f"INSERT INTO lab_requests(visit_id, test_id, requested_by, requested_at) VALUES (?,?,?,{NOW})", (visit_id, t, user["id"]))
            added += 1
    if added:
        audit(con, user["id"], "request_lab", "visits", visit_id, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"{added} test(s) requested." if added else "Choose at least one new test.", "ok" if added else "err")
    return go(f"/doctor/visit/{visit_id}")


@router.post("/doctor/visit/{visit_id}/lab/{req_id}/cancel")
def doctor_lab_cancel(request: Request, visit_id: int, req_id: int, user=Depends(require("doctor")), con: sqlite3.Connection = Depends(get_db)):
    if s2.visit_at(con, visit_id, "doctor"):
        con.execute("UPDATE lab_requests SET status='cancelled' WHERE id=? AND visit_id=? AND status='pending'", (req_id, visit_id))
        audit(con, user["id"], "cancel_lab", "lab_requests", req_id, category="clinical_edit", ip=m.client_ip(request))
        con.commit()
    return go(f"/doctor/visit/{visit_id}")


@router.post("/doctor/visit/{visit_id}/order")
def doctor_order(
    request: Request, visit_id: int, service_id: int = Form(...), qty: float = Form(1),
    note: str = Form(""), user=Depends(require("doctor")), con: sqlite3.Connection = Depends(get_db),
):
    if not s2.visit_at(con, visit_id, "doctor"):
        return go("/doctor")
    if not con.execute("SELECT 1 FROM services WHERE id=? AND active=1 AND category='procedure'", (service_id,)).fetchone() or not 0 < qty <= 100:
        flash(request, "Choose a procedure and a valid quantity.", "err")
        return go(f"/doctor/visit/{visit_id}")
    oid = con.execute(
        f"INSERT INTO procedure_orders(visit_id, service_id, qty, note, ordered_by, ordered_at) VALUES (?,?,?,?,?,{NOW})",
        (visit_id, service_id, qty, note.strip()[:120] or None, user["id"]),
    ).lastrowid
    audit(con, user["id"], "order_procedure", "procedure_orders", oid, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, "Ordered for the nurse.")
    return go(f"/doctor/visit/{visit_id}")


@router.post("/doctor/visit/{visit_id}/order/{order_id}/cancel")
def doctor_order_cancel(request: Request, visit_id: int, order_id: int, user=Depends(require("doctor")), con: sqlite3.Connection = Depends(get_db)):
    if s2.visit_at(con, visit_id, "doctor"):
        con.execute("UPDATE procedure_orders SET status='cancelled' WHERE id=? AND visit_id=? AND status='pending'", (order_id, visit_id))
        audit(con, user["id"], "cancel_order", "procedure_orders", order_id, category="clinical_edit", ip=m.client_ip(request))
        con.commit()
    return go(f"/doctor/visit/{visit_id}")


# ------------------------------------------------------------------ Observation & Handover
@router.get("/observation", response_class=HTMLResponse)
def observation_page(request: Request, user=Depends(require("nurse", "doctor")), con: sqlite3.Connection = Depends(get_db)):
    rows = con.execute(
        """SELECT v.id AS visit_id, v.reason, v.created_at, p.opd_no, p.full_name, p.age_years, p.sex, p.allergies
           FROM visits v JOIN patients p ON p.id = v.patient_id WHERE v.current_station='observation' ORDER BY v.id"""
    ).fetchall()
    notes = {
        r["visit_id"]: con.execute(
            """SELECT nr.detail, nr.done_at, u.name AS who FROM nurse_records nr LEFT JOIN users u ON u.id = nr.done_by
               WHERE nr.visit_id=? AND nr.record_type='observation' ORDER BY nr.id""",
            (r["visit_id"],),
        ).fetchall()
        for r in rows
    }
    return render(request, "observation.html", user, rows=rows, notes=notes)


@router.post("/observation/{visit_id}/note")
def observation_note(request: Request, visit_id: int, note: str = Form(...), user=Depends(require("nurse", "doctor")), con: sqlite3.Connection = Depends(get_db)):
    if con.execute("SELECT 1 FROM visits WHERE id=? AND current_station='observation'", (visit_id,)).fetchone() and note.strip():
        con.execute(
            f"INSERT INTO nurse_records(visit_id, record_type, detail, done_by, done_at) VALUES (?,'observation',?,?,{NOW})",
            (visit_id, note.strip()[:300], user["id"]),
        )
        audit(con, user["id"], "observation_note", "visits", visit_id, category="clinical_edit", ip=m.client_ip(request))
        con.commit()
        flash(request, "Note added.")
    return go("/observation")


@router.post("/observation/{visit_id}/review")
def observation_review(request: Request, visit_id: int, user=Depends(require("doctor")), con: sqlite3.Connection = Depends(get_db)):
    moved = con.execute("UPDATE visits SET current_station='doctor' WHERE id=? AND current_station='observation'", (visit_id,)).rowcount
    if moved:
        move(con, visit_id, "observation", "doctor", user["id"], "Doctor reviewing after observation")
        audit(con, user["id"], "review_observation", "visits", visit_id, category="clinical_edit", ip=m.client_ip(request))
        con.commit()
        return go(f"/doctor/visit/{visit_id}")
    flash(request, "That patient is no longer in observation.", "err")
    return go("/observation")


@router.get("/handover", response_class=HTMLResponse)
def handover_page(request: Request, user=Depends(require("nurse", "doctor", "finance", "owner")), con: sqlite3.Connection = Depends(get_db)):
    start = con.execute(
        """SELECT CASE WHEN time('now','localtime') >= '17:00:00'
           THEN datetime(date('now','localtime') || ' 17:00:00')
           ELSE datetime(date('now','localtime','-1 day') || ' 17:00:00') END"""
    ).fetchone()[0]
    night = con.execute(
        """SELECT v.id AS visit_id, v.purpose, v.payer, v.current_station, v.created_at, p.opd_no, p.full_name,
                  NOT EXISTS(SELECT 1 FROM sha_checks s WHERE s.visit_id = v.id) AS unchecked,
                  (SELECT nr.detail FROM nurse_records nr WHERE nr.visit_id = v.id AND nr.record_type='observation'
                   ORDER BY nr.id DESC LIMIT 1) AS last_note
           FROM visits v JOIN patients p ON p.id = v.patient_id WHERE v.created_at >= ? ORDER BY v.id""",
        (start,),
    ).fetchall()
    obs = con.execute("SELECT COUNT(*) FROM visits WHERE current_station='observation'").fetchone()[0]
    billing = con.execute("SELECT COUNT(*) FROM visits WHERE current_station='finance_billing'").fetchone()[0]
    pending = con.execute(
        """SELECT COUNT(*) FROM visits v WHERE v.current_station != 'finance_eligibility' AND v.purpose != 'course_dose'
           AND NOT EXISTS(SELECT 1 FROM sha_checks s WHERE s.visit_id = v.id)
           AND v.visit_date >= date('now','localtime','-3 days')"""
    ).fetchone()[0]
    return render(request, "handover.html", user, night=night, since=start, obs=obs, billing=billing, pending=pending)


# ------------------------------------------------------------------ Finance: Pending SHA Checks & Credits Due
@router.get("/finance/pending", response_class=HTMLResponse)
def pending_checks_page(request: Request, user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db)):
    rows = con.execute(
        """SELECT v.id AS visit_id, v.visit_date, v.payer, v.purpose, v.current_station, p.opd_no, p.full_name, p.id_number
           FROM visits v JOIN patients p ON p.id = v.patient_id
           WHERE v.current_station != 'finance_eligibility' AND v.purpose != 'course_dose'
             AND NOT EXISTS(SELECT 1 FROM sha_checks s WHERE s.visit_id = v.id)
             AND v.visit_date >= date('now','localtime','-3 days') ORDER BY v.id"""
    ).fetchall()
    return render(request, "finance_pending.html", user, rows=[cdb.read_patient_pii(r) for r in rows])


@router.post("/finance/pending/{visit_id}")
def pending_check_save(
    request: Request, visit_id: int, outcome: str = Form(...), id_number_checked: str = Form(""),
    note: str = Form(""), user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db),
):
    idn = id_number_checked.strip()
    if outcome not in ("sha_eligible", "sha_not_eligible", "cash") or (outcome != "cash" and not idn):
        flash(request, "Choose the result and enter the ID number that was checked.", "err")
        return go("/finance/pending")
    if con.execute("SELECT 1 FROM sha_checks WHERE visit_id=?", (visit_id,)).fetchone() or not con.execute(
        "SELECT 1 FROM visits WHERE id=?", (visit_id,)
    ).fetchone():
        flash(request, "That visit has already been checked.", "err")
        return go("/finance/pending")
    payer = "sha" if outcome == "sha_eligible" else "cash"
    label = {"sha_eligible": "SHA eligible", "sha_not_eligible": "SHA not eligible, pays cash", "cash": "Cash patient"}[outcome]
    old = con.execute("SELECT v.payer, v.patient_id, p.id_number FROM visits v JOIN patients p ON p.id = v.patient_id WHERE v.id=?", (visit_id,)).fetchone()
    con.execute("UPDATE visits SET payer=? WHERE id=?", (payer, visit_id))
    con.execute("UPDATE bills SET payer=? WHERE visit_id=? AND status='open'", (payer, visit_id))
    con.execute(
        f"INSERT INTO sha_checks(visit_id, id_number_checked, eligible, note, checked_by, checked_at) VALUES (?,?,?,?,?,{NOW})",
        (visit_id, idn, 1 if outcome == "sha_eligible" else 0, (note.strip() or label) + " (checked later)", user["id"]),
    )
    if idn:
        id_enc, id_hash, _, _ = cdb.store_patient_pii(idn)
        con.execute("UPDATE patients SET id_number=?, id_number_hash=? WHERE id=?", (id_enc, id_hash, old["patient_id"]))
    audit(con, user["id"], "late_sha_check", "visits", visit_id, category="billing", ip=m.client_ip(request))
    if old and old["payer"] != payer:
        audit(con, user["id"], "change_payer", "visits", visit_id, old=old["payer"], new=payer, category="billing", ip=m.client_ip(request))
    con.commit()
    flash(request, "Check recorded.")
    return go("/finance/pending")


@router.get("/billing/credits", response_class=HTMLResponse)
def credits_page(request: Request, user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db)):
    rows = con.execute(
        """SELECT v.id AS visit_id, p.full_name, p.opd_no, d.name, d.strength, pr.qty, pr.qty_dispensed,
                  (pr.qty - pr.qty_dispensed) AS short, d.price_per_unit, d.is_free, pr.dispensed_at
           FROM prescriptions pr JOIN drugs d ON d.id = pr.drug_id JOIN visits v ON v.id = pr.visit_id
           JOIN patients p ON p.id = v.patient_id
           WHERE pr.status='dispensed' AND pr.qty_dispensed IS NOT NULL AND pr.qty_dispensed < pr.qty
           ORDER BY pr.id DESC"""
    ).fetchall()
    total = sum(r["short"] * r["price_per_unit"] for r in rows if not r["is_free"])
    return render(request, "credits.html", user, rows=rows, total=total)


# ------------------------------------------------------------------ Lab
@router.get("/lab", response_class=HTMLResponse)
def lab_queue(request: Request, user=Depends(require("lab")), con: sqlite3.Connection = Depends(get_db)):
    queue = con.execute(
        """SELECT v.id AS visit_id, v.reason, p.opd_no, p.full_name,
                  (SELECT COUNT(*) FROM lab_requests lr WHERE lr.visit_id = v.id AND lr.status='pending') AS pending
           FROM visits v JOIN patients p ON p.id = v.patient_id WHERE v.current_station='lab' ORDER BY v.id"""
    ).fetchall()
    return render(request, "lab_queue.html", user, queue=queue)


@router.get("/lab/visit/{visit_id}", response_class=HTMLResponse)
def lab_visit(request: Request, visit_id: int, user=Depends(require("lab")), con: sqlite3.Connection = Depends(get_db)):
    v = s2.visit_at(con, visit_id, "lab")
    if not v:
        flash(request, "That patient is not waiting at the lab.", "err")
        return go("/lab")
    reqs = con.execute(
        """SELECT lr.id, lr.status, lt.name, lt.result_type, r.result_text, r.unit, r.comment FROM lab_requests lr
           JOIN lab_tests lt ON lt.id = lr.test_id LEFT JOIN lab_results r ON r.request_id = lr.id
           WHERE lr.visit_id=? AND lr.status != 'cancelled' ORDER BY lr.id""",
        (visit_id,),
    ).fetchall()
    return render(request, "lab_visit.html", user, v=v, reqs=reqs, words=RESULT_WORDS,
                  pending=sum(1 for r in reqs if r["status"] == "pending"))


@router.post("/lab/visit/{visit_id}/result/{request_id}")
def lab_result(
    request: Request, visit_id: int, request_id: int, result_text: str = Form(...),
    unit: str = Form(""), comment: str = Form(""),
    user=Depends(require("lab")), con: sqlite3.Connection = Depends(get_db),
):
    back = f"/lab/visit/{visit_id}"
    if not s2.visit_at(con, visit_id, "lab"):
        return go("/lab")
    r = con.execute(
        """SELECT lr.id, lt.result_type FROM lab_requests lr JOIN lab_tests lt ON lt.id = lr.test_id
           WHERE lr.id=? AND lr.visit_id=? AND lr.status IN ('pending','done')""",
        (request_id, visit_id),
    ).fetchone()
    result_text = result_text.strip()
    if not r or not result_text or len(result_text) > 200 or (r["result_type"] == "posneg" and result_text not in RESULT_WORDS):
        flash(request, "Enter a valid result for this test.", "err")
        return go(back)
    old = con.execute("SELECT result_text FROM lab_results WHERE request_id=?", (request_id,)).fetchone()
    if old:
        con.execute(
            f"UPDATE lab_results SET result_text=?, unit=?, comment=?, entered_by=?, entered_at={NOW} WHERE request_id=?",
            (result_text, unit.strip() or None, comment.strip()[:200] or None, user["id"], request_id),
        )
    else:
        con.execute(
            f"INSERT INTO lab_results(request_id, result_text, unit, comment, entered_by, entered_at) VALUES (?,?,?,?,?,{NOW})",
            (request_id, result_text, unit.strip() or None, comment.strip()[:200] or None, user["id"]),
        )
    con.execute("UPDATE lab_requests SET status='done' WHERE id=?", (request_id,))
    audit(con, user["id"], "lab_result", "lab_requests", request_id,
          old=old["result_text"] if old else None, new=result_text, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, "Result saved.")
    return go(back)


@router.post("/lab/visit/{visit_id}/finish")
def lab_finish(request: Request, visit_id: int, user=Depends(require("lab")), con: sqlite3.Connection = Depends(get_db)):
    v = s2.visit_at(con, visit_id, "lab")
    if not v:
        return go("/lab")
    if con.execute("SELECT COUNT(*) FROM lab_requests WHERE visit_id=? AND status='pending'", (visit_id,)).fetchone()[0]:
        flash(request, "Some tests still have no result.", "err")
        return go(f"/lab/visit/{visit_id}")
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
            WHERE id=? AND current_station='lab'""",
        (nxt, nxt, nxt, visit_id),
    ).rowcount
    if moved:
        move(con, visit_id, "lab", nxt, user["id"], "Lab results ready")
        audit(con, user["id"], "lab_finish", "visits", visit_id, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, "Results sent back to doctor." if nxt == "doctor" else "Patient sent onward.")
    return go("/lab")


# ------------------------------------------------------------------ Pharmacy & Stock (supports Standalone & External Billing)
def stock_of(con, drug_id):
    statuses = s2._dispensable_statuses(con)
    return con.execute(
        f"""SELECT COALESCE(SUM(qty_remaining),0) FROM drug_batches
            WHERE drug_id=? AND approval_status IN {statuses}
              AND (expiry_date IS NULL OR expiry_date >= {TODAY})""",
        (drug_id,),
    ).fetchone()[0]


@router.get("/pharmacy", response_class=HTMLResponse)
def pharmacy_page(request: Request, user=Depends(require(*DISPENSERS, perms=("night_pharmacy_incharge",))), con: sqlite3.Connection = Depends(get_db)):
    sql = """SELECT v.id AS visit_id, v.current_station, v.payer, v.external_ref, p.opd_no, p.full_name, p.allergies,
                    (SELECT COUNT(*) FROM prescriptions pr WHERE pr.visit_id = v.id AND pr.status='pending'
                     AND pr.given_in_clinic=0) AS n
             FROM visits v JOIN patients p ON p.id = v.patient_id WHERE v.current_station=? ORDER BY v.id"""
    ready = [r for r in con.execute(sql, ("pharmacy",)).fetchall() if r["n"]]
    night = [r for r in con.execute(sql, ("finance_billing",)).fetchall() if r["n"]]
    drugs = con.execute("SELECT id, name, strength, form, unit FROM drugs WHERE active=1 ORDER BY name, strength").fetchall()
    fac = m.get_facility_settings(con)
    standalone_mode = ("clinical" not in m.ENABLED) or (fac.get("billing_mode") == "external")
    return render(request, "pharmacy.html", user, ready=ready, night=night, drugs=drugs, standalone_mode=standalone_mode)


@router.post("/pharmacy/walkin")
def pharmacy_walkin(
    request: Request,
    full_name: str = Form(...),
    phone: str = Form(""),
    external_ref: str = Form(""),
    drug_id: int = Form(...),
    qty: int = Form(...),
    dose: str = Form(""),
    instructions: str = Form(""),
    user=Depends(require(*DISPENSERS, perms=("night_pharmacy_incharge",))),
    con: sqlite3.Connection = Depends(get_db),
):
    """Create a walk-in or external-Rx pharmacy order directly (useful when Clinical is off or Billing is external)."""
    full_name = full_name.strip()
    drug = con.execute("SELECT id, name, price_per_unit, is_free FROM drugs WHERE id=? AND active=1", (drug_id,)).fetchone()
    if not full_name or not drug or not 1 <= qty <= 1000:
        flash(request, "Enter patient name, drug, and valid quantity.", "err")
        return go("/pharmacy")

    fac = m.get_facility_settings(con)
    prefix = fac.get("opd_prefix") or "OPD"
    con.execute("BEGIN IMMEDIATE")
    n = int(con.execute("SELECT value FROM settings WHERE key='next_opd_no'").fetchone()[0])
    opd_no = f"{prefix}{n}"
    con.execute("UPDATE settings SET value=? WHERE key='next_opd_no'", (str(n + 1),))
    pid = con.execute(
        f"INSERT INTO patients(opd_no, full_name, phone, created_at) VALUES (?,?,?,{NOW})",
        (opd_no, full_name[:120], phone.strip() or None),
    ).lastrowid

    billing_off = ("billing" not in m.ENABLED) or (fac.get("billing_mode") == "external")
    payer = "external" if fac.get("billing_mode") == "external" else "cash"
    station = "pharmacy" if billing_off else "finance_billing"
    vid = con.execute(
        f"""INSERT INTO visits(patient_id, visit_date, visit_type, purpose, reason, payer, external_ref, current_station, created_by, created_at)
            VALUES (?,{TODAY},'new','external_rx','Walk-in / External Rx',?,?,?, ?,{NOW})""",
        (pid, payer, external_ref.strip() or None, station, user["id"]),
    ).lastrowid
    con.execute(
        "INSERT INTO prescriptions(visit_id, drug_id, dose, route, qty, instructions, prescribed_by) VALUES (?,?,?,'PO',?,?,?)",
        (vid, drug_id, dose.strip() or None, qty, instructions.strip() or None, user["id"]),
    )
    if fac.get("billing_mode") == "external":
        unit_p = 0 if drug["is_free"] else drug["price_per_unit"]
        ds.enqueue_outbox(
            con, "external_webhook", "visit_charges", vid,
            {"event": "charge.created", "visit_id": vid, "external_ref": external_ref.strip(),
             "items": [{"drug_id": drug_id, "name": drug["name"], "qty": qty, "unit_price": unit_p, "amount": round(qty * unit_p, 2)}],
             "total": round(qty * unit_p, 2)},
            idempotency_key=f"walkin-charge:{vid}",
        )
    audit(con, user["id"], "pharmacy_walkin_rx", "visits", vid, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Created pharmacy order for {full_name} ({opd_no}).")
    return go(f"/pharmacy/visit/{vid}" if station == "pharmacy" else "/pharmacy")


@router.get("/pharmacy/visit/{visit_id}", response_class=HTMLResponse)
def pharmacy_visit(request: Request, visit_id: int, user=Depends(require(*DISPENSERS, perms=("night_pharmacy_incharge",))), con: sqlite3.Connection = Depends(get_db)):
    v = con.execute(
        """SELECT v.*, p.opd_no, p.full_name, p.age_years, p.sex, p.allergies FROM visits v
           JOIN patients p ON p.id = v.patient_id WHERE v.id=? AND v.current_station IN ('pharmacy','finance_billing')""",
        (visit_id,),
    ).fetchone()
    if not v:
        flash(request, "That patient is not waiting at the pharmacy.", "err")
        return go("/pharmacy")
    rx = []
    for r in con.execute(
        """SELECT pr.*, d.name, d.strength, d.unit FROM prescriptions pr JOIN drugs d ON d.id = pr.drug_id
           WHERE pr.visit_id=? AND pr.given_in_clinic=0 AND pr.status IN ('pending','dispensed') ORDER BY pr.id""",
        (visit_id,),
    ).fetchall():
        r = dict(r)
        r["stock"] = stock_of(con, r["drug_id"])
        rx.append(r)
    return render(request, "pharmacy_visit.html", user, v=v, rx=rx, night=v["current_station"] == "finance_billing")


@router.post("/pharmacy/visit/{visit_id}/dispense/{rx_id}")
def pharmacy_dispense(
    request: Request, visit_id: int, rx_id: int, qty_given: int = Form(...),
    user=Depends(require(*DISPENSERS, perms=("night_pharmacy_incharge",))), con: sqlite3.Connection = Depends(get_db),
):
    back = f"/pharmacy/visit/{visit_id}"
    v = con.execute("SELECT current_station FROM visits WHERE id=? AND current_station IN ('pharmacy','finance_billing')", (visit_id,)).fetchone()
    if not v:
        return go("/pharmacy")
    rx = con.execute("SELECT * FROM prescriptions WHERE id=? AND visit_id=? AND given_in_clinic=0 AND status='pending'", (rx_id, visit_id)).fetchone()
    if not rx:
        flash(request, "That item was already dispensed.", "err")
        return go(back)
    available = stock_of(con, rx["drug_id"])
    if not 1 <= qty_given <= rx["qty"] or qty_given > available:
        flash(request, f"Quantity must be between 1 and {min(rx['qty'], available)} (stock on hand: {available}).", "err")
        return go(back)
    s2.take_stock(con, rx["drug_id"], qty_given, visit_id, user["id"])
    con.execute(f"UPDATE prescriptions SET status='dispensed', qty_dispensed=?, dispensed_by=?, dispensed_at={NOW} WHERE id=?", (qty_given, user["id"], rx_id))
    left = con.execute("SELECT COUNT(*) FROM prescriptions WHERE visit_id=? AND status='pending' AND given_in_clinic=0", (visit_id,)).fetchone()[0]
    night = v["current_station"] == "finance_billing"
    if not left and not night:
        con.execute(f"UPDATE visits SET current_station='done', outcome=COALESCE(outcome,'treated'), closed_at={NOW} WHERE id=? AND current_station='pharmacy'", (visit_id,))
        move(con, visit_id, "pharmacy", "done", user["id"], "All drugs dispensed")
        s2._queue_visit_fhir_if_eligible(con, visit_id, "dispensed")
    elif night:
        move(con, visit_id, "finance_billing", "finance_billing", user["id"], f"Dispensed before billing by {user['name']} (bill in the morning)")
    audit(con, user["id"], "dispense", "prescriptions", rx_id, new=f"qty={qty_given}", category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, "Dispensed." + ("" if qty_given == rx["qty"] else f" Short by {rx['qty'] - qty_given}: finance will see a credit due."))
    return go(back if left else "/pharmacy")


@router.get("/pharmacy/drugs", response_class=HTMLResponse)
def drugs_page(request: Request, user=Depends(require("pharmacy", perms=("night_pharmacy_incharge",))), con: sqlite3.Connection = Depends(get_db)):
    statuses = s2._dispensable_statuses(con)
    fac = m.get_facility_settings(con)
    today = con.execute(f"SELECT {TODAY}").fetchone()[0]
    drugs = con.execute(
        f"""SELECT d.*, COALESCE((SELECT SUM(qty_remaining) FROM drug_batches b WHERE b.drug_id = d.id
                                   AND b.approval_status IN {statuses}
                                   AND (b.expiry_date IS NULL OR b.expiry_date >= {TODAY})), 0) AS stock
            FROM drugs d WHERE d.active=1 ORDER BY d.category, d.name, d.strength"""
    ).fetchall()
    batches = con.execute(
        f"""SELECT b.*, d.name, d.strength, (b.expiry_date IS NOT NULL AND b.expiry_date < {TODAY}) AS expired,
                   (b.expiry_date IS NOT NULL AND b.expiry_date >= {TODAY}
                    AND b.expiry_date <= date('now','localtime','+90 days')) AS soon
            FROM drug_batches b JOIN drugs d ON d.id = b.drug_id WHERE b.qty_remaining > 0
            ORDER BY (b.approval_status = 'pending') DESC, b.expiry_date IS NULL, b.expiry_date, b.id DESC"""
    ).fetchall()
    return render(
        request, "pharmacy_drugs.html", user, drugs=drugs, batches=batches,
        low=[d for d in drugs if d["stock"] <= d["reorder_level"]],
        soon=[b for b in batches if b["soon"]], expired=[b for b in batches if b["expired"]],
        today=today,
        allow_direct=fac.get("allow_pharmacy_direct_stock", "1") == "1",
        pending_dispensable=fac.get("pharmacy_pending_dispensable", "1") == "1",
    )


@router.post("/pharmacy/drugs/add")
def drug_add(
    request: Request, name: str = Form(...), strength: str = Form(""), form: str = Form("tablet"),
    unit: str = Form("tablet"), pack_size: Optional[int] = Form(None), price_per_unit: float = Form(0),
    reorder_level: int = Form(0), category: str = Form(""), group_name: str = Form("Orals"),
    is_free: Optional[str] = Form(None), user=Depends(require("pharmacy")), con: sqlite3.Connection = Depends(get_db),
):
    if not name.strip() or not unit.strip() or not 0 <= price_per_unit <= 1_000_000 or reorder_level < 0:
        flash(request, "Please check the name, unit and price.", "err")
        return go("/pharmacy/drugs")
    n_clean = name.strip()[:80]
    s_clean = strength.strip()[:40]
    u_clean = unit.strip()[:20]
    try:
        did = con.execute(
            """INSERT INTO drugs(name, strength, form, unit, pack_size, price_per_unit, is_free, reorder_level, category, group_name)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (n_clean, s_clean, form.strip()[:30], u_clean, pack_size, price_per_unit,
             1 if is_free else 0, reorder_level, category.strip()[:40] or None, group_name.strip()[:30] or None),
        ).lastrowid
    except sqlite3.IntegrityError:
        flash(request, "That drug (same name, strength and form) is already in the list.", "err")
        return go("/pharmacy/drugs")
    sname = f"{n_clean} {s_clean}".strip() if s_clean else n_clean
    con.execute(
        "INSERT OR IGNORE INTO store_items(name, category, unit, reorder_level, drug_id) VALUES (?,'medicine',?,?,?)",
        (sname, u_clean, reorder_level, did),
    )
    audit(con, user["id"], "add_drug", "drugs", did, category="pharmacy", ip=m.client_ip(request))
    con.commit()
    flash(request, "Drug added to Pharmacy and Main Store catalog. Receive stock for it below.")
    return go("/pharmacy/drugs")


@router.post("/pharmacy/stock/receive")
def stock_receive(
    request: Request, drug_id: int = Form(...), batch_no: str = Form(""), expiry_date: str = Form(""),
    qty: int = Form(...), source: str = Form("purchase"), unit_cost: float = Form(0),
    donor_or_supplier: str = Form(""), transaction_date: str = Form(""),
    user=Depends(require("pharmacy", perms=("night_pharmacy_incharge",))), con: sqlite3.Connection = Depends(get_db),
):
    fac = m.get_facility_settings(con)
    rset = set(user.get("roles") or [user["role"]])
    is_approver = bool(rset & {"owner", "storekeeper", "incharge", "approver", "admin"}) or m.has_perm(user, "approve_pharmacy_batch")
    if fac.get("allow_pharmacy_direct_stock", "1") != "1" and not is_approver:
        flash(request, "Direct Pharmacy stock entry is disabled. Request stock from Main Store.", "err")
        return go("/pharmacy/drugs")

    expiry_date = expiry_date.strip()
    tx_date = transaction_date.strip() or con.execute(f"SELECT {TODAY}").fetchone()[0]
    if (
        not con.execute("SELECT 1 FROM drugs WHERE id=? AND active=1", (drug_id,)).fetchone()
        or not 1 <= qty <= 100000 or source not in ("purchase", "donation", "opening_balance")
        or unit_cost < 0 or not s2.valid_date(tx_date)
        or (expiry_date and not s2.valid_date(expiry_date))
    ):
        flash(request, "Please check the drug, quantity, cost, source and dates.", "err")
        return go("/pharmacy/drugs")

    app_status = "approved" if is_approver else "pending"
    app_by = user["id"] if is_approver else None
    bid = con.execute(
        f"""INSERT INTO drug_batches(drug_id, batch_no, expiry_date, qty_received, qty_remaining, source,
            unit_cost, donor_or_supplier, transaction_date, approval_status, approved_by, approved_at,
            received_by, received_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,CASE WHEN ?='approved' THEN {NOW} ELSE NULL END,?,{NOW})""",
        (drug_id, batch_no.strip()[:40] or None, expiry_date or None, qty, qty, source,
         float(unit_cost), donor_or_supplier.strip()[:120] or None, tx_date, app_status, app_by, app_status, user["id"]),
    ).lastrowid
    con.execute(
        f"""INSERT INTO stock_movements(drug_id, batch_id, change_units, reason, transaction_date, note, user_id, at)
            VALUES (?,?,?,'receive',?,?,?,{NOW})""",
        (drug_id, bid, qty, tx_date, f"{source} ({app_status}) {donor_or_supplier.strip()}".strip()[:200], user["id"]),
    )
    audit(
        con, user["id"], "receive_stock", "drug_batches", bid,
        new=f"qty={qty} src={source} cost={unit_cost} tx_date={tx_date} status={app_status}",
        category="pharmacy", ip=m.client_ip(request),
    )
    con.commit()
    if app_status == "pending":
        flash(request, "Direct purchase recorded and queued for Storekeeper / Owner verification.")
    else:
        flash(request, "Stock received and approved.")
    return go("/pharmacy/drugs")


@router.post("/pharmacy/batch/{batch_id}/adjust")
def batch_adjust(
    request: Request, batch_id: int, reason: str = Form(...), change: int = Form(...),
    transaction_date: str = Form(""),
    user=Depends(require("pharmacy")), con: sqlite3.Connection = Depends(get_db),
):
    b = con.execute("SELECT * FROM drug_batches WHERE id=?", (batch_id,)).fetchone()
    tx_date = transaction_date.strip() or con.execute(f"SELECT {TODAY}").fetchone()[0]
    if not b or reason not in ("adjust", "expired", "damaged") or change == 0 or not s2.valid_date(tx_date):
        flash(request, "Please check the reason, quantity and date.", "err")
        return go("/pharmacy/drugs")
    delta = -abs(change) if reason in ("expired", "damaged") else change
    if b["qty_remaining"] + delta < 0:
        flash(request, f"Only {b['qty_remaining']} left in that batch.", "err")
        return go("/pharmacy/drugs")
    con.execute("UPDATE drug_batches SET qty_remaining = qty_remaining + ? WHERE id=?", (delta, batch_id))
    con.execute(
        f"""INSERT INTO stock_movements(drug_id, batch_id, change_units, reason, transaction_date, note, user_id, at)
            VALUES (?,?,?,?,?,?,?,{NOW})""",
        (b["drug_id"], batch_id, delta, reason, tx_date, reason, user["id"]),
    )
    audit(con, user["id"], f"stock_{reason}", "drug_batches", batch_id, old=b["qty_remaining"], new=b["qty_remaining"] + delta, category="pharmacy", ip=m.client_ip(request))
    con.commit()
    flash(request, "Stock updated.")
    return go("/pharmacy/drugs")


@router.get("/pharmacy/stock-sheet", response_class=HTMLResponse)
def stock_sheet(request: Request, day: str = "", user=Depends(require("pharmacy", "owner", "finance", perms=("night_pharmacy_incharge",))), con: sqlite3.Connection = Depends(get_db)):
    if not s2.valid_date(day):
        day = con.execute(f"SELECT {TODAY}").fetchone()[0]
    rows = con.execute(
        """SELECT d.id, d.name, d.strength, d.category, d.group_name,
             COALESCE((SELECT SUM(change_units) FROM stock_movements s WHERE s.drug_id = d.id AND COALESCE(s.transaction_date, date(s.at)) < ?), 0) AS opening,
             COALESCE((SELECT SUM(change_units) FROM stock_movements s WHERE s.drug_id = d.id AND COALESCE(s.transaction_date, date(s.at)) = ? AND s.reason='receive'), 0) AS received,
             COALESCE((SELECT -SUM(change_units) FROM stock_movements s WHERE s.drug_id = d.id AND COALESCE(s.transaction_date, date(s.at)) = ? AND s.reason='dispense'), 0) AS dispensed,
             COALESCE((SELECT SUM(change_units) FROM stock_movements s WHERE s.drug_id = d.id AND COALESCE(s.transaction_date, date(s.at)) = ? AND s.reason IN ('adjust','expired','damaged')), 0) AS adjusted
           FROM drugs d WHERE d.active=1 ORDER BY d.category, d.group_name, d.name, d.strength""",
        (day, day, day, day),
    ).fetchall()
    sheet = [dict(r, closing=r["opening"] + r["received"] - r["dispensed"] + r["adjusted"]) for r in rows]
    return render(request, "stock_sheet.html", user, day=day, sheet=sheet)


# ------------------------------------------------------------------ Admin Settings (Full Multi-Hospital Customisation)
@router.get("/admin/settings", response_class=HTMLResponse)
def settings_page(request: Request, user=Depends(require("admin")), con: sqlite3.Connection = Depends(get_db)):
    vals = m.get_facility_settings(con)
    top = con.execute("SELECT MAX(receipt_no) FROM receipts").fetchone()[0]
    return render(request, "settings.html", user, vals=vals, top_receipt=top)


@router.post("/admin/settings")
def settings_save(
    request: Request,
    facility_name: str = Form(...),
    facility_subtitle: str = Form("Outpatient & Clinical System"),
    registration_cert_no: str = Form(""),
    mfl_code: str = Form(""),
    sha_provider_code: str = Form(""),
    facility_phone: str = Form(""),
    facility_address: str = Form(""),
    hours_label: str = Form("Open 24 hours"),
    opd_prefix: str = Form("OPD"),
    next_opd_no: int = Form(...),
    receipt_mode: str = Form("auto"),
    next_receipt_no: int = Form(...),
    billing_mode: str = Form("internal"),
    dha_env: str = Form("offline"),
    dha_base_url: str = Form("https://api-uat.dha.go.ke"),
    password_max_age_days: int = Form(90),
    idle_timeout_seconds: int = Form(600),
    next_checkup_date: str = Form(""),
    allow_pharmacy_direct_stock: str = Form("1"),
    pharmacy_pending_dispensable: str = Form("1"),
    etims_enabled: str = Form("0"),
    etims_pin: str = Form(""),
    etims_bhf_id: str = Form("00"),
    etims_api_url: str = Form(""),
    user=Depends(require("admin")),
    con: sqlite3.Connection = Depends(get_db),
):
    top = con.execute("SELECT MAX(receipt_no) FROM receipts").fetchone()[0] or 0
    if (
        not facility_name.strip() or receipt_mode not in ("auto", "manual")
        or billing_mode not in ("internal", "external")
        or dha_env not in ("offline", "sandbox", "production")
        or allow_pharmacy_direct_stock not in ("0", "1")
        or pharmacy_pending_dispensable not in ("0", "1")
        or etims_enabled not in ("0", "1")
        or next_opd_no < 1 or next_receipt_no < 1
        or (receipt_mode == "auto" and next_receipt_no <= top)
        or not 0 <= password_max_age_days <= 365
        or not 60 <= idle_timeout_seconds <= 7200
    ):
        flash(request, f"Please check the values. Next auto receipt must exceed {top}.", "err")
        return go("/admin/settings")

    if dha_env != "offline":
        ok_url, err_url = ds.validate_outbound_url(dha_base_url, allow_lan=False)
        if not ok_url:
            flash(request, f"Invalid DHA HIE URL: {err_url}", "err")
            return go("/admin/settings")

    et_url = etims_api_url.strip()[:200]
    if etims_enabled == "1" and et_url:
        ok_et, err_et = ds.validate_outbound_url(et_url, allow_lan=True)
        if not ok_et:
            flash(request, f"Invalid KRA eTIMS URL: {err_et}", "err")
            return go("/admin/settings")

    before = m.get_facility_settings(con)
    after = {
        "facility_name": facility_name.strip()[:120],
        "facility_subtitle": facility_subtitle.strip()[:120] or "Outpatient & Clinical System",
        "registration_cert_no": registration_cert_no.strip()[:60],
        "mfl_code": mfl_code.strip()[:30],
        "sha_provider_code": sha_provider_code.strip()[:40],
        "facility_phone": facility_phone.strip()[:40],
        "facility_address": facility_address.strip()[:120],
        "hours_label": hours_label.strip()[:60] or "Open 24 hours",
        "opd_prefix": opd_prefix.strip().upper()[:10] or "OPD",
        "next_opd_no": str(next_opd_no),
        "receipt_mode": receipt_mode,
        "next_receipt_no": str(next_receipt_no),
        "billing_mode": billing_mode,
        "dha_env": dha_env,
        "dha_base_url": dha_base_url.strip()[:200],
        "password_max_age_days": str(password_max_age_days),
        "idle_timeout_seconds": str(idle_timeout_seconds),
        "next_checkup_date": next_checkup_date.strip()[:20],
        "allow_pharmacy_direct_stock": allow_pharmacy_direct_stock,
        "pharmacy_pending_dispensable": pharmacy_pending_dispensable,
        "etims_enabled": etims_enabled,
        "etims_pin": etims_pin.strip().upper()[:20],
        "etims_bhf_id": etims_bhf_id.strip()[:10] or "00",
        "etims_api_url": et_url,
    }
    for k, val in after.items():
        con.execute("INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, val))
    changed = [k for k in after if before.get(k) != after[k]]
    if changed:
        audit(con, user["id"], "change_settings", "settings", None,
              old=json.dumps({k: before.get(k) for k in changed}),
              new=json.dumps({k: after[k] for k in changed}),
              category="admin", ip=m.client_ip(request))
    con.commit()
    flash(request, "Facility & compliance settings saved.")
    return go("/admin/settings")


@router.get("/admin/audit", response_class=HTMLResponse)
def audit_page(request: Request, q: str = "", user=Depends(require("admin", "owner")), con: sqlite3.Connection = Depends(get_db)):
    term = f"%{q.strip()}%"
    rows = con.execute(
        """SELECT a.id, a.at, a.event_category, a.action, a.table_name, a.record_id, a.old_value, a.new_value,
                  a.ip_address, a.entry_hash, u.name AS who, u.role
           FROM audit_log a LEFT JOIN users u ON u.id = a.user_id
           WHERE a.action LIKE ? OR a.table_name LIKE ? OR COALESCE(u.name,'') LIKE ? OR COALESCE(a.event_category,'') LIKE ?
           ORDER BY a.id DESC LIMIT 200""",
        (term, term, term, term),
    ).fetchall()
    chain_ok, total_rows, broken_id = cdb.verify_audit_chain(con)
    return render(request, "audit.html", user, rows=rows, q=q, chain_ok=chain_ok, total_rows=total_rows, broken_id=broken_id)


# ------------------------------------------------------------------ Templates & Wiring
TEMPLATES3 = {
"reception.html": """{% extends "base.html" %}{% block content %}
{% if night %}<div class="mb-4 p-3 bg-amber-50 border border-amber-200 rounded-xl text-sm text-amber-800">Night registration: patients go straight to triage and Finance checks SHA in the morning.</div>{% endif %}
<div class="grid grid-cols-1 lg:grid-cols-3 gap-6">
<div class="lg:col-span-2 bg-white rounded-2xl shadow p-6 border">
  <div class="border-b pb-3 mb-4"><h2 class="text-xl font-black">Register a patient</h2>
    <p class="text-xs text-slate-500">Next OPD number: <b class="text-emerald-700">{{ next_opd }}</b></p></div>
  <form method="POST" action="/reception/register" class="space-y-4">
    <div class="grid md:grid-cols-2 gap-4">
      <div class="md:col-span-2"><label class="block text-sm font-bold mb-1">Full name (three names)</label>
        <input name="full_name" placeholder="e.g. Mary Atieno Odhiambo" class="w-full h-12 px-4 rounded-xl border"></div>
      <div><label class="block text-sm font-semibold mb-1">Age in years</label><input type="number" name="age_years" min="0" max="120" class="w-full h-12 px-4 rounded-xl border"></div>
      <div><label class="block text-sm font-semibold mb-1">Sex</label><select name="sex" class="w-full h-12 px-4 rounded-xl border"><option value="">Choose</option><option value="F">Female</option><option value="M">Male</option></select></div>
      <div><label class="block text-sm font-semibold mb-1">National ID number</label><input name="id_number" class="w-full h-12 px-4 rounded-xl border font-mono"></div>
      <div><label class="block text-sm font-semibold mb-1">Phone</label><input name="phone" class="w-full h-12 px-4 rounded-xl border"></div>
      {% if 'sha' in enabled %}
      <div><label class="block text-sm font-semibold mb-1">SHA Member No.</label><input name="sha_number" class="w-full h-12 px-4 rounded-xl border font-mono"></div>
      <div><label class="block text-sm font-semibold mb-1">NUPI (Client Registry ID)</label><input name="nupi" class="w-full h-12 px-4 rounded-xl border font-mono"></div>
      {% endif %}
      <div><label class="block text-sm font-semibold mb-1">Village / landmark</label><input name="village_landmark" class="w-full h-12 px-4 rounded-xl border"></div>
      <div><label class="block text-sm font-semibold mb-1">County / sub-county</label><input name="county_subcounty" class="w-full h-12 px-4 rounded-xl border"></div>
      <div><label class="block text-sm font-semibold mb-1">Why is the patient here?</label><select name="purpose" class="w-full h-12 px-4 rounded-xl border font-bold">{% for k, label in purposes %}<option value="{{ k }}">{{ label }}</option>{% endfor %}</select></div>
      <div><label class="block text-sm font-semibold mb-1">Payer</label><select name="payer" class="w-full h-12 px-4 rounded-xl border font-bold">{% if 'sha' in enabled %}<option value="sha">SHA</option>{% endif %}<option value="cash">Cash</option></select></div>
      <div><label class="block text-sm font-semibold mb-1">Referred from</label><select name="referred_from" class="w-full h-12 px-4 rounded-xl border">{% for k, label in referred_from %}<option value="{{ k }}">{{ label }}</option>{% endfor %}</select></div>
      <div><label class="block text-sm font-semibold mb-1">Reason for visit</label><input name="reason" class="w-full h-12 px-4 rounded-xl border"></div>
      <div class="md:col-span-2"><label class="block text-sm font-semibold mb-1">Known drug allergies</label><input name="allergies" placeholder="Leave blank if none" class="w-full h-12 px-4 rounded-xl border"></div>
    </div>
    <label class="flex items-center gap-2 text-sm bg-emerald-50 border border-emerald-200 p-3 rounded-xl">
      <input type="checkbox" name="hie_consent" value="1" class="w-5 h-5">
      <span>Patient / guardian consents to sharing health records with Kenya HIE / SHA (ODPC Data Protection notice explained).</span>
    </label>
    <details class="bg-slate-50 rounded-xl p-4 border"><summary class="font-semibold cursor-pointer">Child or unconscious patient (brought by someone)</summary>
      <div class="grid md:grid-cols-3 gap-3 mt-3"><input name="brought_by_name" placeholder="Brought by (name)" class="h-12 px-4 rounded-xl border"><input name="brought_by_phone" placeholder="Their phone" class="h-12 px-4 rounded-xl border"><input name="brought_by_relation" placeholder="Relationship" class="h-12 px-4 rounded-xl border"></div>
      <label class="flex items-center gap-2 mt-3 text-sm"><input type="checkbox" name="is_unknown" value="1" class="w-5 h-5"> Patient identity unknown (fill in later)</label></details>
    <button class="w-full h-14 bg-emerald-600 hover:bg-emerald-700 text-white font-bold text-lg rounded-xl">Register and send on &rarr;</button>
  </form>
</div>
<div class="space-y-6">
  <div class="bg-white rounded-2xl shadow p-6 border"><h3 class="text-lg font-black mb-1">Returning patient</h3>
    <p class="text-xs text-slate-500 mb-3">Search by name, phone, ID, NUPI or OPD number</p>
    <input name="q" placeholder="Type at least 2 letters" hx-get="/reception/search" hx-trigger="keyup changed delay:300ms" hx-target="#search-results" class="w-full h-12 px-4 rounded-xl border mb-3">
    <div id="search-results" class="divide-y max-h-96 overflow-y-auto"></div></div>
  <div class="bg-white rounded-2xl shadow p-6 border"><h3 class="text-lg font-black mb-2">Today</h3>
    {% for v in today %}<div class="flex justify-between text-sm py-1 border-b last:border-0"><span>{{ v.full_name }}</span><span class="text-xs bg-slate-100 px-2 py-0.5 rounded">{{ v.current_station | station }}</span></div>
    {% else %}<p class="text-sm text-slate-400">No patients yet today.</p>{% endfor %}</div>
  {% if not night %}<a href="/reception/old-records" class="block text-center bg-emerald-50 border border-emerald-200 text-emerald-800 font-bold rounded-2xl p-4">Enter old patient files &rarr;</a>{% endif %}
</div></div>{% endblock %}""",

"search_results.html": """{% if short %}<p class="text-sm text-slate-400 py-3 text-center">Type at least 2 letters.</p>
{% elif not patients %}<p class="text-sm text-slate-500 py-3 text-center">No patient found. Register as new on the left.</p>
{% else %}{% for p in patients %}
<div class="py-3 space-y-2">
  <div><div class="font-bold">{{ p.full_name }}{% if p.from_old_file %} <span class="text-[10px] bg-amber-100 text-amber-800 px-1.5 py-0.5 rounded">old file</span>{% endif %}</div>
    <div class="text-xs text-slate-500">{{ p.opd_no }} &middot; {{ p.sex or '-' }}, {{ p.age_years if p.age_years is not none else '-' }} yrs &middot; {{ p.phone or 'no phone' }} &middot; ID {{ p.id_number or 'none' }} &middot; <a class="underline text-emerald-700" href="/reception/patient/{{ p.id }}/edit">Edit / Merge</a></div></div>
  {% for c in courses.get(p.id, []) %}<form method="POST" action="/reception/course/{{ c.id }}" class="flex items-center justify-between gap-2 p-2 bg-blue-50 border border-blue-200 rounded-lg">
    <span class="text-xs text-blue-900"><b>Injection course:</b> {{ c.name }} {{ c.strength or '' }}, dose {{ c.doses_given + 1 }} of {{ c.doses_total }} (already paid)</span>
    {% if c.can_give %}<button class="h-9 px-3 bg-blue-600 text-white text-xs font-bold rounded">Next dose &rarr; nurse</button>{% else %}<span class="text-[10px] font-bold text-amber-700">given today</span>{% endif %}</form>{% endfor %}
  <form method="POST" action="/reception/revisit/{{ p.id }}" class="flex flex-wrap gap-2">
    <select name="purpose" class="h-10 text-xs rounded border px-2 font-semibold">{% for k, label in purposes %}<option value="{{ k }}">{{ label }}</option>{% endfor %}</select>
    <select name="payer" class="h-10 text-xs rounded border px-2 font-semibold">{% if 'sha' in enabled %}<option value="sha">SHA</option>{% endif %}<option value="cash">Cash</option></select>
    <input name="reason" placeholder="Reason" class="flex-1 min-w-[6rem] h-10 text-xs px-3 rounded border">
    <button class="h-10 px-3 bg-emerald-600 text-white text-xs font-bold rounded">Start visit</button></form>
</div>{% endfor %}{% endif %}""",

"triage.html": """{% extends "base.html" %}{% block content %}
<div class="mb-6 flex justify-between items-center gap-3"><div><h2 class="text-2xl font-black">Triage nurse</h2><p class="text-sm text-slate-500">Record vitals. Abnormal values turn red.</p></div>
  <div class="bg-amber-100 text-amber-800 font-bold px-4 py-2 rounded-xl text-sm">Waiting: {{ visits|length }}</div></div>
{% if not visits %}<div class="bg-white rounded-2xl p-12 text-center shadow border"><p class="text-lg font-bold text-slate-600">Nobody waiting at triage.</p></div>
{% else %}<div class="space-y-6">{% for v in visits %}{% set id = v.visit_id %}
<div class="bg-white rounded-2xl shadow p-6 border">
  <div class="flex flex-col md:flex-row md:items-center justify-between pb-4 border-b mb-5 gap-2">
    <div><div class="flex flex-wrap items-center gap-3"><span class="font-mono text-sm font-bold bg-slate-100 px-3 py-1 rounded">{{ v.opd_no }}</span>
      <h3 class="text-xl font-black">{{ v.full_name }}</h3>
      <span class="text-xs uppercase font-bold px-2.5 py-1 rounded bg-purple-100 text-purple-800">{{ v.payer }}</span>
      <span class="text-xs font-bold px-2.5 py-1 rounded bg-blue-100 text-blue-800">{{ {'consultation':'See a doctor','checkup':'Check-up','nurse_only':'Nurse only'}.get(v.purpose, v.purpose) }}</span>
      {% if 'sha' in enabled and not v.checked %}<span class="text-xs font-bold px-2.5 py-1 rounded bg-amber-100 text-amber-800">SHA check pending</span>{% endif %}</div>
      <p class="text-xs text-slate-500 mt-1">{{ v.sex or '-' }}, {{ v.age_years if v.age_years is not none else '-' }} yrs &middot; Reason: <b>{{ v.reason or 'not recorded' }}</b></p>
      {% if last[id] %}<p class="text-xs text-slate-500 mt-1">Last readings: {% for t in last[id] %}{{ t.visit_date }} BP {{ t.bp_sys if t.bp_sys is not none else '-' }}/{{ t.bp_dia if t.bp_dia is not none else '-' }} ({{ t.weight_kg if t.weight_kg is not none else '-' }} kg){% if not loop.last %}; {% endif %}{% endfor %}</p>{% endif %}</div>
    {% if v.allergies %}<div class="bg-red-50 border border-red-300 text-red-700 px-3 py-1.5 rounded-lg text-xs font-bold">ALLERGY: {{ v.allergies }}</div>{% endif %}
  </div>
  <form method="POST" action="/triage/save/{{ id }}" class="space-y-5">
    <div class="grid grid-cols-2 md:grid-cols-4 gap-4">
      <div><label class="block text-xs font-bold mb-1">Weight (kg){% if v.purpose == 'consultation' %}*{% endif %}</label><input type="number" step="0.1" min="0.3" max="300" name="weight_kg" id="w-{{ id }}" {% if v.purpose == 'consultation' %}required{% endif %} oninput="bmi({{ id }})" class="w-full h-12 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Height (cm){% if v.purpose == 'consultation' %}*{% endif %}</label><input type="number" step="0.5" min="30" max="250" name="height_cm" id="h-{{ id }}" {% if v.purpose == 'consultation' %}required{% endif %} oninput="bmi({{ id }})" class="w-full h-12 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">BMI (auto)</label><input readonly id="bmi-{{ id }}" class="w-full h-12 px-3 font-bold bg-slate-100 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Temp (&deg;C){% if v.purpose == 'consultation' %}*{% endif %}</label><input type="number" step="0.1" min="30" max="45" name="temp_c" id="t-{{ id }}" {% if v.purpose == 'consultation' %}required{% endif %} oninput="chk({{ id }})" class="w-full h-12 px-3 rounded-xl border"><p class="text-[10px] text-slate-400">Normal 36.4 to 37.5</p></div>
      <div><label class="block text-xs font-bold mb-1">BP top{% if v.purpose != 'nurse_only' %}*{% endif %}</label><input type="number" min="50" max="300" name="bp_sys" id="s-{{ id }}" {% if v.purpose != 'nurse_only' %}required{% endif %} oninput="chk({{ id }})" class="w-full h-12 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">BP bottom{% if v.purpose != 'nurse_only' %}*{% endif %}</label><input type="number" min="30" max="200" name="bp_dia" id="d-{{ id }}" {% if v.purpose != 'nurse_only' %}required{% endif %} oninput="chk({{ id }})" class="w-full h-12 px-3 rounded-xl border"><p class="text-[10px] text-slate-400">Flag from 140/90</p></div>
      <div><label class="block text-xs font-bold mb-1">Pulse</label><input type="number" min="20" max="250" name="pulse" class="w-full h-12 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Visual acuity R / L</label><div class="flex gap-1"><input name="visual_acuity_re" placeholder="RE" class="w-1/2 h-12 px-2 rounded-xl border"><input name="visual_acuity_le" placeholder="LE" class="w-1/2 h-12 px-2 rounded-xl border"></div></div>
      <div class="col-span-2"><label class="block text-xs font-bold mb-1">TB screening</label><select name="tb_screening" class="w-full h-12 px-3 rounded-xl border">{% for k, label in tb_options %}<option value="{{ k }}" {% if k == 'not_done' %}selected{% endif %}>{{ label }}</option>{% endfor %}</select></div>
      <div class="col-span-2"><label class="block text-xs font-bold mb-1">Malaria</label><select name="malaria_status" class="w-full h-12 px-3 rounded-xl border">{% for k, label in malaria_options %}<option value="{{ k }}">{{ label }}</option>{% endfor %}</select></div>
      <div class="col-span-2 md:col-span-4"><label class="block text-xs font-bold mb-1">Nurse notes</label><input name="notes" class="w-full h-12 px-3 rounded-xl border"></div>
    </div>
    {% if v.purpose == 'checkup' and 'lab' in enabled %}<details class="bg-slate-50 rounded-xl p-3 border"><summary class="font-semibold text-sm cursor-pointer">Lab tests for this check-up (e.g. blood sugar)</summary>
      <div class="grid md:grid-cols-3 gap-1 mt-2">{% for t in lab_tests %}<label class="flex items-center gap-2 text-sm py-1"><input type="checkbox" name="lab_test_ids" value="{{ t.id }}" class="w-5 h-5"> {{ t.name }}</label>{% endfor %}</div></details>{% endif %}
    <div class="flex flex-wrap gap-3">
      {% if v.purpose == 'consultation' %}<button name="next" value="doctor" class="px-8 h-14 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Save and send to Doctor &rarr;</button>
      {% elif v.purpose == 'checkup' %}<button name="next" value="billing" class="px-8 h-14 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Check-up done &rarr;</button>
        <button name="next" value="doctor" class="px-6 h-14 bg-slate-800 text-white font-bold rounded-xl">Needs the doctor</button>
      {% else %}<button name="next" value="nurse" class="px-8 h-14 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Save and go to Procedures &rarr;</button>
        <button name="next" value="doctor" class="px-6 h-14 bg-slate-800 text-white font-bold rounded-xl">Needs the doctor</button>{% endif %}
      <button name="next" value="observation" class="px-6 h-14 bg-amber-500 text-white font-bold rounded-xl">Keep for observation</button>
    </div>
  </form>
</div>{% endfor %}</div>
<script>
function g(i){return document.getElementById(i)}
function bmi(id){var w=parseFloat(g('w-'+id).value),h=parseFloat(g('h-'+id).value);g('bmi-'+id).value=(w>0&&h>0)?(w/((h/100)*(h/100))).toFixed(1):''}
function mark(el,bad){['border-red-500','bg-red-50','text-red-700'].forEach(function(c){el.classList.toggle(c,bad)})}
function chk(id){var t=parseFloat(g('t-'+id).value),s=parseInt(g('s-'+id).value),d=parseInt(g('d-'+id).value);
 mark(g('t-'+id),!isNaN(t)&&(t<36.4||t>37.5));var bp=(!isNaN(s)&&s>=140)||(!isNaN(d)&&d>=90);mark(g('s-'+id),bp);mark(g('d-'+id),bp)}
</script>{% endif %}{% endblock %}""",

"observation.html": """{% extends "base.html" %}{% block content %}
<div class="mb-6 flex justify-between items-center"><div><h2 class="text-2xl font-black">Overnight observation</h2><p class="text-sm text-slate-500">Nurses add notes. The doctor reviews in the morning and decides: outpatient, admit or refer.</p></div>
  <div class="bg-amber-100 text-amber-800 font-bold px-4 py-2 rounded-xl text-sm">In observation: {{ rows|length }}</div></div>
{% if not rows %}<div class="bg-white rounded-2xl p-12 text-center shadow border"><p class="text-lg font-bold text-slate-600">Nobody in observation.</p></div>
{% else %}<div class="space-y-4">{% for r in rows %}<div class="bg-white rounded-2xl shadow border p-5">
  <div class="flex flex-wrap justify-between gap-2"><div><span class="font-mono text-xs bg-slate-100 px-2 py-1 rounded">{{ r.opd_no }}</span> <b class="text-lg ml-2">{{ r.full_name }}</b>
    <span class="text-xs text-slate-500 ml-2">since {{ r.created_at[5:16] }}</span></div>
    {% if r.allergies %}<span class="text-xs bg-red-100 text-red-700 px-2 py-1 rounded font-bold">ALLERGY: {{ r.allergies }}</span>{% endif %}</div>
  <p class="text-xs text-slate-500 mt-1">{{ r.reason or '' }}</p>
  <div class="mt-3 space-y-1">{% for n in notes[r.visit_id] %}<p class="text-sm border-b last:border-0 py-1">{{ n.detail }} <span class="text-xs text-slate-400">{{ n.who or '' }} {{ n.done_at[5:16] }}</span></p>{% else %}<p class="text-sm text-slate-400">No notes yet.</p>{% endfor %}</div>
  <form method="POST" action="/observation/{{ r.visit_id }}/note" class="flex gap-2 mt-3"><input name="note" required placeholder="Add an observation note" class="flex-1 h-11 px-3 rounded-xl border"><button class="px-5 h-11 bg-slate-800 text-white font-bold rounded-xl">Add</button></form>
  {% if 'doctor' in user.roles or 'admin' in user.roles %}<form method="POST" action="/observation/{{ r.visit_id }}/review" class="mt-3"><button class="w-full h-12 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Review now &rarr; consultation</button></form>{% endif %}
</div>{% endfor %}</div>{% endif %}{% endblock %}""",

"handover.html": """{% extends "base.html" %}{% block content %}
<h2 class="text-2xl font-black mb-1">Night handover</h2><p class="text-sm text-slate-500 mb-5">Everything since {{ since }}.</p>
<div class="grid grid-cols-3 gap-3 mb-6">
  <a href="/observation" class="bg-amber-50 border border-amber-200 rounded-2xl p-4 text-center"><p class="text-3xl font-black text-amber-700">{{ obs }}</p><p class="text-xs uppercase text-slate-500">In observation</p></a>
  <div class="bg-blue-50 border border-blue-200 rounded-2xl p-4 text-center"><p class="text-3xl font-black text-blue-700">{{ billing }}</p><p class="text-xs uppercase text-slate-500">Waiting for billing</p></div>
  <div class="bg-purple-50 border border-purple-200 rounded-2xl p-4 text-center"><p class="text-3xl font-black text-purple-700">{{ pending }}</p><p class="text-xs uppercase text-slate-500">SHA checks pending</p></div></div>
<div class="bg-white rounded-2xl border p-5"><h3 class="font-bold mb-2">Patients registered since then</h3>
  {% for n in night %}<div class="py-2 border-b last:border-0 text-sm"><div class="flex justify-between"><span><b>{{ n.full_name }}</b> <span class="text-xs text-slate-400">{{ n.opd_no }} &middot; {{ n.created_at[5:16] }}</span></span>
    <span class="text-xs bg-slate-100 px-2 py-0.5 rounded">{{ n.current_station | station }}</span></div>
    {% if n.unchecked %}<span class="text-[10px] bg-amber-100 text-amber-800 px-1.5 py-0.5 rounded font-bold">SHA check pending</span>{% endif %}
    {% if n.last_note %}<p class="text-xs text-slate-600 mt-1">Note: {{ n.last_note }}</p>{% endif %}</div>
  {% else %}<p class="text-sm text-slate-400">No patients in this period.</p>{% endfor %}</div>{% endblock %}""",

"finance_pending.html": """{% extends "base.html" %}{% block content %}
<h2 class="text-2xl font-black mb-1">SHA checks still pending</h2><p class="text-sm text-slate-500 mb-5">Patients registered by a night nurse, or who skipped the check. Record each result here.</p>
{% if not rows %}<div class="bg-white rounded-2xl p-12 text-center shadow border"><p class="text-lg font-bold text-slate-600">Nothing pending.</p></div>
{% else %}<div class="space-y-3">{% for r in rows %}<form method="POST" action="/finance/pending/{{ r.visit_id }}" class="bg-white rounded-2xl shadow border p-4 flex flex-wrap items-center gap-2">
  <div class="flex-1 min-w-[10rem]"><b>{{ r.full_name }}</b><div class="text-xs text-slate-500">{{ r.opd_no }} &middot; {{ r.visit_date }} &middot; now at {{ r.current_station | station }}</div></div>
  <select name="outcome" class="h-11 px-2 rounded-lg border font-bold text-sm"><option value="sha_eligible" {% if r.payer == 'sha' %}selected{% endif %}>SHA eligible</option><option value="sha_not_eligible">SHA not eligible</option><option value="cash" {% if r.payer == 'cash' %}selected{% endif %}>Cash patient</option></select>
  <input name="id_number_checked" value="{{ r.id_number or '' }}" placeholder="ID checked" class="w-36 h-11 px-2 rounded-lg border font-mono text-sm">
  <button class="h-11 px-4 bg-blue-600 text-white font-bold rounded-lg">Save</button></form>{% endfor %}</div>{% endif %}{% endblock %}""",

"credits.html": """{% extends "base.html" %}{% block content %}
<div class="mb-6 flex justify-between items-center"><div><h2 class="text-2xl font-black">Credits due</h2><p class="text-sm text-slate-500">Drugs the pharmacy gave less of than the patient paid for.</p></div>
  <div class="bg-amber-100 text-amber-800 font-bold px-4 py-2 rounded-xl text-sm">{{ fac.currency_code }} {{ total | money }}</div></div>
{% if not rows %}<div class="bg-white rounded-2xl p-12 text-center shadow border"><p class="text-lg font-bold text-slate-600">No credits due.</p></div>
{% else %}<div class="space-y-2">{% for r in rows %}<div class="bg-white rounded-2xl shadow border p-4 flex justify-between gap-2 text-sm"><div><b>{{ r.full_name }}</b> <span class="text-xs text-slate-400">{{ r.opd_no }}</span><br>{{ r.name }} {{ r.strength or '' }}: paid for {{ r.qty }}, given {{ r.qty_dispensed }}</div>
  <span class="font-black">{{ 0 if r.is_free else (r.short * r.price_per_unit) | money }}</span></div>{% endfor %}</div>{% endif %}{% endblock %}""",

"lab_queue.html": """{% extends "base.html" %}{% block content %}
<div class="mb-6 flex justify-between items-center"><div><h2 class="text-2xl font-black">Laboratory</h2><p class="text-sm text-slate-500">Patients sent for tests</p></div>
  <div class="bg-blue-100 text-blue-800 font-bold px-4 py-2 rounded-xl text-sm">Waiting: {{ queue|length }}</div></div>
{% if not queue %}<div class="bg-white rounded-2xl p-12 text-center shadow border"><p class="text-lg font-bold text-slate-600">No patients waiting.</p></div>
{% else %}<div class="space-y-3">{% for q in queue %}<a href="/lab/visit/{{ q.visit_id }}" class="flex justify-between items-center bg-white rounded-2xl shadow border p-5 hover:bg-slate-50">
  <div><span class="font-mono text-xs bg-slate-100 px-2 py-1 rounded">{{ q.opd_no }}</span> <b class="text-lg ml-2">{{ q.full_name }}</b></div>
  <span class="text-xs font-bold bg-amber-100 text-amber-800 px-3 py-1 rounded-full">{{ q.pending }} test(s) to do</span></a>{% endfor %}</div>{% endif %}{% endblock %}""",

"lab_visit.html": """{% extends "base.html" %}{% block content %}
<a href="/lab" class="text-sm text-emerald-700 font-bold">&larr; Back</a>
<div class="mt-2 mb-4"><span class="font-mono text-xs font-bold bg-slate-100 px-2.5 py-1 rounded">{{ v.opd_no }}</span><h2 class="text-2xl font-black mt-1">{{ v.full_name }}</h2>
  <p class="text-sm text-slate-500">{{ v.sex or '-' }}, {{ v.age_years if v.age_years is not none else '-' }} yrs</p></div>
<div class="space-y-3 mb-6">{% for r in reqs %}<form method="POST" action="/lab/visit/{{ v.id }}/result/{{ r.id }}" class="bg-white rounded-2xl shadow border p-4 {% if r.status == 'done' %}border-emerald-300{% endif %}">
  <div class="flex justify-between mb-2"><b>{{ r.name }}</b>{% if r.status == 'done' %}<span class="text-xs font-bold text-emerald-700">DONE</span>{% endif %}</div>
  <div class="grid md:grid-cols-4 gap-2">
    {% if r.result_type == 'posneg' %}<select name="result_text" class="h-11 px-2 rounded-lg border font-bold">{% for w in words %}<option {% if r.result_text == w %}selected{% endif %}>{{ w }}</option>{% endfor %}</select>
    {% else %}<input name="result_text" required value="{{ r.result_text or '' }}" placeholder="Result" class="h-11 px-3 rounded-lg border">{% endif %}
    <input name="unit" value="{{ r.unit or '' }}" placeholder="Unit" class="h-11 px-3 rounded-lg border"><input name="comment" value="{{ r.comment or '' }}" placeholder="Comment" class="h-11 px-3 rounded-lg border">
    <button class="h-11 bg-slate-800 text-white font-bold rounded-lg">{% if r.status == 'done' %}Update{% else %}Save result{% endif %}</button></div></form>{% endfor %}</div>
<form method="POST" action="/lab/visit/{{ v.id }}/finish"><button class="w-full h-14 {% if pending %}bg-slate-300 cursor-not-allowed{% else %}bg-emerald-600 hover:bg-emerald-700{% endif %} text-white font-bold text-lg rounded-xl" {% if pending %}disabled{% endif %}>All results in: send back &rarr;</button></form>{% endblock %}""",

"pharmacy.html": """{% extends "base.html" %}{% block content %}
<h2 class="text-2xl font-black mb-5">Pharmacy</h2>
{% if standalone_mode %}
<form method="POST" action="/pharmacy/walkin" class="bg-white rounded-2xl shadow border p-5 mb-6 space-y-3">
  <h3 class="font-black text-base">Walk-in / External Prescription</h3>
  <div class="grid md:grid-cols-3 gap-3">
    <input name="full_name" required placeholder="Patient Full Name*" class="h-11 px-3 rounded-xl border">
    <input name="phone" placeholder="Phone (optional)" class="h-11 px-3 rounded-xl border">
    <input name="external_ref" placeholder="External EMR / Receipt Ref" class="h-11 px-3 rounded-xl border font-mono">
    <select name="drug_id" class="md:col-span-2 h-11 px-3 rounded-xl border">{% for d in drugs %}<option value="{{ d.id }}">{{ d.name }} {{ d.strength or '' }} ({{ d.form }})</option>{% endfor %}</select>
    <input type="number" name="qty" min="1" max="1000" required placeholder="Qty*" class="h-11 px-3 rounded-xl border">
    <input name="dose" placeholder="Dose (e.g. 500mg TDS x 5d)" class="h-11 px-3 rounded-xl border">
    <input name="instructions" placeholder="Instructions" class="md:col-span-2 h-11 px-3 rounded-xl border">
  </div>
  <button class="px-6 h-11 bg-emerald-600 text-white font-bold rounded-xl">Create &amp; Dispense &rarr;</button>
</form>
{% endif %}
<h3 class="font-bold mb-2">Ready to dispense (paid, SHA, or external cleared)</h3>
{% for r in ready %}<a href="/pharmacy/visit/{{ r.visit_id }}" class="flex justify-between items-center bg-white rounded-2xl shadow border p-4 mb-2 hover:bg-slate-50"><div><span class="font-mono text-xs bg-slate-100 px-2 py-1 rounded">{{ r.opd_no }}</span> <b class="ml-2">{{ r.full_name }}</b>{% if r.external_ref %} <span class="text-xs font-mono text-slate-500">[{{ r.external_ref }}]</span>{% endif %}{% if r.allergies %} <span class="text-xs bg-red-100 text-red-700 px-2 py-0.5 rounded font-bold">ALLERGY</span>{% endif %}</div><span class="text-xs font-bold bg-emerald-100 text-emerald-800 px-3 py-1 rounded-full">{{ r.n }} item(s)</span></a>
{% else %}<p class="text-sm text-slate-400 mb-4">Nobody waiting.</p>{% endfor %}
<h3 class="font-bold mt-6 mb-1">Waiting for billing (night dispensing)</h3><p class="text-xs text-slate-500 mb-2">Use only when Finance is not in. The bill is done in the morning and your name is recorded.</p>
{% for r in night %}<a href="/pharmacy/visit/{{ r.visit_id }}" class="flex justify-between items-center bg-amber-50 border border-amber-200 rounded-2xl p-4 mb-2 hover:bg-amber-100"><div><span class="font-mono text-xs bg-white px-2 py-1 rounded">{{ r.opd_no }}</span> <b class="ml-2">{{ r.full_name }}</b></div><span class="text-xs font-bold">{{ r.n }} item(s), {{ r.payer }}</span></a>
{% else %}<p class="text-sm text-slate-400">None.</p>{% endfor %}{% endblock %}""",

"pharmacy_visit.html": """{% extends "base.html" %}{% block content %}
<a href="/pharmacy" class="text-sm text-emerald-700 font-bold">&larr; Back</a>
<div class="mt-2 mb-4"><span class="font-mono text-xs font-bold bg-slate-100 px-2.5 py-1 rounded">{{ v.opd_no }}</span><h2 class="text-2xl font-black mt-1">{{ v.full_name }}</h2><p class="text-sm text-slate-500">{{ v.sex or '-' }}, {{ v.age_years if v.age_years is not none else '-' }} yrs</p></div>
{% if night %}<div class="mb-4 p-3 bg-amber-50 border border-amber-200 rounded-xl text-sm text-amber-800">Night dispensing: this patient has not been billed yet. Finance will bill in the morning.</div>{% endif %}
{% if v.allergies %}<div class="mb-4 p-3 bg-red-100 border border-red-300 text-red-800 rounded-xl text-sm font-bold">ALLERGIES: {{ v.allergies }}</div>{% endif %}
<div class="space-y-3">{% for r in rx %}<div class="bg-white rounded-2xl shadow border p-4 {% if r.status == 'dispensed' %}bg-emerald-50{% endif %}">
  <div class="flex justify-between gap-2 mb-2"><div><b>{{ r.name }} {{ r.strength or '' }}</b><div class="text-xs text-slate-500">{{ r.dose or '' }} {{ r.route }} {{ r.frequency or '' }}{% if r.duration_days %} x {{ r.duration_days }}/7{% endif %} &middot; prescribed {{ r.qty }} {{ r.unit }}{% if r.instructions %} &middot; {{ r.instructions }}{% endif %}</div></div>
    <span class="text-xs font-bold {% if r.stock < r.qty %}text-red-600{% else %}text-slate-500{% endif %}">stock {{ r.stock }}</span></div>
  {% if r.status == 'pending' %}<form method="POST" action="/pharmacy/visit/{{ v.id }}/dispense/{{ r.id }}" class="flex gap-2"><input type="number" name="qty_given" min="1" max="{{ r.qty }}" value="{{ r.qty if r.stock >= r.qty else r.stock }}" class="w-28 h-11 px-3 rounded-lg border"><button class="flex-1 h-11 bg-emerald-600 text-white font-bold rounded-lg">Dispense</button></form>
  {% else %}<p class="text-xs font-bold text-emerald-700">DISPENSED: {{ r.qty_dispensed }}</p>{% endif %}</div>
{% else %}<p class="text-sm text-slate-400">Nothing to dispense.</p>{% endfor %}</div>{% endblock %}""",

"pharmacy_drugs.html": """{% extends "base.html" %}{% block content %}
<div class="mb-4 flex flex-wrap justify-between items-center gap-3">
  <div><h2 class="text-2xl font-black">Drugs and stock</h2>
    <p class="text-xs text-slate-500"><b>Add a new drug</b> registers a new medicine type in the catalog; <b>Receive stock</b> adds quantities &amp; batches.</p></div>
  <a href="/store/requisitions" class="px-4 py-2 bg-emerald-50 border border-emerald-200 text-emerald-800 rounded-xl text-sm font-bold">Request stock from Main Store &rarr;</a>
</div>
{% if low or soon or expired %}<div class="mb-6 grid md:grid-cols-3 gap-3 text-sm">
  <div class="bg-red-50 border border-red-200 rounded-2xl p-4"><b>Low stock ({{ low|length }})</b>{% for d in low %}<div class="text-xs">{{ d.name }} {{ d.strength or '' }}: {{ d.stock }}</div>{% endfor %}</div>
  <div class="bg-amber-50 border border-amber-200 rounded-2xl p-4"><b>Expiring in 90 days ({{ soon|length }})</b>{% for b in soon %}<div class="text-xs">{{ b.name }}: {{ b.qty_remaining }} by {{ b.expiry_date }}</div>{% endfor %}</div>
  <div class="bg-slate-100 border rounded-2xl p-4"><b>Expired, still on shelf ({{ expired|length }})</b>{% for b in expired %}<div class="text-xs">{{ b.name }}: {{ b.qty_remaining }} ({{ b.expiry_date }})</div>{% endfor %}</div></div>{% endif %}
<div class="grid md:grid-cols-2 gap-6 mb-6">
<form method="POST" action="/pharmacy/stock/receive" class="bg-white rounded-2xl shadow border p-5 space-y-3">
  <div><h3 class="font-black">Receive stock (Counter Purchase / Opening Balance)</h3>
    <p class="text-xs text-slate-500">{% if allow_direct %}Entries by Pharmacist enter <b>Pending Store/Owner approval</b>.{% else %}Direct entry disabled &mdash; request via Main Store.{% endif %}</p></div>
  <select name="drug_id" class="w-full h-11 px-2 rounded-lg border">{% for d in drugs %}<option value="{{ d.id }}">{{ d.name }} {{ d.strength or '' }} ({{ d.form }})</option>{% endfor %}</select>
  <div class="grid grid-cols-2 gap-2">
    <select name="source" class="h-11 px-2 rounded-lg border"><option value="purchase">Direct Purchase</option><option value="donation">Donation (priced)</option><option value="opening_balance">Opening Balance (May)</option></select>
    <input type="date" name="transaction_date" value="{{ today }}" title="Transaction date" class="h-11 px-3 rounded-lg border">
    <input type="number" name="qty" min="1" required placeholder="Quantity (units)*" class="h-11 px-3 rounded-lg border">
    <input type="number" step="0.01" min="0" name="unit_cost" value="0" placeholder="Unit cost ({{ fac.currency_code }})" class="h-11 px-3 rounded-lg border">
    <input name="batch_no" placeholder="Batch no." class="h-11 px-3 rounded-lg border">
    <input type="date" name="expiry_date" title="Expiry date" class="h-11 px-3 rounded-lg border">
    <input name="donor_or_supplier" placeholder="Supplier / Donor name" class="col-span-2 h-11 px-3 rounded-lg border">
  </div>
  <button class="w-full h-11 bg-emerald-600 text-white font-bold rounded-lg">Receive</button></form>
<form method="POST" action="/pharmacy/drugs/add" class="bg-white rounded-2xl shadow border p-5 space-y-3"><h3 class="font-black">Add a new drug to catalog</h3>
  <div class="grid grid-cols-2 gap-2"><input name="name" required placeholder="Name" class="h-11 px-3 rounded-lg border"><input name="strength" placeholder="Strength" class="h-11 px-3 rounded-lg border">
    <input name="form" placeholder="Form (tablet, syrup)" class="h-11 px-3 rounded-lg border"><input name="unit" required placeholder="Unit (tablet, vial)" class="h-11 px-3 rounded-lg border">
    <input type="number" step="0.5" min="0" name="price_per_unit" placeholder="Selling price per unit" class="h-11 px-3 rounded-lg border"><input type="number" min="0" name="reorder_level" placeholder="Reorder level" class="h-11 px-3 rounded-lg border">
    <input name="category" placeholder="Category (Antibiotics)" class="h-11 px-3 rounded-lg border"><select name="group_name" class="h-11 px-2 rounded-lg border"><option>Orals</option><option>Injectables</option><option>Other</option></select></div>
  <label class="flex items-center gap-2 text-sm"><input type="checkbox" name="is_free" value="1" class="w-5 h-5"> Free to patients ({{ fac.currency_code }} 0 &mdash; leave unticked for normal selling price)</label>
  <button class="w-full h-11 bg-slate-800 text-white font-bold rounded-lg">Add drug</button></form></div>
<div class="bg-white rounded-2xl shadow border p-5 mb-6"><h3 class="font-black mb-2">Batches</h3>
  {% for b in batches %}<form method="POST" action="/pharmacy/batch/{{ b.id }}/adjust" class="flex flex-wrap items-center gap-2 py-2 border-b last:border-0 text-sm">
    <span class="flex-1 min-w-[14rem]"><b>{{ b.name }} {{ b.strength or '' }}</b>
      <span class="text-[10px] font-bold uppercase px-1.5 py-0.5 rounded {% if b.approval_status == 'pending' %}bg-amber-100 text-amber-800{% elif b.approval_status == 'rejected' %}bg-red-100 text-red-700{% else %}bg-emerald-100 text-emerald-800{% endif %}">{{ b.approval_status }}</span>
      <span class="text-xs text-slate-500">tx {{ b.transaction_date or '-' }}, batch {{ b.batch_no or '-' }}, exp {{ b.expiry_date or '-' }}, {{ b.source }}{% if b.unit_cost %}, cost {{ b.unit_cost | money }}{% endif %}</span></span>
    <b>{{ b.qty_remaining }}</b><input type="date" name="transaction_date" value="{{ today }}" class="h-9 px-2 rounded border text-xs"><select name="reason" class="h-9 px-1 rounded border text-xs"><option value="expired">Expired</option><option value="damaged">Damaged</option><option value="adjust">Count correction (+/-)</option></select>
    <input type="number" name="change" placeholder="Qty" class="w-20 h-9 px-2 rounded border"><button class="px-3 h-9 bg-slate-800 text-white text-xs font-bold rounded">Save</button></form>
  {% else %}<p class="text-sm text-slate-400">No stock recorded.</p>{% endfor %}</div>
<div class="bg-white rounded-2xl shadow border p-5"><h3 class="font-black mb-2">All drugs</h3>
  {% for d in drugs %}<div class="flex justify-between text-sm py-1 border-b last:border-0"><span>{{ d.name }} {{ d.strength or '' }} <span class="text-xs text-slate-400">{{ d.category or '' }} {{ d.group_name or '' }} &middot; {{ fac.currency_code }} {{ d.price_per_unit | money }}</span></span><span class="{% if d.stock <= d.reorder_level %}text-red-600 font-bold{% endif %}">{{ d.stock }} {{ d.unit }}</span></div>{% endfor %}</div>{% endblock %}""",

"stock_sheet.html": """{% extends "base.html" %}{% block content %}
<div class="mb-4 flex flex-wrap justify-between items-center gap-3 print:hidden"><h2 class="text-2xl font-black">Pharmacy stock control</h2>
  <form method="GET" class="flex gap-2"><input type="date" name="day" value="{{ day }}" class="h-11 px-3 rounded-xl border"><button class="px-4 bg-slate-800 text-white font-bold rounded-xl">Show</button><button type="button" onclick="window.print()" class="px-4 bg-emerald-600 text-white font-bold rounded-xl">Print</button></form></div>
<h2 class="hidden print:block text-xl font-black mb-1">{{ fac.facility_name | upper }}: PHARMACY STOCK CONTROL</h2><p class="mb-2 text-sm">Date: <b>{{ day }}</b></p>
<table class="w-full text-sm bg-white border"><thead><tr class="bg-slate-100 text-left text-xs uppercase"><th class="p-2 border">Drug</th><th class="p-2 border">Opening</th><th class="p-2 border">Received</th><th class="p-2 border">Dispensed</th><th class="p-2 border">Adjusted</th><th class="p-2 border">Closing</th><th class="p-2 border">Requested</th><th class="p-2 border">Sign</th></tr></thead><tbody>
{% set ns = namespace(cat='') %}{% for r in sheet %}{% if (r.category or '') + (r.group_name or '') != ns.cat %}{% set ns.cat = (r.category or '') + (r.group_name or '') %}<tr class="bg-slate-50"><td colspan="8" class="p-2 border font-bold">{{ r.category or 'Other' }} ({{ r.group_name or '' }})</td></tr>{% endif %}
<tr><td class="p-2 border">{{ r.name }} {{ r.strength or '' }}</td><td class="p-2 border">{{ r.opening }}</td><td class="p-2 border">{{ r.received }}</td><td class="p-2 border">{{ r.dispensed }}</td><td class="p-2 border">{{ r.adjusted }}</td><td class="p-2 border font-bold">{{ r.closing }}</td><td class="p-2 border"></td><td class="p-2 border"></td></tr>{% endfor %}
</tbody></table>{% endblock %}""",

"settings.html": """{% extends "base.html" %}{% block content %}
<h2 class="text-2xl font-black mb-1">Facility &amp; Compliance Settings</h2>
<p class="text-sm text-slate-500 mb-5">Customize hospital identity, numbering, billing mode, DHA AfyaConnect mode, and security thresholds.</p>
<form method="POST" action="/admin/settings" class="bg-white rounded-2xl shadow border p-6 space-y-4 max-w-3xl">
  <div class="grid md:grid-cols-2 gap-4">
    <div><label class="block text-xs font-bold mb-1">Facility name*</label><input name="facility_name" required value="{{ vals.get('facility_name', '') }}" class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Subtitle</label><input name="facility_subtitle" value="{{ vals.get('facility_subtitle', '') }}" class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Registration / KMPDC Cert No.</label><input name="registration_cert_no" value="{{ vals.get('registration_cert_no', '') }}" class="w-full h-11 px-3 rounded-xl border font-mono"></div>
    <div><label class="block text-xs font-bold mb-1">KMHFL MFL Code</label><input name="mfl_code" value="{{ vals.get('mfl_code', '') }}" class="w-full h-11 px-3 rounded-xl border font-mono"></div>
    <div><label class="block text-xs font-bold mb-1">SHA Provider Code</label><input name="sha_provider_code" value="{{ vals.get('sha_provider_code', '') }}" class="w-full h-11 px-3 rounded-xl border font-mono"></div>
    <div><label class="block text-xs font-bold mb-1">Facility Phone</label><input name="facility_phone" value="{{ vals.get('facility_phone', '') }}" class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Facility Address</label><input name="facility_address" value="{{ vals.get('facility_address', '') }}" class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Operating Hours Label</label><input name="hours_label" value="{{ vals.get('hours_label', 'Open 24 hours') }}" class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">OPD Number Prefix</label><input name="opd_prefix" value="{{ vals.get('opd_prefix', 'OPD') }}" class="w-full h-11 px-3 rounded-xl border font-mono"></div>
    <div><label class="block text-xs font-bold mb-1">Next OPD Number</label><input type="number" name="next_opd_no" min="1" value="{{ vals.get('next_opd_no', 1) }}" class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Receipt Mode</label><select name="receipt_mode" class="w-full h-11 px-3 rounded-xl border"><option value="auto" {% if vals.get('receipt_mode') != 'manual' %}selected{% endif %}>Automatic</option><option value="manual" {% if vals.get('receipt_mode') == 'manual' %}selected{% endif %}>Manual paper book</option></select></div>
    <div><label class="block text-xs font-bold mb-1">Next Auto Receipt (highest: {{ top_receipt or 'none' }})</label><input type="number" name="next_receipt_no" min="1" value="{{ vals.get('next_receipt_no', 1) }}" class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Billing Mode</label><select name="billing_mode" class="w-full h-11 px-3 rounded-xl border"><option value="internal" {% if vals.get('billing_mode') != 'external' %}selected{% endif %}>Internal Billing</option><option value="external" {% if vals.get('billing_mode') == 'external' %}selected{% endif %}>External Finance System (API/Webhook)</option></select></div>
    <div><label class="block text-xs font-bold mb-1">DHA AfyaConnect Mode</label><select name="dha_env" class="w-full h-11 px-3 rounded-xl border"><option value="offline" {% if vals.get('dha_env') == 'offline' %}selected{% endif %}>Offline (Local Only)</option><option value="sandbox" {% if vals.get('dha_env') == 'sandbox' %}selected{% endif %}>DHA Sandbox (UAT)</option><option value="production" {% if vals.get('dha_env') == 'production' %}selected{% endif %}>DHA Production</option></select></div>
    <div class="md:col-span-2"><label class="block text-xs font-bold mb-1">DHA AfyaConnect Base URL</label><input name="dha_base_url" value="{{ vals.get('dha_base_url', 'https://api-uat.dha.go.ke') }}" class="w-full h-11 px-3 rounded-xl border font-mono text-sm"></div>
    <div><label class="block text-xs font-bold mb-1">Password Expiry (days, 0 = off)</label><input type="number" name="password_max_age_days" min="0" max="365" value="{{ vals.get('password_max_age_days', 90) }}" class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Idle Auto-Lock (seconds)</label><input type="number" name="idle_timeout_seconds" min="60" max="7200" value="{{ vals.get('idle_timeout_seconds', 600) }}" class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Next Monthly Checkup Date</label><input type="date" name="next_checkup_date" value="{{ vals.get('next_checkup_date', '') }}" class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Allow Pharmacy Direct Stock Entry</label><select name="allow_pharmacy_direct_stock" class="w-full h-11 px-3 rounded-xl border"><option value="1" {% if vals.get('allow_pharmacy_direct_stock', '1') == '1' %}selected{% endif %}>Yes (queued for Store/Owner approval)</option><option value="0" {% if vals.get('allow_pharmacy_direct_stock') == '0' %}selected{% endif %}>No (Storekeeper only)</option></select></div>
    <div><label class="block text-xs font-bold mb-1">Allow Pending Counter Stock to Dispense</label><select name="pharmacy_pending_dispensable" class="w-full h-11 px-3 rounded-xl border"><option value="1" {% if vals.get('pharmacy_pending_dispensable', '1') == '1' %}selected{% endif %}>Yes (dispense while awaiting Store approval)</option><option value="0" {% if vals.get('pharmacy_pending_dispensable') == '0' %}selected{% endif %}>No (must be approved first)</option></select></div>
    <div class="md:col-span-2 pt-3 border-t"><h3 class="font-black text-sm">Optional KRA eTIMS / VSCU Tax Integration</h3><p class="text-xs text-slate-500">When enabled, valid cash/M-Pesa receipts queue a kra_etims invoice in the store-and-forward outbox.</p></div>
    <div><label class="block text-xs font-bold mb-1">KRA eTIMS Integration</label><select name="etims_enabled" class="w-full h-11 px-3 rounded-xl border"><option value="0" {% if vals.get('etims_enabled', '0') != '1' %}selected{% endif %}>Disabled</option><option value="1" {% if vals.get('etims_enabled') == '1' %}selected{% endif %}>Enabled (Queue receipts for eTIMS)</option></select></div>
    <div><label class="block text-xs font-bold mb-1">Facility KRA PIN (TIN)</label><input name="etims_pin" value="{{ vals.get('etims_pin', '') }}" placeholder="e.g. P051234567X" class="w-full h-11 px-3 rounded-xl border font-mono"></div>
    <div><label class="block text-xs font-bold mb-1">eTIMS Branch ID (BHF ID)</label><input name="etims_bhf_id" value="{{ vals.get('etims_bhf_id', '00') }}" placeholder="00" class="w-full h-11 px-3 rounded-xl border font-mono"></div>
    <div><label class="block text-xs font-bold mb-1">eTIMS VSCU / OSCU Endpoint URL</label><input name="etims_api_url" value="{{ vals.get('etims_api_url', '') }}" placeholder="http://127.0.0.1:8088/etims/saveSales" class="w-full h-11 px-3 rounded-xl border font-mono text-xs"></div>
  </div>
  <button class="w-full h-14 bg-emerald-600 hover:bg-emerald-700 text-white font-bold text-lg rounded-xl">Save settings</button>
</form>{% endblock %}""",

"duplicate.html": """{% extends "base.html" %}{% block content %}
<div class="max-w-2xl mx-auto bg-white rounded-2xl shadow border p-6">
  <h2 class="text-xl font-black mb-1">This patient may already be registered</h2>
  <p class="text-sm text-slate-500 mb-4">Someone with the same ID, SHA number, or phone number is already in the system. Check before creating a second file.</p>
  {% for d in dups %}<div class="p-3 mb-3 rounded-xl border bg-amber-50"><div class="flex flex-wrap justify-between gap-2"><div><b>{{ d.full_name }}</b> <span class="text-xs text-slate-500">{{ d.opd_no }} &middot; {{ d.sex or '-' }}, {{ d.age_years if d.age_years is not none else '-' }} yrs &middot; {{ d.phone or 'no phone' }}</span><div class="text-xs text-amber-800 font-bold">{{ d.why }}</div></div>
    <form method="POST" action="/reception/revisit/{{ d.id }}"><input type="hidden" name="payer" value="{{ form.payer }}"><input type="hidden" name="purpose" value="{{ form.purpose }}"><input type="hidden" name="reason" value="{{ form.reason }}"><button class="h-11 px-4 bg-emerald-600 text-white font-bold rounded-lg">Same person: start a visit</button></form></div></div>{% endfor %}
  <form method="POST" action="/reception/register" class="mt-4">{% for k, val in form.items() %}<input type="hidden" name="{{ k }}" value="{{ val }}">{% endfor %}<input type="hidden" name="confirm_duplicate" value="1">
    <button class="w-full h-12 bg-white border-2 border-slate-300 font-bold rounded-xl">Different person: register as new</button></form>
  <a href="/reception" class="block text-center mt-3 text-sm text-slate-500 underline">Cancel</a>
</div>{% endblock %}""",

"patient_edit.html": """{% extends "base.html" %}{% block content %}
<div class="max-w-xl mx-auto space-y-6">
<div class="bg-white rounded-2xl shadow border p-6"><h2 class="text-xl font-black mb-1">Edit patient details</h2><p class="text-xs text-slate-500 mb-4">{{ p.opd_no }}. Every change is logged with the old value.</p>
<form method="POST" action="/reception/patient/{{ p.id }}/edit" class="space-y-3">
  <input name="full_name" required value="{{ p.full_name }}" placeholder="Full name" class="w-full h-12 px-4 rounded-xl border">
  <div class="grid grid-cols-2 gap-3"><input type="number" name="age_years" min="0" max="120" value="{{ p.age_years if p.age_years is not none else '' }}" placeholder="Age" class="h-12 px-4 rounded-xl border">
    <select name="sex" class="h-12 px-4 rounded-xl border"><option value="">Sex</option><option value="F" {% if p.sex == 'F' %}selected{% endif %}>Female</option><option value="M" {% if p.sex == 'M' %}selected{% endif %}>Male</option></select>
    <input name="id_number" value="{{ p.id_number or '' }}" placeholder="National ID" class="h-12 px-4 rounded-xl border font-mono"><input name="phone" value="{{ p.phone or '' }}" placeholder="Phone" class="h-12 px-4 rounded-xl border">
    <input name="sha_number" value="{{ p.sha_number or '' }}" placeholder="SHA Member No." class="h-12 px-4 rounded-xl border font-mono"><input name="nupi" value="{{ p.nupi or '' }}" placeholder="NUPI" class="h-12 px-4 rounded-xl border font-mono">
    <input name="village_landmark" value="{{ p.village_landmark or '' }}" placeholder="Village / landmark" class="h-12 px-4 rounded-xl border"><input name="county_subcounty" value="{{ p.county_subcounty or '' }}" placeholder="County / sub-county" class="h-12 px-4 rounded-xl border"></div>
  <input name="allergies" value="{{ p.allergies or '' }}" placeholder="Known allergies" class="w-full h-12 px-4 rounded-xl border">
  <label class="flex items-center gap-2 text-sm"><input type="checkbox" name="hie_consent" value="1" {% if p.hie_consent %}checked{% endif %} class="w-5 h-5"> HIE / SHA sharing consent given</label>
  <button class="w-full h-14 bg-emerald-600 hover:bg-emerald-700 text-white font-bold text-lg rounded-xl">Save changes</button></form></div>
<form method="POST" action="/reception/patient/{{ p.id }}/merge" class="bg-amber-50 border border-amber-200 rounded-2xl p-5 space-y-3">
  <h3 class="font-bold text-amber-900 text-sm">Merge Duplicate Patient</h3>
  <p class="text-xs text-amber-800">Moves all visits from <b>{{ p.opd_no }}</b> into the primary patient record selected below (no records are deleted).</p>
  <select name="target_patient_id" class="w-full h-11 px-3 rounded-xl border bg-white text-sm">{% for o in others %}<option value="{{ o.id }}">{{ o.opd_no }} &mdash; {{ o.full_name }} ({{ o.phone or 'no phone' }})</option>{% endfor %}</select>
  <button class="px-5 h-11 bg-amber-600 text-white font-bold text-sm rounded-xl">Merge into selected patient</button>
</form>
</div>{% endblock %}""",

"audit.html": """{% extends "base.html" %}{% block content %}
<div class="mb-4 flex flex-wrap justify-between items-center gap-3">
  <div><h2 class="text-2xl font-black">Tamper-Evident Activity Log</h2>
    <p class="text-sm text-slate-500">Hash-chained audit trail ({{ total_rows }} entries). Chain status:
      {% if chain_ok %}<span class="font-bold text-emerald-700">VERIFIED INTACT</span>
      {% else %}<span class="font-bold text-red-700">TAMPER DETECTED AT ENTRY #{{ broken_id }}</span>{% endif %}
    </p></div>
  <form method="GET" class="flex gap-2"><input name="q" value="{{ q }}" placeholder="Search action, category, or person" class="h-11 px-3 rounded-xl border"><button class="px-4 bg-slate-800 text-white font-bold rounded-xl">Search</button></form></div>
<div class="bg-white rounded-2xl border overflow-x-auto"><table class="w-full text-xs"><thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-2">When</th><th>Category</th><th>Who</th><th>Action</th><th>Record</th><th>Old</th><th>New</th><th>Hash</th></tr></thead><tbody>
{% for r in rows %}<tr class="border-b align-top"><td class="p-2 whitespace-nowrap">{{ r.at }}</td><td><span class="px-1.5 py-0.5 rounded bg-slate-100">{{ r.event_category }}</span></td><td>{{ r.who or 'API/System' }} <span class="text-slate-400">{{ r.role or '' }}</span></td><td class="font-semibold">{{ r.action }}</td><td>{{ r.table_name or '' }} {{ r.record_id if r.record_id is not none else '' }}</td><td class="max-w-[12rem] break-words">{{ r.old_value or '' }}</td><td class="max-w-[12rem] break-words">{{ r.new_value or '' }}</td><td class="font-mono text-[10px] text-slate-400">{{ (r.entry_hash or '')[:10] }}</td></tr>
{% else %}<tr><td colspan="8" class="p-6 text-center text-slate-400">Nothing logged.</td></tr>{% endfor %}</tbody></table></div>{% endblock %}""",
}

m.ROLE_HOME.update({"lab": "/lab", "pharmacy": "/pharmacy"})
m.NAV.extend([
    ("nurse", "/reception", "Register (night)"),
    ("nurse", "/observation", "Observation"), ("doctor", "/observation", "Observation"),
    ("nurse", "/pharmacy", "Pharmacy (night)"), ("doctor", "/pharmacy", "Pharmacy (night)"),
    ("nurse", "/handover", "Handover"), ("doctor", "/handover", "Handover"),
    ("finance", "/handover", "Handover"),
    ("finance", "/finance/pending", "Pending checks"), ("finance", "/billing/credits", "Credits due"),
    ("finance", "/pharmacy/stock-sheet", "Stock sheet"), ("owner", "/pharmacy/stock-sheet", "Stock sheet"),
    ("lab", "/lab", "Lab"),
    ("pharmacy", "/pharmacy", "Pharmacy"), ("pharmacy", "/pharmacy/drugs", "Drugs and stock"),
    ("pharmacy", "/pharmacy/stock-sheet", "Stock sheet"),
    ("admin", "/admin/settings", "Settings"), ("admin", "/admin/audit", "Activity log"), ("owner", "/admin/audit", "Activity log"),
])
