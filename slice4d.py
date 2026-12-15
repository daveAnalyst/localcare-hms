"""
Slice 4d (Phase B3):
- Dedicated In-Charge & Approver Workspace (/incharge) for approving requisitions, LPOs, and Pharmacy counter batches
- Owner Executive KPI Dashboard & In-Charge/Approver Role Delegation (/owner, /owner/staff/{uid}/roles)
- MOH 204B Outpatient Attendance / IDSR Morbidity & SHA Claims Report (/reports/moh-sha, /reports/moh-sha/export.csv)
Loaded by main.py after slice4c.py.
"""
import csv
import io
import json
import sqlite3
import sys
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

import core_db as cdb
import slice2 as s2
import slice4 as s4
import slice4b as s4b

m = sys.modules.get("main") or sys.modules["__main__"]
get_db, require, render, go, flash, audit = m.get_db, m.require, m.render, m.go, m.flash, m.audit
NOW, TODAY = m.NOW, m.TODAY
router = APIRouter()


def _csv_safe(v) -> str:
    s = "" if v is None else str(v)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


# ------------------------------------------------------------------ Dedicated In-Charge & Approver Workspace
@router.get("/incharge", response_class=HTMLResponse)
def incharge_hub(
    request: Request,
    user=Depends(require("incharge", "approver", "owner", perms=("approve_lpo", "approve_purchase", "approve_requisition", "approve_pharmacy_batch"))),
    con: sqlite3.Connection = Depends(get_db),
):
    if "store" not in m.ENABLED and "pharmacy" not in m.ENABLED:
        raise HTTPException(status_code=404, detail="Store and Pharmacy modules are disabled.")

    pending_reqs = con.execute(
        """SELECT r.*, u1.name AS req_by_name
           FROM issue_requisitions r
           LEFT JOIN users u1 ON u1.id = r.requested_by
           WHERE r.status='requested'
           ORDER BY r.id DESC"""
    ).fetchall()
    approved_reqs = con.execute(
        """SELECT r.*, u1.name AS req_by_name, u4.name AS app_by_name
           FROM issue_requisitions r
           LEFT JOIN users u1 ON u1.id = r.requested_by
           LEFT JOIN users u4 ON u4.id = r.approved_by
           WHERE r.status='approved'
           ORDER BY r.id DESC LIMIT 30"""
    ).fetchall()
    req_lines = {}
    for r in (*pending_reqs, *approved_reqs):
        req_lines[r["id"]] = con.execute(
            f"""SELECT iri.*, si.name AS item_name, si.unit, si.category,
                       COALESCE((SELECT SUM(sb.qty_remaining) FROM store_batches sb
                                 WHERE sb.item_id = si.id AND (sb.expiry_date IS NULL OR sb.expiry_date >= {TODAY})), 0) AS store_stock
                FROM issue_requisition_items iri JOIN store_items si ON si.id = iri.item_id
                WHERE iri.requisition_id=?""",
            (r["id"],),
        ).fetchall()

    pending_lpos = con.execute(
        """SELECT p.*, u1.name AS req_by_name
           FROM purchase_requisitions p
           LEFT JOIN users u1 ON u1.id = p.requested_by
           WHERE p.status='pending_approval'
           ORDER BY p.id DESC"""
    ).fetchall()
    lpo_lines = {}
    for p in pending_lpos:
        lpo_lines[p["id"]] = con.execute(
            """SELECT pri.*, si.name AS item_name, si.unit
               FROM purchase_requisition_items pri JOIN store_items si ON si.id = pri.item_id
               WHERE pri.purchase_id=?""",
            (p["id"],),
        ).fetchall()

    pending_pharm = con.execute(
        """SELECT db.*, d.name AS drug_name, d.strength, d.unit, u.name AS who
           FROM drug_batches db JOIN drugs d ON d.id = db.drug_id LEFT JOIN users u ON u.id = db.received_by
           WHERE db.approval_status='pending'
           ORDER BY db.id DESC"""
    ).fetchall()

    items = con.execute(
        f"""SELECT si.*, COALESCE((SELECT SUM(sb.qty_remaining) FROM store_batches sb
                                 WHERE sb.item_id = si.id AND (sb.expiry_date IS NULL OR sb.expiry_date >= {TODAY})), 0) AS stock
            FROM store_items si WHERE si.active=1 ORDER BY si.category, si.name"""
    ).fetchall()
    rset = set(user.get("roles") or [user["role"]])
    allowed_depts = s4b._allowed_departments(rset)
    can_app_req = m.has_perm(user, "approve_requisition")
    can_app_lpo = m.has_perm(user, "approve_lpo")
    can_app_pharm = m.has_perm(user, "approve_pharmacy_batch") or m.has_perm(user, "approve_purchase")

    return render(
        request, "incharge_hub.html", user,
        pending_reqs=pending_reqs, approved_reqs=approved_reqs, req_lines=req_lines,
        pending_lpos=pending_lpos, lpo_lines=lpo_lines, pending_pharm=pending_pharm,
        items=items, departments=allowed_depts, dept_categories=s4b.DEPT_CATEGORIES,
        today=s4b._today_str(con),
        can_app_req=can_app_req, can_app_lpo=can_app_lpo, can_app_pharm=can_app_pharm,
    )


