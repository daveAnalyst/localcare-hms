"""
Slice 4a + Compliance & Integrations:
- Multi-role staff accounts (one login, multiple roles, regulatory reg_no), password policy & forced change
- Modules status & commercial tier/planned module visibility (inpatient, imaging)
- DHA Compliance Center (/admin/compliance): tamper-evident audit verification, Store-and-Forward Outbox
  queue, Kenya Core FHIR R4 bundle exporter, encrypted .hmsbak backup create/verify/download, DHA Sandbox tests
- Hybrid /api/v1 Integration Bridge management (/admin/integrations): API tokens & HMAC webhooks
Loaded by main.py after slice3.py.
"""
import json
import os
import re
import secrets
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

import core_db as cdb
import crypto_utils as cu
import dha_sync as ds

m = sys.modules.get("main") or sys.modules["__main__"]
get_db, require, render, go, flash, audit = m.get_db, m.require, m.render, m.go, m.flash, m.audit
NOW = m.NOW
router = APIRouter()

ROLE_LABELS = {
    "reception": "Reception",
    "finance": "Finance",
    "nurse": "Nurse",
    "doctor": "Doctor",
    "lab": "Lab",
    "radiographer": "Radiographer",
    "pharmacy": "Pharmacy",
    "storekeeper": "Storekeeper",
    "incharge": "In-charge",
    "approver": "Approver",
    "owner": "Owner",
    "admin": "Admin",
}
WEAK_PASSWORDS = cu.WEAK_PASSWORDS
password_problem = cu.password_problem
MODULE_INFO = {
    "clinical": ("Patient care", "Reception, triage, doctor, nurse procedures, observation, home care outreach", "Core clinical workflow"),
    "lab": ("Laboratory", "Test requests, LOINC mapping, results", "Can run with clinical or standalone"),
    "imaging": ("Radiology & Imaging", "X-Ray / Ultrasound / CT worklist, structured reports, critical alerts, FHIR DiagnosticReport", "Can run with clinical or standalone"),
    "pharmacy": ("Pharmacy", "Prescriptions, dispensing, walk-in / external Rx, FEFO stock", "Works with clinical or standalone via /api/v1"),
    "billing": ("Billing", "Bills, non-destructive voidable receipts, eTIMS hook, prices", "Switch to external mode when another system bills"),
    "sha": ("SHA", "Eligibility check, pre-auth, case codes, FHIR Claim bundle", "Requires SHA / DHA sync"),
    "store": ("Store", "Bulk stock, requisitions, purchase orders, equipment register", "Stands alone (Phase B slice 4b)"),
    "inpatient": ("Inpatient & Wards", "Admissions, bed management, ward rounds, nursing MAR, bed billing, discharge summaries", "Requires Clinical module"),
    "maternity": ("Maternity, ANC & Immunisation", "ANC booking, live Partograph SVG, Delivery/APGAR register, PNC & MOH 510 KEPI vaccines", "Works with Clinical or standalone MCH"),
    "theatre": ("Operating Theatre", "Room booking, WHO 3-stage Surgical Safety Checklist, Intra-op vitals, Store consumables & billing", "Works with Clinical / Inpatient / Store"),
}


def assignable_roles():
    """Roles whose module is switched on at this hospital (incharge/approver enabled for store or pharmacy)."""
    out = []
    for r, label in ROLE_LABELS.items():
        if r in ("incharge", "approver"):
            if "store" in m.ENABLED or "pharmacy" in m.ENABLED:
                out.append((r, label))
        elif m.ROLE_MODULE.get(r) is None or m.ROLE_MODULE[r] in m.ENABLED:
            out.append((r, label))
    return out


def staff_rows(con: sqlite3.Connection):
    out = []
    for r in con.execute(
        "SELECT id, name, username, role, shift, reg_no, active, must_change_password, last_password_change"
        " FROM users ORDER BY active DESC, name"
    ).fetchall():
        roles = [x["role"] for x in con.execute("SELECT role FROM user_roles WHERE user_id=? ORDER BY role", (r["id"],))]
        perms = [
            (pr["perm_key"], pr["shift_scope"])
            for pr in con.execute(
                "SELECT perm_key, shift_scope FROM user_permissions WHERE user_id=? ORDER BY perm_key",
                (r["id"],),
            ).fetchall()
        ]
        last = con.execute("SELECT MAX(at) FROM login_log WHERE user_id=? AND action='login'", (r["id"],)).fetchone()[0]
        d = dict(r)
        d["roles"] = roles or [r["role"]]
        d["permissions"] = perms
        d["last_login"] = last
        out.append(d)
    return out


def other_active_admins(con: sqlite3.Connection, uid: int) -> int:
    return con.execute(
        """SELECT COUNT(*) FROM users u JOIN user_roles r ON r.user_id = u.id
           WHERE u.active=1 AND r.role='admin' AND u.id != ?""",
        (uid,),
    ).fetchone()[0]


def clean_roles(primary: str, extra: List[str]):
    allowed = dict(assignable_roles())
    roles = {primary, *extra}
    return roles if primary in allowed and roles <= set(allowed) else None


def _backup_dir() -> str:
    d = os.environ.get("HMS_BACKUP_DIR", "").strip()
    if d:
        return os.path.abspath(d)
    return os.path.join(m.HERE, "backups")


def _list_backups() -> List[dict]:
    bdir = _backup_dir()
    if not os.path.isdir(bdir):
        return []
    out = []
    for name in sorted(os.listdir(bdir), reverse=True):
        if name.endswith(".hmsbak"):
            p = os.path.join(bdir, name)
            st = os.stat(p)
            out.append({"name": name, "size_kb": round(st.st_size / 1024, 1)})
    return out[:20]


# ------------------------------------------------------------------ Admin Control Hub
@router.get("/admin", response_class=HTMLResponse)
def admin_hub(request: Request, user=Depends(require("admin")), con: sqlite3.Connection = Depends(get_db)):
    fac = m.get_facility_settings(con)
    today = con.execute(f"SELECT {m.TODAY}").fetchone()[0]
    active_staff = con.execute("SELECT COUNT(*) FROM users WHERE active=1").fetchone()[0]
    roster_today = con.execute("SELECT COUNT(*) FROM staff_roster WHERE roster_date=?", (today,)).fetchone()[0]
    chain_ok, audit_count, _ = cdb.verify_audit_chain(con)
    pending_outbox = con.execute("SELECT COUNT(*) FROM sync_outbox WHERE status IN ('pending','failed')").fetchone()[0]
    return render(
        request, "admin_hub.html", user,
        active_staff=active_staff,
        roster_today=roster_today,
        chain_ok=chain_ok,
        audit_count=audit_count,
        pending_outbox=pending_outbox,
        hms_version=cdb.HMS_VERSION,
        is_demo=(fac.get("is_demo") == "1"),
    )


# ------------------------------------------------------------------ Staff List & Add
@router.get("/admin/staff", response_class=HTMLResponse)
def staff_page(request: Request, user=Depends(require("admin")), con: sqlite3.Connection = Depends(get_db)):
    return render(
        request, "staff.html", user,
        staff=staff_rows(con),
        role_options=assignable_roles(),
        labels=ROLE_LABELS,
        perm_labels=dict(cdb.SUBROLE_PERMS),
    )


