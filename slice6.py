"""
Slice 6 (Phase C):
- Maternity, ANC Booking, Live Partograph SVG, Delivery/APGAR Register, PNC & MOH 510 KEPI Immunisation (/maternity)
- Operating Theatre Scheduling, Mandatory 3-Stage WHO Surgical Safety Checklist, Intra-Op Vitals, Store Consumables & Billing (/theatre)
- Elderly & Chronic Home Care Outreach Visits tied to Patient Records (/outreach)
Loaded by main.py after slice5.py.
"""
import csv
import io
import sqlite3
import sys
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

import slice2 as s2
import slice4b as s4b

m = sys.modules.get("main") or sys.modules["__main__"]
get_db, require, render, go, flash, audit = m.get_db, m.require, m.render, m.go, m.flash, m.audit
NOW, TODAY = m.NOW, m.TODAY
router = APIRouter()

MATERNITY_ROLES = ("nurse", "doctor", "reception", "owner")
THEATRE_ROLES = ("doctor", "nurse", "owner")
OUTREACH_ROLES = ("nurse", "doctor", "owner")

KEPI_VACCINES = [
    "BCG", "OPV-0", "OPV-1", "OPV-2", "OPV-3",
    "Penta-1", "Penta-2", "Penta-3",
    "PCV10-1", "PCV10-2", "PCV10-3",
    "Rota-1", "Rota-2", "Rota-3",
    "IPV", "MR-1 (9m)", "MR-2 (18m)", "Vit A", "HPV", "TTV / Td",
]
THEATRE_ROOMS = ["Theatre 1", "Theatre 2", "Minor Theatre", "Maternity Theatre"]
ANAESTHESIA_TYPES = ["General", "Spinal", "Regional", "Local", "Sedation"]
ASA_GRADES = ["ASA I", "ASA II", "ASA III", "ASA IV", "ASA V"]
DELIVERY_MODES = ["SVD", "Assisted Vacuum", "Assisted Forceps", "Caesarean Section", "Breech"]
MOBILITY_OPTIONS = ["Independent", "Ambulatory with support", "Wheelchair / Chair-bound", "Bedbound"]


def _csv_safe(v) -> str:
    s = "" if v is None else str(v)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def _opt_int(val: Optional[str]) -> Optional[int]:
    txt = (val or "").strip()
    if not txt:
        return None
    try:
        return int(txt)
    except ValueError:
        return None


def _opt_float(val: Optional[str]) -> Optional[float]:
    txt = (val or "").strip()
    if not txt:
        return None
    try:
        return float(txt)
    except ValueError:
        return None


def _attach_charge_to_visit_bill(
    con: sqlite3.Connection,
    visit_id: Optional[int],
    item_type: str,
    ref_id: Optional[int],
    description: str,
    qty: float,
    unit_price: float,
    user_id: int,
) -> Optional[int]:
    """Attach a manual bill_item (is_auto=0) to a visit's open bill when billing is internal & active."""
    if not visit_id or unit_price <= 0 or qty <= 0:
        return None
    fac = m.get_facility_settings(con)
    if "billing" not in m.ENABLED or fac.get("billing_mode") != "internal":
        return None
    v = con.execute("SELECT id, payer FROM visits WHERE id=?", (visit_id,)).fetchone()
    if not v:
        return None
    bill = con.execute("SELECT id, status FROM bills WHERE visit_id=?", (visit_id,)).fetchone()
    if not bill:
        bid = con.execute(
            f"INSERT INTO bills(visit_id, payer, total, status, created_by, created_at) VALUES (?,?,0,'open',?,{NOW})",
            (visit_id, v["payer"], user_id),
        ).lastrowid
    else:
        bid = bill["id"]
        if bill["status"] not in ("open", "owing"):
            return None
    amount = round(qty * unit_price, 2)
    con.execute(
        """INSERT INTO bill_items(bill_id, item_type, item_ref_id, description, qty, unit_price, amount, is_auto)
           VALUES (?,?,?,?,?,?,?,0)""",
        (bid, item_type, ref_id, description[:120], qty, unit_price, amount),
    )
    s2.recalc(con, bid)
    return bid


def _build_partograph_svg(entries) -> dict:
    """Compute SVG polyline coordinates for WHO modified Partograph (4-10cm over 0-12h)."""
    w, h = 680, 250
    pad_l, pad_r, pad_t, pad_b = 48, 24, 18, 34
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b

    def x_px(hr: float) -> float:
        clamped = max(0.0, min(12.0, float(hr)))
        return round(pad_l + (clamped / 12.0) * plot_w, 1)

    def y_px(cm: float) -> float:
        clamped = max(4.0, min(10.0, float(cm)))
        return round(pad_t + ((10.0 - clamped) / 6.0) * plot_h, 1)

    alert_line = f"{x_px(0)},{y_px(4)} {x_px(6)},{y_px(10)}"
    action_line = f"{x_px(4)},{y_px(4)} {x_px(10)},{y_px(10)}"

    pts = []
    poly_coords = []
    alert_crossed = False
    action_crossed = False
    for e in entries:
        hr = float(e["hours_since_active"] or 0)
        cm = float(e["cervical_dilation_cm"] or 4)
        px, py = x_px(hr), y_px(cm)
        pts.append({"x": px, "y": py, "hr": hr, "cm": cm, "fhr": e["fhr_bpm"]})
        poly_coords.append(f"{px},{py}")
        if cm < min(10.0, 4.0 + hr):
            alert_crossed = True
        if hr >= 4.0 and cm < min(10.0, 4.0 + (hr - 4.0)):
            action_crossed = True

    grid_x = [{"hr": i, "x": x_px(i)} for i in range(0, 13, 2)]
    grid_y = [{"cm": cm, "y": y_px(cm)} for cm in range(4, 11)]
    return {
        "w": w, "h": h, "pad_l": pad_l, "pad_r": pad_r, "pad_t": pad_t, "pad_b": pad_b,
        "plot_w": plot_w, "plot_h": plot_h,
        "alert_line": alert_line,
        "action_line": action_line,
        "polyline": " ".join(poly_coords),
        "points": pts,
        "grid_x": grid_x,
        "grid_y": grid_y,
        "alert_crossed": alert_crossed,
        "action_crossed": action_crossed,
    }