# ------------------------------------------------------------------ Owner Executive Dashboard & Role Delegation
@router.get("/owner", response_class=HTMLResponse)
def owner_dashboard(
    request: Request,
    user=Depends(require("owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    today = s4b._today_str(con)
    visits_today = con.execute("SELECT COUNT(*) FROM visits WHERE visit_date=?", (today,)).fetchone()[0] if "clinical" in m.ENABLED else 0
    sha_visits_today = con.execute("SELECT COUNT(*) FROM visits WHERE visit_date=? AND payer='sha'", (today,)).fetchone()[0] if "clinical" in m.ENABLED else 0

    collections_row = con.execute(
        "SELECT COALESCE(SUM(amount), 0) AS total, COUNT(*) AS cnt FROM receipts WHERE date(paid_at)=? AND status='valid'",
        (today,),
    ).fetchone()
    by_method = con.execute(
        "SELECT method, COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total FROM receipts WHERE date(paid_at)=? AND status='valid' GROUP BY method",
        (today,),
    ).fetchall()
    sha_pending = con.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(total), 0) AS total FROM bills WHERE status='sha_pending'"
    ).fetchone()
    unpaid = con.execute(
        """SELECT COUNT(*) AS n,
                  COALESCE(SUM(b.total - COALESCE((SELECT SUM(r.amount) FROM receipts r WHERE r.bill_id=b.id AND r.status='valid'), 0)), 0) AS due
           FROM bills b WHERE b.status='owing'"""
    ).fetchone()

    store_val = con.execute(
        "SELECT COALESCE(SUM(qty_remaining * unit_cost), 0) FROM store_batches WHERE qty_remaining > 0"
    ).fetchone()[0] if "store" in m.ENABLED else 0.0
    pharm_val = con.execute(
        "SELECT COALESCE(SUM(qty_remaining * unit_cost), 0) FROM drug_batches WHERE qty_remaining > 0 AND approval_status IN ('pending','approved')"
    ).fetchone()[0] if "pharmacy" in m.ENABLED else 0.0

    pend_req = con.execute("SELECT COUNT(*) FROM issue_requisitions WHERE status='requested'").fetchone()[0]
    pend_lpo = con.execute("SELECT COUNT(*) FROM purchase_requisitions WHERE status='pending_approval'").fetchone()[0]
    pend_pharm = con.execute("SELECT COUNT(*) FROM drug_batches WHERE approval_status='pending'").fetchone()[0]

    total_beds = con.execute("SELECT COUNT(*) FROM beds WHERE active=1").fetchone()[0] if "inpatient" in m.ENABLED else 0
    occ_beds = con.execute("SELECT COUNT(*) FROM beds WHERE active=1 AND status='occupied'").fetchone()[0] if "inpatient" in m.ENABLED else 0
    ward_intake = con.execute(
        "SELECT COUNT(*) FROM visits WHERE current_station='ward' AND care_setting='inpatient'"
        " AND NOT EXISTS (SELECT 1 FROM admissions a WHERE a.visit_id=visits.id AND a.status='active')"
    ).fetchone()[0] if "inpatient" in m.ENABLED else 0
    img_today = con.execute("SELECT COUNT(*) FROM imaging_requests WHERE date(requested_at)=? AND status != 'cancelled'", (today,)).fetchone()[0] if "imaging" in m.ENABLED else 0
    img_pending = con.execute("SELECT COUNT(*) FROM imaging_requests WHERE status IN ('pending','in_progress')").fetchone()[0] if "imaging" in m.ENABLED else 0

    fac = m.get_facility_settings(con)
    staff = s4.staff_rows(con)
    delegable = [s for s in staff if s["active"] and "admin" not in s["roles"]]
    today_roster = con.execute(
        """SELECT sr.*, u.name AS staff_name, u.role AS primary_role
           FROM staff_roster sr JOIN users u ON u.id = sr.user_id
           WHERE sr.roster_date=?
           ORDER BY sr.shift_type, sr.department, sr.is_incharge DESC, u.name""",
        (today,),
    ).fetchall()

    return render(
        request, "owner_dashboard.html", user,
        today=today,
        hms_version=cdb.HMS_VERSION,
        support_plan=fac.get("support_plan", "trial_3mo"),
        kpis={
            "visits_today": visits_today,
            "sha_visits_today": sha_visits_today,
            "collections_today": float(collections_row["total"] or 0),
            "receipts_today": int(collections_row["cnt"] or 0),
            "sha_pending_n": int(sha_pending["n"] or 0),
            "sha_pending_total": float(sha_pending["total"] or 0),
            "unpaid_n": int(unpaid["n"] or 0),
            "unpaid_due": float(unpaid["due"] or 0),
            "store_val": float(store_val or 0),
            "pharm_val": float(pharm_val or 0),
            "pending_approvals": int(pend_req + pend_lpo + pend_pharm),
            "pend_req": int(pend_req),
            "pend_lpo": int(pend_lpo),
            "pend_pharm": int(pend_pharm),
            "total_beds": int(total_beds),
            "occ_beds": int(occ_beds),
            "ward_intake": int(ward_intake),
            "img_today": int(img_today),
            "img_pending": int(img_pending),
        },
        by_method=by_method,
        staff=delegable,
        today_roster=today_roster,
        labels=s4.ROLE_LABELS,
        perm_options=cdb.SUBROLE_PERMS,
        perm_labels=dict(cdb.SUBROLE_PERMS),
        shift_scopes=cdb.SHIFT_SCOPES,
    )


@router.post("/owner/staff/{uid}/roles")
def owner_delegate_roles(
    request: Request,
    uid: int,
    grant_incharge: Optional[str] = Form(None),
    grant_approver: Optional[str] = Form(None),
    perms: List[str] = Form([]),
    perm_scope: str = Form("all"),
    user=Depends(require("owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    target = con.execute("SELECT id, name, role, active FROM users WHERE id=?", (uid,)).fetchone()
    if not target:
        raise HTTPException(status_code=404, detail="Staff member not found.")
    old_roles = {r["role"] for r in con.execute("SELECT role FROM user_roles WHERE user_id=?", (uid,)).fetchall()}
    if target["role"] == "admin" or "admin" in old_roles:
        raise HTTPException(status_code=403, detail="Owners cannot modify Admin accounts.")

    new_roles = set(old_roles) or {target["role"]}
    if grant_incharge:
        new_roles.add("incharge")
    elif target["role"] != "incharge":
        new_roles.discard("incharge")

    if grant_approver:
        new_roles.add("approver")
    elif target["role"] != "approver":
        new_roles.discard("approver")

    if not new_roles:
        new_roles.add(target["role"])

    valid_perms = dict(cdb.SUBROLE_PERMS)
    valid_scopes = dict(cdb.SHIFT_SCOPES)
    clean_scope = perm_scope if perm_scope in valid_scopes else "all"
    clean_perms = sorted({p for p in perms if p in valid_perms})
    old_perms = {
        r["perm_key"]: r["shift_scope"]
        for r in con.execute("SELECT perm_key, shift_scope FROM user_permissions WHERE user_id=?", (uid,)).fetchall()
    }
    new_perms = {p: clean_scope for p in clean_perms}

    con.execute("DELETE FROM user_roles WHERE user_id=?", (uid,))
    for r in sorted(new_roles):
        con.execute("INSERT INTO user_roles(user_id, role) VALUES (?,?)", (uid, r))

    con.execute("DELETE FROM user_permissions WHERE user_id=?", (uid,))
    for pk in clean_perms:
        con.execute(
            "INSERT INTO user_permissions(user_id, perm_key, shift_scope, granted_by) VALUES (?,?,?,?)",
            (uid, pk, clean_scope, user["id"]),
        )

    if sorted(old_roles) != sorted(new_roles) or old_perms != new_perms:
        audit(
            con, user["id"], "owner_delegate_roles", "users", uid,
            old=json.dumps({"roles": sorted(old_roles), "perms": old_perms}),
            new=json.dumps({"roles": sorted(new_roles), "perms": new_perms}),
            category="admin", ip=m.client_ip(request),
        )
    con.commit()
    flash(request, f"Updated roles & sub-roles for {target['name']}.")
    return go("/owner")


# ------------------------------------------------------------------ MOH 204B / IDSR & SHA Claims Report
def _moh_sha_data(con: sqlite3.Connection, from_date: str, to_date: str) -> dict:
    att = con.execute(
        """SELECT
             COUNT(*) AS total_visits,
             COALESCE(SUM(CASE WHEN visit_type='new' THEN 1 ELSE 0 END), 0) AS new_visits,
             COALESCE(SUM(CASE WHEN visit_type='revisit' THEN 1 ELSE 0 END), 0) AS revisits,
             COALESCE(SUM(CASE WHEN payer='sha' THEN 1 ELSE 0 END), 0) AS sha_visits,
             COALESCE(SUM(CASE WHEN payer='cash' THEN 1 ELSE 0 END), 0) AS cash_visits,
             COALESCE(SUM(CASE WHEN outcome='treated' THEN 1 ELSE 0 END), 0) AS treated,
             COALESCE(SUM(CASE WHEN outcome='admitted' THEN 1 ELSE 0 END), 0) AS admitted,
             COALESCE(SUM(CASE WHEN outcome='referred_out' THEN 1 ELSE 0 END), 0) AS referred_out
           FROM visits WHERE visit_date >= ? AND visit_date <= ?""",
        (from_date, to_date),
    ).fetchone()

    dx_rows = con.execute(
        """SELECT d.name, d.icd11_code, d.icd10_code, d.code, d.is_notifiable, COUNT(*) AS cases
           FROM consultation_diagnoses cd
           JOIN diagnoses d ON d.id = cd.diagnosis_id
           JOIN consultations c ON c.id = cd.consultation_id
           JOIN visits v ON v.id = c.visit_id
           WHERE v.visit_date >= ? AND v.visit_date <= ?
           GROUP BY d.id
           ORDER BY d.is_notifiable DESC, cases DESC, d.name""",
        (from_date, to_date),
    ).fetchall()

    cash_total = con.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM receipts WHERE status='valid' AND date(paid_at) >= ? AND date(paid_at) <= ?",
        (from_date, to_date),
    ).fetchone()[0]

    sha_claims = con.execute(
        """SELECT b.id AS bill_id, b.total, b.status, v.visit_date, v.sha_case_code, v.sha_preauth_code,
                  p.opd_no, p.full_name, p.sha_number
           FROM bills b
           JOIN visits v ON v.id = b.visit_id
           JOIN patients p ON p.id = v.patient_id
           WHERE b.payer='sha' AND v.visit_date >= ? AND v.visit_date <= ?
           ORDER BY v.visit_date DESC, b.id DESC""",
        (from_date, to_date),
    ).fetchall()

    sha_sum = sum(float(c["total"] or 0) for c in sha_claims)
    idsr_cases = sum(int(d["cases"]) for d in dx_rows if d["is_notifiable"])

    ipd_admissions = con.execute(
        "SELECT COUNT(*) FROM admissions WHERE date(admitted_at) >= ? AND date(admitted_at) <= ?",
        (from_date, to_date),
    ).fetchone()[0]
    ipd_discharges = con.execute(
        "SELECT COUNT(*) FROM admissions WHERE status='discharged' AND date(discharged_at) >= ? AND date(discharged_at) <= ?",
        (from_date, to_date),
    ).fetchone()[0]
    img_reported = con.execute(
        "SELECT COUNT(*) FROM imaging_requests WHERE status='reported' AND date(requested_at) >= ? AND date(requested_at) <= ?",
        (from_date, to_date),
    ).fetchone()[0]

    return {
        "att": att,
        "dx_rows": dx_rows,
        "cash_total": float(cash_total or 0),
        "sha_claims": sha_claims,
        "sha_sum": sha_sum,
        "idsr_cases": idsr_cases,
        "ipd_admissions": int(ipd_admissions or 0),
        "ipd_discharges": int(ipd_discharges or 0),
        "img_reported": int(img_reported or 0),
    }


@router.get("/reports/moh-sha", response_class=HTMLResponse)
def moh_sha_report(
    request: Request,
    from_date: str = "",
    to_date: str = "",
    user=Depends(require("finance", "owner", "incharge", "doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    today = s4b._today_str(con)
    if not s2.valid_date(from_date):
        from_date = f"{today[:7]}-01"
    if not s2.valid_date(to_date):
        to_date = today
    data = _moh_sha_data(con, from_date, to_date)
    return render(
        request, "moh_sha_report.html", user,
        from_date=from_date, to_date=to_date, **data,
    )


@router.get("/reports/moh-sha/export.csv")
def moh_sha_export_csv(
    request: Request,
    from_date: str = "",
    to_date: str = "",
    user=Depends(require("finance", "owner", "incharge", "doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    today = s4b._today_str(con)
    if not s2.valid_date(from_date):
        from_date = f"{today[:7]}-01"
    if not s2.valid_date(to_date):
        to_date = today
    data = _moh_sha_data(con, from_date, to_date)

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["MOH 204B & SHA Summary Report", f"{from_date} to {to_date}"])
    w.writerow(["Metric", "Count / Value"])
    att = data["att"]
    w.writerow(["Total Visits", att["total_visits"]])
    w.writerow(["New Visits", att["new_visits"]])
    w.writerow(["Revisits", att["revisits"]])
    w.writerow(["SHA Visits", att["sha_visits"]])
    w.writerow(["Cash Visits", att["cash_visits"]])
    w.writerow(["IDSR Notifiable Cases", data["idsr_cases"]])
    w.writerow(["Inpatient Admissions", data["ipd_admissions"]])
    w.writerow(["Inpatient Discharges", data["ipd_discharges"]])
    w.writerow(["Imaging Studies Reported", data["img_reported"]])
    w.writerow(["Valid Cash/M-Pesa Collected", f"{data['cash_total']:.2f}"])
    w.writerow(["SHA Billed Total", f"{data['sha_sum']:.2f}"])
    w.writerow([])
    w.writerow(["MOH 204B Diagnoses", "ICD-11", "ICD-10", "IDSR Notifiable", "Cases"])
    for d in data["dx_rows"]:
        w.writerow([
            _csv_safe(d["name"]),
            _csv_safe(d["icd11_code"] or d["code"] or ""),
            _csv_safe(d["icd10_code"] or ""),
            "YES" if d["is_notifiable"] else "NO",
            d["cases"],
        ])
    w.writerow([])
    w.writerow(["SHA Claims", "Visit Date", "OPD No", "Patient", "SHA No", "Case Code", "Status", "Total"])
    for c in data["sha_claims"]:
        w.writerow([
            c["bill_id"],
            c["visit_date"],
            _csv_safe(c["opd_no"]),
            _csv_safe(c["full_name"]),
            _csv_safe(c["sha_number"] or ""),
            _csv_safe(c["sha_case_code"] or ""),
            c["status"],
            f"{float(c['total'] or 0):.2f}",
        ])
    audit(con, user["id"], "export_moh_sha_csv", "reports", None, new=f"{from_date}..{to_date}", category="data_export", ip=m.client_ip(request))
    con.commit()
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="moh_sha_{from_date}_{to_date}.csv"'},
    )


# ------------------------------------------------------------------ Templates & Wiring
TEMPLATES4D: Dict[str, str] = {
"incharge_hub.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3">
  <div><h2 class="text-2xl font-black">In-Charge &amp; Approver Workspace</h2>
    <p class="text-sm text-slate-500">Review and approve department store requisitions, supplier LPOs, Pharmacy counter purchases, or submit a clinical/store request.</p></div>
  <div class="flex gap-2">
    <a href="/store/requisitions" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold">All Requisitions</a>
    {% if 'owner' in user.roles %}<a href="/owner" class="px-4 py-2 bg-emerald-600 text-white rounded-xl text-sm font-bold">Owner Dashboard</a>{% endif %}
  </div>
</div>

<div class="grid grid-cols-3 gap-4 mb-6">
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">Requisitions Awaiting Approval</div><div class="text-2xl font-black text-amber-700 tabular-nums mt-1">{{ pending_reqs | length }}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">LPOs Awaiting Approval</div><div class="text-2xl font-black text-indigo-700 tabular-nums mt-1">{{ pending_lpos | length }}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">Pharmacy Batches to Verify</div><div class="text-2xl font-black text-emerald-700 tabular-nums mt-1">{{ pending_pharm | length }}</div></div>
</div>

<div class="bg-white rounded-2xl shadow border p-5 mb-6">
  <h3 class="font-black text-lg mb-3">1. Pending Department Requisitions ({{ pending_reqs | length }})</h3>
  {% if not can_app_req %}
  <p class="text-xs text-slate-500">Your current sub-roles do not include <b>Approve Department Requisitions</b> (view-only).</p>
  {% endif %}
  <div class="space-y-3 mt-2">
    {% for r in pending_reqs %}
    <div class="border rounded-xl p-4 bg-slate-50">
      <div class="flex flex-wrap justify-between items-center gap-2 mb-2">
        <div>
          <span class="font-mono text-xs font-bold bg-white border px-2 py-0.5 rounded">{{ r.req_no }}</span>
          <b class="ml-2 uppercase text-sm">{{ r.department }}</b>
          <span class="text-xs text-slate-500 ml-2">{{ r.transaction_date }} &middot; Requested by {{ r.req_by_name or '-' }}</span>
          {% if r.note %}<span class="text-xs text-slate-600 ml-2 italic">({{ r.note }})</span>{% endif %}
        </div>
        <span class="text-xs font-bold uppercase px-2.5 py-0.5 rounded bg-amber-100 text-amber-800">requested</span>
      </div>
      {% for l in req_lines[r.id] %}
      <div class="flex flex-wrap items-center justify-between gap-2 text-sm">
        <div><b>{{ l.item_name }}</b> &middot; Requested: <b>{{ l.qty_requested }} {{ l.unit }}</b> <span class="text-xs text-slate-500">(Store balance: {{ l.store_stock }})</span></div>
        {% if can_app_req %}
        <div class="flex flex-wrap gap-2 items-center">
          <form method="POST" action="/store/requisitions/{{ r.id }}/approve" class="flex gap-2 items-center">
            <input name="approval_note" placeholder="Approval note" class="h-9 px-2 rounded border text-xs w-40 bg-white">
            <button class="px-4 h-9 bg-emerald-600 text-white font-bold text-xs rounded-lg">Approve for Store Issue</button>
          </form>
          <form method="POST" action="/store/requisitions/{{ r.id }}/reject"><button class="px-3 h-9 bg-red-100 text-red-700 font-bold text-xs rounded-lg">Reject</button></form>
        </div>
        {% endif %}
      </div>
      {% endfor %}
    </div>
    {% else %}<p class="text-sm text-slate-400">No pending department requisitions awaiting approval.</p>{% endfor %}
  </div>
</div>

{% if pending_lpos and can_app_lpo %}
<div class="bg-white rounded-2xl shadow border p-5 mb-6">
  <h3 class="font-black text-lg mb-3">2. Supplier Purchase Orders (LPOs) Awaiting Approval ({{ pending_lpos | length }})</h3>
  <div class="space-y-3">
    {% for p in pending_lpos %}
    <div class="border rounded-xl p-4 bg-slate-50">
      <div class="flex flex-wrap justify-between items-center gap-2 mb-2">
        <div><span class="font-mono text-xs font-bold bg-white border px-2 py-0.5 rounded">DRAFT #{{ p.id }}</span> <b class="ml-2">{{ p.supplier_name }}</b> <span class="text-xs text-slate-500 ml-2">Total {{ fac.currency_code }} {{ p.total_cost | money }} &middot; By {{ p.req_by_name or '-' }}</span></div>
        <div class="flex gap-2 items-center">
          {% if p.requested_by != user.id %}
          <form method="POST" action="/store/lpos/{{ p.id }}/approve"><button class="px-4 h-9 bg-emerald-600 text-white font-bold text-xs rounded-lg">Approve &amp; Issue LPO</button></form>
          {% else %}<span class="text-xs text-amber-700 font-semibold">Maker-Checker: drafted by you</span>{% endif %}
          <form method="POST" action="/store/lpos/{{ p.id }}/reject"><button class="px-3 h-9 bg-red-100 text-red-700 font-bold text-xs rounded-lg">Reject</button></form>
        </div>
      </div>
      {% for l in lpo_lines[p.id] %}<div class="text-xs text-slate-600">{{ l.item_name }}: {{ l.qty_ordered }} {{ l.unit }} @ {{ fac.currency_code }} {{ l.unit_cost | money }}</div>{% endfor %}
    </div>
    {% endfor %}
  </div>
</div>
{% endif %}

{% if pending_pharm and can_app_pharm %}
<div class="bg-amber-50 border border-amber-300 rounded-2xl p-5 mb-6">
  <h3 class="font-black text-lg text-amber-950 mb-3">3. Pending Pharmacy Counter Purchases ({{ pending_pharm | length }})</h3>
  <div class="space-y-2">
    {% for p in pending_pharm %}
    <form method="POST" action="/store/pharmacy-batch/{{ p.id }}/decide" class="bg-white rounded-xl border p-3 flex flex-wrap items-center gap-2 text-sm">
      <div class="flex-1 min-w-[14rem]">
        <b>{{ p.drug_name }} {{ p.strength or '' }}</b> &middot; Qty <b>{{ p.qty_received }}</b> {{ p.unit }} ({{ p.source }})
        <div class="text-xs text-slate-500">{{ p.transaction_date }} &middot; Cost {{ fac.currency_code }} {{ p.unit_cost | money }} &middot; Supplier: {{ p.donor_or_supplier or '-' }} &middot; By {{ p.who or 'Staff' }}</div>
      </div>
      <input name="approval_note" placeholder="Verification note" class="h-9 px-3 rounded-lg border text-xs w-40">
      <button name="decision" value="approved" class="px-4 h-9 bg-emerald-600 text-white font-bold text-xs rounded-lg">Approve</button>
      <button name="decision" value="rejected" class="px-4 h-9 bg-red-600 text-white font-bold text-xs rounded-lg">Reject</button>
    </form>
    {% endfor %}
  </div>
</div>
{% endif %}

<form method="POST" action="/store/requisitions/new" class="bg-white rounded-2xl shadow border p-5 mb-6 space-y-3">
  <h3 class="font-black text-lg">Request Supplies From Main Store</h3>
  <div class="grid md:grid-cols-5 gap-3">
    <div><label class="block text-xs font-bold mb-1">Department*</label>
      <select name="department" id="ic-dept" onchange="filterIcItems()" class="w-full h-11 px-2 rounded-xl border">{% for k, lbl in departments %}<option value="{{ k }}">{{ lbl }}</option>{% endfor %}</select></div>
    <div class="md:col-span-2"><label class="block text-xs font-bold mb-1">Store Item*</label>
      <select name="item_id" id="ic-item" class="w-full h-11 px-2 rounded-xl border">{% for i in items %}<option value="{{ i.id }}" data-cat="{{ i.category }}">[{{ i.category }}] {{ i.name }} (In store: {{ i.stock }} {{ i.unit }})</option>{% endfor %}</select></div>
    <div><label class="block text-xs font-bold mb-1">Qty Requested*</label>
      <input type="number" name="qty_requested" min="1" required class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Date</label>
      <input type="date" name="transaction_date" value="{{ today }}" class="w-full h-11 px-3 rounded-xl border"></div>
  </div>
  <div class="flex flex-wrap gap-3">
    <input name="note" placeholder="Clinical/ward justification" class="flex-1 h-11 px-3 rounded-xl border">
    <button class="px-6 h-11 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Submit Request</button>
  </div>
</form>
<script>
var _icCats = {{ dept_categories | tojson }};
function filterIcItems(){
  var deptEl = document.getElementById('ic-dept');
  var itemEl = document.getElementById('ic-item');
  if(!deptEl || !itemEl) return;
  var allowed = _icCats[deptEl.value] || [];
  var firstVis = null;
  Array.from(itemEl.options).forEach(function(opt){
    var ok = allowed.indexOf(opt.getAttribute('data-cat')) > -1;
    opt.hidden = !ok; opt.disabled = !ok;
    if(ok && !firstVis) firstVis = opt;
  });
  if(itemEl.selectedOptions.length && itemEl.selectedOptions[0].disabled && firstVis) firstVis.selected = true;
}
filterIcItems();
</script>

{% if approved_reqs %}
<div class="bg-white rounded-2xl border p-5">
  <h3 class="font-black mb-2">Approved &amp; Awaiting Storekeeper Issue ({{ approved_reqs | length }})</h3>
  <div class="divide-y text-xs">
    {% for r in approved_reqs %}
    <div class="py-2 flex justify-between items-center">
      <span><b class="font-mono">{{ r.req_no }}</b> &middot; {{ r.department | upper }} &middot; {% for l in req_lines[r.id] %}{{ l.item_name }} ({{ l.qty_requested }} {{ l.unit }}){% endfor %}</span>
      <span class="text-indigo-700 font-bold">Approved by {{ r.app_by_name or '-' }}</span>
    </div>
    {% endfor %}
  </div>
</div>
{% endif %}
{% endblock %}""",

"owner_dashboard.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3">
  <div><h2 class="text-2xl font-black">Owner Executive Dashboard</h2>
    <p class="text-sm text-slate-500">Live clinic snapshot for <b>{{ today }}</b>, stock valuation, pending approvals, and In-Charge / Approver delegation.</p></div>
  <div class="flex flex-wrap gap-2">
    <a href="/admin/updates" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold font-mono">v{{ hms_version }} &middot; Updates</a>
    <a href="/incharge" class="px-4 py-2 bg-amber-50 border border-amber-300 text-amber-900 rounded-xl text-sm font-bold">Approvals ({{ kpis.pending_approvals }})</a>
    <a href="/reports/moh-sha" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold">MOH 204B &amp; SHA Reports</a>
    {% if 'store' in enabled %}<a href="/store" class="px-4 py-2 bg-emerald-600 text-white rounded-xl text-sm font-bold">Main Store</a>{% endif %}
  </div>
</div>

<div class="grid grid-cols-2 lg:grid-cols-4 gap-4 mb-6">
  <div class="bg-white rounded-2xl border p-4 shadow-sm">
    <p class="text-xs uppercase text-slate-500 font-bold">Today's Collections</p>
    <p class="text-2xl font-black text-emerald-700 tabular-nums mt-1">{{ fac.currency_code }} {{ kpis.collections_today | money }}</p>
    <p class="text-xs text-slate-400 mt-1">{{ kpis.receipts_today }} valid receipt(s)</p>
  </div>
  <div class="bg-white rounded-2xl border p-4 shadow-sm">
    <p class="text-xs uppercase text-slate-500 font-bold">Today's Visits</p>
    <p class="text-2xl font-black tabular-nums mt-1">{{ kpis.visits_today }}</p>
    <p class="text-xs text-slate-400 mt-1">{{ kpis.sha_visits_today }} SHA &middot; {{ kpis.visits_today - kpis.sha_visits_today }} Cash</p>
  </div>
  <div class="bg-white rounded-2xl border p-4 shadow-sm">
    <p class="text-xs uppercase text-slate-500 font-bold">SHA Claims Pending</p>
    <p class="text-2xl font-black text-purple-700 tabular-nums mt-1">{{ fac.currency_code }} {{ kpis.sha_pending_total | money }}</p>
    <p class="text-xs text-slate-400 mt-1">{{ kpis.sha_pending_n }} claim(s) &middot; Unpaid owing: {{ fac.currency_code }} {{ kpis.unpaid_due | money }}</p>
  </div>
  <div class="bg-white rounded-2xl border p-4 shadow-sm">
    <p class="text-xs uppercase text-slate-500 font-bold">Inventory Valuation</p>
    <p class="text-2xl font-black text-blue-700 tabular-nums mt-1">{{ fac.currency_code }} {{ (kpis.store_val + kpis.pharm_val) | money }}</p>
    <p class="text-xs text-slate-400 mt-1">Store: {{ kpis.store_val | money }} &middot; Pharmacy: {{ kpis.pharm_val | money }}</p>
  </div>
</div>

{% if 'inpatient' in enabled or 'imaging' in enabled %}
<div class="grid grid-cols-1 md:grid-cols-2 gap-4 mb-6">
  {% if 'inpatient' in enabled %}
  <div class="bg-white rounded-2xl border p-4 shadow-sm flex justify-between items-center">
    <div>
      <p class="text-xs uppercase text-slate-500 font-bold">Ward Bed Occupancy</p>
      <p class="text-2xl font-black tabular-nums mt-1">{{ kpis.occ_beds }} / {{ kpis.total_beds }} beds</p>
      <p class="text-xs text-slate-400 mt-0.5">{{ kpis.ward_intake }} awaiting bed assignment</p>
    </div>
    <a href="/wards" class="px-3 py-2 bg-slate-100 rounded-xl text-xs font-bold">Open Wards &rarr;</a>
  </div>
  {% endif %}
  {% if 'imaging' in enabled %}
  <div class="bg-white rounded-2xl border p-4 shadow-sm flex justify-between items-center">
    <div>
      <p class="text-xs uppercase text-slate-500 font-bold">Radiology &amp; Imaging</p>
      <p class="text-2xl font-black tabular-nums mt-1">{{ kpis.img_today }} ordered today</p>
      <p class="text-xs text-slate-400 mt-0.5">{{ kpis.img_pending }} pending / in progress</p>
    </div>
    <a href="/imaging" class="px-3 py-2 bg-slate-100 rounded-xl text-xs font-bold">Open Worklist &rarr;</a>
  </div>
  {% endif %}
</div>
{% endif %}

<div class="grid lg:grid-cols-3 gap-6 mb-6">
  <div class="bg-white rounded-2xl border p-5">
    <h3 class="font-black mb-3">Collections Breakdown ({{ today }})</h3>
    {% for mth in by_method %}
    <div class="flex justify-between py-2 border-b last:border-0 text-sm">
      <span class="uppercase font-bold text-slate-600">{{ mth.method }} ({{ mth.n }})</span>
      <span class="font-black tabular-nums">{{ fac.currency_code }} {{ mth.total | money }}</span>
    </div>
    {% else %}<p class="text-sm text-slate-400">No valid receipts recorded today.</p>{% endfor %}
    <div class="mt-4 pt-3 border-t text-xs text-slate-500 space-y-1">
      <div>Pending Requisitions: <b>{{ kpis.pend_req }}</b></div>
      <div>Pending LPOs: <b>{{ kpis.pend_lpo }}</b></div>
      <div>Pending Pharmacy Counter Batches: <b>{{ kpis.pend_pharm }}</b></div>
    </div>
  </div>

  <div class="lg:col-span-2 bg-white rounded-2xl border p-5 overflow-x-auto">
    <div class="flex flex-wrap justify-between items-center gap-2 mb-2">
      <div>
        <h3 class="font-black">Delegate In-Charge &amp; Granular Sub-Roles</h3>
        <p class="text-xs text-slate-500">Assign rotating daily In-Charge / Approver authority or specific sub-roles (e.g. Night Pharmacy In-Charge, LPO Approval) with shift scope.</p>
      </div>
      <a href="/admin/roster" class="px-3 py-1.5 bg-slate-100 rounded-lg text-xs font-bold">Manage Duty Roster &rarr;</a>
    </div>
    <table class="w-full text-xs">
      <thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-2">Staff Member</th><th>Current Roles &amp; Sub-Roles</th><th>Delegate Authority</th></tr></thead>
      <tbody>
        {% for s in staff %}
        <tr class="border-b last:border-0 align-top">
          <td class="p-2 font-semibold whitespace-nowrap">{{ s.name }}<div class="font-mono text-[10px] text-slate-400">{{ s.username }} &middot; {{ labels.get(s.role, s.role) }}</div></td>
          <td class="p-2">
            <div class="flex flex-wrap gap-1 mb-1">{% for r in s.roles %}<span class="inline-block px-1.5 py-0.5 rounded bg-slate-100 font-semibold">{{ labels.get(r, r) }}</span>{% endfor %}</div>
            {% if s.permissions %}
            <div class="flex flex-wrap gap-1">{% for pk, psc in s.permissions %}<span class="inline-block px-1.5 py-0.5 rounded bg-emerald-50 border border-emerald-200 text-emerald-800 text-[10px]">{{ perm_labels.get(pk, pk) }} ({{ psc }})</span>{% endfor %}</div>
            {% endif %}
          </td>
          <td class="p-2">
            {% set cur_p = [] %}{% for pk, _ in s.permissions %}{% set _ = cur_p.append(pk) %}{% endfor %}
            {% set cur_sc = s.permissions[0][1] if s.permissions else 'all' %}
            <form method="POST" action="/owner/staff/{{ s.id }}/roles" class="space-y-1.5">
              <div class="flex flex-wrap items-center gap-2.5">
                <label class="inline-flex items-center gap-1 font-semibold"><input type="checkbox" name="grant_incharge" value="1" {% if 'incharge' in s.roles %}checked{% endif %} class="w-3.5 h-3.5"> In-Charge</label>
                <label class="inline-flex items-center gap-1 font-semibold"><input type="checkbox" name="grant_approver" value="1" {% if 'approver' in s.roles %}checked{% endif %} class="w-3.5 h-3.5"> Approver</label>
                <select name="perm_scope" class="h-7 px-2 rounded border text-[11px] bg-white">
                  {% for sk, sl in shift_scopes %}<option value="{{ sk }}" {% if cur_sc == sk %}selected{% endif %}>{{ sl }}</option>{% endfor %}
                </select>
                <button class="px-3 py-1 bg-slate-800 text-white font-bold rounded-lg text-[11px]">Save</button>
              </div>
              <div class="flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-slate-600">
                {% for pk, pl in perm_options %}
                <label class="inline-flex items-center gap-1"><input type="checkbox" name="perms" value="{{ pk }}" {% if pk in cur_p %}checked{% endif %} class="w-3.5 h-3.5"> {{ pl.split('(')[0].strip() }}</label>
                {% endfor %}
              </div>
            </form>
          </td>
        </tr>
        {% else %}<tr><td colspan="3" class="p-4 text-center text-slate-400">No non-admin staff accounts found.</td></tr>{% endfor %}
      </tbody>
    </table>
  </div>
</div>

<div class="bg-white rounded-2xl border p-5 mb-6">
  <div class="flex flex-wrap justify-between items-center gap-2 mb-3">
    <h3 class="font-black">Today's Duty Roster ({{ today }})</h3>
    <div class="flex gap-2">
      <a href="/roster" class="px-3 py-1.5 bg-slate-100 rounded-lg text-xs font-bold">Full Schedule</a>
      <a href="/admin/roster" class="px-3 py-1.5 bg-emerald-600 text-white rounded-lg text-xs font-bold">Assign Shifts</a>
    </div>
  </div>
  {% if today_roster %}
  <div class="grid sm:grid-cols-2 lg:grid-cols-4 gap-3 text-xs">
    {% for r in today_roster %}
    <div class="p-3 rounded-xl border bg-slate-50">
      <div class="flex justify-between items-center mb-1">
        <span class="uppercase font-black text-[10px] px-1.5 py-0.5 rounded bg-blue-100 text-blue-800">{{ r.shift_type }}</span>
        {% if r.is_incharge %}<span class="text-[10px] font-bold px-1.5 py-0.5 rounded bg-amber-100 text-amber-800">IN-CHARGE</span>{% endif %}
      </div>
      <div class="font-bold text-slate-800">{{ r.staff_name }}</div>
      <div class="text-slate-500">{{ r.department }} &middot; {{ labels.get(r.primary_role, r.primary_role) }}</div>
    </div>
    {% endfor %}
  </div>
  {% else %}<p class="text-xs text-slate-400">No roster shifts assigned for today yet.</p>{% endif %}
</div>
{% endblock %}""",

"moh_sha_report.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3 print:hidden">
  <div><h2 class="text-2xl font-black">MOH 204B Attendance, IDSR &amp; SHA Claims Report</h2>
    <p class="text-sm text-slate-500">Outpatient morbidity summary, notifiable IDSR conditions, cash collections, and SHA billing breakdown.</p></div>
  <div class="flex gap-2">
    <a href="/reports/moh-sha/export.csv?from_date={{ from_date }}&amp;to_date={{ to_date }}" class="px-4 py-2 bg-emerald-600 text-white rounded-xl text-sm font-bold">Download CSV</a>
    <button type="button" onclick="window.print()" class="px-4 py-2 bg-slate-800 text-white rounded-xl text-sm font-bold">Print</button>
  </div>
</div>

<form method="GET" class="bg-white rounded-2xl border p-4 mb-6 flex flex-wrap gap-3 items-end print:hidden">
  <div><label class="block text-xs font-bold mb-1">From Date</label><input type="date" name="from_date" value="{{ from_date }}" class="h-10 px-3 rounded-lg border"></div>
  <div><label class="block text-xs font-bold mb-1">To Date</label><input type="date" name="to_date" value="{{ to_date }}" class="h-10 px-3 rounded-lg border"></div>
  <button class="px-5 h-10 bg-slate-800 text-white font-bold rounded-lg">Run Report</button>
</form>

<div class="grid grid-cols-2 lg:grid-cols-5 gap-4 mb-6">
  <div class="bg-white rounded-2xl border p-4"><p class="text-xs uppercase text-slate-500 font-bold">Total Visits</p><p class="text-2xl font-black tabular-nums">{{ att.total_visits }}</p><p class="text-xs text-slate-400">New {{ att.new_visits }} &middot; Revisit {{ att.revisits }}</p></div>
  <div class="bg-white rounded-2xl border p-4"><p class="text-xs uppercase text-slate-500 font-bold">Payer Split</p><p class="text-2xl font-black text-purple-700 tabular-nums">{{ att.sha_visits }} SHA</p><p class="text-xs text-slate-400">{{ att.cash_visits }} Cash &middot; {{ att.referred_out }} Referred</p></div>
  <div class="bg-white rounded-2xl border p-4"><p class="text-xs uppercase text-slate-500 font-bold">Inpatient &amp; Imaging</p><p class="text-2xl font-black tabular-nums">{{ ipd_admissions }} Adm / {{ ipd_discharges }} Dis</p><p class="text-xs text-slate-400">{{ img_reported }} imaging reported</p></div>
  <div class="bg-white rounded-2xl border p-4"><p class="text-xs uppercase text-slate-500 font-bold">Cash / M-Pesa Collected</p><p class="text-2xl font-black text-emerald-700 tabular-nums">{{ fac.currency_code }} {{ cash_total | money }}</p><p class="text-xs text-slate-400">Valid receipts in range</p></div>
  <div class="bg-white rounded-2xl border p-4"><p class="text-xs uppercase text-slate-500 font-bold">SHA Billed Total</p><p class="text-2xl font-black text-blue-700 tabular-nums">{{ fac.currency_code }} {{ sha_sum | money }}</p><p class="text-xs text-slate-400">{{ sha_claims | length }} claim(s) &middot; {{ idsr_cases }} IDSR cases</p></div>
</div>

<div class="grid lg:grid-cols-2 gap-6">
  <div class="bg-white rounded-2xl border p-5 overflow-x-auto">
    <h3 class="font-black mb-3">MOH 204B Diagnoses &amp; IDSR Morbidity</h3>
    <table class="w-full text-xs">
      <thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-2">Diagnosis</th><th>ICD-11</th><th>ICD-10</th><th>IDSR</th><th class="text-right">Cases</th></tr></thead>
      <tbody>
        {% for d in dx_rows %}
        <tr class="border-b last:border-0">
          <td class="p-2 font-semibold">{{ d.name }}</td>
          <td class="font-mono">{{ d.icd11_code or d.code or '-' }}</td>
          <td class="font-mono">{{ d.icd10_code or '-' }}</td>
          <td>{% if d.is_notifiable %}<span class="text-[10px] font-bold px-1.5 py-0.5 rounded bg-red-100 text-red-700">NOTIFIABLE</span>{% else %}-{% endif %}</td>
          <td class="text-right font-black tabular-nums">{{ d.cases }}</td>
        </tr>
        {% else %}<tr><td colspan="5" class="p-4 text-center text-slate-400">No coded diagnoses in selected date range.</td></tr>{% endfor %}
      </tbody>
    </table>
  </div>

  <div class="bg-white rounded-2xl border p-5 overflow-x-auto">
    <h3 class="font-black mb-3">SHA Claims Detail</h3>
    <table class="w-full text-xs">
      <thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-2">Date</th><th>Patient</th><th>SHA No.</th><th>Status</th><th class="text-right">Amount</th></tr></thead>
      <tbody>
        {% for c in sha_claims %}
        <tr class="border-b last:border-0">
          <td class="p-2 font-mono">{{ c.visit_date }}</td>
          <td><b>{{ c.full_name }}</b> <span class="text-slate-400">{{ c.opd_no }}</span></td>
          <td class="font-mono">{{ c.sha_number or '-' }}</td>
          <td><span class="px-1.5 py-0.5 rounded bg-purple-100 text-purple-800 font-bold uppercase">{{ c.status }}</span></td>
          <td class="text-right font-black tabular-nums">{{ fac.currency_code }} {{ c.total | money }}</td>
        </tr>
        {% else %}<tr><td colspan="5" class="p-4 text-center text-slate-400">No SHA claims in selected date range.</td></tr>{% endfor %}
      </tbody>
    </table>
  </div>
</div>
{% endblock %}""",
}

m.NAV.extend([
    ("incharge", "/incharge", "In-Charge"),
    ("approver", "/incharge", "In-Charge"),
    ("owner", "/incharge", "In-Charge"),
    ("owner", "/owner", "Owner KPIs"),
    ("finance", "/reports/moh-sha", "MOH / SHA reports"),
    ("owner", "/reports/moh-sha", "MOH / SHA reports"),
    ("incharge", "/reports/moh-sha", "MOH / SHA reports"),
    ("doctor", "/reports/moh-sha", "MOH / SHA reports"),
])