@router.post("/admin/staff/add")
def staff_add(
    request: Request,
    name: str = Form(...),
    username: str = Form(...),
    password: str = Form(...),
    primary_role: str = Form(...),
    extra_roles: List[str] = Form([]),
    shift: str = Form(""),
    reg_no: str = Form(""),
    user=Depends(require("admin")),
    con: sqlite3.Connection = Depends(get_db),
):
    username, name = username.strip().lower(), name.strip()
    roles = clean_roles(primary_role, extra_roles)
    problem = password_problem(password, username)
    if not name or not re.match(r"^[a-z0-9._-]{3,30}$", username) or roles is None or shift not in ("", "day", "night", "both"):
        flash(request, "Check the name, username (3 to 30 letters, numbers, dot, dash) and roles.", "err")
        return go("/admin/staff")
    if problem:
        flash(request, problem, "err")
        return go("/admin/staff")
    try:
        uid = con.execute(
            f"""INSERT INTO users(name, username, password_hash, role, shift, reg_no, must_change_password, active, last_password_change)
                VALUES (?,?,?,?,?,?,1,1,{NOW})""",
            (name[:80], username, m.hash_password(password), primary_role, shift or None, reg_no.strip()[:40] or None),
        ).lastrowid
    except sqlite3.IntegrityError:
        con.rollback()
        flash(request, "That username is already taken.", "err")
        return go("/admin/staff")
    for r in roles:
        con.execute("INSERT INTO user_roles(user_id, role) VALUES (?,?)", (uid, r))
    audit(con, user["id"], "add_staff", "users", uid,
          new=json.dumps({"username": username, "roles": sorted(roles)}),
          category="admin", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Account created for {name}. They must choose a new password when they first sign in.")
    return go("/admin/staff")


# ------------------------------------------------------------------ Edit One Person
def _load(con: sqlite3.Connection, uid: int):
    r = con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not r:
        raise HTTPException(status_code=404, detail="Staff member not found.")
    roles = [x["role"] for x in con.execute("SELECT role FROM user_roles WHERE user_id=?", (uid,))] or [r["role"]]
    return r, roles


def _load_perms(con: sqlite3.Connection, uid: int) -> Dict[str, str]:
    return {
        pr["perm_key"]: pr["shift_scope"]
        for pr in con.execute("SELECT perm_key, shift_scope FROM user_permissions WHERE user_id=?", (uid,)).fetchall()
    }


@router.get("/admin/staff/{uid}", response_class=HTMLResponse)
def staff_edit_page(request: Request, uid: int, user=Depends(require("admin")), con: sqlite3.Connection = Depends(get_db)):
    r, roles = _load(con, uid)
    return render(
        request, "staff_edit.html", user,
        p=r, roles_now=roles, role_options=assignable_roles(),
        perms_now=_load_perms(con, uid),
        perm_options=cdb.SUBROLE_PERMS,
        shift_scopes=cdb.SHIFT_SCOPES,
    )


@router.post("/admin/staff/{uid}/permissions")
async def staff_save_permissions(
    request: Request,
    uid: int,
    user=Depends(require("admin")),
    con: sqlite3.Connection = Depends(get_db),
):
    r, _ = _load(con, uid)
    form = await request.form()
    selected = [str(x) for x in form.getlist("perms")]
    valid_perms = dict(cdb.SUBROLE_PERMS)
    valid_scopes = dict(cdb.SHIFT_SCOPES)
    old_perms = _load_perms(con, uid)
    new_perms: Dict[str, str] = {}
    for pk in selected:
        if pk in valid_perms:
            sc = str(form.get(f"scope_{pk}") or "all")
            new_perms[pk] = sc if sc in valid_scopes else "all"

    con.execute("DELETE FROM user_permissions WHERE user_id=?", (uid,))
    for pk, sc in sorted(new_perms.items()):
        con.execute(
            "INSERT INTO user_permissions(user_id, perm_key, shift_scope, granted_by) VALUES (?,?,?,?)",
            (uid, pk, sc, user["id"]),
        )
    if old_perms != new_perms:
        audit(
            con, user["id"], "edit_staff_permissions", "user_permissions", uid,
            old=json.dumps(old_perms), new=json.dumps(new_perms),
            category="admin", ip=m.client_ip(request),
        )
    con.commit()
    flash(request, f"Updated sub-role permissions for {r['name']}.")
    return go(f"/admin/staff/{uid}")


@router.post("/admin/staff/{uid}/save")
def staff_save(
    request: Request,
    uid: int,
    name: str = Form(...),
    primary_role: str = Form(...),
    extra_roles: List[str] = Form([]),
    shift: str = Form(""),
    reg_no: str = Form(""),
    user=Depends(require("admin")),
    con: sqlite3.Connection = Depends(get_db),
):
    r, old_roles = _load(con, uid)
    roles = clean_roles(primary_role, extra_roles)
    if not name.strip() or roles is None or shift not in ("", "day", "night", "both"):
        flash(request, "Check the name and roles.", "err")
        return go(f"/admin/staff/{uid}")
    if "admin" in old_roles and "admin" not in roles and r["active"] and other_active_admins(con, uid) == 0:
        flash(request, "You cannot remove the last admin.", "err")
        return go(f"/admin/staff/{uid}")
    old = {"name": r["name"], "role": r["role"], "roles": sorted(old_roles), "shift": r["shift"], "reg_no": r["reg_no"]}
    new = {
        "name": name.strip()[:80],
        "role": primary_role,
        "roles": sorted(roles),
        "shift": shift or None,
        "reg_no": reg_no.strip()[:40] or None,
    }
    con.execute("UPDATE users SET name=?, role=?, shift=?, reg_no=? WHERE id=?",
                (new["name"], primary_role, new["shift"], new["reg_no"], uid))
    con.execute("DELETE FROM user_roles WHERE user_id=?", (uid,))
    for x in roles:
        con.execute("INSERT INTO user_roles(user_id, role) VALUES (?,?)", (uid, x))
    changed = [k for k in new if old[k] != new[k]]
    if changed:
        audit(con, user["id"], "edit_staff", "users", uid,
              old=json.dumps({k: old[k] for k in changed}),
              new=json.dumps({k: new[k] for k in changed}),
              category="admin", ip=m.client_ip(request))
    con.commit()
    flash(request, "Saved." if changed else "Nothing was changed.")
    return go("/admin/staff")


@router.post("/admin/staff/{uid}/active")
def staff_active(request: Request, uid: int, user=Depends(require("admin")), con: sqlite3.Connection = Depends(get_db)):
    """Deactivate or reactivate. Accounts are never deleted, so every old record keeps its author."""
    r, roles = _load(con, uid)
    if uid == user["id"]:
        flash(request, "You cannot deactivate your own account.", "err")
        return go("/admin/staff")
    if r["active"] and "admin" in roles and other_active_admins(con, uid) == 0:
        flash(request, "You cannot deactivate the last admin.", "err")
        return go("/admin/staff")
    new = 0 if r["active"] else 1
    con.execute("UPDATE users SET active=? WHERE id=?", (new, uid))
    audit(con, user["id"], "deactivate_staff" if not new else "reactivate_staff", "users", uid,
          old=r["active"], new=new, category="admin", ip=m.client_ip(request))
    con.commit()
    flash(request, f"{r['name']} is now {'active' if new else 'deactivated'}.")
    return go("/admin/staff")


@router.post("/admin/staff/{uid}/reset")
def staff_reset(
    request: Request,
    uid: int,
    new_password: str = Form(...),
    user=Depends(require("admin")),
    con: sqlite3.Connection = Depends(get_db),
):
    r, _ = _load(con, uid)
    problem = password_problem(new_password, r["username"])
    if problem:
        flash(request, problem, "err")
        return go(f"/admin/staff/{uid}")
    con.execute(
        f"UPDATE users SET password_hash=?, must_change_password=1, last_password_change={NOW} WHERE id=?",
        (m.hash_password(new_password), uid),
    )
    audit(con, user["id"], "reset_password", "users", uid, category="auth", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Temporary password set for {r['name']}. They must choose a new one at sign-in.")
    return go("/admin/staff")


# ------------------------------------------------------------------ Own Password
@router.get("/account/password", response_class=HTMLResponse)
def password_page(request: Request, user=Depends(require(allow_pw_change=True))):
    return render(request, "password.html", user, forced=bool(user["must_change_password"]))


@router.post("/account/password")
def password_save(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
    user=Depends(require(allow_pw_change=True)),
    con: sqlite3.Connection = Depends(get_db),
):
    row = con.execute("SELECT password_hash FROM users WHERE id=?", (user["id"],)).fetchone()
    problem = password_problem(new_password, user["username"])
    if not m.verify_password(current_password, row["password_hash"]):
        flash(request, "Your current password is not right.", "err")
    elif new_password != confirm_password:
        flash(request, "The two new passwords do not match.", "err")
    elif new_password == current_password:
        flash(request, "Choose a password different from the old one.", "err")
    elif problem:
        flash(request, problem, "err")
    else:
        con.execute(
            f"UPDATE users SET password_hash=?, must_change_password=0, last_password_change={NOW} WHERE id=?",
            (m.hash_password(new_password), user["id"]),
        )
        audit(con, user["id"], "change_own_password", "users", user["id"], category="auth", ip=m.client_ip(request))
        con.commit()
        flash(request, "Password changed.")
        return go(m.home_for_user(user["role"]))
    return go("/account/password")


# ------------------------------------------------------------------ Modules & Vendor License Switcher
def _can_switch_modules(request: Request, fac: dict) -> bool:
    return fac.get("is_demo") == "1" or bool(request.session.get("dev_unlocked"))


@router.get("/admin/modules", response_class=HTMLResponse)
def modules_page(request: Request, user=Depends(require("admin")), con: sqlite3.Connection = Depends(get_db)):
    fac = m.get_facility_settings(con)
    rows = [(k, v[0], v[1], v[2], k in m.ENABLED, False) for k, v in MODULE_INFO.items()]
    return render(
        request,
        "modules.html",
        user,
        rows=rows,
        presets=m.MODULE_PRESETS,
        can_switch=_can_switch_modules(request, fac),
        has_dev_key=bool(os.environ.get("HMS_DEV_KEY", "").strip()),
        is_demo=(fac.get("is_demo") == "1"),
    )


@router.post("/admin/modules/dev-unlock")
def modules_dev_unlock(
    request: Request,
    dev_key: str = Form(""),
    user=Depends(require("admin")),
    con: sqlite3.Connection = Depends(get_db),
):
    expected = os.environ.get("HMS_DEV_KEY", "").strip()
    if not expected:
        flash(request, "HMS_DEV_KEY is not configured on this server. Set it in environment to unlock vendor module switching.", "err")
        return go("/admin/modules")
    if not secrets.compare_digest(dev_key.strip(), expected):
        audit(con, user["id"], "dev_unlock_failed", "settings", None, category="auth", ip=m.client_ip(request))
        con.commit()
        flash(request, "Invalid developer license key.", "err")
        return go("/admin/modules")
    request.session["dev_unlocked"] = True
    audit(con, user["id"], "dev_unlock_modules", "settings", None, category="admin", ip=m.client_ip(request))
    con.commit()
    flash(request, "Developer module switcher unlocked for this session.")
    return go("/admin/modules")


@router.post("/admin/modules/preset")
def modules_apply_preset(
    request: Request,
    preset: str = Form(""),
    modules: List[str] = Form([]),
    user=Depends(require("admin")),
    con: sqlite3.Connection = Depends(get_db),
):
    fac = m.get_facility_settings(con)
    if not _can_switch_modules(request, fac):
        raise HTTPException(status_code=403, detail="Modules are locked to your facility license.")
    if preset in m.MODULE_PRESETS:
        chosen = list(m.MODULE_PRESETS[preset][1])
        label = m.MODULE_PRESETS[preset][0]
    else:
        chosen = [x for x in m.ALL_CORE_MODULES if x in set(modules)]
        label = "Custom Bundle"
    if not chosen:
        flash(request, "Select at least one active module.", "err")
        return go("/admin/modules")
    old_val = fac.get("licensed_modules") or ",".join(sorted(m.ENABLED))
    new_val = ",".join(chosen)
    con.execute(
        "INSERT INTO settings(key, value) VALUES ('licensed_modules', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (new_val,),
    )
    audit(con, user["id"], "set_licensed_modules", "settings", None, old=old_val, new=new_val, category="admin", ip=m.client_ip(request))
    con.commit()
    m.sync_enabled_modules(con)
    flash(request, f"Active modules switched to: {label} ({new_val}).")
    return go("/admin/modules")


# ------------------------------------------------------------------ DHA Compliance, FHIR R4 & Encrypted Backups
@router.get("/admin/compliance", response_class=HTMLResponse)
def compliance_page(request: Request, user=Depends(require("admin", "owner")), con: sqlite3.Connection = Depends(get_db)):
    chain_ok, audit_count, broken_id = cdb.verify_audit_chain(con)
    outbox_rows = con.execute(
        "SELECT id, target, entity_type, entity_id, fhir_resource_type, status, attempts, last_error, created_at, sent_at"
        " FROM sync_outbox ORDER BY id DESC LIMIT 30"
    ).fetchall()
    recent_visits = con.execute(
        """SELECT v.id, v.visit_date, v.payer, v.current_station, p.opd_no, p.full_name
           FROM visits v JOIN patients p ON p.id = v.patient_id ORDER BY v.id DESC LIMIT 20"""
    ).fetchall()
    has_env_key = bool(cu.get_field_key())
    sandbox_result = request.session.pop("sandbox_result", None)
    return render(
        request,
        "compliance.html",
        user,
        chain_ok=chain_ok,
        audit_count=audit_count,
        broken_id=broken_id,
        outbox=outbox_rows,
        recent_visits=recent_visits,
        backups=_list_backups(),
        has_env_key=has_env_key,
        has_sqlcipher=cdb.HAS_SQLCIPHER,
        has_crypto=cu.HAS_CRYPTOGRAPHY,
        sandbox_result=sandbox_result,
    )


@router.post("/admin/compliance/verify-audit")
def compliance_verify_audit(request: Request, user=Depends(require("admin", "owner")), con: sqlite3.Connection = Depends(get_db)):
    ok, count, broken_id = cdb.verify_audit_chain(con)
    if ok:
        flash(request, f"Audit log verified intact across all {count} entries.")
    else:
        flash(request, f"Audit integrity mismatch detected at entry #{broken_id}!", "err")
    return go("/admin/compliance")


@router.get("/admin/compliance/fhir/{visit_id}")
def compliance_fhir_export(
    visit_id: int,
    request: Request,
    user=Depends(require("doctor", "admin", "owner", "finance")),
    con: sqlite3.Connection = Depends(get_db),
):
    try:
        bundle = ds.build_fhir_bundle(con, visit_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Visit not found.")
    audit(con, user["id"], "export_fhir_r4", "visits", visit_id, category="data_export", ip=m.client_ip(request))
    con.commit()
    return Response(
        content=json.dumps(bundle, indent=2),
        media_type="application/fhir+json",
        headers={"Content-Disposition": f'attachment; filename="fhir_visit_{visit_id}.json"'},
    )


@router.post("/admin/compliance/backup")
def compliance_create_backup(
    request: Request,
    passphrase: str = Form(""),
    user=Depends(require("admin", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    key = passphrase.strip() or cu.get_field_key()
    if len(key) < 8:
        flash(request, "Provide a backup passphrase of at least 8 characters (or set HMS_FIELD_KEY in .env).", "err")
        return go("/admin/compliance")
    try:
        out_path = cu.create_encrypted_backup(m.DB_PATH, _backup_dir(), key, label="hms")
        audit(con, user["id"], "create_encrypted_backup", "backups", None,
              new=os.path.basename(out_path), category="admin", ip=m.client_ip(request))
        con.commit()
        flash(request, f"Encrypted backup created and verified: {os.path.basename(out_path)}")
    except Exception as exc:
        flash(request, f"Backup failed: {exc}", "err")
    return go("/admin/compliance")


@router.post("/admin/compliance/backup/verify")
def compliance_verify_backup(
    request: Request,
    filename: str = Form(...),
    passphrase: str = Form(""),
    user=Depends(require("admin", "owner")),
):
    key = passphrase.strip() or cu.get_field_key()
    if not key:
        flash(request, "Enter the backup passphrase to verify.", "err")
        return go("/admin/compliance")
    try:
        target = cu.safe_path_inside(_backup_dir(), filename)
        res = cu.verify_backup_file(target, key)
        flash(request, f"Verified {filename}: SQLite OK, {res['size_bytes']} bytes, SHA-256 {res['sha256'][:12]}...")
    except Exception as exc:
        flash(request, f"Backup verification failed: {exc}", "err")
    return go("/admin/compliance")


@router.get("/admin/compliance/backup/download/{filename}")
def compliance_download_backup(
    filename: str,
    user=Depends(require("admin", "owner")),
):
    try:
        target = cu.safe_path_inside(_backup_dir(), filename)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid filename.")
    if not os.path.isfile(target) or not filename.endswith(".hmsbak"):
        raise HTTPException(status_code=404, detail="Backup file not found.")
    return FileResponse(target, media_type="application/octet-stream", filename=os.path.basename(target))


@router.post("/admin/compliance/sandbox-test")
def compliance_sandbox_test(
    request: Request,
    user=Depends(require("admin", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    res = ds.test_sandbox_connection(con)
    request.session["sandbox_result"] = res
    flash(request, res["message"], "ok" if res["ok"] else "err")
    return go("/admin/compliance")


@router.post("/admin/compliance/sandbox-lookup")
def compliance_sandbox_lookup(
    request: Request,
    identifier: str = Form(...),
    user=Depends(require("admin", "owner", "finance")),
    con: sqlite3.Connection = Depends(get_db),
):
    if not identifier.strip():
        flash(request, "Enter a National ID or NUPI to look up.", "err")
        return go("/admin/compliance")
    res = ds.sandbox_lookup_patient(con, identifier.strip())
    request.session["sandbox_result"] = res
    flash(request, "Client Registry response received." if res["ok"] else res.get("message", "Lookup failed"),
          "ok" if res["ok"] else "err")
    return go("/admin/compliance")


# ------------------------------------------------------------------ Hybrid External API & Webhook Management
@router.get("/admin/integrations", response_class=HTMLResponse)
def integrations_page(request: Request, user=Depends(require("admin")), con: sqlite3.Connection = Depends(get_db)):
    clients = con.execute(
        "SELECT id, name, token_prefix, scopes, webhook_url, active, created_at FROM api_clients ORDER BY id DESC"
    ).fetchall()
    new_token = request.session.pop("new_api_token", None)
    return render(request, "integrations.html", user, clients=clients, new_token=new_token)


@router.post("/admin/integrations/add")
def integrations_add(
    request: Request,
    name: str = Form(...),
    scopes: str = Form("rx:write,billing:read,billing:clear"),
    webhook_url: str = Form(""),
    webhook_secret: str = Form(""),
    user=Depends(require("admin")),
    con: sqlite3.Connection = Depends(get_db),
):
    cname = name.strip()[:60]
    wurl = webhook_url.strip()
    if not cname:
        flash(request, "Client system name is required.", "err")
        return go("/admin/integrations")
    if wurl:
        ok_u, err_u = ds.validate_outbound_url(wurl, allow_lan=True)
        if not ok_u:
            flash(request, f"Invalid webhook URL: {err_u}", "err")
            return go("/admin/integrations")
    raw_token = "hms_" + secrets.token_urlsafe(32)
    thash = __import__("hashlib").sha256(raw_token.encode("utf-8")).hexdigest()
    prefix = raw_token[:10]
    try:
        cid = con.execute(
            """INSERT INTO api_clients(name, token_prefix, token_hash, scopes, webhook_url, webhook_secret, active, created_by)
               VALUES (?,?,?,?,?,?,1,?)""",
            (cname, prefix, thash, scopes.strip()[:120], wurl or None, webhook_secret.strip() or None, user["id"]),
        ).lastrowid
    except sqlite3.IntegrityError:
        con.rollback()
        flash(request, "An API client with that name already exists.", "err")
        return go("/admin/integrations")
    audit(con, user["id"], "add_api_client", "api_clients", cid, new=cname, category="admin", ip=m.client_ip(request))
    con.commit()
    request.session["new_api_token"] = {"name": cname, "token": raw_token}
    flash(request, f"API client '{cname}' created. Copy the bearer token below now — it will not be shown again.")
    return go("/admin/integrations")


@router.post("/admin/integrations/{cid}/toggle")
def integrations_toggle(
    request: Request,
    cid: int,
    user=Depends(require("admin")),
    con: sqlite3.Connection = Depends(get_db),
):
    row = con.execute("SELECT id, name, active FROM api_clients WHERE id=?", (cid,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="API client not found.")
    nxt = 0 if row["active"] else 1
    con.execute("UPDATE api_clients SET active=? WHERE id=?", (nxt, cid))
    audit(con, user["id"], "toggle_api_client", "api_clients", cid, old=row["active"], new=nxt, category="admin", ip=m.client_ip(request))
    con.commit()
    flash(request, f"API client '{row['name']}' {'enabled' if nxt else 'revoked'}.")
    return go("/admin/integrations")


# ------------------------------------------------------------------ Update Center & Support SLA
def _parse_semver(ver: str) -> Tuple[int, ...]:
    nums: List[int] = []
    for part in str(ver or "").strip().lstrip("vV").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        nums.append(int(digits) if digits else 0)
    return tuple(nums or [0])


SUPPORT_PLAN_LABELS = {
    "trial_3mo": ("3-Month Launch Support Included", "bg-emerald-50 border-emerald-200 text-emerald-900"),
    "active_sla": ("Active Updates & Support SLA (KES 10,000/mo)", "bg-blue-50 border-blue-200 text-blue-900"),
    "expired_call": ("Support Window Ended — Contact Developer for Updates", "bg-amber-50 border-amber-300 text-amber-900"),
}


@router.get("/admin/updates", response_class=HTMLResponse)
def updates_page(request: Request, user=Depends(require("admin", "owner")), con: sqlite3.Connection = Depends(get_db)):
    fac = m.get_facility_settings(con)
    plan_key = fac.get("support_plan", "trial_3mo")
    plan_label, plan_cls = SUPPORT_PLAN_LABELS.get(plan_key, SUPPORT_PLAN_LABELS["trial_3mo"])
    check_res = request.session.get("update_check")
    return render(
        request,
        "updates.html",
        user,
        hms_version=cdb.HMS_VERSION,
        releases=cdb.HMS_RELEASES,
        plan_key=plan_key,
        plan_label=plan_label,
        plan_cls=plan_cls,
        support_expires_on=fac.get("support_expires_on", ""),
        developer_name=fac.get("developer_name", "David Angaya"),
        developer_contact=fac.get("developer_contact", "+254 717 143 031"),
        manifest_url=fac.get("update_manifest_url", ""),
        enabled_list=sorted(m.ENABLED),
        can_manage_policy=_can_switch_modules(request, fac),
        has_dev_key=bool(os.environ.get("HMS_DEV_KEY", "").strip()),
        is_demo=(fac.get("is_demo") == "1"),
        check_res=check_res,
    )


@router.post("/admin/updates/check")
def updates_check_online(request: Request, user=Depends(require("admin", "owner")), con: sqlite3.Connection = Depends(get_db)):
    fac = m.get_facility_settings(con)
    url = (fac.get("update_manifest_url") or "").strip()
    if not url:
        flash(request, "No public release manifest URL is configured yet. Ask your developer to link your update feed or inspect built-in release notes below.", "err")
        return go("/admin/updates")
    ok_u, err_u = ds.validate_outbound_url(url, allow_lan=False)
    if not ok_u:
        flash(request, f"Blocked unsafe update manifest URL: {err_u}", "err")
        return go("/admin/updates")
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": f"LocalCareHMS/{cdb.HMS_VERSION}"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read(65536).decode("utf-8", errors="replace")
        data = json.loads(raw)
        latest = str(data.get("latest_version") or cdb.HMS_VERSION).strip()
        released_at = str(data.get("released_at") or "").strip()
        remote_releases = data.get("releases") if isinstance(data.get("releases"), list) else []
        newer = _parse_semver(latest) > _parse_semver(cdb.HMS_VERSION)
        request.session["update_check"] = {
            "ok": True,
            "latest_version": latest,
            "released_at": released_at,
            "newer": newer,
            "latest_title": str((remote_releases[0] or {}).get("title", "")) if remote_releases else "",
            "latest_highlights": list((remote_releases[0] or {}).get("highlights", []))[:4] if remote_releases else [],
        }
        audit(con, user["id"], "check_updates", "settings", None, new=latest, category="admin", ip=m.client_ip(request))
        con.commit()
        if newer:
            flash(request, f"Newer LocalCare HMS release v{latest} is available! Contact your developer to apply safely after backing up.")
        else:
            flash(request, f"Your clinic is running the latest version (v{cdb.HMS_VERSION}).")
    except Exception as exc:
        request.session["update_check"] = {"ok": False, "error": str(exc)[:180]}
        flash(request, f"Could not reach update feed while offline or unreachable: {exc}", "err")
    return go("/admin/updates")


@router.post("/admin/updates/policy")
def updates_save_policy(
    request: Request,
    support_plan: str = Form("trial_3mo"),
    support_expires_on: str = Form(""),
    developer_name: str = Form("David Angaya"),
    developer_contact: str = Form(""),
    update_manifest_url: str = Form(""),
    user=Depends(require("admin")),
    con: sqlite3.Connection = Depends(get_db),
):
    fac = m.get_facility_settings(con)
    if not _can_switch_modules(request, fac):
        raise HTTPException(status_code=403, detail="Support plan & update feed settings require developer key unlock.")
    if support_plan not in SUPPORT_PLAN_LABELS:
        support_plan = "trial_3mo"
    murl = update_manifest_url.strip()
    if murl:
        ok_u, err_u = ds.validate_outbound_url(murl, allow_lan=False)
        if not ok_u:
            flash(request, f"Invalid update manifest URL: {err_u}", "err")
            return go("/admin/updates")
    updates = {
        "support_plan": support_plan,
        "support_expires_on": support_expires_on.strip()[:20],
        "developer_name": developer_name.strip()[:80] or "David Angaya",
        "developer_contact": developer_contact.strip()[:80],
        "update_manifest_url": murl[:255],
    }
    for k, v in updates.items():
        con.execute("INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
    audit(con, user["id"], "update_support_policy", "settings", None, new=json.dumps(updates), category="admin", ip=m.client_ip(request))
    con.commit()
    flash(request, "Support SLA and release feed policy saved.")
    return go("/admin/updates")


# ------------------------------------------------------------------ Staff Duty Roster
ROSTER_SHIFTS = [
    ("morning", "Morning (7am–2pm)"),
    ("afternoon", "Afternoon (2pm–7pm)"),
    ("night", "Night (7pm–7am)"),
    ("on_call", "On-Call (24h Cover)"),
]
ROSTER_DEPTS = [
    "Clinical / OPD",
    "Maternity & ANC",
    "Operating Theatre",
    "Pharmacy",
    "Laboratory",
    "Radiology",
    "Inpatient Ward",
    "Main Store",
    "Finance & Reception",
]


def _valid_date_str(val: str, fallback: str) -> str:
    txt = (val or "").strip()
    try:
        datetime.strptime(txt, "%Y-%m-%d")
        return txt
    except ValueError:
        return fallback


def _roster_context(con: sqlite3.Connection, roster_date: str):
    start_dt = datetime.strptime(roster_date, "%Y-%m-%d").date()
    end_date = (start_dt + timedelta(days=6)).strftime("%Y-%m-%d")
    rows = con.execute(
        """SELECT sr.*, u.name AS staff_name, u.username, u.role AS primary_role, u.reg_no
           FROM staff_roster sr
           JOIN users u ON u.id = sr.user_id
           WHERE sr.roster_date >= ? AND sr.roster_date <= ?
           ORDER BY sr.roster_date, CASE sr.shift_type WHEN 'morning' THEN 0 WHEN 'afternoon' THEN 1 WHEN 'night' THEN 2 ELSE 3 END,
                    sr.department, sr.is_incharge DESC, u.name""",
        (roster_date, end_date),
    ).fetchall()
    staff_list = con.execute(
        "SELECT id, name, username, role FROM users WHERE active=1 ORDER BY name"
    ).fetchall()
    return end_date, rows, staff_list


@router.get("/roster", response_class=HTMLResponse)
def roster_view(
    request: Request,
    roster_date: str = "",
    user=Depends(require("*")),
    con: sqlite3.Connection = Depends(get_db),
):
    today = str(con.execute(f"SELECT {m.TODAY}").fetchone()[0])
    target_date = _valid_date_str(roster_date, today)
    end_date, rows, staff_list = _roster_context(con, target_date)
    return render(
        request, "roster.html", user,
        roster_date=target_date,
        end_date=end_date,
        today=today,
        rows=rows,
        staff_list=staff_list,
        shifts=ROSTER_SHIFTS,
        shift_labels=dict(ROSTER_SHIFTS),
        depts=ROSTER_DEPTS,
        labels=ROLE_LABELS,
        can_manage=m.has_perm(user, "manage_roster"),
    )


@router.get("/admin/roster", response_class=HTMLResponse)
def admin_roster_page(
    request: Request,
    roster_date: str = "",
    user=Depends(require("admin", "owner", "incharge", perms=("manage_roster",))),
    con: sqlite3.Connection = Depends(get_db),
):
    today = str(con.execute(f"SELECT {m.TODAY}").fetchone()[0])
    target_date = _valid_date_str(roster_date, today)
    end_date, rows, staff_list = _roster_context(con, target_date)
    return render(
        request, "roster.html", user,
        roster_date=target_date,
        end_date=end_date,
        today=today,
        rows=rows,
        staff_list=staff_list,
        shifts=ROSTER_SHIFTS,
        shift_labels=dict(ROSTER_SHIFTS),
        depts=ROSTER_DEPTS,
        labels=ROLE_LABELS,
        can_manage=True,
    )


@router.post("/admin/roster/add")
def admin_roster_add(
    request: Request,
    roster_date: str = Form(...),
    shift_type: str = Form(...),
    department: str = Form(...),
    user_id: int = Form(...),
    is_incharge: Optional[str] = Form(None),
    notes: str = Form(""),
    user=Depends(require("admin", "owner", "incharge", perms=("manage_roster",))),
    con: sqlite3.Connection = Depends(get_db),
):
    today = str(con.execute(f"SELECT {m.TODAY}").fetchone()[0])
    rdate = _valid_date_str(roster_date, "")
    dept = department.strip()[:60]
    staff = con.execute("SELECT id, name FROM users WHERE id=? AND active=1", (user_id,)).fetchone()
    if not rdate or shift_type not in dict(ROSTER_SHIFTS) or not dept or not staff:
        flash(request, "Check date, shift, department, and staff member.", "err")
        return go(f"/admin/roster?roster_date={rdate or today}")
    inc = 1 if is_incharge else 0
    try:
        rid = con.execute(
            """INSERT INTO staff_roster(roster_date, shift_type, department, user_id, is_incharge, notes, created_by)
               VALUES (?,?,?,?,?,?,?)""",
            (rdate, shift_type, dept, user_id, inc, notes.strip()[:200] or None, user["id"]),
        ).lastrowid
    except sqlite3.IntegrityError:
        con.rollback()
        flash(request, f"{staff['name']} is already rostered on {rdate} ({shift_type}, {dept}).", "err")
        return go(f"/admin/roster?roster_date={rdate}")
    audit(
        con, user["id"], "assign_roster_shift", "staff_roster", rid,
        new=f"{rdate} {shift_type} {dept} user={staff['name']} incharge={inc}",
        category="admin", ip=m.client_ip(request),
    )
    con.commit()
    flash(request, f"Assigned {staff['name']} to {dept} ({shift_type}) on {rdate}.")
    return go(f"/admin/roster?roster_date={rdate}")


@router.post("/admin/roster/{rid}/delete")
def admin_roster_delete(
    request: Request,
    rid: int,
    user=Depends(require("admin", "owner", "incharge", perms=("manage_roster",))),
    con: sqlite3.Connection = Depends(get_db),
):
    row = con.execute("SELECT * FROM staff_roster WHERE id=?", (rid,)).fetchone()
    if not row:
        flash(request, "Roster entry not found.", "err")
        return go("/admin/roster")
    con.execute("DELETE FROM staff_roster WHERE id=?", (rid,))
    audit(
        con, user["id"], "remove_roster_shift", "staff_roster", rid,
        old=f"{row['roster_date']} {row['shift_type']} {row['department']} uid={row['user_id']}",
        category="admin", ip=m.client_ip(request),
    )
    con.commit()
    flash(request, "Removed shift from duty roster.")
    return go(f"/admin/roster?roster_date={row['roster_date']}")


@router.get("/admin/roster/print", response_class=HTMLResponse)
def admin_roster_print(
    request: Request,
    roster_date: str = "",
    user=Depends(require("*")),
    con: sqlite3.Connection = Depends(get_db),
):
    today = str(con.execute(f"SELECT {m.TODAY}").fetchone()[0])
    target_date = _valid_date_str(roster_date, today)
    end_date, rows, _ = _roster_context(con, target_date)
    return render(
        request, "roster_print.html", user,
        roster_date=target_date,
        end_date=end_date,
        rows=rows,
        shift_labels=dict(ROSTER_SHIFTS),
        labels=ROLE_LABELS,
    )


# ------------------------------------------------------------------ Templates & Wiring
TEMPLATES4 = {
"admin_hub.html": """{% extends "base.html" %}{% block content %}
<div class="mb-6 flex flex-wrap justify-between items-center gap-3">
  <div>
    <h2 class="text-2xl font-black">Admin Control Hub</h2>
    <p class="text-sm text-slate-500">Categorized system administration, staff &amp; sub-role governance, module licensing, and compliance controls.</p>
  </div>
  <div class="flex flex-wrap gap-2 text-xs">
    <span class="px-3 py-1.5 rounded-xl bg-white border font-mono font-bold">v{{ hms_version }}</span>
    <span class="px-3 py-1.5 rounded-xl bg-emerald-50 border border-emerald-200 text-emerald-800 font-bold">{{ enabled | length }} Active Modules</span>
  </div>
</div>

<div class="grid grid-cols-2 lg:grid-cols-4 gap-4 mb-6">
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">Active Staff</div><div class="text-2xl font-black mt-1 tabular-nums">{{ active_staff }}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">Rostered Today</div><div class="text-2xl font-black text-emerald-700 mt-1 tabular-nums">{{ roster_today }}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">Audit Chain</div><div class="text-lg font-black mt-1 {% if chain_ok %}text-emerald-700{% else %}text-red-700{% endif %}">{% if chain_ok %}INTACT ({{ audit_count }}){% else %}CHECK{% endif %}</div></div>
  <div class="bg-white rounded-2xl border p-4"><div class="text-xs uppercase text-slate-500 font-bold">Outbox Pending</div><div class="text-2xl font-black text-amber-700 mt-1 tabular-nums">{{ pending_outbox }}</div></div>
</div>

<div class="grid md:grid-cols-3 gap-6">
  <div class="bg-white rounded-2xl border p-5 space-y-3">
    <div class="text-xs font-black uppercase tracking-wider text-emerald-700">1. People &amp; Scheduling</div>
    <a href="/admin/staff" class="block p-3.5 rounded-xl border hover:bg-slate-50">
      <div class="font-bold text-sm">Staff &amp; Granular Sub-Roles</div>
      <div class="text-xs text-slate-500 mt-0.5">Accounts, multi-roles, regulatory IDs, Night Pharmacy &amp; approval sub-roles.</div>
    </a>
    <a href="/admin/roster" class="block p-3.5 rounded-xl border hover:bg-slate-50">
      <div class="font-bold text-sm">Staff Duty Roster</div>
      <div class="text-xs text-slate-500 mt-0.5">Assign Morning, Afternoon, Night &amp; On-Call shifts by department.</div>
    </a>
  </div>

  <div class="bg-white rounded-2xl border p-5 space-y-3">
    <div class="text-xs font-black uppercase tracking-wider text-blue-700">2. System &amp; Licensing</div>
    <a href="/admin/modules" class="block p-3.5 rounded-xl border hover:bg-slate-50">
      <div class="font-bold text-sm">Modules &amp; License Presets</div>
      <div class="text-xs text-slate-500 mt-0.5">{% if is_demo %}Demo Mode unlocked for live module switching.{% else %}Locked behind HMS_DEV_KEY at clinic.{% endif %}</div>
    </a>
    <a href="/admin/settings" class="block p-3.5 rounded-xl border hover:bg-slate-50">
      <div class="font-bold text-sm">Facility &amp; Receipt Settings</div>
      <div class="text-xs text-slate-500 mt-0.5">MFL code, SHA provider code, OPD numbering, billing mode, eTIMS hook.</div>
    </a>
    <a href="/admin/updates" class="block p-3.5 rounded-xl border hover:bg-slate-50">
      <div class="font-bold text-sm">Software Updates &amp; SLA</div>
      <div class="text-xs text-slate-500 mt-0.5">Release changelog, support window, and backup-first update check.</div>
    </a>
  </div>

  <div class="bg-white rounded-2xl border p-5 space-y-3">
    <div class="text-xs font-black uppercase tracking-wider text-purple-700">3. Compliance &amp; Security</div>
    <a href="/admin/compliance" class="block p-3.5 rounded-xl border hover:bg-slate-50">
      <div class="font-bold text-sm">DHA Compliance &amp; Backups</div>
      <div class="text-xs text-slate-500 mt-0.5">Encrypted .hmsbak snapshots, Kenya Core FHIR R4 &amp; AfyaConnect queue.</div>
    </a>
    <a href="/admin/integrations" class="block p-3.5 rounded-xl border hover:bg-slate-50">
      <div class="font-bold text-sm">External API &amp; Webhooks (/api/v1)</div>
      <div class="text-xs text-slate-500 mt-0.5">Bearer tokens &amp; signed webhooks for hybrid pharmacy/ERP bridges.</div>
    </a>
    <a href="/admin/audit" class="block p-3.5 rounded-xl border hover:bg-slate-50">
      <div class="font-bold text-sm">Tamper-Evident Audit Log</div>
      <div class="text-xs text-slate-500 mt-0.5">Full SHA-256 hash-chained log of clinical, stock &amp; security actions.</div>
    </a>
  </div>
</div>
{% endblock %}""",

"roster.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3">
  <div>
    <h2 class="text-2xl font-black">Staff Duty Roster</h2>
    <p class="text-sm text-slate-500">7-day schedule from <b>{{ roster_date }}</b> to <b>{{ end_date }}</b>.</p>
  </div>
  <div class="flex flex-wrap gap-2 items-center">
    <form method="GET" class="flex gap-2 items-center">
      <input type="date" name="roster_date" value="{{ roster_date }}" class="h-10 px-3 rounded-xl border text-sm bg-white">
      <button class="h-10 px-4 bg-slate-800 text-white font-bold rounded-xl text-xs">View Week</button>
    </form>
    <a href="/admin/roster/print?roster_date={{ roster_date }}" class="h-10 px-4 inline-flex items-center bg-white border rounded-xl text-xs font-bold">Print A4 Roster</a>
  </div>
</div>

{% if can_manage %}
<form method="POST" action="/admin/roster/add" class="bg-white rounded-2xl shadow border p-5 mb-6 space-y-3">
  <h3 class="font-black text-base">Assign Shift</h3>
  <div class="grid sm:grid-cols-2 lg:grid-cols-5 gap-3">
    <div><label class="block text-xs font-bold mb-1">Date*</label><input type="date" name="roster_date" value="{{ roster_date }}" required class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Shift*</label>
      <select name="shift_type" class="w-full h-11 px-3 rounded-xl border">{% for k, l in shifts %}<option value="{{ k }}">{{ l }}</option>{% endfor %}</select></div>
    <div><label class="block text-xs font-bold mb-1">Department*</label>
      <select name="department" class="w-full h-11 px-3 rounded-xl border">{% for d in depts %}<option value="{{ d }}">{{ d }}</option>{% endfor %}</select></div>
    <div class="lg:col-span-2"><label class="block text-xs font-bold mb-1">Staff Member*</label>
      <select name="user_id" class="w-full h-11 px-3 rounded-xl border">{% for s in staff_list %}<option value="{{ s.id }}">{{ s.name }} ({{ labels.get(s.role, s.role) }})</option>{% endfor %}</select></div>
  </div>
  <div class="flex flex-wrap items-center gap-3">
    <label class="inline-flex items-center gap-2 text-sm font-semibold"><input type="checkbox" name="is_incharge" value="1" class="w-4 h-4"> Shift In-Charge</label>
    <input name="notes" placeholder="Handover / cover note (optional)" class="flex-1 min-w-[14rem] h-11 px-3 rounded-xl border text-sm">
    <button class="px-6 h-11 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Assign to Roster</button>
  </div>
</form>
{% endif %}

<div class="bg-white rounded-2xl border overflow-x-auto">
  <table class="w-full text-sm">
    <thead><tr class="text-left text-xs uppercase text-slate-500 border-b"><th class="p-3">Date</th><th>Shift</th><th>Department</th><th>Staff</th><th>Notes</th>{% if can_manage %}<th></th>{% endif %}</tr></thead>
    <tbody>
      {% for r in rows %}
      <tr class="border-b last:border-0">
        <td class="p-3 font-mono text-xs font-bold">{{ r.roster_date }}{% if r.roster_date == today %} <span class="text-[10px] bg-emerald-100 text-emerald-800 px-1.5 py-0.5 rounded">TODAY</span>{% endif %}</td>
        <td><span class="px-2 py-0.5 rounded text-xs font-bold {% if r.shift_type=='night' %}bg-indigo-100 text-indigo-800{% elif r.shift_type=='on_call' %}bg-purple-100 text-purple-800{% else %}bg-blue-50 text-blue-800{% endif %}">{{ shift_labels.get(r.shift_type, r.shift_type) }}</span></td>
        <td class="font-semibold">{{ r.department }}</td>
        <td>
          <b>{{ r.staff_name }}</b> <span class="text-xs text-slate-500">({{ labels.get(r.primary_role, r.primary_role) }})</span>
          {% if r.is_incharge %}<span class="ml-1 text-[10px] font-black px-1.5 py-0.5 rounded bg-amber-100 text-amber-800">IN-CHARGE</span>{% endif %}
        </td>
        <td class="text-xs text-slate-500">{{ r.notes or '-' }}</td>
        {% if can_manage %}
        <td class="p-3 text-right">
          <form method="POST" action="/admin/roster/{{ r.id }}/delete"><button class="text-xs font-bold text-red-600 hover:underline">Remove</button></form>
        </td>
        {% endif %}
      </tr>
      {% else %}<tr><td colspan="6" class="p-8 text-center text-slate-400">No duty shifts scheduled for this 7-day window.</td></tr>{% endfor %}
    </tbody>
  </table>
</div>
{% endblock %}""",

"roster_print.html": """{% extends "base.html" %}{% block content %}
<div class="max-w-4xl mx-auto bg-white p-8 rounded-2xl border print:border-0">
  <div class="flex justify-between items-start border-b pb-4 mb-5">
    <div>
      <h2 class="text-xl font-black">{{ fac.facility_name }}</h2>
      <p class="text-xs text-slate-500">Staff Duty Roster &middot; {{ roster_date }} to {{ end_date }}</p>
    </div>
    <button type="button" onclick="window.print()" class="px-4 py-2 bg-slate-800 text-white text-xs font-bold rounded-lg print:hidden">Print A4</button>
  </div>
  <table class="w-full text-xs border-collapse">
    <thead><tr class="border-b-2 text-left uppercase text-slate-500"><th class="py-2">Date</th><th>Shift</th><th>Department</th><th>Staff Member</th><th>Role</th><th>Notes</th></tr></thead>
    <tbody>
      {% for r in rows %}
      <tr class="border-b"><td class="py-2 font-mono">{{ r.roster_date }}</td><td>{{ shift_labels.get(r.shift_type, r.shift_type) }}</td><td>{{ r.department }}</td>
        <td><b>{{ r.staff_name }}</b>{% if r.is_incharge %} [IN-CHARGE]{% endif %}</td><td>{{ labels.get(r.primary_role, r.primary_role) }}</td><td>{{ r.notes or '-' }}</td></tr>
      {% else %}<tr><td colspan="6" class="py-6 text-center text-slate-400">No shifts scheduled.</td></tr>{% endfor %}
    </tbody>
  </table>
</div>
{% endblock %}""",

"staff.html": """{% extends "base.html" %}{% block content %}
<div class="mb-4 flex flex-wrap justify-between items-center gap-3">
  <div><h2 class="text-2xl font-black">Staff &amp; Sub-Roles</h2><p class="text-sm text-slate-500">One login per person. Regulatory registration numbers (KMPDC/NCK/PPB) appear on FHIR R4 &amp; SHA claims. Accounts are deactivated, never deleted.</p></div>
  <div class="flex gap-2"><a href="/admin" class="px-3 py-2 bg-white border rounded-xl text-xs font-bold">&larr; Admin Hub</a><a href="/admin/roster" class="px-3 py-2 bg-slate-800 text-white rounded-xl text-xs font-bold">Duty Roster</a></div>
</div>
<div class="bg-white rounded-2xl border overflow-x-auto mb-6"><table class="w-full text-sm"><thead><tr class="text-left text-xs uppercase text-slate-500 border-b"><th class="p-3">Name</th><th>Username</th><th>Roles &amp; Sub-Roles</th><th>Shift</th><th>Last sign-in</th><th></th></tr></thead><tbody>
{% for s in staff %}<tr class="border-b {% if not s.active %}bg-slate-50 text-slate-400{% endif %}"><td class="p-3 font-semibold">{{ s.name }}{% if s.reg_no %}<div class="text-[11px] font-normal text-slate-500">Reg {{ s.reg_no }}</div>{% endif %}</td><td class="font-mono text-xs">{{ s.username }}</td>
  <td class="py-2"><div class="flex flex-wrap gap-1">{% for r in s.roles %}<span class="inline-block text-[11px] bg-slate-100 text-slate-700 px-2 py-0.5 rounded">{{ labels.get(r, r) }}</span>{% endfor %}</div>
    {% if s.permissions %}<div class="flex flex-wrap gap-1 mt-1">{% for pk, psc in s.permissions %}<span class="inline-block text-[10px] bg-emerald-50 border border-emerald-200 text-emerald-800 px-1.5 py-0.5 rounded">{{ perm_labels.get(pk, pk).split('(')[0].strip() }} ({{ psc }})</span>{% endfor %}</div>{% endif %}</td>
  <td>{{ s.shift or '-' }}</td><td class="text-xs">{{ s.last_login or 'never' }}{% if s.must_change_password %} <span class="text-amber-700 font-bold">(must set password)</span>{% endif %}</td>
  <td class="p-3 text-right whitespace-nowrap"><a href="/admin/staff/{{ s.id }}" class="text-emerald-700 font-bold text-xs underline">Edit / Sub-Roles</a>
   <form method="POST" action="/admin/staff/{{ s.id }}/active" class="inline ml-2"><button class="text-xs font-bold {% if s.active %}text-red-600{% else %}text-emerald-700{% endif %}">{% if s.active %}Deactivate{% else %}Reactivate{% endif %}</button></form></td></tr>{% endfor %}</tbody></table></div>
<form method="POST" action="/admin/staff/add" class="bg-white rounded-2xl shadow border p-6 space-y-3 max-w-2xl"><h3 class="font-black">Add a staff member</h3>
  <div class="grid md:grid-cols-2 gap-3"><input name="name" required placeholder="Full name" class="h-12 px-4 rounded-xl border"><input name="username" required placeholder="Username (e.g. jane.w)" autocapitalize="none" class="h-12 px-4 rounded-xl border">
    <input name="password" required placeholder="Temporary password (min 8, letters and numbers)" class="h-12 px-4 rounded-xl border"><input name="reg_no" placeholder="Regulatory Reg No. (clinicians)" class="h-12 px-4 rounded-xl border">
    <select name="primary_role" class="h-12 px-4 rounded-xl border font-semibold">{% for k, label in role_options %}<option value="{{ k }}">Main role: {{ label }}</option>{% endfor %}</select>
    <select name="shift" class="h-12 px-4 rounded-xl border"><option value="">Shift (optional)</option><option value="day">Day 8am-5pm</option><option value="night">Night 5pm-8am</option><option value="both">Both</option></select></div>
  <div><p class="text-xs font-bold mb-1">Extra roles (for cover, e.g. a night nurse who also registers)</p><div class="flex flex-wrap gap-3">{% for k, label in role_options %}<label class="flex items-center gap-1 text-sm"><input type="checkbox" name="extra_roles" value="{{ k }}" class="w-5 h-5"> {{ label }}</label>{% endfor %}</div></div>
  <button class="w-full h-12 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Create account</button></form>{% endblock %}""",

"staff_edit.html": """{% extends "base.html" %}{% block content %}
<a href="/admin/staff" class="text-sm text-emerald-700 font-bold">&larr; Staff</a>
<div class="grid lg:grid-cols-2 gap-6 mt-2 items-start">
  <div class="space-y-6">
    <form method="POST" action="/admin/staff/{{ p.id }}/save" class="bg-white rounded-2xl shadow border p-6 space-y-3"><h2 class="text-xl font-black">{{ p.name }} <span class="text-sm font-mono text-slate-400">{{ p.username }}</span></h2>
      <input name="name" required value="{{ p.name }}" class="w-full h-12 px-4 rounded-xl border"><div class="grid grid-cols-2 gap-3"><input name="reg_no" value="{{ p.reg_no or '' }}" placeholder="Regulatory Reg No." class="h-12 px-4 rounded-xl border">
        <select name="shift" class="h-12 px-4 rounded-xl border"><option value="">Shift</option>{% for v, l in [('day','Day'),('night','Night'),('both','Both')] %}<option value="{{ v }}" {% if p.shift == v %}selected{% endif %}>{{ l }}</option>{% endfor %}</select></div>
      <select name="primary_role" class="w-full h-12 px-4 rounded-xl border font-semibold">{% for k, label in role_options %}<option value="{{ k }}" {% if p.role == k %}selected{% endif %}>Main role: {{ label }}</option>{% endfor %}</select>
      <div><p class="text-xs font-bold mb-1">Extra roles</p><div class="flex flex-wrap gap-3">{% for k, label in role_options %}<label class="flex items-center gap-1 text-sm"><input type="checkbox" name="extra_roles" value="{{ k }}" {% if k in roles_now %}checked{% endif %} class="w-5 h-5"> {{ label }}</label>{% endfor %}</div></div>
      <button class="w-full h-12 bg-emerald-600 text-white font-bold rounded-xl">Save profile &amp; roles</button></form>
    <form method="POST" action="/admin/staff/{{ p.id }}/reset" class="bg-white rounded-2xl shadow border p-6 space-y-3"><h3 class="font-black">Reset password</h3><p class="text-xs text-slate-500">Give them the temporary password in person. They must choose their own at the next sign-in.</p>
      <input name="new_password" required placeholder="Temporary password" class="w-full h-12 px-4 rounded-xl border"><button class="w-full h-12 bg-slate-800 text-white font-bold rounded-xl">Set temporary password</button></form>
  </div>

  <form method="POST" action="/admin/staff/{{ p.id }}/permissions" class="bg-white rounded-2xl shadow border p-6 space-y-4">
    <div>
      <h3 class="font-black text-lg">Granular Sub-Roles &amp; Shift Scope</h3>
      <p class="text-xs text-slate-500 mt-1">Delegate specific approvals or Night Pharmacy cover without granting full admin or full In-Charge access.</p>
    </div>
    <div class="space-y-2.5">
      {% for pk, pl in perm_options %}
      {% set cur_sc = perms_now.get(pk, 'all') %}
      <div class="p-3 rounded-xl border bg-slate-50 flex flex-wrap justify-between items-center gap-2">
        <label class="flex items-center gap-2.5 text-sm font-semibold flex-1 min-w-[14rem]">
          <input type="checkbox" name="perms" value="{{ pk }}" {% if pk in perms_now %}checked{% endif %} class="w-5 h-5">
          <span>{{ pl }}</span>
        </label>
        <select name="scope_{{ pk }}" class="h-9 px-2.5 rounded-lg border text-xs bg-white">
          {% for sk, sl in shift_scopes %}<option value="{{ sk }}" {% if cur_sc == sk %}selected{% endif %}>{{ sl }}</option>{% endfor %}
        </select>
      </div>
      {% endfor %}
    </div>
    <button class="w-full h-12 bg-slate-800 hover:bg-black text-white font-bold rounded-xl">Save Sub-Role Permissions</button>
  </form>
</div>{% endblock %}""",

"password.html": """{% extends "base.html" %}{% block content %}
<div class="max-w-md mx-auto bg-white rounded-2xl shadow border p-6"><h2 class="text-xl font-black mb-1">{% if forced %}Choose your own password{% else %}Change my password{% endif %}</h2>
  <p class="text-sm text-slate-500 mb-4">{% if forced %}Password update required before continuing.{% else %}Use at least 8 characters, mixing letters and numbers.{% endif %}</p>
  <form method="POST" action="/account/password" class="space-y-3"><input type="password" name="current_password" required placeholder="Current password" class="w-full h-12 px-4 rounded-xl border">
    <input type="password" name="new_password" required placeholder="New password" class="w-full h-12 px-4 rounded-xl border"><input type="password" name="confirm_password" required placeholder="New password again" class="w-full h-12 px-4 rounded-xl border">
    <button class="w-full h-14 bg-emerald-600 hover:bg-emerald-700 text-white font-bold text-lg rounded-xl">Save password</button></form></div>{% endblock %}""",

"modules.html": """{% extends "base.html" %}{% block content %}
<h2 class="text-2xl font-black mb-1">Modules &amp; Subscription Tier</h2>
<p class="text-sm text-slate-500 mb-5">Plan: <b>{{ fac.plan_tier }}</b> &middot; Billing mode: <b>{{ fac.billing_mode }}</b>{% if fac.next_checkup_date %} &middot; Next checkup: <b>{{ fac.next_checkup_date }}</b>{% endif %}.</p>

<div class="grid lg:grid-cols-2 gap-6 items-start">
  <div class="space-y-3">
    {% for k, title, what, need, on, planned in rows %}
    <div class="bg-white rounded-2xl border p-4 flex justify-between items-center gap-3">
      <div><b>{{ title }}</b><div class="text-xs text-slate-500">{{ what }}</div><div class="text-[11px] text-slate-400">{{ need }}</div></div>
      <span class="h-7 text-xs font-bold px-3 py-1 rounded-full whitespace-nowrap {% if on %}bg-emerald-100 text-emerald-800{% elif planned %}bg-blue-50 text-blue-700{% else %}bg-slate-100 text-slate-500{% endif %}">{% if on %}ON{% elif planned %}ROADMAP{% else %}OFF{% endif %}</span>
    </div>
    {% endfor %}
  </div>

  <div class="bg-white rounded-2xl border p-6 space-y-5">
    <div>
      <h3 class="font-black text-lg">Vendor / Developer Module Control</h3>
      <p class="text-xs text-slate-500 mt-1">
        {% if is_demo %}Demo Mode active &mdash; switch presets live to showcase Standalone Store, Pharmacy/Chemist, Lab, or Full Hospital.
        {% elif can_switch %}Developer session unlocked &mdash; changes apply to this facility license immediately.
        {% else %}Modules are locked to this facility's contracted bundle so staff cannot enable unpaid modules.{% endif %}
      </p>
    </div>

    {% if can_switch %}
      <div class="space-y-2">
        <div class="text-xs font-bold uppercase text-slate-500">One-Click Pitch / License Presets</div>
        <div class="grid sm:grid-cols-2 gap-2">
          {% for pk, pinfo in presets.items() %}
          <form method="POST" action="/admin/modules/preset">
            <input type="hidden" name="preset" value="{{ pk }}">
            <button class="w-full text-left p-3 rounded-xl border hover:bg-slate-50 text-xs">
              <div class="font-bold text-slate-800">{{ pinfo[0] }}</div>
              <div class="text-slate-400 font-mono mt-0.5">{{ pinfo[1] | join(', ') }}</div>
            </button>
          </form>
          {% endfor %}
        </div>
      </div>

      <form method="POST" action="/admin/modules/preset" class="border-t pt-4 space-y-3">
        <div class="text-xs font-bold uppercase text-slate-500">Custom Active Modules</div>
        <div class="grid grid-cols-2 gap-2 text-sm">
          {% for k, title, what, need, on, planned in rows if not planned %}
          <label class="flex items-center gap-2 p-2 rounded-lg border">
            <input type="checkbox" name="modules" value="{{ k }}" {% if on %}checked{% endif %} class="w-4 h-4">
            <span>{{ title }}</span>
          </label>
          {% endfor %}
        </div>
        <button class="w-full h-11 bg-slate-800 hover:bg-black text-white font-bold rounded-xl text-sm">Apply Custom Module Selection</button>
      </form>
    {% else %}
      <div class="p-4 bg-slate-50 border rounded-xl text-xs text-slate-600">
        <b>Locked Facility License:</b> Active modules ({{ enabled | sort | join(', ') }}) cannot be changed by facility admins.
      </div>
      {% if has_dev_key %}
      <form method="POST" action="/admin/modules/dev-unlock" class="space-y-2 border-t pt-4">
        <label class="block text-xs font-bold">Vendor / Developer Unlock Key</label>
        <div class="flex gap-2">
          <input type="password" name="dev_key" required placeholder="Enter HMS_DEV_KEY" class="flex-1 h-10 px-3 rounded-xl border text-sm">
          <button class="h-10 px-4 bg-slate-800 text-white font-bold rounded-xl text-xs">Unlock</button>
        </div>
      </form>
      {% endif %}
    {% endif %}
  </div>
</div>
{% endblock %}""",

"compliance.html": """{% extends "base.html" %}{% block content %}
<h2 class="text-2xl font-black mb-1">DHA Compliance, FHIR R4 &amp; Encrypted Backups</h2>
<p class="text-sm text-slate-500 mb-6">AfyaConnect HIE sync queue, Kenya Core FHIR R4 exports, tamper-evident audit chain, and encrypted local backups.</p>

<div class="grid md:grid-cols-3 gap-4 mb-6">
  <div class="bg-white rounded-2xl border p-5">
    <div class="text-xs uppercase font-bold text-slate-400">Audit Chain Integrity</div>
    <div class="text-lg font-black mt-1 {% if chain_ok %}text-emerald-700{% else %}text-red-700{% endif %}">
      {% if chain_ok %}INTACT ({{ audit_count }} rows){% else %}BROKEN AT #{{ broken_id }}{% endif %}
    </div>
    <form method="POST" action="/admin/compliance/verify-audit" class="mt-3">
      <button class="px-3 py-1.5 bg-slate-800 text-white text-xs font-bold rounded-lg">Re-verify Hash Chain</button>
    </form>
  </div>
  <div class="bg-white rounded-2xl border p-5">
    <div class="text-xs uppercase font-bold text-slate-400">Encryption Status</div>
    <div class="text-xs mt-2 space-y-1">
      <div>Field PII Key: <b>{{ 'Configured (HMS_FIELD_KEY)' if has_env_key else 'Not set (BitLocker/OS disk required)' }}</b></div>
      <div>SQLCipher DB: <b>{{ 'Active' if has_sqlcipher else 'Optional driver not installed' }}</b></div>
      <div>Crypto Engine: <b>{{ 'cryptography.fernet' if has_crypto else 'PBKDF2+CTR+HMAC stdlib' }}</b></div>
    </div>
  </div>
  <div class="bg-white rounded-2xl border p-5">
    <div class="text-xs uppercase font-bold text-slate-400">AfyaConnect ({{ fac.dha_env }})</div>
    <div class="text-xs mt-1 text-slate-600 truncate">{{ fac.dha_base_url }}</div>
    <div class="flex flex-wrap gap-2 mt-3">
      <form method="POST" action="/admin/compliance/sandbox-test"><button class="px-3 py-1.5 bg-blue-600 text-white text-xs font-bold rounded-lg">Test OAuth / Net</button></form>
      <form method="POST" action="/sync/run"><button class="px-3 py-1.5 bg-emerald-600 text-white text-xs font-bold rounded-lg">Run Outbox Sync</button></form>
    </div>
  </div>
</div>

{% if sandbox_result %}
<div class="mb-6 bg-slate-900 text-emerald-200 rounded-2xl p-4 text-xs font-mono overflow-x-auto">
  <div class="font-bold text-white mb-1">DHA AfyaConnect Diagnostic Output:</div>
  <pre>{{ sandbox_result | tojson(indent=2) }}</pre>
</div>
{% endif %}

<div class="grid lg:grid-cols-2 gap-6 mb-6">
  <div class="bg-white rounded-2xl border p-6 space-y-4">
    <h3 class="font-black text-lg">Encrypted Backups (.hmsbak)</h3>
    <form method="POST" action="/admin/compliance/backup" class="flex flex-wrap gap-2">
      <input name="passphrase" type="password" placeholder="{% if has_env_key %}Passphrase (optional: uses HMS_FIELD_KEY){% else %}Backup key (min 8 chars){% endif %}" class="flex-1 min-w-[12rem] h-11 px-3 rounded-xl border text-sm">
      <button class="h-11 px-4 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl text-sm">Create Backup</button>
    </form>
    <div class="divide-y text-xs">
      {% for b in backups %}
      <div class="py-2 flex flex-wrap justify-between items-center gap-2">
        <div><b class="font-mono">{{ b.name }}</b> <span class="text-slate-400">({{ b.size_kb }} KB)</span></div>
        <div class="flex items-center gap-2">
          <form method="POST" action="/admin/compliance/backup/verify" class="flex items-center gap-1">
            <input type="hidden" name="filename" value="{{ b.name }}">
            {% if not has_env_key %}<input name="passphrase" type="password" placeholder="Key" class="h-7 w-24 px-2 border rounded text-[11px]">{% endif %}
            <button class="px-2 py-1 bg-slate-100 hover:bg-slate-200 rounded font-bold">Verify</button>
          </form>
          <a href="/admin/compliance/backup/download/{{ b.name }}" class="px-2 py-1 bg-blue-50 text-blue-700 rounded font-bold">Download</a>
        </div>
      </div>
      {% else %}<p class="text-xs text-slate-400">No encrypted backups yet in backup folder.</p>{% endfor %}
    </div>
  </div>

  <div class="bg-white rounded-2xl border p-6 space-y-4">
    <h3 class="font-black text-lg">Kenya Core FHIR R4 Export &amp; Client Registry Test</h3>
    <form method="POST" action="/admin/compliance/sandbox-lookup" class="flex gap-2">
      <input name="identifier" placeholder="National ID or NUPI for Sandbox lookup" class="flex-1 h-11 px-3 rounded-xl border text-sm font-mono">
      <button class="h-11 px-4 bg-slate-800 text-white font-bold rounded-xl text-sm">Lookup CR</button>
    </form>
    <div>
      <h4 class="text-xs font-bold uppercase text-slate-500 mb-2">Recent Visits (Download FHIR R4 Bundle)</h4>
      <div class="divide-y text-xs max-h-52 overflow-y-auto">
        {% for v in recent_visits %}
        <div class="py-1.5 flex justify-between items-center">
          <span><b>{{ v.opd_no }}</b> &middot; {{ v.full_name }} ({{ v.visit_date }})</span>
          <a href="/admin/compliance/fhir/{{ v.id }}" class="text-emerald-700 font-bold underline">FHIR JSON</a>
        </div>
        {% else %}<p class="text-slate-400">No visits recorded yet.</p>{% endfor %}
      </div>
    </div>
  </div>
</div>

<div class="bg-white rounded-2xl border overflow-x-auto">
  <div class="p-4 border-b font-black">Store-and-Forward Sync Outbox (Last 30)</div>
  <table class="w-full text-xs">
    <thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-3">ID</th><th>Target</th><th>Entity</th><th>Status</th><th>Attempts</th><th>Last Error</th><th>When</th></tr></thead>
    <tbody>
      {% for o in outbox %}
      <tr class="border-b"><td class="p-3 font-mono">{{ o.id }}</td><td>{{ o.target }}</td><td>{{ o.entity_type }} #{{ o.entity_id }}</td>
        <td><span class="px-2 py-0.5 rounded font-bold {% if o.status=='sent' %}bg-emerald-100 text-emerald-800{% elif o.status=='failed' %}bg-red-100 text-red-700{% else %}bg-amber-100 text-amber-800{% endif %}">{{ o.status }}</span></td>
        <td>{{ o.attempts }}</td><td class="max-w-xs break-words text-red-600">{{ o.last_error or '-' }}</td><td>{{ o.sent_at or o.created_at }}</td></tr>
      {% else %}<tr><td colspan="7" class="p-6 text-center text-slate-400">Outbox is empty.</td></tr>{% endfor %}
    </tbody>
  </table>
</div>
{% endblock %}""",

"integrations.html": """{% extends "base.html" %}{% block content %}
<h2 class="text-2xl font-black mb-1">Hybrid External Integrations (/api/v1)</h2>
<p class="text-sm text-slate-500 mb-6">Connect standalone modules (e.g., Pharmacy &amp; Store) with an existing hospital EMR or Finance system using Bearer tokens and signed webhooks.</p>

{% if new_token %}
<div class="mb-6 bg-amber-50 border-2 border-amber-400 rounded-2xl p-5">
  <div class="font-black text-amber-900">One-Time Bearer Token for {{ new_token.name }}</div>
  <p class="text-xs text-amber-800 mb-2">Copy this secret now. Only its SHA-256 hash is stored in the database.</p>
  <code class="block bg-white p-3 rounded-xl border font-mono text-sm select-all">{{ new_token.token }}</code>
</div>
{% endif %}

<div class="grid lg:grid-cols-2 gap-6">
  <form method="POST" action="/admin/integrations/add" class="bg-white rounded-2xl border p-6 space-y-3">
    <h3 class="font-black">Register External System Client</h3>
    <input name="name" required placeholder="e.g. Existing Hospital Finance ERP" class="w-full h-11 px-3 rounded-xl border">
    <input name="scopes" value="rx:write,billing:read,billing:clear" class="w-full h-11 px-3 rounded-xl border font-mono text-xs">
    <input name="webhook_url" placeholder="Outbound webhook URL (optional, http(s)://...)" class="w-full h-11 px-3 rounded-xl border text-sm">
    <input name="webhook_secret" placeholder="HMAC-SHA256 webhook secret (optional)" class="w-full h-11 px-3 rounded-xl border text-sm">
    <button class="w-full h-12 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Generate Bearer Token</button>
  </form>

  <div class="bg-white rounded-2xl border p-6">
    <h3 class="font-black mb-3">Registered API Clients</h3>
    <div class="divide-y text-xs">
      {% for c in clients %}
      <div class="py-3 flex justify-between items-start gap-2">
        <div>
          <div class="font-bold text-sm">{{ c.name }} <span class="font-mono text-xs text-slate-400">({{ c.token_prefix }}...)</span></div>
          <div class="text-slate-500">Scopes: <span class="font-mono">{{ c.scopes }}</span></div>
          {% if c.webhook_url %}<div class="text-slate-500">Webhook: <span class="font-mono">{{ c.webhook_url }}</span></div>{% endif %}
        </div>
        <form method="POST" action="/admin/integrations/{{ c.id }}/toggle">
          <button class="px-3 py-1 rounded font-bold {% if c.active %}bg-red-50 text-red-700{% else %}bg-emerald-50 text-emerald-700{% endif %}">
            {% if c.active %}Revoke{% else %}Re-enable{% endif %}
          </button>
        </form>
      </div>
      {% else %}<p class="text-slate-400">No external API clients registered.</p>{% endfor %}
    </div>
  </div>
</div>
{% endblock %}""",

"updates.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3">
  <div>
    <h2 class="text-2xl font-black">System Updates &amp; Release Notes</h2>
    <p class="text-sm text-slate-500">Installed software version, support status, safe backup-first checklist, and new LocalCare HMS feature announcements.</p>
  </div>
  <div class="flex flex-wrap gap-2">
    <a href="/admin/compliance" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold">Backups (.hmsbak)</a>
    <form method="POST" action="/admin/updates/check">
      <button class="px-4 py-2 bg-emerald-600 hover:bg-emerald-700 text-white rounded-xl text-sm font-bold">Check for Updates</button>
    </form>
  </div>
</div>

<div class="grid lg:grid-cols-3 gap-5 mb-6">
  <div class="bg-white rounded-2xl border p-5">
    <p class="text-xs uppercase font-bold text-slate-500">Installed Software</p>
    <p class="text-3xl font-black font-mono tabular-nums text-slate-900 mt-1">v{{ hms_version }}</p>
    <p class="text-xs text-slate-500 mt-2">Active modules: <span class="font-mono">{{ enabled_list | join(', ') }}</span></p>
  </div>

  <div class="lg:col-span-2 rounded-2xl border p-5 {{ plan_cls }}">
    <div class="flex flex-wrap justify-between items-start gap-2">
      <div>
        <p class="text-xs uppercase font-bold opacity-80">Support &amp; Updates Entitlement</p>
        <h3 class="text-lg font-black mt-0.5">{{ plan_label }}</h3>
        {% if support_expires_on %}<p class="text-xs mt-1 font-mono">Window date: {{ support_expires_on }}</p>{% endif %}
      </div>
      <div class="text-right text-xs">
        <p class="font-bold">{{ developer_name }}</p>
        <p class="font-mono">{{ developer_contact or 'Contact via Support' }}</p>
      </div>
    </div>
    <p class="text-xs mt-3 opacity-90">
      Always create an encrypted <b>.hmsbak</b> snapshot on Compliance before applying any software update or activating new modules.
      {% if plan_key == 'expired_call' %}Call or WhatsApp your developer above to renew monthly updates (KES 10,000/mo) or unlock new modules.{% else %}Contact your developer whenever you want a new release or department module installed.{% endif %}
    </p>
  </div>
</div>

{% if check_res %}
<div class="mb-6 rounded-2xl border p-5 {% if check_res.ok and check_res.newer %}bg-amber-50 border-amber-300 text-amber-950{% elif check_res.ok %}bg-emerald-50 border-emerald-200 text-emerald-950{% else %}bg-red-50 border-red-200 text-red-900{% endif %}">
  {% if check_res.ok %}
    <div class="flex flex-wrap justify-between items-center gap-2">
      <div>
        <div class="font-black">{% if check_res.newer %}New Version Available: v{{ check_res.latest_version }}{% else %}Up to date (v{{ check_res.latest_version }}){% endif %}</div>
        {% if check_res.latest_title %}<div class="text-xs font-semibold mt-0.5">{{ check_res.latest_title }} ({{ check_res.released_at }})</div>{% endif %}
      </div>
      {% if check_res.newer %}<span class="text-xs font-bold px-3 py-1 rounded-lg bg-white border border-amber-300">Call {{ developer_contact or developer_name }} to schedule update</span>{% endif %}
    </div>
    {% if check_res.latest_highlights %}
    <ul class="mt-2 text-xs space-y-1">
      {% for h in check_res.latest_highlights %}<li>&bull; {{ h }}</li>{% endfor %}
    </ul>
    {% endif %}
  {% else %}
    <div class="text-xs font-bold">Online release check unavailable: {{ check_res.error }}</div>
  {% endif %}
</div>
{% endif %}

<div class="grid lg:grid-cols-3 gap-6">
  <div class="lg:col-span-2 bg-white rounded-2xl border p-6">
    <h3 class="font-black mb-4">LocalCare HMS Release Changelog</h3>
    <div class="space-y-4">
      {% for rel in releases %}
      <div class="pb-4 border-b last:border-0 last:pb-0">
        <div class="flex flex-wrap justify-between items-center gap-2">
          <span class="font-mono text-xs font-bold text-emerald-700">v{{ rel.version }}</span>
          <span class="text-xs text-slate-400">{{ rel.date }}</span>
        </div>
        <h4 class="font-bold text-sm mt-0.5">{{ rel.title }}</h4>
        <ul class="mt-1.5 space-y-1 text-xs text-slate-600">
          {% for h in rel.highlights %}<li>&bull; {{ h }}</li>{% endfor %}
        </ul>
      </div>
      {% endfor %}
    </div>
  </div>

  <div class="bg-white rounded-2xl border p-6 space-y-4">
    <h3 class="font-black">Developer Support &amp; Feed Settings</h3>
    {% if can_manage_policy %}
    <form method="POST" action="/admin/updates/policy" class="space-y-3 text-xs">
      <div>
        <label class="block font-bold mb-1">Support Plan Status</label>
        <select name="support_plan" class="w-full h-10 px-3 rounded-lg border">
          <option value="trial_3mo" {% if plan_key=='trial_3mo' %}selected{% endif %}>3-Month Included Support</option>
          <option value="active_sla" {% if plan_key=='active_sla' %}selected{% endif %}>Active Updates &amp; Support SLA</option>
          <option value="expired_call" {% if plan_key=='expired_call' %}selected{% endif %}>Expired — Prompt Owner to Call</option>
        </select>
      </div>
      <div>
        <label class="block font-bold mb-1">Support / Renewal Date</label>
        <input type="date" name="support_expires_on" value="{{ support_expires_on }}" class="w-full h-10 px-3 rounded-lg border">
      </div>
      <div>
        <label class="block font-bold mb-1">Developer Name</label>
        <input name="developer_name" value="{{ developer_name }}" class="w-full h-10 px-3 rounded-lg border">
      </div>
      <div>
        <label class="block font-bold mb-1">Developer Phone / WhatsApp</label>
        <input name="developer_contact" value="{{ developer_contact }}" class="w-full h-10 px-3 rounded-lg border font-mono">
      </div>
      <div>
        <label class="block font-bold mb-1">Public Release Manifest URL (HTTPS)</label>
        <input name="update_manifest_url" value="{{ manifest_url }}" placeholder="https://your-site.vercel.app/releases.json" class="w-full h-10 px-3 rounded-lg border font-mono">
      </div>
      <button class="w-full h-10 bg-slate-800 hover:bg-black text-white font-bold rounded-lg">Save Update Policy</button>
    </form>
    {% else %}
    <p class="text-xs text-slate-600 leading-relaxed">
      Support SLA status and release feed links are managed by your developer (<span class="font-mono">HMS_DEV_KEY</span> on <a href="/admin/modules" class="underline text-emerald-700 font-semibold">Modules</a>).
    </p>
    <div class="p-3 rounded-xl bg-slate-50 border text-xs space-y-1">
      <div><b>Developer:</b> {{ developer_name }}</div>
      <div><b>Phone / WhatsApp:</b> <span class="font-mono">{{ developer_contact or '-' }}</span></div>
      <div><b>Feed URL:</b> <span class="font-mono break-all">{{ manifest_url or 'Not linked (offline release notes active)' }}</span></div>
    </div>
    {% endif %}
  </div>
</div>
{% endblock %}""",
}

m.NAV.extend([
    ("admin", "/admin/staff", "Staff"),
    ("admin", "/admin/roster", "Duty Roster"),
    ("owner", "/admin/roster", "Duty Roster"),
    ("incharge", "/admin/roster", "Duty Roster"),
    ("*", "/roster", "Duty Roster"),
    ("admin", "/admin/modules", "Modules"),
    ("admin", "/admin/compliance", "Compliance"),
    ("owner", "/admin/compliance", "Compliance"),
    ("admin", "/admin/integrations", "Integrations"),
    ("admin", "/admin/updates", "Updates"),
    ("owner", "/admin/updates", "Updates"),
    ("*", "/account/password", "My password"),
])