# ------------------------------------------------------------------ Maternity, ANC & Immunisation
@router.get("/maternity", response_class=HTMLResponse)
def maternity_hub(
    request: Request,
    user=Depends(require(*MATERNITY_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    today = s4b._today_str(con)
    anc_rows = con.execute(
        """SELECT ap.*, p.opd_no, p.full_name, p.age_years, p.phone,
                  (SELECT COUNT(*) FROM anc_visits av WHERE av.anc_profile_id = ap.id) AS visit_count,
                  (SELECT MAX(av.next_anc_date) FROM anc_visits av WHERE av.anc_profile_id = ap.id) AS next_anc_date
           FROM anc_profiles ap
           JOIN patients p ON p.id = ap.patient_id
           ORDER BY CASE ap.status WHEN 'active' THEN 0 WHEN 'delivered' THEN 1 ELSE 2 END, ap.id DESC LIMIT 40"""
    ).fetchall()
    deliveries = con.execute(
        """SELECT d.*, p.opd_no, p.full_name, p.age_years, ap.anc_no,
                  (SELECT COUNT(*) FROM partograph_entries pe WHERE pe.delivery_id = d.id) AS parto_count
           FROM deliveries d
           JOIN patients p ON p.id = d.patient_id
           LEFT JOIN anc_profiles ap ON ap.id = d.anc_profile_id
           ORDER BY CASE d.status WHEN 'in_labour' THEN 0 WHEN 'delivered' THEN 1 ELSE 2 END, d.id DESC LIMIT 40"""
    ).fetchall()
    patients = con.execute(
        "SELECT id, opd_no, full_name, sex, age_years FROM patients ORDER BY id DESC LIMIT 80"
    ).fetchall()
    female_patients = [p for p in patients if p["sex"] != "M"] or patients
    imm_today = con.execute("SELECT COUNT(*) FROM immunisation_records WHERE given_date=?", (today,)).fetchone()[0]
    in_labour_cnt = sum(1 for d in deliveries if d["status"] == "in_labour")
    active_anc_cnt = sum(1 for a in anc_rows if a["status"] == "active")
    return render(
        request, "maternity_hub.html", user,
        anc_rows=anc_rows,
        deliveries=deliveries,
        patients=female_patients,
        today=today,
        stats={
            "active_anc": active_anc_cnt,
            "in_labour": in_labour_cnt,
            "deliveries_total": len(deliveries),
            "imm_today": imm_today,
        },
    )


@router.post("/maternity/anc/new")
def maternity_anc_new(
    request: Request,
    patient_id: int = Form(...),
    lmp_date: str = Form(...),
    gravida: int = Form(1),
    parity: str = Form("0+0"),
    blood_group: str = Form(""),
    rhesus: str = Form("Unknown"),
    hiv_status: str = Form("unknown"),
    syphilis_vdrl: str = Form("not_done"),
    hb_gdl: str = Form(""),
    risk_level: str = Form("normal"),
    risk_notes: str = Form(""),
    user=Depends(require("nurse", "doctor", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    pat = con.execute("SELECT id, full_name FROM patients WHERE id=?", (patient_id,)).fetchone()
    if (
        not pat or not s2.valid_date(lmp_date)
        or gravida < 1 or rhesus not in ("+", "-", "Unknown")
        or hiv_status not in ("negative", "positive", "unknown")
        or risk_level not in ("normal", "high_risk")
    ):
        flash(request, "Check patient, LMP date (YYYY-MM-DD), and ANC fields.", "err")
        return go("/maternity")
    edd = (datetime.strptime(lmp_date, "%Y-%m-%d") + timedelta(days=280)).strftime("%Y-%m-%d")
    nxt_seq = con.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM anc_profiles").fetchone()[0]
    anc_no = f"ANC-{datetime.now().year}-{nxt_seq:03d}"
    hb_val = _opt_float(hb_gdl)
    anc_id = con.execute(
        """INSERT INTO anc_profiles(patient_id, anc_no, lmp_date, edd_date, gravida, parity, blood_group,
           rhesus, hiv_status, syphilis_vdrl, hb_gdl, risk_level, risk_notes, created_by)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            patient_id, anc_no, lmp_date, edd, gravida, parity.strip()[:20] or "0+0",
            blood_group.strip()[:6] or None, rhesus, hiv_status,
            syphilis_vdrl.strip()[:30] or "not_done", hb_val,
            risk_level, risk_notes.strip()[:300] or None, user["id"],
        ),
    ).lastrowid
    audit(con, user["id"], "create_anc_profile", "anc_profiles", anc_id, new=f"{anc_no} EDD={edd}", category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Booked {pat['full_name']} into ANC ({anc_no}). Computed EDD: {edd}.")
    return go(f"/maternity/anc/{anc_id}")


@router.get("/maternity/anc/{anc_id}", response_class=HTMLResponse)
def maternity_anc_detail(
    request: Request,
    anc_id: int,
    user=Depends(require(*MATERNITY_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    prof = con.execute(
        """SELECT ap.*, p.opd_no, p.full_name, p.age_years, p.phone, p.allergies
           FROM anc_profiles ap JOIN patients p ON p.id = ap.patient_id WHERE ap.id=?""",
        (anc_id,),
    ).fetchone()
    if not prof:
        raise HTTPException(status_code=404, detail="ANC profile not found.")
    visits = con.execute(
        """SELECT av.*, u.name AS recorded_by_name
           FROM anc_visits av LEFT JOIN users u ON u.id = av.recorded_by
           WHERE av.anc_profile_id=? ORDER BY av.visit_number DESC, av.id DESC""",
        (anc_id,),
    ).fetchall()
    today = s4b._today_str(con)
    try:
        ga_days = (datetime.strptime(today, "%Y-%m-%d") - datetime.strptime(prof["lmp_date"], "%Y-%m-%d")).days
        est_ga = max(4, min(44, ga_days // 7))
    except ValueError:
        est_ga = 20
    deliv = con.execute("SELECT id, status FROM deliveries WHERE anc_profile_id=? ORDER BY id DESC LIMIT 1", (anc_id,)).fetchone()
    return render(
        request, "maternity_anc_detail.html", user,
        prof=prof, visits=visits, today=today, est_ga=est_ga, deliv=deliv,
    )


@router.post("/maternity/anc/{anc_id}/visit")
def maternity_anc_visit_add(
    request: Request,
    anc_id: int,
    visit_date: str = Form(""),
    gestation_weeks: str = Form(""),
    weight_kg: str = Form(""),
    bp_sys: str = Form(""),
    bp_dia: str = Form(""),
    fundal_height_cm: str = Form(""),
    fhr_bpm: str = Form(""),
    presentation: str = Form("Cephalic"),
    urine_protein: str = Form("nil"),
    iptp_given: Optional[str] = Form(None),
    ttv_given: Optional[str] = Form(None),
    ifas_given: Optional[str] = Form(None),
    clinical_notes: str = Form(""),
    next_anc_date: str = Form(""),
    user=Depends(require("nurse", "doctor", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    prof = con.execute("SELECT * FROM anc_profiles WHERE id=?", (anc_id,)).fetchone()
    if not prof:
        raise HTTPException(status_code=404, detail="ANC profile not found.")
    today = s4b._today_str(con)
    vdate = visit_date.strip() if s2.valid_date(visit_date.strip()) else today
    vno = con.execute("SELECT COALESCE(MAX(visit_number), 0) + 1 FROM anc_visits WHERE anc_profile_id=?", (anc_id,)).fetchone()[0]
    next_d = next_anc_date.strip()
    if next_d and not s2.valid_date(next_d):
        flash(request, "Invalid next ANC date format (YYYY-MM-DD).", "err")
        return go(f"/maternity/anc/{anc_id}")

    vid = con.execute(
        """INSERT INTO anc_visits(anc_profile_id, visit_date, visit_number, gestation_weeks, weight_kg,
           bp_sys, bp_dia, fundal_height_cm, fhr_bpm, presentation, urine_protein,
           iptp_given, ttv_given, ifas_given, clinical_notes, next_anc_date, recorded_by)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            anc_id, vdate, vno, _opt_int(gestation_weeks), _opt_float(weight_kg),
            _opt_int(bp_sys), _opt_int(bp_dia), _opt_float(fundal_height_cm),
            _opt_int(fhr_bpm), presentation.strip()[:40] or None, urine_protein.strip()[:20] or "nil",
            1 if iptp_given else 0, 1 if ttv_given else 0, 1 if ifas_given else 0,
            clinical_notes.strip()[:400] or None, next_d or None, user["id"],
        ),
    ).lastrowid
    audit(con, user["id"], "record_anc_visit", "anc_visits", vid, new=f"ANC#{anc_id} visit={vno}", category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Recorded ANC Visit #{vno}.")
    return go(f"/maternity/anc/{anc_id}")


@router.post("/maternity/labour/admit")
def maternity_labour_admit(
    request: Request,
    patient_id: int = Form(...),
    anc_profile_id: str = Form(""),
    membrane_status: str = Form("intact"),
    user=Depends(require("nurse", "doctor", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    pat = con.execute("SELECT id, full_name FROM patients WHERE id=?", (patient_id,)).fetchone()
    if not pat:
        flash(request, "Patient not found.", "err")
        return go("/maternity")
    anc_id = _opt_int(anc_profile_id)
    did = con.execute(
        f"""INSERT INTO deliveries(patient_id, anc_profile_id, labour_started_at, membrane_status, status)
            VALUES (?,?,{NOW},?,'in_labour')""",
        (patient_id, anc_id, membrane_status.strip()[:40] or "intact"),
    ).lastrowid
    audit(con, user["id"], "admit_labour", "deliveries", did, new=f"patient={pat['full_name']}", category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"{pat['full_name']} admitted to Labour & Partograph monitoring.")
    return go(f"/maternity/labour/{did}")


@router.get("/maternity/labour/{deliv_id}", response_class=HTMLResponse)
def maternity_labour_detail(
    request: Request,
    deliv_id: int,
    user=Depends(require(*MATERNITY_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    d = con.execute(
        """SELECT d.*, p.opd_no, p.full_name, p.age_years, p.allergies, ap.anc_no, ap.edd_date, ap.gravida, ap.parity,
                  u.name AS delivered_by_name
           FROM deliveries d
           JOIN patients p ON p.id = d.patient_id
           LEFT JOIN anc_profiles ap ON ap.id = d.anc_profile_id
           LEFT JOIN users u ON u.id = d.delivered_by
           WHERE d.id=?""",
        (deliv_id,),
    ).fetchone()
    if not d:
        raise HTTPException(status_code=404, detail="Labour/delivery record not found.")
    entries = con.execute(
        """SELECT pe.*, u.name AS recorded_by_name
           FROM partograph_entries pe LEFT JOIN users u ON u.id = pe.recorded_by
           WHERE pe.delivery_id=? ORDER BY pe.hours_since_active, pe.id""",
        (deliv_id,),
    ).fetchall()
    chart = _build_partograph_svg(entries)
    next_hr = round(float(entries[-1]["hours_since_active"]) + 1.0, 1) if entries else 0.0
    return render(
        request, "maternity_labour.html", user,
        d=d, entries=entries, chart=chart, next_hr=next_hr, modes=DELIVERY_MODES,
    )


@router.post("/maternity/labour/{deliv_id}/partograph")
def maternity_partograph_add(
    request: Request,
    deliv_id: int,
    hours_since_active: float = Form(0.0),
    cervical_dilation_cm: float = Form(...),
    descent_fifths: str = Form("3"),
    contractions_per_10m: str = Form("3"),
    fhr_bpm: str = Form("140"),
    liquor: str = Form("Clear"),
    moulding: str = Form("0"),
    bp_sys: str = Form(""),
    bp_dia: str = Form(""),
    pulse: str = Form(""),
    temp_c: str = Form(""),
    oxytocin_mu: str = Form("0"),
    notes: str = Form(""),
    user=Depends(require("nurse", "doctor", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    d = con.execute("SELECT id FROM deliveries WHERE id=?", (deliv_id,)).fetchone()
    if not d or not (0.0 <= hours_since_active <= 36.0) or not (0.0 <= cervical_dilation_cm <= 10.0):
        flash(request, "Check partograph hours (0-36) and dilation (0-10 cm).", "err")
        return go(f"/maternity/labour/{deliv_id}")
    pid = con.execute(
        """INSERT INTO partograph_entries(delivery_id, hours_since_active, cervical_dilation_cm, descent_fifths,
           contractions_per_10m, fhr_bpm, liquor, moulding, bp_sys, bp_dia, pulse, temp_c, oxytocin_mu, notes, recorded_by)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            deliv_id, hours_since_active, cervical_dilation_cm, _opt_int(descent_fifths),
            _opt_int(contractions_per_10m), _opt_int(fhr_bpm), liquor.strip()[:30] or "Clear",
            moulding.strip()[:10] or "0", _opt_int(bp_sys), _opt_int(bp_dia), _opt_int(pulse),
            _opt_float(temp_c), _opt_int(oxytocin_mu) or 0, notes.strip()[:250] or None, user["id"],
        ),
    ).lastrowid
    audit(con, user["id"], "record_partograph", "partograph_entries", pid, new=f"deliv={deliv_id} hr={hours_since_active} cm={cervical_dilation_cm}", category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Logged partograph at {hours_since_active}h ({cervical_dilation_cm} cm).")
    return go(f"/maternity/labour/{deliv_id}")


@router.post("/maternity/labour/{deliv_id}/deliver")
def maternity_record_delivery(
    request: Request,
    deliv_id: int,
    delivery_mode: str = Form(...),
    outcome: str = Form(...),
    newborn_sex: str = Form("F"),
    birth_weight_g: int = Form(...),
    apgar_1: int = Form(8),
    apgar_5: int = Form(9),
    oxytocin_10iu: Optional[str] = Form(None),
    blood_loss_ml: str = Form("200"),
    placenta_complete: Optional[str] = Form(None),
    user=Depends(require("nurse", "doctor", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    d = con.execute("SELECT * FROM deliveries WHERE id=?", (deliv_id,)).fetchone()
    if (
        not d or delivery_mode not in DELIVERY_MODES
        or outcome not in ("live_birth", "stillbirth", "neonatal_death")
        or newborn_sex not in ("M", "F", "Other")
        or not 300 <= birth_weight_g <= 7000
        or not 0 <= apgar_1 <= 10 or not 0 <= apgar_5 <= 10
    ):
        flash(request, "Check delivery mode, outcome, birth weight (g), and APGAR scores (0-10).", "err")
        return go(f"/maternity/labour/{deliv_id}")
    con.execute(
        f"""UPDATE deliveries SET status='delivered', delivery_mode=?, delivered_at={NOW},
            outcome=?, newborn_sex=?, birth_weight_g=?, apgar_1=?, apgar_5=?,
            oxytocin_10iu=?, blood_loss_ml=?, placenta_complete=?, delivered_by=?
            WHERE id=?""",
        (
            delivery_mode, outcome, newborn_sex, birth_weight_g, apgar_1, apgar_5,
            1 if oxytocin_10iu else 0, _opt_int(blood_loss_ml) or 0,
            1 if placenta_complete else 0, user["id"], deliv_id,
        ),
    )
    if d["anc_profile_id"]:
        con.execute("UPDATE anc_profiles SET status='delivered' WHERE id=?", (d["anc_profile_id"],))
    audit(con, user["id"], "record_delivery", "deliveries", deliv_id, new=f"{delivery_mode} {outcome} wt={birth_weight_g}g APGAR={apgar_1}/{apgar_5}", category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Delivery recorded ({delivery_mode}, {outcome.replace('_', ' ')}).")
    return go(f"/maternity/labour/{deliv_id}")


@router.post("/maternity/labour/{deliv_id}/pnc")
def maternity_record_pnc(
    request: Request,
    deliv_id: int,
    pnc_notes: str = Form(...),
    user=Depends(require("nurse", "doctor", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    d = con.execute("SELECT id, status FROM deliveries WHERE id=?", (deliv_id,)).fetchone()
    if not d or not pnc_notes.strip():
        flash(request, "Enter postnatal care notes.", "err")
        return go(f"/maternity/labour/{deliv_id}")
    con.execute(
        "UPDATE deliveries SET status='pnc_done', pnc_notes=? WHERE id=?",
        (pnc_notes.strip()[:500], deliv_id),
    )
    audit(con, user["id"], "record_pnc", "deliveries", deliv_id, new="pnc_done", category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, "Postnatal Care (PNC) review saved.")
    return go(f"/maternity/labour/{deliv_id}")


@router.get("/maternity/labour/{deliv_id}/birth-record", response_class=HTMLResponse)
def maternity_birth_record(
    request: Request,
    deliv_id: int,
    user=Depends(require(*MATERNITY_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    d = con.execute(
        """SELECT d.*, p.opd_no, p.full_name, p.age_years, p.village_landmark, p.phone,
                  ap.anc_no, ap.lmp_date, ap.edd_date, ap.gravida, ap.parity,
                  u.name AS delivered_by_name, u.reg_no AS clinician_reg
           FROM deliveries d
           JOIN patients p ON p.id = d.patient_id
           LEFT JOIN anc_profiles ap ON ap.id = d.anc_profile_id
           LEFT JOIN users u ON u.id = d.delivered_by
           WHERE d.id=?""",
        (deliv_id,),
    ).fetchone()
    if not d:
        raise HTTPException(status_code=404, detail="Birth record not found.")
    return render(request, "birth_record_print.html", user, d=d)


@router.get("/maternity/immunisation", response_class=HTMLResponse)
def immunisation_page(
    request: Request,
    patient_id: str = "",
    user=Depends(require(*MATERNITY_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    today = s4b._today_str(con)
    pid_filter = _opt_int(patient_id)
    where = "WHERE ir.patient_id = ?" if pid_filter else ""
    params = (pid_filter,) if pid_filter else ()
    records = con.execute(
        f"""SELECT ir.*, p.opd_no, p.full_name, p.age_years, u.name AS given_by_name
            FROM immunisation_records ir
            JOIN patients p ON p.id = ir.patient_id
            LEFT JOIN users u ON u.id = ir.given_by
            {where}
            ORDER BY ir.given_date DESC, ir.id DESC LIMIT 100""",
        params,
    ).fetchall()
    due_soon = con.execute(
        """SELECT ir.vaccine_name, ir.next_due_date, p.opd_no, p.full_name, p.phone
           FROM immunisation_records ir JOIN patients p ON p.id = ir.patient_id
           WHERE ir.next_due_date IS NOT NULL AND ir.next_due_date <= date('now','localtime','+14 days')
           ORDER BY ir.next_due_date LIMIT 20"""
    ).fetchall()
    patients = con.execute("SELECT id, opd_no, full_name, age_years FROM patients ORDER BY id DESC LIMIT 100").fetchall()
    return render(
        request, "immunisation.html", user,
        records=records, due_soon=due_soon, patients=patients,
        vaccines=KEPI_VACCINES, today=today, pid_filter=pid_filter,
    )


@router.post("/maternity/immunisation/add")
def immunisation_add(
    request: Request,
    patient_id: int = Form(...),
    vaccine_name: str = Form(...),
    dose_label: str = Form("1st Dose"),
    given_date: str = Form(""),
    batch_no: str = Form(""),
    expiry_date: str = Form(""),
    site: str = Form("Left thigh"),
    vvm_status: str = Form("Stage 1 (Good)"),
    next_due_date: str = Form(""),
    adverse_event: str = Form(""),
    user=Depends(require("nurse", "doctor", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    pat = con.execute("SELECT id, full_name FROM patients WHERE id=?", (patient_id,)).fetchone()
    today = s4b._today_str(con)
    gdate = given_date.strip() if s2.valid_date(given_date.strip()) else today
    exp = expiry_date.strip()
    nxt = next_due_date.strip()
    if not pat or not vaccine_name.strip() or (exp and not s2.valid_date(exp)) or (nxt and not s2.valid_date(nxt)):
        flash(request, "Check patient, vaccine name, and date formats (YYYY-MM-DD).", "err")
        return go("/maternity/immunisation")
    rid = con.execute(
        """INSERT INTO immunisation_records(patient_id, vaccine_name, dose_label, given_date, batch_no,
           expiry_date, site, vvm_status, next_due_date, adverse_event, given_by)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            patient_id, vaccine_name.strip()[:60], dose_label.strip()[:40] or "Standard",
            gdate, batch_no.strip()[:40] or None, exp or None,
            site.strip()[:40] or "Left thigh", vvm_status.strip()[:40] or "Stage 1 (Good)",
            nxt or None, adverse_event.strip()[:200] or None, user["id"],
        ),
    ).lastrowid
    audit(con, user["id"], "record_immunisation", "immunisation_records", rid, new=f"{pat['full_name']} {vaccine_name} ({dose_label})", category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Recorded {vaccine_name} ({dose_label}) for {pat['full_name']}.")
    return go("/maternity/immunisation")


@router.get("/maternity/immunisation/export.csv")
def immunisation_export_csv(
    request: Request,
    user=Depends(require(*MATERNITY_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    rows = con.execute(
        """SELECT ir.*, p.opd_no, p.full_name, p.dob, p.sex, p.phone, u.name AS given_by_name
           FROM immunisation_records ir
           JOIN patients p ON p.id = ir.patient_id
           LEFT JOIN users u ON u.id = ir.given_by
           ORDER BY ir.given_date DESC, ir.id DESC"""
    ).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["MOH 510 KEPI Immunisation Register"])
    w.writerow(["Date", "OPD No", "Patient Name", "Sex", "Vaccine", "Dose", "Batch No", "Expiry", "Site", "VVM Stage", "Next Due", "Adverse Event", "Given By"])
    for r in rows:
        w.writerow([
            r["given_date"], _csv_safe(r["opd_no"]), _csv_safe(r["full_name"]), r["sex"] or "",
            _csv_safe(r["vaccine_name"]), _csv_safe(r["dose_label"]), _csv_safe(r["batch_no"] or ""),
            r["expiry_date"] or "", _csv_safe(r["site"] or ""), _csv_safe(r["vvm_status"] or ""),
            r["next_due_date"] or "", _csv_safe(r["adverse_event"] or ""), _csv_safe(r["given_by_name"] or ""),
        ])
    audit(con, user["id"], "export_immunisation_csv", "immunisation_records", None, new=f"rows={len(rows)}", category="data_export", ip=m.client_ip(request))
    con.commit()
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="moh_510_immunisation.csv"'},
    )


# ------------------------------------------------------------------ Operating Theatre & Anaesthesia
@router.get("/theatre", response_class=HTMLResponse)
def theatre_board(
    request: Request,
    user=Depends(require(*THEATRE_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    today = s4b._today_str(con)
    cases = con.execute(
        """SELECT tc.*, p.opd_no, p.full_name, p.age_years, p.sex,
                  u1.name AS surgeon_name, u2.name AS anaesthetist_name
           FROM theatre_cases tc
           JOIN patients p ON p.id = tc.patient_id
           LEFT JOIN users u1 ON u1.id = tc.surgeon_id
           LEFT JOIN users u2 ON u2.id = tc.anaesthetist_id
           ORDER BY CASE tc.status WHEN 'in_theatre' THEN 0 WHEN 'recovery' THEN 1 WHEN 'scheduled' THEN 2 ELSE 3 END,
                    tc.scheduled_at DESC, tc.id DESC LIMIT 60"""
    ).fetchall()
    patients = con.execute("SELECT id, opd_no, full_name FROM patients ORDER BY id DESC LIMIT 80").fetchall()
    active_visits = con.execute(
        """SELECT v.id, v.current_station, p.id AS patient_id, p.opd_no, p.full_name
           FROM visits v JOIN patients p ON p.id = v.patient_id
           WHERE v.current_station != 'done' ORDER BY v.id DESC LIMIT 50"""
    ).fetchall()
    clinicians = con.execute(
        "SELECT id, name, role FROM users WHERE active=1 AND role IN ('doctor','nurse') ORDER BY name"
    ).fetchall()
    counts = {st: sum(1 for c in cases if c["status"] == st) for st in ("scheduled", "in_theatre", "recovery", "completed")}
    return render(
        request, "theatre_board.html", user,
        cases=cases, patients=patients, active_visits=active_visits, clinicians=clinicians,
        rooms=THEATRE_ROOMS, anaesthesia_types=ANAESTHESIA_TYPES, asa_grades=ASA_GRADES,
        counts=counts, default_dt=f"{today}T09:00",
    )


@router.post("/theatre/schedule")
def theatre_schedule(
    request: Request,
    patient_id: int = Form(...),
    visit_id: str = Form(""),
    theatre_room: str = Form("Theatre 1"),
    procedure_name: str = Form(...),
    urgency: str = Form("elective"),
    scheduled_at: str = Form(...),
    surgeon_id: str = Form(""),
    anaesthetist_id: str = Form(""),
    scrub_nurse_id: str = Form(""),
    asa_grade: str = Form("ASA I"),
    anaesthesia_type: str = Form("General"),
    indication: str = Form(""),
    procedure_fee: float = Form(0.0),
    user=Depends(require(*THEATRE_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    pat = con.execute("SELECT id, full_name FROM patients WHERE id=?", (patient_id,)).fetchone()
    proc = procedure_name.strip()[:120]
    if (
        not pat or not proc or theatre_room not in THEATRE_ROOMS
        or urgency not in ("elective", "emergency")
        or anaesthesia_type not in ANAESTHESIA_TYPES
        or procedure_fee < 0
    ):
        flash(request, "Check patient, theatre room, procedure name, and fee.", "err")
        return go("/theatre")
    sched = scheduled_at.strip().replace("T", " ")[:19]
    vid = _opt_int(visit_id)
    if vid:
        vrow = con.execute("SELECT id, patient_id FROM visits WHERE id=?", (vid,)).fetchone()
        if not vrow:
            vid = None
    cid = con.execute(
        """INSERT INTO theatre_cases(patient_id, visit_id, theatre_room, procedure_name, urgency, scheduled_at,
           surgeon_id, anaesthetist_id, scrub_nurse_id, asa_grade, anaesthesia_type, indication, procedure_fee, created_by)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            patient_id, vid, theatre_room, proc, urgency, sched,
            _opt_int(surgeon_id), _opt_int(anaesthetist_id), _opt_int(scrub_nurse_id),
            asa_grade.strip()[:20] or "ASA I", anaesthesia_type,
            indication.strip()[:300] or None, float(procedure_fee or 0), user["id"],
        ),
    ).lastrowid
    audit(con, user["id"], "schedule_theatre_case", "theatre_cases", cid, new=f"{theatre_room}: {proc} ({urgency})", category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Scheduled {proc} for {pat['full_name']} in {theatre_room}.")
    return go(f"/theatre/case/{cid}")


@router.get("/theatre/case/{case_id}", response_class=HTMLResponse)
def theatre_case_detail(
    request: Request,
    case_id: int,
    user=Depends(require(*THEATRE_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    c = con.execute(
        """SELECT tc.*, p.opd_no, p.full_name, p.age_years, p.sex, p.allergies,
                  u1.name AS surgeon_name, u2.name AS anaesthetist_name, u3.name AS scrub_nurse_name,
                  us1.name AS sign_in_name, us2.name AS time_out_name, us3.name AS sign_out_name
           FROM theatre_cases tc
           JOIN patients p ON p.id = tc.patient_id
           LEFT JOIN users u1 ON u1.id = tc.surgeon_id
           LEFT JOIN users u2 ON u2.id = tc.anaesthetist_id
           LEFT JOIN users u3 ON u3.id = tc.scrub_nurse_id
           LEFT JOIN users us1 ON us1.id = tc.sign_in_by
           LEFT JOIN users us2 ON us2.id = tc.time_out_by
           LEFT JOIN users us3 ON us3.id = tc.sign_out_by
           WHERE tc.id=?""",
        (case_id,),
    ).fetchone()
    if not c:
        raise HTTPException(status_code=404, detail="Theatre case not found.")
    vitals = con.execute(
        """SELECT tv.*, u.name AS recorded_by_name
           FROM theatre_vitals tv LEFT JOIN users u ON u.id = tv.recorded_by
           WHERE tv.case_id=? ORDER BY tv.id DESC""",
        (case_id,),
    ).fetchall()
    consumables = con.execute(
        """SELECT tcon.*, si.name AS item_name, si.unit, u.name AS recorded_by_name
           FROM theatre_consumables tcon
           JOIN store_items si ON si.id = tcon.store_item_id
           LEFT JOIN users u ON u.id = tcon.recorded_by
           WHERE tcon.case_id=? ORDER BY tcon.id DESC""",
        (case_id,),
    ).fetchall()
    store_items = con.execute(
        f"""SELECT si.id, si.name, si.unit, si.category, si.default_unit_cost,
                   COALESCE((SELECT SUM(sb.qty_remaining) FROM store_batches sb
                             WHERE sb.item_id = si.id AND (sb.expiry_date IS NULL OR sb.expiry_date >= {TODAY})), 0) AS stock
            FROM store_items si WHERE si.active=1 AND si.category IN ('non_pharm','medicine')
            ORDER BY si.name"""
    ).fetchall() if "store" in m.ENABLED else []
    return render(
        request, "theatre_case.html", user,
        c=c, vitals=vitals, consumables=consumables, store_items=store_items,
    )


@router.post("/theatre/case/{case_id}/checklist")
def theatre_checklist_update(
    request: Request,
    case_id: int,
    stage: str = Form(...),
    checklist_notes: str = Form(""),
    user=Depends(require(*THEATRE_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    c = con.execute("SELECT * FROM theatre_cases WHERE id=?", (case_id,)).fetchone()
    if not c or stage not in ("sign_in", "time_out", "sign_out"):
        raise HTTPException(status_code=400, detail="Invalid checklist stage.")
    col_done = f"{stage}_done"
    col_by = f"{stage}_by"
    col_at = f"{stage}_at"
    new_note = checklist_notes.strip()[:400] or c["checklist_notes"]
    con.execute(
        f"UPDATE theatre_cases SET {col_done}=1, {col_by}=?, {col_at}={NOW}, checklist_notes=? WHERE id=?",
        (user["id"], new_note, case_id),
    )
    audit(con, user["id"], f"theatre_who_{stage}", "theatre_cases", case_id, new=stage, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"WHO Surgical Safety Checklist: {stage.replace('_', ' ').title()} signed.")
    return go(f"/theatre/case/{case_id}")


@router.post("/theatre/case/{case_id}/status")
def theatre_status_change(
    request: Request,
    case_id: int,
    new_status: str = Form(...),
    user=Depends(require(*THEATRE_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    c = con.execute("SELECT * FROM theatre_cases WHERE id=?", (case_id,)).fetchone()
    if not c or new_status not in ("in_theatre", "recovery", "completed", "cancelled"):
        raise HTTPException(status_code=400, detail="Invalid theatre status.")
    if new_status == "in_theatre" and (not c["sign_in_done"] or not c["time_out_done"]):
        flash(request, "WHO Safety Gate: complete BOTH Sign In and Time Out before starting surgery (In Theatre).", "err")
        return go(f"/theatre/case/{case_id}")
    if new_status == "completed" and not c["sign_out_done"]:
        flash(request, "WHO Safety Gate: complete Sign Out checklist before marking the theatre case Completed.", "err")
        return go(f"/theatre/case/{case_id}")
    if new_status == "in_theatre":
        con.execute(f"UPDATE theatre_cases SET status='in_theatre', started_at=COALESCE(started_at, {NOW}) WHERE id=?", (case_id,))
    elif new_status == "completed":
        con.execute(f"UPDATE theatre_cases SET status='completed', completed_at={NOW} WHERE id=?", (case_id,))
    else:
        con.execute("UPDATE theatre_cases SET status=? WHERE id=?", (new_status, case_id))
    audit(con, user["id"], "theatre_status_change", "theatre_cases", case_id, old=c["status"], new=new_status, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Theatre case moved to {new_status.replace('_', ' ').upper()}.")
    return go(f"/theatre/case/{case_id}")


@router.post("/theatre/case/{case_id}/vitals")
def theatre_vitals_add(
    request: Request,
    case_id: int,
    phase: str = Form("intra_op"),
    bp_sys: str = Form(""),
    bp_dia: str = Form(""),
    pulse: str = Form(""),
    spo2: str = Form(""),
    rr: str = Form(""),
    temp_c: str = Form(""),
    notes: str = Form(""),
    user=Depends(require(*THEATRE_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    c = con.execute("SELECT id FROM theatre_cases WHERE id=?", (case_id,)).fetchone()
    if not c or phase not in ("pre_op", "intra_op", "recovery"):
        flash(request, "Invalid vitals phase.", "err")
        return go(f"/theatre/case/{case_id}")
    vid = con.execute(
        """INSERT INTO theatre_vitals(case_id, phase, bp_sys, bp_dia, pulse, spo2, rr, temp_c, notes, recorded_by)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (
            case_id, phase, _opt_int(bp_sys), _opt_int(bp_dia), _opt_int(pulse),
            _opt_int(spo2), _opt_int(rr), _opt_float(temp_c), notes.strip()[:250] or None, user["id"],
        ),
    ).lastrowid
    audit(con, user["id"], "theatre_vitals", "theatre_vitals", vid, new=f"case={case_id} {phase}", category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Recorded {phase.replace('_', '-')} vitals.")
    return go(f"/theatre/case/{case_id}")


@router.post("/theatre/case/{case_id}/consumable")
def theatre_consumable_add(
    request: Request,
    case_id: int,
    store_item_id: int = Form(...),
    qty: int = Form(...),
    selling_charge: float = Form(0.0),
    user=Depends(require(*THEATRE_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    c = con.execute("SELECT * FROM theatre_cases WHERE id=?", (case_id,)).fetchone()
    si = con.execute("SELECT * FROM store_items WHERE id=? AND active=1", (store_item_id,)).fetchone()
    if not c or not si or not 1 <= qty <= 1000 or selling_charge < 0:
        flash(request, "Check store item, quantity, and charge.", "err")
        return go(f"/theatre/case/{case_id}")
    today = s4b._today_str(con)
    issued, avg_cost = s4b._take_store_fifo(
        con, store_item_id, qty, "issue_ward", today,
        f"Theatre Case #{case_id}: {c['procedure_name']}", user["id"],
    )
    if issued <= 0:
        flash(request, f"No available stock in Main Store for {si['name']}.", "err")
        return go(f"/theatre/case/{case_id}")
    ucost = avg_cost or float(si["default_unit_cost"] or 0)
    tid = con.execute(
        """INSERT INTO theatre_consumables(case_id, store_item_id, qty, unit_cost, selling_charge, recorded_by)
           VALUES (?,?,?,?,?,?)""",
        (case_id, store_item_id, issued, ucost, float(selling_charge or 0), user["id"]),
    ).lastrowid
    if c["visit_id"] and selling_charge > 0:
        _attach_charge_to_visit_bill(
            con, c["visit_id"], "service", store_item_id,
            f"Theatre Consumable: {si['name']}", issued, float(selling_charge), user["id"],
        )
    audit(con, user["id"], "theatre_consumable_issue", "theatre_consumables", tid, new=f"{si['name']} qty={issued} cost={ucost}", category="store", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Issued {issued} {si['unit']} of {si['name']} from Main Store for Theatre Case #{case_id}.")
    return go(f"/theatre/case/{case_id}")


@router.post("/theatre/case/{case_id}/notes")
def theatre_save_notes(
    request: Request,
    case_id: int,
    operative_findings: str = Form(""),
    ebl_ml: str = Form("0"),
    post_op_orders: str = Form(""),
    user=Depends(require(*THEATRE_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    c = con.execute("SELECT id FROM theatre_cases WHERE id=?", (case_id,)).fetchone()
    if not c:
        raise HTTPException(status_code=404, detail="Theatre case not found.")
    con.execute(
        "UPDATE theatre_cases SET operative_findings=?, ebl_ml=?, post_op_orders=? WHERE id=?",
        (operative_findings.strip()[:1000] or None, _opt_int(ebl_ml) or 0, post_op_orders.strip()[:600] or None, case_id),
    )
    audit(con, user["id"], "theatre_operative_notes", "theatre_cases", case_id, category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, "Operative findings and post-op orders saved.")
    return go(f"/theatre/case/{case_id}")


@router.post("/theatre/case/{case_id}/bill")
def theatre_attach_bill(
    request: Request,
    case_id: int,
    user=Depends(require(*THEATRE_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    c = con.execute("SELECT * FROM theatre_cases WHERE id=?", (case_id,)).fetchone()
    if not c:
        raise HTTPException(status_code=404, detail="Theatre case not found.")
    if c["billed"]:
        flash(request, "Theatre procedure fee has already been attached to billing.")
        return go(f"/theatre/case/{case_id}")
    if float(c["procedure_fee"] or 0) <= 0:
        flash(request, "Procedure fee is 0 — nothing to attach to billing.", "err")
        return go(f"/theatre/case/{case_id}")
    vid = c["visit_id"]
    if not vid:
        vid = con.execute(
            f"""INSERT INTO visits(patient_id, visit_date, visit_type, purpose, reason, payer, current_station, created_by, created_at)
                VALUES (?,{TODAY},'new','consultation',?,'cash','finance_billing',?,{NOW})""",
            (c["patient_id"], f"Theatre: {c['procedure_name']}", user["id"]),
        ).lastrowid
        con.execute("UPDATE theatre_cases SET visit_id=? WHERE id=?", (vid, case_id))
    bid = _attach_charge_to_visit_bill(
        con, vid, "service", case_id,
        f"Theatre: {c['procedure_name']} ({c['theatre_room']})",
        1, float(c["procedure_fee"]), user["id"],
    )
    if bid is None:
        flash(request, "Billing module disabled, external billing active, or bill already finalized.", "err")
        return go(f"/theatre/case/{case_id}")
    con.execute("UPDATE theatre_cases SET billed=1 WHERE id=?", (case_id,))
    audit(con, user["id"], "theatre_attach_bill", "theatre_cases", case_id, new=f"bill={bid} fee={c['procedure_fee']}", category="billing", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Attached Theatre procedure fee ({c['procedure_fee']:,.2f}) to Visit #{vid} Bill #{bid}.")
    return go(f"/theatre/case/{case_id}")


@router.get("/theatre/case/{case_id}/print", response_class=HTMLResponse)
def theatre_case_print(
    request: Request,
    case_id: int,
    user=Depends(require(*THEATRE_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    c = con.execute(
        """SELECT tc.*, p.opd_no, p.full_name, p.age_years, p.sex, p.allergies,
                  u1.name AS surgeon_name, u2.name AS anaesthetist_name, u3.name AS scrub_nurse_name,
                  us1.name AS sign_in_name, us2.name AS time_out_name, us3.name AS sign_out_name
           FROM theatre_cases tc
           JOIN patients p ON p.id = tc.patient_id
           LEFT JOIN users u1 ON u1.id = tc.surgeon_id
           LEFT JOIN users u2 ON u2.id = tc.anaesthetist_id
           LEFT JOIN users u3 ON u3.id = tc.scrub_nurse_id
           LEFT JOIN users us1 ON us1.id = tc.sign_in_by
           LEFT JOIN users us2 ON us2.id = tc.time_out_by
           LEFT JOIN users us3 ON us3.id = tc.sign_out_by
           WHERE tc.id=?""",
        (case_id,),
    ).fetchone()
    if not c:
        raise HTTPException(status_code=404, detail="Theatre case not found.")
    vitals = con.execute("SELECT * FROM theatre_vitals WHERE case_id=? ORDER BY id", (case_id,)).fetchall()
    consumables = con.execute(
        """SELECT tcon.*, si.name AS item_name, si.unit
           FROM theatre_consumables tcon JOIN store_items si ON si.id = tcon.store_item_id
           WHERE tcon.case_id=? ORDER BY tcon.id""",
        (case_id,),
    ).fetchall()
    return render(request, "theatre_case_print.html", user, c=c, vitals=vitals, consumables=consumables)


# ------------------------------------------------------------------ Elderly & Chronic Home Care Outreach
@router.get("/outreach", response_class=HTMLResponse)
def outreach_hub(
    request: Request,
    status_filter: str = "all",
    user=Depends(require(*OUTREACH_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    today = s4b._today_str(con)
    where = ""
    params: tuple = ()
    if status_filter in ("scheduled", "completed"):
        where = "WHERE hv.status=?"
        params = (status_filter,)
    visits = con.execute(
        f"""SELECT hv.*, p.opd_no, p.full_name, p.age_years, p.sex, p.phone, p.village_landmark,
                   u1.name AS assigned_name, u2.name AS completed_name
            FROM home_visits hv
            JOIN patients p ON p.id = hv.patient_id
            LEFT JOIN users u1 ON u1.id = hv.assigned_to
            LEFT JOIN users u2 ON u2.id = hv.completed_by
            {where}
            ORDER BY CASE hv.status WHEN 'scheduled' THEN 0 WHEN 'completed' THEN 1 ELSE 2 END,
                     hv.scheduled_date DESC, hv.id DESC LIMIT 60""",
        params,
    ).fetchall()
    patients = con.execute(
        "SELECT id, opd_no, full_name, age_years, village_landmark, phone FROM patients ORDER BY age_years DESC, id DESC LIMIT 80"
    ).fetchall()
    clinicians = con.execute(
        "SELECT id, name, role FROM users WHERE active=1 AND role IN ('nurse','doctor') ORDER BY name"
    ).fetchall()
    stats = {
        "scheduled": sum(1 for v in visits if v["status"] == "scheduled"),
        "today_due": sum(1 for v in visits if v["status"] == "scheduled" and v["scheduled_date"] <= today),
        "completed": sum(1 for v in visits if v["status"] == "completed"),
    }
    return render(
        request, "outreach.html", user,
        visits=visits, patients=patients, clinicians=clinicians,
        mobility_options=MOBILITY_OPTIONS, today=today,
        status_filter=status_filter, stats=stats,
    )


@router.post("/outreach/schedule")
def outreach_schedule(
    request: Request,
    patient_id: int = Form(...),
    scheduled_date: str = Form(...),
    assigned_to: str = Form(""),
    address_landmark: str = Form(""),
    caregiver_contact: str = Form(""),
    mobility_status: str = Form("Ambulatory with support"),
    reason: str = Form(...),
    visit_fee: float = Form(0.0),
    user=Depends(require(*OUTREACH_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    pat = con.execute("SELECT id, full_name, village_landmark, phone FROM patients WHERE id=?", (patient_id,)).fetchone()
    if not pat or not s2.valid_date(scheduled_date.strip()) or not reason.strip() or visit_fee < 0:
        flash(request, "Check patient, scheduled date (YYYY-MM-DD), and reason for home visit.", "err")
        return go("/outreach")
    landmark = address_landmark.strip()[:160] or (pat["village_landmark"] or "")
    cg = caregiver_contact.strip()[:80] or (pat["phone"] or "")
    hid = con.execute(
        """INSERT INTO home_visits(patient_id, scheduled_date, assigned_to, address_landmark, caregiver_contact,
           mobility_status, reason, visit_fee, created_by)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            patient_id, scheduled_date.strip(), _opt_int(assigned_to) or user["id"],
            landmark or None, cg or None, mobility_status.strip()[:60] or "Ambulatory with support",
            reason.strip()[:300], float(visit_fee or 0), user["id"],
        ),
    ).lastrowid
    audit(con, user["id"], "schedule_home_visit", "home_visits", hid, new=f"{pat['full_name']} on {scheduled_date}", category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Scheduled home care visit for {pat['full_name']} on {scheduled_date}.")
    return go("/outreach")


@router.post("/outreach/visit/{hv_id}/chart")
def outreach_chart_visit(
    request: Request,
    hv_id: int,
    bp_sys: str = Form(""),
    bp_dia: str = Form(""),
    pulse: str = Form(""),
    temp_c: str = Form(""),
    spo2: str = Form(""),
    rbs_mmol: str = Form(""),
    assessment_notes: str = Form(...),
    meds_reviewed: str = Form(""),
    next_visit_date: str = Form(""),
    attach_to_bill: Optional[str] = Form("1"),
    user=Depends(require(*OUTREACH_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    hv = con.execute(
        """SELECT hv.*, p.full_name FROM home_visits hv JOIN patients p ON p.id = hv.patient_id WHERE hv.id=?""",
        (hv_id,),
    ).fetchone()
    if not hv or not assessment_notes.strip():
        flash(request, "Home visit not found or missing assessment notes.", "err")
        return go("/outreach")
    nxt = next_visit_date.strip()
    if nxt and not s2.valid_date(nxt):
        flash(request, "Invalid next visit date (YYYY-MM-DD).", "err")
        return go("/outreach")

    vid = hv["visit_id"]
    if not vid:
        vid = con.execute(
            f"""INSERT INTO visits(patient_id, visit_date, visit_type, purpose, reason, payer, current_station, outcome, created_by, created_at)
                VALUES (?,{TODAY},'revisit','consultation',?,'cash','done','treated',?,{NOW})""",
            (hv["patient_id"], f"Home Care Outreach: {hv['reason']}", user["id"]),
        ).lastrowid

    con.execute(
        f"""INSERT INTO vitals(visit_id, temp_c, bp_sys, bp_dia, pulse, notes, taken_by, taken_at)
            VALUES (?,?,?,?,?,?,?,{NOW})""",
        (vid, _opt_float(temp_c), _opt_int(bp_sys), _opt_int(bp_dia), _opt_int(pulse), f"Home Visit: {assessment_notes.strip()[:200]}", user["id"]),
    )

    billed_flag = hv["billed"]
    if attach_to_bill and float(hv["visit_fee"] or 0) > 0 and not hv["billed"]:
        bid = _attach_charge_to_visit_bill(
            con, vid, "service", hv_id,
            f"Home Care Outreach Visit ({hv['scheduled_date']})",
            1, float(hv["visit_fee"]), user["id"],
        )
        if bid:
            con.execute("UPDATE visits SET current_station='finance_billing' WHERE id=? AND current_station='done'", (vid,))
            billed_flag = 1

    con.execute(
        f"""UPDATE home_visits SET visit_id=?, status='completed', bp_sys=?, bp_dia=?, pulse=?, temp_c=?,
            spo2=?, rbs_mmol=?, assessment_notes=?, meds_reviewed=?, billed=?, next_visit_date=?,
            completed_by=?, completed_at={NOW}
            WHERE id=?""",
        (
            vid, _opt_int(bp_sys), _opt_int(bp_dia), _opt_int(pulse), _opt_float(temp_c),
            _opt_int(spo2), _opt_float(rbs_mmol), assessment_notes.strip()[:600],
            meds_reviewed.strip()[:400] or None, billed_flag, nxt or None, user["id"], hv_id,
        ),
    )
    audit(con, user["id"], "complete_home_visit", "home_visits", hv_id, new=f"patient={hv['full_name']} visit={vid} billed={billed_flag}", category="clinical_edit", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Completed home care visit for {hv['full_name']} (linked to Visit #{vid}).")
    return go("/outreach")


@router.get("/outreach/print", response_class=HTMLResponse)
def outreach_print(
    request: Request,
    user=Depends(require(*OUTREACH_ROLES)),
    con: sqlite3.Connection = Depends(get_db),
):
    rows = con.execute(
        """SELECT hv.*, p.opd_no, p.full_name, p.age_years, p.phone, u.name AS assigned_name
           FROM home_visits hv
           JOIN patients p ON p.id = hv.patient_id
           LEFT JOIN users u ON u.id = hv.assigned_to
           WHERE hv.status='scheduled'
           ORDER BY hv.scheduled_date, hv.id"""
    ).fetchall()
    return render(request, "outreach_print.html", user, rows=rows)


# ------------------------------------------------------------------ Templates & Navigation
TEMPLATES6: Dict[str, str] = {
"maternity_hub.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3">
  <div>
    <h2 class="text-2xl font-black">Maternity, ANC &amp; Labour Ward</h2>
    <p class="text-sm text-slate-500">Antenatal booking, live WHO Partograph monitoring, delivery &amp; APGAR register, and postnatal care.</p>
  </div>
  <div class="flex gap-2">
    <a href="/maternity/immunisation" class="px-4 py-2 bg-emerald-600 hover:bg-emerald-700 text-white rounded-xl text-sm font-bold">MOH 510 Immunisation &rarr;</a>
  </div>
</div>

<div class="grid grid-cols-2 lg:grid-cols-4 gap-4 mb-6">
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">Active ANC Bookings</div><div class="text-2xl font-black text-emerald-700 mt-1 tabular-nums">{{ stats.active_anc }}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">In Active Labour</div><div class="text-2xl font-black text-amber-700 mt-1 tabular-nums">{{ stats.in_labour }}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">Deliveries Registered</div><div class="text-2xl font-black text-blue-700 mt-1 tabular-nums">{{ stats.deliveries_total }}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">KEPI Vaccines Today</div><div class="text-2xl font-black text-purple-700 mt-1 tabular-nums">{{ stats.imm_today }}</div></div>
</div>

<div class="grid lg:grid-cols-2 gap-6 mb-6">
  <form method="POST" action="/maternity/anc/new" class="bg-white rounded-2xl shadow border p-5 space-y-3">
    <h3 class="font-black text-base">Book New ANC Mother</h3>
    <div class="grid sm:grid-cols-2 gap-3">
      <div class="sm:col-span-2"><label class="block text-xs font-bold mb-1">Mother (Patient)*</label>
        <select name="patient_id" class="w-full h-11 px-3 rounded-xl border">{% for p in patients %}<option value="{{ p.id }}">{{ p.opd_no }} &middot; {{ p.full_name }} ({{ p.age_years or '-' }}y)</option>{% endfor %}</select></div>
      <div><label class="block text-xs font-bold mb-1">LMP Date*</label><input type="date" name="lmp_date" required class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Gravida / Parity</label>
        <div class="flex gap-2"><input type="number" name="gravida" value="1" min="1" class="w-20 h-11 px-3 rounded-xl border"><input name="parity" value="0+0" class="flex-1 h-11 px-3 rounded-xl border"></div></div>
      <div><label class="block text-xs font-bold mb-1">Blood Group &amp; Rhesus</label>
        <div class="flex gap-2"><input name="blood_group" placeholder="e.g. O" class="w-24 h-11 px-3 rounded-xl border"><select name="rhesus" class="flex-1 h-11 px-2 rounded-xl border"><option value="Unknown">Rh Unknown</option><option value="+">Rh +</option><option value="-">Rh -</option></select></div></div>
      <div><label class="block text-xs font-bold mb-1">HIV / VDRL / Hb (g/dL)</label>
        <div class="flex gap-1"><select name="hiv_status" class="flex-1 h-11 px-2 rounded-xl border text-xs"><option value="unknown">HIV Unk</option><option value="negative">HIV -ve</option><option value="positive">HIV +ve</option></select><input name="hb_gdl" placeholder="Hb" class="w-20 h-11 px-2 rounded-xl border"></div></div>
      <div><label class="block text-xs font-bold mb-1">Risk Level</label>
        <select name="risk_level" class="w-full h-11 px-3 rounded-xl border"><option value="normal">Normal Risk</option><option value="high_risk">High Risk Pregnancy</option></select></div>
      <div><label class="block text-xs font-bold mb-1">Risk Notes</label><input name="risk_notes" placeholder="e.g. Previous CS, PET" class="w-full h-11 px-3 rounded-xl border"></div>
    </div>
    <button class="w-full h-11 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Create ANC Profile (Auto-Compute EDD)</button>
  </form>

  <form method="POST" action="/maternity/labour/admit" class="bg-white rounded-2xl shadow border p-5 space-y-3">
    <h3 class="font-black text-base">Admit Directly to Labour Ward</h3>
    <p class="text-xs text-slate-500">Opens a live Partograph &amp; Delivery register. You can also admit directly from a mother's ANC chart.</p>
    <div><label class="block text-xs font-bold mb-1">Mother (Patient)*</label>
      <select name="patient_id" class="w-full h-11 px-3 rounded-xl border">{% for p in patients %}<option value="{{ p.id }}">{{ p.opd_no }} &middot; {{ p.full_name }}</option>{% endfor %}</select></div>
    <div><label class="block text-xs font-bold mb-1">Linked ANC Booking (Optional)</label>
      <select name="anc_profile_id" class="w-full h-11 px-3 rounded-xl border"><option value="">-- Unbooked / Walk-in --</option>{% for a in anc_rows if a.status=='active' %}<option value="{{ a.id }}">{{ a.anc_no }} &middot; {{ a.full_name }} (EDD {{ a.edd_date }})</option>{% endfor %}</select></div>
    <div><label class="block text-xs font-bold mb-1">Membrane Status</label>
      <select name="membrane_status" class="w-full h-11 px-3 rounded-xl border"><option value="intact">Intact Membranes</option><option value="ruptured">Ruptured (Clear Liquor)</option><option value="meconium">Meconium-Stained</option></select></div>
    <button class="w-full h-11 bg-slate-800 hover:bg-black text-white font-bold rounded-xl">Admit to Labour &amp; Open Partograph &rarr;</button>
  </form>
</div>

<div class="grid lg:grid-cols-2 gap-6">
  <div class="bg-white rounded-2xl border p-5 overflow-x-auto">
    <h3 class="font-black mb-3">Labour &amp; Delivery Register</h3>
    <div class="space-y-2.5 text-xs">
      {% for d in deliveries %}
      <div class="p-3 rounded-xl border bg-slate-50 flex flex-wrap justify-between items-center gap-2">
        <div>
          <b>{{ d.full_name }}</b> <span class="font-mono text-slate-400">{{ d.opd_no }}</span>
          {% if d.anc_no %}<span class="ml-1 px-1.5 py-0.5 rounded bg-white border font-mono">{{ d.anc_no }}</span>{% endif %}
          <div class="text-slate-500 mt-0.5">
            {% if d.status == 'in_labour' %}Started {{ d.labour_started_at[:16] }} &middot; {{ d.parto_count }} partograph entries
            {% else %}{{ d.delivery_mode }} &middot; {{ d.outcome | replace('_',' ') | upper }} &middot; {{ d.birth_weight_g or '-' }}g (APGAR {{ d.apgar_1 or '-' }}/{{ d.apgar_5 or '-' }}){% endif %}
          </div>
        </div>
        <div class="flex items-center gap-2">
          <span class="px-2 py-0.5 rounded font-bold uppercase {% if d.status=='in_labour' %}bg-amber-100 text-amber-800{% elif d.status=='delivered' %}bg-emerald-100 text-emerald-800{% else %}bg-blue-100 text-blue-800{% endif %}">{{ d.status }}</span>
          <a href="/maternity/labour/{{ d.id }}" class="px-3 py-1.5 bg-slate-800 text-white rounded-lg font-bold">Open Chart</a>
        </div>
      </div>
      {% else %}<p class="text-slate-400 text-sm">No active labour or delivery records yet.</p>{% endfor %}
    </div>
  </div>

  <div class="bg-white rounded-2xl border p-5 overflow-x-auto">
    <h3 class="font-black mb-3">ANC Profiles ({{ anc_rows | length }})</h3>
    <table class="w-full text-xs">
      <thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-2">ANC No</th><th>Mother</th><th>EDD</th><th>G/P</th><th>Risk</th><th></th></tr></thead>
      <tbody>
        {% for a in anc_rows %}
        <tr class="border-b last:border-0">
          <td class="p-2 font-mono font-bold">{{ a.anc_no }}</td>
          <td><b>{{ a.full_name }}</b><div class="text-slate-400">{{ a.visit_count }} visit(s)</div></td>
          <td class="font-mono">{{ a.edd_date }}</td>
          <td>G{{ a.gravida }} {{ a.parity }}</td>
          <td>{% if a.risk_level=='high_risk' %}<span class="px-1.5 py-0.5 rounded bg-red-100 text-red-700 font-bold">HIGH RISK</span>{% else %}<span class="text-emerald-700 font-bold">{{ a.status }}</span>{% endif %}</td>
          <td class="text-right"><a href="/maternity/anc/{{ a.id }}" class="text-emerald-700 font-bold underline">Chart</a></td>
        </tr>
        {% else %}<tr><td colspan="6" class="p-6 text-center text-slate-400">No ANC bookings yet.</td></tr>{% endfor %}
      </tbody>
    </table>
  </div>
</div>
{% endblock %}""",

"maternity_anc_detail.html": """{% extends "base.html" %}{% block content %}
<div class="mb-4 flex flex-wrap justify-between items-center gap-3">
  <div>
    <a href="/maternity" class="text-xs font-bold text-emerald-700">&larr; Maternity Hub</a>
    <h2 class="text-2xl font-black mt-1">{{ prof.full_name }} <span class="font-mono text-sm text-slate-500">{{ prof.anc_no }} &middot; {{ prof.opd_no }}</span></h2>
  </div>
  <div class="flex gap-2 items-center">
    {% if deliv %}
      <a href="/maternity/labour/{{ deliv.id }}" class="px-4 py-2 bg-amber-600 text-white font-bold rounded-xl text-xs">Open Labour / Partograph &rarr;</a>
    {% else %}
      <form method="POST" action="/maternity/labour/admit">
        <input type="hidden" name="patient_id" value="{{ prof.patient_id }}">
        <input type="hidden" name="anc_profile_id" value="{{ prof.id }}">
        <button class="px-4 py-2 bg-slate-800 text-white font-bold rounded-xl text-xs">Admit to Labour Ward &rarr;</button>
      </form>
    {% endif %}
  </div>
</div>

<div class="grid grid-cols-2 md:grid-cols-6 gap-3 mb-6 text-xs">
  <div class="bg-white rounded-xl border p-3"><span class="text-slate-400 uppercase font-bold block">LMP / EDD</span><b class="font-mono">{{ prof.lmp_date }} &rarr; {{ prof.edd_date }}</b></div>
  <div class="bg-white rounded-xl border p-3"><span class="text-slate-400 uppercase font-bold block">Gravida / Parity</span><b>G{{ prof.gravida }} {{ prof.parity }}</b></div>
  <div class="bg-white rounded-xl border p-3"><span class="text-slate-400 uppercase font-bold block">Blood / Rh</span><b>{{ prof.blood_group or '-' }} {{ prof.rhesus }}</b></div>
  <div class="bg-white rounded-xl border p-3"><span class="text-slate-400 uppercase font-bold block">HIV / VDRL</span><b>{{ prof.hiv_status }} / {{ prof.syphilis_vdrl }}</b></div>
  <div class="bg-white rounded-xl border p-3"><span class="text-slate-400 uppercase font-bold block">Baseline Hb</span><b>{{ prof.hb_gdl or '-' }} g/dL</b></div>
  <div class="bg-white rounded-xl border p-3"><span class="text-slate-400 uppercase font-bold block">Risk</span><b class="{% if prof.risk_level=='high_risk' %}text-red-700{% else %}text-emerald-700{% endif %} uppercase">{{ prof.risk_level }}</b></div>
</div>

<div class="grid lg:grid-cols-3 gap-6">
  <form method="POST" action="/maternity/anc/{{ prof.id }}/visit" class="bg-white rounded-2xl shadow border p-5 space-y-3">
    <h3 class="font-black text-base">Record ANC Visit</h3>
    <div class="grid grid-cols-2 gap-2.5 text-xs">
      <div><label class="font-bold block mb-1">Visit Date</label><input type="date" name="visit_date" value="{{ today }}" class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">Gestation (wks)</label><input type="number" name="gestation_weeks" value="{{ est_ga }}" class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">Weight (kg)</label><input type="number" step="0.1" name="weight_kg" class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">BP (Sys / Dia)</label><div class="flex gap-1"><input type="number" name="bp_sys" placeholder="118" class="w-1/2 h-10 px-2 rounded-lg border"><input type="number" name="bp_dia" placeholder="74" class="w-1/2 h-10 px-2 rounded-lg border"></div></div>
      <div><label class="font-bold block mb-1">Fundal Ht (cm)</label><input type="number" step="0.5" name="fundal_height_cm" class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">FHR (bpm)</label><input type="number" name="fhr_bpm" placeholder="140" class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">Presentation</label><select name="presentation" class="w-full h-10 px-2 rounded-lg border"><option>Cephalic</option><option>Breech</option><option>Transverse</option></select></div>
      <div><label class="font-bold block mb-1">Urine Protein</label><select name="urine_protein" class="w-full h-10 px-2 rounded-lg border"><option>nil</option><option>trace</option><option>+</option><option>++</option><option>+++</option></select></div>
    </div>
    <div class="flex flex-wrap gap-3 text-xs font-semibold pt-1">
      <label class="inline-flex items-center gap-1"><input type="checkbox" name="iptp_given" value="1" class="w-4 h-4"> IPTp-SP</label>
      <label class="inline-flex items-center gap-1"><input type="checkbox" name="ttv_given" value="1" class="w-4 h-4"> TTV/Td</label>
      <label class="inline-flex items-center gap-1"><input type="checkbox" name="ifas_given" value="1" checked class="w-4 h-4"> IFAS (Iron/Folate)</label>
    </div>
    <input name="clinical_notes" placeholder="Clinical findings / advice" class="w-full h-10 px-3 rounded-lg border text-sm">
    <div><label class="text-xs font-bold block mb-1">Next ANC Return Date</label><input type="date" name="next_anc_date" class="w-full h-10 px-2 rounded-lg border"></div>
    <button class="w-full h-11 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Save ANC Visit</button>
  </form>

  <div class="lg:col-span-2 bg-white rounded-2xl border p-5 overflow-x-auto">
    <h3 class="font-black mb-3">Antenatal Visit History ({{ visits | length }})</h3>
    <table class="w-full text-xs">
      <thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-2">#</th><th>Date</th><th>GA</th><th>BP / Wt</th><th>FH / FHR / Pres</th><th>Prophylaxis</th><th>Next Date</th></tr></thead>
      <tbody>
        {% for v in visits %}
        <tr class="border-b last:border-0">
          <td class="p-2 font-bold">ANC {{ v.visit_number }}</td>
          <td class="font-mono">{{ v.visit_date }}</td>
          <td>{{ v.gestation_weeks or '-' }}w</td>
          <td>{{ v.bp_sys or '-' }}/{{ v.bp_dia or '-' }} &middot; {{ v.weight_kg or '-' }}kg</td>
          <td>{{ v.fundal_height_cm or '-' }}cm &middot; {{ v.fhr_bpm or '-' }}bpm &middot; {{ v.presentation or '-' }}</td>
          <td>{% if v.iptp_given %}<span class="px-1 bg-blue-50 text-blue-700 rounded">IPTp</span> {% endif %}{% if v.ttv_given %}<span class="px-1 bg-purple-50 text-purple-700 rounded">TTV</span> {% endif %}{% if v.ifas_given %}<span class="px-1 bg-emerald-50 text-emerald-700 rounded">IFAS</span>{% endif %}</td>
          <td class="font-mono">{{ v.next_anc_date or '-' }}</td>
        </tr>
        {% else %}<tr><td colspan="7" class="p-6 text-center text-slate-400">No ANC visits logged yet.</td></tr>{% endfor %}
      </tbody>
    </table>
  </div>
</div>
{% endblock %}""",

"maternity_labour.html": """{% extends "base.html" %}{% block content %}
<div class="mb-4 flex flex-wrap justify-between items-center gap-3">
  <div>
    <a href="/maternity" class="text-xs font-bold text-emerald-700">&larr; Maternity Hub</a>
    <h2 class="text-2xl font-black mt-1">{{ d.full_name }} <span class="font-mono text-sm text-slate-500">{{ d.opd_no }}{% if d.anc_no %} &middot; {{ d.anc_no }}{% endif %}</span></h2>
    <p class="text-xs text-slate-500">Labour started: {{ d.labour_started_at[:16] }} &middot; Membranes: <b>{{ d.membrane_status }}</b> &middot; Status: <b class="uppercase">{{ d.status }}</b></p>
  </div>
  {% if d.status != 'in_labour' %}
  <a href="/maternity/labour/{{ d.id }}/birth-record" class="px-4 py-2 bg-slate-800 text-white rounded-xl text-xs font-bold">Print A4 Birth Summary</a>
  {% endif %}
</div>

{% if chart.action_crossed %}
<div class="mb-4 p-3 rounded-xl bg-red-100 border border-red-300 text-red-900 text-xs font-bold">
  PARTOGRAPH ALERT: Cervical dilation has crossed the WHO Action Line (+4h). Escalate immediately for senior obstetric review / Theatre readiness.
</div>
{% elif chart.alert_crossed %}
<div class="mb-4 p-3 rounded-xl bg-amber-100 border border-amber-300 text-amber-900 text-xs font-bold">
  PARTOGRAPH NOTICE: Progress has crossed the Alert Line (1 cm/hr). Monitor contractions &amp; FHR closely.
</div>
{% endif %}

<div class="bg-white rounded-2xl border p-5 mb-6 overflow-x-auto">
  <div class="flex justify-between items-center mb-2">
    <h3 class="font-black text-base">WHO Modified Partograph (Cervical Dilation 4&ndash;10 cm vs Hours)</h3>
    <div class="flex gap-4 text-[11px]">
      <span class="inline-flex items-center gap-1"><span class="w-4 h-0.5 bg-emerald-600 inline-block"></span> Alert Line (1 cm/hr)</span>
      <span class="inline-flex items-center gap-1"><span class="w-4 h-0.5 bg-red-600 inline-block"></span> Action Line (+4h)</span>
      <span class="inline-flex items-center gap-1"><span class="w-3 h-3 rounded-full bg-blue-700 inline-block"></span> Observed Dilation</span>
    </div>
  </div>
  <svg viewBox="0 0 {{ chart.w }} {{ chart.h }}" class="w-full max-w-3xl border rounded-xl bg-slate-50">
    {% for gy in chart.grid_y %}
    <line x1="{{ chart.pad_l }}" y1="{{ gy.y }}" x2="{{ chart.w - chart.pad_r }}" y2="{{ gy.y }}" stroke="#cbd5e1" stroke-width="1"/>
    <text x="12" y="{{ gy.y + 4 }}" font-size="11" fill="#475569" font-weight="bold">{{ gy.cm }}cm</text>
    {% endfor %}
    {% for gx in chart.grid_x %}
    <line x1="{{ gx.x }}" y1="{{ chart.pad_t }}" x2="{{ gx.x }}" y2="{{ chart.h - chart.pad_b }}" stroke="#e2e8f0" stroke-width="1"/>
    <text x="{{ gx.x - 6 }}" y="{{ chart.h - 10 }}" font-size="11" fill="#475569">{{ gx.hr }}h</text>
    {% endfor %}
    <polyline fill="none" stroke="#059669" stroke-width="2" stroke-dasharray="6,4" points="{{ chart.alert_line }}"/>
    <polyline fill="none" stroke="#dc2626" stroke-width="2" stroke-dasharray="6,4" points="{{ chart.action_line }}"/>
    {% if chart.polyline %}
    <polyline fill="none" stroke="#1d4ed8" stroke-width="3" points="{{ chart.polyline }}"/>
    {% endif %}
    {% for pt in chart.points %}
    <circle cx="{{ pt.x }}" cy="{{ pt.y }}" r="5" fill="#1d4ed8" stroke="#ffffff" stroke-width="1.5"/>
    <text x="{{ pt.x + 7 }}" y="{{ pt.y - 6 }}" font-size="10" fill="#1e293b" font-weight="bold">{{ pt.cm }}cm</text>
    {% endfor %}
  </svg>
</div>

<div class="grid lg:grid-cols-2 gap-6 mb-6">
  <form method="POST" action="/maternity/labour/{{ d.id }}/partograph" class="bg-white rounded-2xl shadow border p-5 space-y-3">
    <h3 class="font-black text-base">Log Partograph Observation</h3>
    <div class="grid grid-cols-3 gap-2.5 text-xs">
      <div><label class="font-bold block mb-1">Hours Active*</label><input type="number" step="0.5" min="0" max="36" name="hours_since_active" value="{{ next_hr }}" required class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">Dilation (cm)*</label><input type="number" step="0.5" min="0" max="10" name="cervical_dilation_cm" required placeholder="5" class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">Descent (/5)</label><input type="number" min="0" max="5" name="descent_fifths" value="3" class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">FHR (bpm)</label><input type="number" name="fhr_bpm" value="140" class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">Contractions/10m</label><input type="number" min="0" max="7" name="contractions_per_10m" value="3" class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">Liquor / Moulding</label><div class="flex gap-1"><input name="liquor" value="Clear" class="w-2/3 h-10 px-2 rounded-lg border"><input name="moulding" value="0" class="w-1/3 h-10 px-2 rounded-lg border"></div></div>
      <div><label class="font-bold block mb-1">BP (Sys / Dia)</label><div class="flex gap-1"><input type="number" name="bp_sys" placeholder="120" class="w-1/2 h-10 px-2 rounded-lg border"><input type="number" name="bp_dia" placeholder="78" class="w-1/2 h-10 px-2 rounded-lg border"></div></div>
      <div><label class="font-bold block mb-1">Pulse / Temp</label><div class="flex gap-1"><input type="number" name="pulse" placeholder="84" class="w-1/2 h-10 px-2 rounded-lg border"><input type="number" step="0.1" name="temp_c" placeholder="36.8" class="w-1/2 h-10 px-2 rounded-lg border"></div></div>
      <div><label class="font-bold block mb-1">Oxytocin (mU)</label><input type="number" name="oxytocin_mu" value="0" class="w-full h-10 px-2 rounded-lg border"></div>
    </div>
    <input name="notes" placeholder="Clinical observations" class="w-full h-10 px-3 rounded-lg border text-sm">
    <button class="w-full h-11 bg-blue-700 hover:bg-blue-800 text-white font-bold rounded-xl">Plot on Partograph</button>
  </form>

  <div class="space-y-4">
    <form method="POST" action="/maternity/labour/{{ d.id }}/deliver" class="bg-white rounded-2xl shadow border p-5 space-y-3">
      <h3 class="font-black text-base">Record Delivery &amp; Newborn APGAR</h3>
      <div class="grid grid-cols-2 gap-2.5 text-xs">
        <div><label class="font-bold block mb-1">Delivery Mode*</label><select name="delivery_mode" class="w-full h-10 px-2 rounded-lg border">{% for m in modes %}<option value="{{ m }}" {% if d.delivery_mode==m %}selected{% endif %}>{{ m }}</option>{% endfor %}</select></div>
        <div><label class="font-bold block mb-1">Birth Outcome*</label><select name="outcome" class="w-full h-10 px-2 rounded-lg border"><option value="live_birth">Live Birth</option><option value="stillbirth">Stillbirth</option><option value="neonatal_death">Neonatal Death</option></select></div>
        <div><label class="font-bold block mb-1">Newborn Sex</label><select name="newborn_sex" class="w-full h-10 px-2 rounded-lg border"><option value="F">Female</option><option value="M">Male</option><option value="Other">Other</option></select></div>
        <div><label class="font-bold block mb-1">Birth Weight (g)*</label><input type="number" min="300" max="7000" name="birth_weight_g" value="{{ d.birth_weight_g or 3200 }}" required class="w-full h-10 px-2 rounded-lg border"></div>
        <div><label class="font-bold block mb-1">APGAR (1m / 5m)</label><div class="flex gap-1"><input type="number" min="0" max="10" name="apgar_1" value="{{ d.apgar_1 or 8 }}" class="w-1/2 h-10 px-2 rounded-lg border"><input type="number" min="0" max="10" name="apgar_5" value="{{ d.apgar_5 or 9 }}" class="w-1/2 h-10 px-2 rounded-lg border"></div></div>
        <div><label class="font-bold block mb-1">Est. Blood Loss (mL)</label><input type="number" name="blood_loss_ml" value="{{ d.blood_loss_ml or 200 }}" class="w-full h-10 px-2 rounded-lg border"></div>
      </div>
      <div class="flex flex-wrap gap-4 text-xs font-semibold">
        <label class="inline-flex items-center gap-1"><input type="checkbox" name="oxytocin_10iu" value="1" checked class="w-4 h-4"> Active Management: Oxytocin 10 IU IM</label>
        <label class="inline-flex items-center gap-1"><input type="checkbox" name="placenta_complete" value="1" checked class="w-4 h-4"> Placenta &amp; Membranes Complete</label>
      </div>
      <button class="w-full h-11 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Save Delivery Outcome</button>
    </form>

    {% if d.status != 'in_labour' %}
    <form method="POST" action="/maternity/labour/{{ d.id }}/pnc" class="bg-white rounded-2xl border p-5 space-y-2.5">
      <h3 class="font-black text-sm">Postnatal Care (PNC) Mother &amp; Baby Check</h3>
      <textarea name="pnc_notes" rows="2" required class="w-full p-2.5 rounded-xl border text-xs" placeholder="Uterus contracted, lochia normal, breastfeeding initiated, Vit K given...">{{ d.pnc_notes or '' }}</textarea>
      <button class="px-5 h-10 bg-slate-800 text-white font-bold rounded-xl text-xs">Complete PNC Review</button>
    </form>
    {% endif %}
  </div>
</div>

<div class="bg-white rounded-2xl border p-5 overflow-x-auto">
  <h3 class="font-black mb-3">Partograph Log ({{ entries | length }})</h3>
  <table class="w-full text-xs">
    <thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-2">Hour</th><th>Dilation</th><th>Descent</th><th>FHR</th><th>Contr/10m</th><th>Liquor / Moulding</th><th>BP / Pulse</th><th>By</th></tr></thead>
    <tbody>
      {% for e in entries %}
      <tr class="border-b last:border-0">
        <td class="p-2 font-mono font-bold">{{ e.hours_since_active }}h</td>
        <td class="font-bold text-blue-700">{{ e.cervical_dilation_cm }} cm</td>
        <td>{{ e.descent_fifths if e.descent_fifths is not none else '-' }}/5</td>
        <td>{{ e.fhr_bpm or '-' }} bpm</td>
        <td>{{ e.contractions_per_10m or '-' }}</td>
        <td>{{ e.liquor }} / {{ e.moulding }}</td>
        <td>{{ e.bp_sys or '-' }}/{{ e.bp_dia or '-' }} &middot; {{ e.pulse or '-' }}</td>
        <td>{{ e.recorded_by_name or '-' }}</td>
      </tr>
      {% else %}<tr><td colspan="8" class="p-4 text-center text-slate-400">No partograph observations logged yet.</td></tr>{% endfor %}
    </tbody>
  </table>
</div>
{% endblock %}""",

"birth_record_print.html": """{% extends "base.html" %}{% block content %}
<div class="max-w-3xl mx-auto bg-white p-8 rounded-2xl border print:border-0">
  <div class="flex justify-between items-start border-b pb-4 mb-5">
    <div>
      <h2 class="text-xl font-black">{{ fac.facility_name }}</h2>
      <p class="text-xs text-slate-500">Maternity Birth &amp; Delivery Summary{% if fac.mfl_code %} &middot; MFL {{ fac.mfl_code }}{% endif %}</p>
    </div>
    <button type="button" onclick="window.print()" class="px-4 py-2 bg-slate-800 text-white text-xs font-bold rounded-lg print:hidden">Print A4</button>
  </div>
  <div class="grid grid-cols-2 gap-4 text-sm mb-6">
    <div class="p-3 bg-slate-50 rounded-xl border space-y-1">
      <div class="text-xs uppercase font-bold text-slate-400">Mother Details</div>
      <div><b>Name:</b> {{ d.full_name }} ({{ d.opd_no }})</div>
      <div><b>Age:</b> {{ d.age_years or '-' }} yrs &middot; <b>ANC No:</b> {{ d.anc_no or 'Unbooked' }}</div>
      <div><b>Gravida / Parity:</b> G{{ d.gravida or '-' }} {{ d.parity or '' }}</div>
    </div>
    <div class="p-3 bg-slate-50 rounded-xl border space-y-1">
      <div class="text-xs uppercase font-bold text-slate-400">Delivery &amp; Newborn</div>
      <div><b>Mode:</b> {{ d.delivery_mode or '-' }} &middot; <b>Outcome:</b> {{ (d.outcome or '-') | replace('_',' ') | upper }}</div>
      <div><b>Sex / Weight:</b> {{ d.newborn_sex or '-' }} &middot; {{ d.birth_weight_g or '-' }} g</div>
      <div><b>APGAR:</b> 1 min: {{ d.apgar_1 if d.apgar_1 is not none else '-' }} &middot; 5 min: {{ d.apgar_5 if d.apgar_5 is not none else '-' }}</div>
      <div><b>Delivered At:</b> {{ d.delivered_at or '-' }}</div>
    </div>
  </div>
  {% if d.pnc_notes %}<div class="p-3 rounded-xl border text-xs mb-6"><b>Postnatal Review:</b> {{ d.pnc_notes }}</div>{% endif %}
  <div class="pt-4 border-t text-xs text-slate-500 flex justify-between">
    <span>Conducted by: <b>{{ d.delivered_by_name or '-' }}</b>{% if d.clinician_reg %} (Reg {{ d.clinician_reg }}){% endif %}</span>
    <span>Printed from LocalCare HMS</span>
  </div>
</div>
{% endblock %}""",

"immunisation.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3">
  <div>
    <h2 class="text-2xl font-black">MOH 510 KEPI Immunisation Register</h2>
    <p class="text-sm text-slate-500">Child &amp; maternal vaccination tracking with batch/VVM cold-chain stage and next due alerts.</p>
  </div>
  <div class="flex gap-2">
    <a href="/maternity" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold">&larr; Maternity Hub</a>
    <a href="/maternity/immunisation/export.csv" class="px-4 py-2 bg-emerald-600 text-white rounded-xl text-sm font-bold">Export MOH 510 CSV</a>
  </div>
</div>

{% if due_soon %}
<div class="mb-6 bg-amber-50 border border-amber-300 rounded-2xl p-4 text-xs">
  <div class="font-black text-amber-900 mb-1.5">Upcoming / Due Vaccines (Next 14 Days)</div>
  <div class="flex flex-wrap gap-2">
    {% for ds in due_soon %}
    <span class="px-2.5 py-1 rounded-lg bg-white border border-amber-200"><b>{{ ds.full_name }}</b> ({{ ds.opd_no }}) &middot; after {{ ds.vaccine_name }} due <b class="font-mono">{{ ds.next_due_date }}</b></span>
    {% endfor %}
  </div>
</div>
{% endif %}

<div class="grid lg:grid-cols-3 gap-6">
  <form method="POST" action="/maternity/immunisation/add" class="bg-white rounded-2xl shadow border p-5 space-y-3">
    <h3 class="font-black text-base">Administer &amp; Log Vaccine</h3>
    <div><label class="block text-xs font-bold mb-1">Child / Mother*</label>
      <select name="patient_id" class="w-full h-11 px-3 rounded-xl border">{% for p in patients %}<option value="{{ p.id }}" {% if pid_filter == p.id %}selected{% endif %}>{{ p.opd_no }} &middot; {{ p.full_name }} ({{ p.age_years or 0 }}y)</option>{% endfor %}</select></div>
    <div class="grid grid-cols-2 gap-2.5 text-xs">
      <div><label class="font-bold block mb-1">KEPI Vaccine*</label><select name="vaccine_name" class="w-full h-10 px-2 rounded-lg border">{% for v in vaccines %}<option value="{{ v }}">{{ v }}</option>{% endfor %}</select></div>
      <div><label class="font-bold block mb-1">Dose Label*</label><input name="dose_label" value="Standard Dose" required class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">Given Date</label><input type="date" name="given_date" value="{{ today }}" class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">Next Due Date</label><input type="date" name="next_due_date" class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">Batch No.</label><input name="batch_no" placeholder="e.g. KEPI-241" class="w-full h-10 px-2 rounded-lg border font-mono"></div>
      <div><label class="font-bold block mb-1">Batch Expiry</label><input type="date" name="expiry_date" class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">Site</label><select name="site" class="w-full h-10 px-2 rounded-lg border"><option>Left thigh</option><option>Right thigh</option><option>Left upper arm</option><option>Oral</option></select></div>
      <div><label class="font-bold block mb-1">VVM Cold Chain</label><select name="vvm_status" class="w-full h-10 px-2 rounded-lg border"><option>Stage 1 (Good)</option><option>Stage 2 (Use First)</option><option>Stage 3 (Discard - Do Not Use)</option></select></div>
    </div>
    <input name="adverse_event" placeholder="AEFI / adverse reaction (leave blank if none)" class="w-full h-10 px-3 rounded-lg border text-xs">
    <button class="w-full h-11 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Record Vaccination</button>
  </form>

  <div class="lg:col-span-2 bg-white rounded-2xl border p-5 overflow-x-auto">
    <h3 class="font-black mb-3">Immunisation Log ({{ records | length }})</h3>
    <table class="w-full text-xs">
      <thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-2">Date</th><th>Patient</th><th>Vaccine</th><th>Batch / VVM</th><th>Next Due</th><th>By</th></tr></thead>
      <tbody>
        {% for r in records %}
        <tr class="border-b last:border-0">
          <td class="p-2 font-mono">{{ r.given_date }}</td>
          <td><b>{{ r.full_name }}</b> <span class="text-slate-400">{{ r.opd_no }}</span></td>
          <td><b class="text-emerald-700">{{ r.vaccine_name }}</b> <span class="text-slate-500">({{ r.dose_label }})</span><div class="text-[11px] text-slate-400">{{ r.site }}</div></td>
          <td><span class="font-mono">{{ r.batch_no or '-' }}</span><div class="text-[11px] text-slate-500">{{ r.vvm_status }}</div></td>
          <td class="font-mono">{{ r.next_due_date or '-' }}</td>
          <td>{{ r.given_by_name or '-' }}</td>
        </tr>
        {% else %}<tr><td colspan="6" class="p-6 text-center text-slate-400">No vaccinations recorded yet.</td></tr>{% endfor %}
      </tbody>
    </table>
  </div>
</div>
{% endblock %}""",

"theatre_board.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3">
  <div>
    <h2 class="text-2xl font-black">Operating Theatre &amp; Anaesthesia</h2>
    <p class="text-sm text-slate-500">Theatre room booking, mandatory 3-stage WHO Surgical Safety Checklist, intra-op vitals, Store consumables &amp; billing.</p>
  </div>
</div>

<div class="grid grid-cols-2 lg:grid-cols-4 gap-4 mb-6">
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">Scheduled</div><div class="text-2xl font-black text-blue-700 mt-1 tabular-nums">{{ counts.scheduled }}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">In Theatre Now</div><div class="text-2xl font-black text-amber-700 mt-1 tabular-nums">{{ counts.in_theatre }}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">Recovery / PACU</div><div class="text-2xl font-black text-purple-700 mt-1 tabular-nums">{{ counts.recovery }}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">Completed</div><div class="text-2xl font-black text-emerald-700 mt-1 tabular-nums">{{ counts.completed }}</div></div>
</div>

<div class="grid lg:grid-cols-3 gap-6">
  <form method="POST" action="/theatre/schedule" class="bg-white rounded-2xl shadow border p-5 space-y-3">
    <h3 class="font-black text-base">Book Theatre Case</h3>
    <div><label class="block text-xs font-bold mb-1">Patient*</label>
      <select name="patient_id" class="w-full h-11 px-3 rounded-xl border">{% for p in patients %}<option value="{{ p.id }}">{{ p.opd_no }} &middot; {{ p.full_name }}</option>{% endfor %}</select></div>
    <div><label class="block text-xs font-bold mb-1">Link Active Visit (for Billing)</label>
      <select name="visit_id" class="w-full h-10 px-3 rounded-xl border text-xs"><option value="">-- Optional / Auto on bill --</option>{% for v in active_visits %}<option value="{{ v.id }}">#{{ v.id }} &middot; {{ v.opd_no }} {{ v.full_name }} ({{ v.current_station }})</option>{% endfor %}</select></div>
    <input name="procedure_name" required placeholder="Procedure name (e.g. Emergency Caesarean Section)" class="w-full h-11 px-3 rounded-xl border">
    <div class="grid grid-cols-2 gap-2.5 text-xs">
      <div><label class="font-bold block mb-1">Theatre Room*</label><select name="theatre_room" class="w-full h-10 px-2 rounded-lg border">{% for r in rooms %}<option value="{{ r }}">{{ r }}</option>{% endfor %}</select></div>
      <div><label class="font-bold block mb-1">Urgency*</label><select name="urgency" class="w-full h-10 px-2 rounded-lg border"><option value="elective">Elective</option><option value="emergency">Emergency</option></select></div>
      <div><label class="font-bold block mb-1">Scheduled Date/Time*</label><input type="datetime-local" name="scheduled_at" value="{{ default_dt }}" required class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">Procedure Fee ({{ fac.currency_code }})</label><input type="number" step="50" min="0" name="procedure_fee" value="5000" class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">Anaesthesia</label><select name="anaesthesia_type" class="w-full h-10 px-2 rounded-lg border">{% for a in anaesthesia_types %}<option value="{{ a }}">{{ a }}</option>{% endfor %}</select></div>
      <div><label class="font-bold block mb-1">ASA Grade</label><select name="asa_grade" class="w-full h-10 px-2 rounded-lg border">{% for g in asa_grades %}<option value="{{ g }}">{{ g }}</option>{% endfor %}</select></div>
      <div><label class="font-bold block mb-1">Surgeon</label><select name="surgeon_id" class="w-full h-10 px-2 rounded-lg border"><option value="">-- Select --</option>{% for cl in clinicians %}<option value="{{ cl.id }}">{{ cl.name }}</option>{% endfor %}</select></div>
      <div><label class="font-bold block mb-1">Anaesthetist</label><select name="anaesthetist_id" class="w-full h-10 px-2 rounded-lg border"><option value="">-- Select --</option>{% for cl in clinicians %}<option value="{{ cl.id }}">{{ cl.name }}</option>{% endfor %}</select></div>
    </div>
    <input name="indication" placeholder="Surgical indication / pre-op diagnosis" class="w-full h-10 px-3 rounded-lg border text-sm">
    <button class="w-full h-11 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Schedule Surgery</button>
  </form>

  <div class="lg:col-span-2 bg-white rounded-2xl border p-5 overflow-x-auto">
    <h3 class="font-black mb-3">Theatre Schedule &amp; Case Board</h3>
    <div class="space-y-3">
      {% for c in cases %}
      <div class="p-4 rounded-xl border bg-slate-50 flex flex-wrap justify-between items-center gap-3">
        <div>
          <div class="flex flex-wrap items-center gap-2">
            <span class="font-mono text-xs font-bold px-2 py-0.5 rounded bg-white border">{{ c.theatre_room }}</span>
            <span class="text-xs font-bold uppercase px-2 py-0.5 rounded {% if c.urgency=='emergency' %}bg-red-100 text-red-700{% else %}bg-blue-50 text-blue-700{% endif %}">{{ c.urgency }}</span>
            <span class="text-xs font-bold uppercase px-2 py-0.5 rounded {% if c.status=='in_theatre' %}bg-amber-100 text-amber-800{% elif c.status=='completed' %}bg-emerald-100 text-emerald-800{% else %}bg-slate-200 text-slate-700{% endif %}">{{ c.status | replace('_',' ') }}</span>
          </div>
          <div class="font-black text-base mt-1">{{ c.procedure_name }}</div>
          <div class="text-xs text-slate-500"><b>{{ c.full_name }}</b> ({{ c.opd_no }}) &middot; {{ c.scheduled_at }} &middot; {{ c.anaesthesia_type }} ({{ c.asa_grade }}) &middot; Surgeon: {{ c.surgeon_name or '-' }}</div>
          <div class="flex gap-2 mt-1.5 text-[10px] font-bold">
            <span class="px-1.5 py-0.5 rounded {% if c.sign_in_done %}bg-emerald-100 text-emerald-800{% else %}bg-slate-200 text-slate-500{% endif %}">Sign In {% if c.sign_in_done %}&check;{% endif %}</span>
            <span class="px-1.5 py-0.5 rounded {% if c.time_out_done %}bg-emerald-100 text-emerald-800{% else %}bg-slate-200 text-slate-500{% endif %}">Time Out {% if c.time_out_done %}&check;{% endif %}</span>
            <span class="px-1.5 py-0.5 rounded {% if c.sign_out_done %}bg-emerald-100 text-emerald-800{% else %}bg-slate-200 text-slate-500{% endif %}">Sign Out {% if c.sign_out_done %}&check;{% endif %}</span>
          </div>
        </div>
        <a href="/theatre/case/{{ c.id }}" class="px-4 py-2 bg-slate-800 text-white rounded-xl text-xs font-bold">Open Case &rarr;</a>
      </div>
      {% else %}<p class="text-slate-400 text-sm p-6 text-center">No theatre cases scheduled yet.</p>{% endfor %}
    </div>
  </div>
</div>
{% endblock %}""",

"theatre_case.html": """{% extends "base.html" %}{% block content %}
<div class="mb-4 flex flex-wrap justify-between items-center gap-3">
  <div>
    <a href="/theatre" class="text-xs font-bold text-emerald-700">&larr; Operating Theatre Board</a>
    <h2 class="text-2xl font-black mt-1">{{ c.procedure_name }} <span class="font-mono text-sm text-slate-500">Case #{{ c.id }} &middot; {{ c.theatre_room }}</span></h2>
    <p class="text-xs text-slate-500">Patient: <b>{{ c.full_name }}</b> ({{ c.opd_no }}) &middot; {{ c.anaesthesia_type }} ({{ c.asa_grade }}) &middot; Surgeon: {{ c.surgeon_name or '-' }} &middot; Anaesthetist: {{ c.anaesthetist_name or '-' }}</p>
  </div>
  <div class="flex flex-wrap gap-2 items-center">
    <span class="px-3 py-1.5 rounded-xl text-xs font-black uppercase bg-slate-800 text-white">{{ c.status | replace('_',' ') }}</span>
    <a href="/theatre/case/{{ c.id }}/print" class="px-4 py-2 bg-white border rounded-xl text-xs font-bold">Print A4 Record</a>
    {% if not c.billed and c.procedure_fee > 0 %}
    <form method="POST" action="/theatre/case/{{ c.id }}/bill">
      <button class="px-4 py-2 bg-emerald-600 text-white rounded-xl text-xs font-bold">Attach Fee ({{ fac.currency_code }} {{ c.procedure_fee | money }}) to Bill</button>
    </form>
    {% elif c.billed %}
    <span class="px-3 py-1.5 rounded-xl bg-emerald-50 border border-emerald-200 text-emerald-800 text-xs font-bold">Billed &check;</span>
    {% endif %}
  </div>
</div>

{% if c.allergies %}<div class="mb-4 p-3 rounded-xl bg-red-100 border border-red-300 text-red-900 text-xs font-bold">ALLERGIES: {{ c.allergies }}</div>{% endif %}

<div class="bg-white rounded-2xl border p-5 mb-6">
  <div class="flex flex-wrap justify-between items-center gap-2 mb-3">
    <div>
      <h3 class="font-black text-base">1. Mandatory WHO Surgical Safety Checklist</h3>
      <p class="text-xs text-slate-500">Sign In &amp; Time Out are required before moving to In Theatre. Sign Out is required before Completing the case.</p>
    </div>
    <div class="flex flex-wrap gap-2">
      {% if c.status == 'scheduled' %}
      <form method="POST" action="/theatre/case/{{ c.id }}/status"><input type="hidden" name="new_status" value="in_theatre"><button class="px-4 py-2 bg-amber-600 text-white rounded-xl text-xs font-bold">Start Surgery (In Theatre) &rarr;</button></form>
      {% elif c.status == 'in_theatre' %}
      <form method="POST" action="/theatre/case/{{ c.id }}/status"><input type="hidden" name="new_status" value="recovery"><button class="px-4 py-2 bg-purple-600 text-white rounded-xl text-xs font-bold">Move to Recovery / PACU &rarr;</button></form>
      {% endif %}
      {% if c.status in ('in_theatre','recovery') %}
      <form method="POST" action="/theatre/case/{{ c.id }}/status"><input type="hidden" name="new_status" value="completed"><button class="px-4 py-2 bg-emerald-600 text-white rounded-xl text-xs font-bold">Mark Completed &check;</button></form>
      {% endif %}
    </div>
  </div>
  <div class="grid md:grid-cols-3 gap-4 text-xs">
    <form method="POST" action="/theatre/case/{{ c.id }}/checklist" class="p-4 rounded-xl border {% if c.sign_in_done %}bg-emerald-50 border-emerald-300{% else %}bg-slate-50{% endif %} space-y-2">
      <input type="hidden" name="stage" value="sign_in">
      <div class="font-black text-sm">Stage 1: Sign In (Before Induction)</div>
      <p class="text-slate-600">Patient identity, procedure/site marked, consent signed, pulse oximeter &amp; allergies checked.</p>
      {% if c.sign_in_done %}<div class="text-emerald-800 font-bold">Signed by {{ c.sign_in_name }} ({{ c.sign_in_at }})</div>
      {% else %}<button class="px-3 py-2 bg-slate-800 text-white font-bold rounded-lg">Confirm Sign In &check;</button>{% endif %}
    </form>
    <form method="POST" action="/theatre/case/{{ c.id }}/checklist" class="p-4 rounded-xl border {% if c.time_out_done %}bg-emerald-50 border-emerald-300{% else %}bg-slate-50{% endif %} space-y-2">
      <input type="hidden" name="stage" value="time_out">
      <div class="font-black text-sm">Stage 2: Time Out (Before Incision)</div>
      <p class="text-slate-600">Team introductions, prophylactic antibiotics, critical steps, sterility &amp; equipment confirmed.</p>
      {% if c.time_out_done %}<div class="text-emerald-800 font-bold">Signed by {{ c.time_out_name }} ({{ c.time_out_at }})</div>
      {% else %}<button class="px-3 py-2 bg-slate-800 text-white font-bold rounded-lg">Confirm Time Out &check;</button>{% endif %}
    </form>
    <form method="POST" action="/theatre/case/{{ c.id }}/checklist" class="p-4 rounded-xl border {% if c.sign_out_done %}bg-emerald-50 border-emerald-300{% else %}bg-slate-50{% endif %} space-y-2">
      <input type="hidden" name="stage" value="sign_out">
      <div class="font-black text-sm">Stage 3: Sign Out (Before Leaving Room)</div>
      <p class="text-slate-600">Swab/needle/instrument count complete, specimen labelled, equipment issues &amp; recovery plan noted.</p>
      <input name="checklist_notes" value="{{ c.checklist_notes or '' }}" placeholder="Swab count / notes" class="w-full h-9 px-2 rounded border bg-white">
      {% if c.sign_out_done %}<div class="text-emerald-800 font-bold">Signed by {{ c.sign_out_name }} ({{ c.sign_out_at }})</div>
      {% else %}<button class="px-3 py-2 bg-slate-800 text-white font-bold rounded-lg">Confirm Sign Out &check;</button>{% endif %}
    </form>
  </div>
</div>

<div class="grid lg:grid-cols-2 gap-6 mb-6">
  <div class="bg-white rounded-2xl border p-5 space-y-4">
    <h3 class="font-black text-base">2. Intra-Op &amp; Recovery Anaesthesia Vitals</h3>
    <form method="POST" action="/theatre/case/{{ c.id }}/vitals" class="space-y-2.5 text-xs">
      <div class="grid grid-cols-3 gap-2">
        <select name="phase" class="h-10 px-2 rounded-lg border font-bold"><option value="pre_op">Pre-Op</option><option value="intra_op" selected>Intra-Op</option><option value="recovery">Recovery</option></select>
        <input type="number" name="bp_sys" placeholder="BP Sys" class="h-10 px-2 rounded-lg border">
        <input type="number" name="bp_dia" placeholder="BP Dia" class="h-10 px-2 rounded-lg border">
        <input type="number" name="pulse" placeholder="Pulse" class="h-10 px-2 rounded-lg border">
        <input type="number" name="spo2" placeholder="SpO2 %" class="h-10 px-2 rounded-lg border">
        <input type="number" step="0.1" name="temp_c" placeholder="Temp C" class="h-10 px-2 rounded-lg border">
      </div>
      <div class="flex gap-2">
        <input name="notes" placeholder="Anaesthesia drug / airway note" class="flex-1 h-10 px-3 rounded-lg border">
        <button class="px-4 h-10 bg-blue-700 text-white font-bold rounded-lg">Log Vitals</button>
      </div>
    </form>
    <div class="divide-y text-xs max-h-56 overflow-y-auto">
      {% for v in vitals %}
      <div class="py-2 flex justify-between">
        <div><span class="uppercase font-bold px-1.5 py-0.5 rounded bg-slate-100">{{ v.phase }}</span> <b>BP {{ v.bp_sys or '-' }}/{{ v.bp_dia or '-' }}</b> &middot; HR {{ v.pulse or '-' }} &middot; SpO2 {{ v.spo2 or '-' }}% &middot; {{ v.notes or '' }}</div>
        <span class="text-slate-400">{{ v.recorded_at[11:16] }}</span>
      </div>
      {% else %}<p class="text-slate-400">No anaesthesia vitals recorded yet.</p>{% endfor %}
    </div>
  </div>

  <div class="bg-white rounded-2xl border p-5 space-y-4">
    <h3 class="font-black text-base">3. Theatre Consumables (FEFO Main Store Deduction)</h3>
    {% if store_items %}
    <form method="POST" action="/theatre/case/{{ c.id }}/consumable" class="grid grid-cols-4 gap-2 text-xs">
      <select name="store_item_id" class="col-span-2 h-10 px-2 rounded-lg border">{% for si in store_items %}<option value="{{ si.id }}">{{ si.name }} ({{ si.stock }} {{ si.unit }})</option>{% endfor %}</select>
      <input type="number" name="qty" min="1" value="1" required class="h-10 px-2 rounded-lg border" placeholder="Qty">
      <input type="number" step="10" min="0" name="selling_charge" value="0" class="h-10 px-2 rounded-lg border" placeholder="Bill charge">
      <button class="col-span-4 h-10 bg-slate-800 text-white font-bold rounded-lg">Issue Consumable from Store</button>
    </form>
    {% else %}<p class="text-xs text-slate-400">Main Store module is off or has no consumable items.</p>{% endif %}
    <div class="divide-y text-xs">
      {% for tc in consumables %}
      <div class="py-2 flex justify-between">
        <span><b>{{ tc.item_name }}</b> &times; {{ tc.qty }} {{ tc.unit }} (Cost {{ fac.currency_code }} {{ tc.unit_cost | money }})</span>
        <span class="font-bold text-slate-500">{% if tc.selling_charge > 0 %}Billed {{ tc.selling_charge | money }}{% else %}Included{% endif %}</span>
      </div>
      {% else %}<p class="text-slate-400">No theatre consumables issued yet.</p>{% endfor %}
    </div>
  </div>
</div>

<form method="POST" action="/theatre/case/{{ c.id }}/notes" class="bg-white rounded-2xl border p-5 space-y-3">
  <h3 class="font-black text-base">4. Operative Findings, EBL &amp; Post-Op Orders</h3>
  <div class="grid md:grid-cols-3 gap-3 text-xs">
    <div class="md:col-span-2"><label class="font-bold block mb-1">Operative Findings &amp; Procedure Notes</label><textarea name="operative_findings" rows="3" class="w-full p-3 rounded-xl border">{{ c.operative_findings or '' }}</textarea></div>
    <div><label class="font-bold block mb-1">Estimated Blood Loss (mL)</label><input type="number" name="ebl_ml" value="{{ c.ebl_ml or 0 }}" class="w-full h-11 px-3 rounded-xl border mb-2">
      <label class="font-bold block mb-1">Post-Op Orders</label><textarea name="post_op_orders" rows="2" class="w-full p-2 rounded-xl border">{{ c.post_op_orders or '' }}</textarea></div>
  </div>
  <button class="px-6 h-11 bg-emerald-600 text-white font-bold rounded-xl text-sm">Save Operative Notes</button>
</form>
{% endblock %}""",

"theatre_case_print.html": """{% extends "base.html" %}{% block content %}
<div class="max-w-3xl mx-auto bg-white p-8 rounded-2xl border print:border-0 text-xs">
  <div class="flex justify-between items-start border-b pb-4 mb-4">
    <div><h2 class="text-xl font-black">{{ fac.facility_name }}</h2><p class="text-slate-500">Perioperative &amp; WHO Surgical Safety Record &middot; Case #{{ c.id }}</p></div>
    <button type="button" onclick="window.print()" class="px-4 py-2 bg-slate-800 text-white font-bold rounded-lg print:hidden">Print A4</button>
  </div>
  <div class="grid grid-cols-2 gap-3 mb-4">
    <div class="p-3 bg-slate-50 rounded-xl border space-y-1">
      <div><b>Patient:</b> {{ c.full_name }} ({{ c.opd_no }})</div>
      <div><b>Age/Sex:</b> {{ c.age_years or '-' }}y / {{ c.sex or '-' }}</div>
      <div><b>Room / Urgency:</b> {{ c.theatre_room }} ({{ c.urgency | upper }})</div>
    </div>
    <div class="p-3 bg-slate-50 rounded-xl border space-y-1">
      <div><b>Procedure:</b> {{ c.procedure_name }}</div>
      <div><b>Anaesthesia:</b> {{ c.anaesthesia_type }} ({{ c.asa_grade }})</div>
      <div><b>Team:</b> Surgeon {{ c.surgeon_name or '-' }} &middot; Anaes {{ c.anaesthetist_name or '-' }}</div>
    </div>
  </div>
  <div class="p-3 rounded-xl border mb-4 grid grid-cols-3 gap-2">
    <div><b>Sign In:</b> {{ c.sign_in_name or 'Pending' }} ({{ c.sign_in_at or '-' }})</div>
    <div><b>Time Out:</b> {{ c.time_out_name or 'Pending' }} ({{ c.time_out_at or '-' }})</div>
    <div><b>Sign Out:</b> {{ c.sign_out_name or 'Pending' }} ({{ c.sign_out_at or '-' }})</div>
  </div>
  {% if c.operative_findings %}<div class="p-3 rounded-xl border mb-3"><b>Operative Findings (EBL {{ c.ebl_ml or 0 }} mL):</b> {{ c.operative_findings }}</div>{% endif %}
  {% if c.post_op_orders %}<div class="p-3 rounded-xl border mb-3"><b>Post-Op Orders:</b> {{ c.post_op_orders }}</div>{% endif %}
  {% if consumables %}
  <div class="mb-3"><b>Consumables Used:</b> {% for tc in consumables %}{{ tc.item_name }} (&times;{{ tc.qty }}){% if not loop.last %}, {% endif %}{% endfor %}</div>
  {% endif %}
</div>
{% endblock %}""",

"outreach.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3">
  <div>
    <h2 class="text-2xl font-black">Elderly &amp; Chronic Home Care Outreach</h2>
    <p class="text-sm text-slate-500">Schedule and chart nurse &amp; clinician home visits for elderly, immobile, or chronic-care patients, linked straight to their hospital chart.</p>
  </div>
  <a href="/outreach/print" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold">Print Outreach Route Sheet</a>
</div>

<div class="grid grid-cols-3 gap-4 mb-6">
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">Scheduled Visits</div><div class="text-2xl font-black text-blue-700 mt-1 tabular-nums">{{ stats.scheduled }}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">Due Today / Overdue</div><div class="text-2xl font-black text-amber-700 mt-1 tabular-nums">{{ stats.today_due }}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">Completed Visits</div><div class="text-2xl font-black text-emerald-700 mt-1 tabular-nums">{{ stats.completed }}</div></div>
</div>

<div class="grid lg:grid-cols-3 gap-6">
  <form method="POST" action="/outreach/schedule" class="bg-white rounded-2xl shadow border p-5 space-y-3 h-fit">
    <h3 class="font-black text-base">Schedule House Visit</h3>
    <div><label class="block text-xs font-bold mb-1">Patient*</label>
      <select name="patient_id" class="w-full h-11 px-3 rounded-xl border">{% for p in patients %}<option value="{{ p.id }}">{{ p.opd_no }} &middot; {{ p.full_name }} ({{ p.age_years or '-' }}y &middot; {{ p.village_landmark or 'No village' }})</option>{% endfor %}</select></div>
    <div class="grid grid-cols-2 gap-2.5 text-xs">
      <div><label class="font-bold block mb-1">Visit Date*</label><input type="date" name="scheduled_date" value="{{ today }}" required class="w-full h-10 px-2 rounded-lg border"></div>
      <div><label class="font-bold block mb-1">Assigned Nurse/Dr</label><select name="assigned_to" class="w-full h-10 px-2 rounded-lg border">{% for cl in clinicians %}<option value="{{ cl.id }}">{{ cl.name }}</option>{% endfor %}</select></div>
      <div><label class="font-bold block mb-1">Mobility Status</label><select name="mobility_status" class="w-full h-10 px-2 rounded-lg border">{% for mb in mobility_options %}<option value="{{ mb }}">{{ mb }}</option>{% endfor %}</select></div>
      <div><label class="font-bold block mb-1">Visit Fee ({{ fac.currency_code }})</label><input type="number" step="50" min="0" name="visit_fee" value="500" class="w-full h-10 px-2 rounded-lg border"></div>
    </div>
    <input name="address_landmark" placeholder="Home landmark / directions (defaults to village on file)" class="w-full h-10 px-3 rounded-lg border text-sm">
    <input name="caregiver_contact" placeholder="Caregiver name &amp; phone" class="w-full h-10 px-3 rounded-lg border text-sm">
    <input name="reason" required placeholder="Clinical reason (e.g. BP &amp; blood sugar review, wound dressing)" class="w-full h-10 px-3 rounded-lg border text-sm">
    <button class="w-full h-11 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Schedule Outreach Visit</button>
  </form>

  <div class="lg:col-span-2 space-y-4">
    {% for v in visits %}
    <div class="bg-white rounded-2xl border p-5">
      <div class="flex flex-wrap justify-between items-start gap-2 mb-2">
        <div>
          <span class="font-mono text-xs font-bold px-2 py-0.5 rounded bg-slate-100">{{ v.scheduled_date }}</span>
          <b class="text-base ml-1">{{ v.full_name }}</b> <span class="text-xs text-slate-500">({{ v.opd_no }}, {{ v.age_years or '-' }}y)</span>
          <div class="text-xs text-slate-600 mt-1"><b>Reason:</b> {{ v.reason }} &middot; <b>Mobility:</b> {{ v.mobility_status }}</div>
          <div class="text-xs text-slate-500"><b>Landmark:</b> {{ v.address_landmark or v.village_landmark or '-' }} &middot; <b>Caregiver:</b> {{ v.caregiver_contact or v.phone or '-' }} &middot; <b>Clinician:</b> {{ v.assigned_name or '-' }}</div>
        </div>
        <span class="text-xs font-bold uppercase px-2.5 py-0.5 rounded {% if v.status=='completed' %}bg-emerald-100 text-emerald-800{% else %}bg-amber-100 text-amber-800{% endif %}">{{ v.status }}</span>
      </div>

      {% if v.status == 'scheduled' %}
      <form method="POST" action="/outreach/visit/{{ v.id }}/chart" class="mt-3 pt-3 border-t space-y-2.5 text-xs bg-slate-50 p-3 rounded-xl">
        <div class="font-bold text-slate-700">Chart House Visit Assessment &amp; Vitals</div>
        <div class="grid grid-cols-3 sm:grid-cols-6 gap-2">
          <input type="number" name="bp_sys" placeholder="BP Sys" class="h-9 px-2 rounded border bg-white">
          <input type="number" name="bp_dia" placeholder="BP Dia" class="h-9 px-2 rounded border bg-white">
          <input type="number" name="pulse" placeholder="Pulse" class="h-9 px-2 rounded border bg-white">
          <input type="number" step="0.1" name="temp_c" placeholder="Temp C" class="h-9 px-2 rounded border bg-white">
          <input type="number" name="spo2" placeholder="SpO2 %" class="h-9 px-2 rounded border bg-white">
          <input type="number" step="0.1" name="rbs_mmol" placeholder="RBS mmol" class="h-9 px-2 rounded border bg-white">
        </div>
        <textarea name="assessment_notes" rows="2" required placeholder="Clinical assessment at home..." class="w-full p-2 rounded border bg-white"></textarea>
        <div class="grid sm:grid-cols-2 gap-2">
          <input name="meds_reviewed" placeholder="Chronic meds adherence / refills needed" class="h-9 px-2 rounded border bg-white">
          <input type="date" name="next_visit_date" title="Next scheduled home visit" class="h-9 px-2 rounded border bg-white">
        </div>
        <div class="flex flex-wrap justify-between items-center gap-2">
          {% if v.visit_fee > 0 %}<label class="inline-flex items-center gap-1.5 font-semibold"><input type="checkbox" name="attach_to_bill" value="1" checked class="w-4 h-4"> Attach outreach fee ({{ fac.currency_code }} {{ v.visit_fee | money }}) to Visit Bill</label>{% else %}<span></span>{% endif %}
          <button class="px-4 h-9 bg-emerald-600 text-white font-bold rounded-lg">Complete Home Visit &check;</button>
        </div>
      </form>
      {% else %}
      <div class="mt-2 pt-2 border-t text-xs text-slate-600 space-y-1">
        <div><b>Vitals:</b> BP {{ v.bp_sys or '-' }}/{{ v.bp_dia or '-' }} &middot; Pulse {{ v.pulse or '-' }} &middot; Temp {{ v.temp_c or '-' }}&deg;C &middot; SpO2 {{ v.spo2 or '-' }}% &middot; RBS {{ v.rbs_mmol or '-' }} mmol/L</div>
        <div><b>Notes:</b> {{ v.assessment_notes }} {% if v.meds_reviewed %}&middot; <b>Meds:</b> {{ v.meds_reviewed }}{% endif %}</div>
        <div class="text-slate-400">Completed by {{ v.completed_name or '-' }} ({{ v.completed_at }}){% if v.visit_id %} &middot; Charted on Visit #{{ v.visit_id }}{% endif %}{% if v.billed %} &middot; <span class="text-emerald-700 font-bold">Billed</span>{% endif %}</div>
      </div>
      {% endif %}
    </div>
    {% else %}<div class="bg-white rounded-2xl border p-8 text-center text-slate-400">No home care outreach visits scheduled yet.</div>{% endfor %}
  </div>
</div>
{% endblock %}""",

"outreach_print.html": """{% extends "base.html" %}{% block content %}
<div class="max-w-4xl mx-auto bg-white p-8 rounded-2xl border print:border-0 text-xs">
  <div class="flex justify-between items-start border-b pb-4 mb-4">
    <div><h2 class="text-xl font-black">{{ fac.facility_name }}</h2><p class="text-slate-500">Scheduled Home Care Outreach Route Sheet</p></div>
    <button type="button" onclick="window.print()" class="px-4 py-2 bg-slate-800 text-white font-bold rounded-lg print:hidden">Print A4</button>
  </div>
  <table class="w-full border-collapse">
    <thead><tr class="border-b-2 text-left uppercase text-slate-500"><th class="py-2">Date</th><th>Patient</th><th>Landmark / Contact</th><th>Mobility &amp; Reason</th><th>Assigned To</th></tr></thead>
    <tbody>
      {% for r in rows %}
      <tr class="border-b"><td class="py-2 font-mono">{{ r.scheduled_date }}</td><td><b>{{ r.full_name }}</b> ({{ r.opd_no }}, {{ r.age_years or '-' }}y)</td>
        <td>{{ r.address_landmark or '-' }}<div class="text-slate-500">{{ r.caregiver_contact or r.phone or '-' }}</div></td>
        <td>{{ r.mobility_status }} &middot; {{ r.reason }}</td><td>{{ r.assigned_name or '-' }}</td></tr>
      {% else %}<tr><td colspan="5" class="py-6 text-center text-slate-400">No scheduled outreach visits.</td></tr>{% endfor %}
    </tbody>
  </table>
</div>
{% endblock %}""",
}

m.NAV.extend([
    ("nurse", "/maternity", "Maternity & ANC"),
    ("doctor", "/maternity", "Maternity & ANC"),
    ("reception", "/maternity", "Maternity & ANC"),
    ("nurse", "/maternity/immunisation", "Immunisation"),
    ("doctor", "/maternity/immunisation", "Immunisation"),
    ("reception", "/maternity/immunisation", "Immunisation"),
    ("doctor", "/theatre", "Operating Theatre"),
    ("nurse", "/theatre", "Operating Theatre"),
])
