"""
LocalCare HMS - Modular, Offline-First Hospital Management System (Core Gateway)
Multi-hospital customizable, Kenya DHA / ODPC compliant, AfyaConnect Sandbox & Hybrid API ready.

Run locally:
    pip install -r requirements.txt
    python seed.py          # demo database (or python init_prod.py for empty live hospital)
    uvicorn main:app --host 0.0.0.0 --port 8000
"""
import hashlib
import json
import os
import secrets
import sqlite3
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import DictLoader, Environment
from markupsafe import Markup
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

import core_db as cdb
import crypto_utils as cu
import dha_sync as ds

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("HMS_DB", os.path.join(HERE, "hospital.db"))
STATIC_DIR = os.path.join(HERE, "static")
NOW = cdb.NOW
TODAY = cdb.TODAY
OPD_PREFIX = "OPD"

hash_password = cu.hash_password
verify_password = cu.verify_password
audit = cdb.audit
get_facility_settings = cdb.get_facility_settings

# ------------------------------------------------------------------ Modules Config
ALL_CORE_MODULES = ("clinical", "lab", "imaging", "pharmacy", "billing", "sha", "store", "inpatient", "maternity", "theatre")

MODULE_PRESETS: Dict[str, Tuple[str, List[str]]] = {
    "full_hospital": ("Full Hospital HMIS (All Modules)", ["clinical", "lab", "imaging", "pharmacy", "billing", "sha", "store", "inpatient", "maternity", "theatre"]),
    "maternity_outpatient": ("Maternity, ANC & Outpatient Clinic", ["clinical", "maternity", "lab", "pharmacy", "billing", "sha"]),
    "standalone_store": ("Standalone Main Store / Warehouse", ["store"]),
    "pharmacy_only": ("Pharmacy / Chemist Only (POS + Billing)", ["pharmacy", "billing"]),
    "pharmacy_store": ("Pharmacy + Main Store (with Billing)", ["pharmacy", "store", "billing"]),
    "lab_only": ("Standalone Laboratory", ["lab"]),
    "radiology_only": ("Standalone Radiology / Imaging", ["imaging", "billing"]),
    "outpatient_core": ("Outpatient Clinical + SHA Core", ["clinical", "billing", "sha"]),
}


def load_enabled_modules() -> set:
    env_mods = os.environ.get("HMS_MODULES", "").strip()
    if env_mods:
        return {x.strip().lower() for x in env_mods.split(",") if x.strip()}
    mod_file = os.path.join(HERE, "modules.json")
    if os.path.exists(mod_file):
        try:
            with open(mod_file, encoding="utf-8") as f:
                data = json.load(f)
                return {str(x).strip().lower() for x in data.get("modules", []) if str(x).strip()}
        except Exception:
            pass
    return set(ALL_CORE_MODULES)


ENABLED = load_enabled_modules()


def sync_enabled_modules(con: Optional[sqlite3.Connection] = None, fac: Optional[dict] = None) -> set:
    """Sync active ENABLED set from DB facility license (or env/modules.json fallback)."""
    raw = ""
    if fac is not None:
        raw = str(fac.get("licensed_modules") or "").strip()
    elif con is not None:
        try:
            row = con.execute("SELECT value FROM settings WHERE key='licensed_modules'").fetchone()
            raw = str(row[0]).strip() if row else ""
        except Exception:
            raw = ""
    if raw:
        mods = {x.strip().lower() for x in raw.split(",") if x.strip() in ALL_CORE_MODULES}
        if mods:
            ENABLED.clear()
            ENABLED.update(mods)
            return ENABLED
    mods = load_enabled_modules()
    ENABLED.clear()
    ENABLED.update(mods)
    return ENABLED

MODULE_PATHS = [
    ("/reception", "clinical"),
    ("/triage", "clinical"),
    ("/doctor", "clinical"),
    ("/nurse", "clinical"),
    ("/observation", "clinical"),
    ("/handover", "clinical"),
    ("/outreach", "clinical"),
    ("/wards", "inpatient"),
    ("/maternity", "maternity"),
    ("/theatre", "theatre"),
    ("/lab", "lab"),
    ("/imaging", "imaging"),
    ("/pharmacy", "pharmacy"),
    ("/billing", "billing"),
    ("/prices", "billing"),
    ("/finance/pending", "sha"),
    ("/finance", "sha"),
    ("/store", "store"),
]

ROLE_MODULE = {
    "reception": "clinical",
    "doctor": "clinical",
    "nurse": "clinical",
    "lab": "lab",
    "radiographer": "imaging",
    "pharmacy": "pharmacy",
    "storekeeper": "store",
    "incharge": "store",
    "approver": "store",
}

STATION_LABELS = {
    "reception": "Reception", "finance_eligibility": "Finance (SHA check)", "triage": "Triage",
    "doctor": "Doctor", "lab": "Lab", "imaging": "Imaging / X-Ray", "nurse": "Nurse",
    "ward": "Inpatient Ward", "finance_billing": "Finance (bill)",
    "pharmacy": "Pharmacy", "observation": "Observation", "done": "Done",
}

NAV: List[Tuple[str, str, str]] = [
    ("reception", "/reception", "1. Reception"),
    ("finance", "/finance", "2. SHA Check"),
    ("nurse", "/triage", "3. Triage"),
    ("doctor", "/doctor", "4. Doctor"),
    ("nurse", "/wards", "Wards & Beds"),
    ("doctor", "/wards", "Wards & Beds"),
    ("nurse", "/outreach", "Home Care Outreach"),
    ("doctor", "/outreach", "Home Care Outreach"),
    ("radiographer", "/imaging", "Imaging"),
    ("doctor", "/imaging", "Imaging"),
    ("lab", "/imaging", "Imaging"),
    ("reception", "/reception/old-records", "Old records"),
]
ROLE_HOME: Dict[str, str] = {
    "reception": "/reception",
    "finance": "/finance" if "sha" in ENABLED else "/billing/credits",
    "nurse": "/triage",
    "doctor": "/doctor",
    "lab": "/lab",
    "radiographer": "/imaging",
    "pharmacy": "/pharmacy",
    "storekeeper": "/store" if "store" in ENABLED else "/home",
    "incharge": "/incharge" if ("store" in ENABLED or "pharmacy" in ENABLED) else "/home",
    "approver": "/incharge" if ("store" in ENABLED or "pharmacy" in ENABLED) else "/home",
    "owner": "/owner",
    "admin": "/admin",
}


def home_for_user(role: str, active_mods: Optional[set] = None) -> str:
    mods = active_mods if active_mods is not None else ENABLED
    if role in ("reception", "nurse", "doctor"):
        return ROLE_HOME[role] if "clinical" in mods else ("/maternity" if "maternity" in mods else "/home")
    if role == "finance":
        if "sha" in mods:
            return "/finance"
        if "billing" in mods:
            return "/billing/credits"
        return "/home"
    if role == "lab":
        return "/lab" if "lab" in mods else "/home"
    if role == "radiographer":
        return "/imaging" if "imaging" in mods else "/home"
    if role == "pharmacy":
        return "/pharmacy" if "pharmacy" in mods else "/home"
    if role == "storekeeper":
        return "/store" if "store" in mods else "/home"
    if role in ("incharge", "approver"):
        return "/incharge" if ("store" in mods or "pharmacy" in mods) else "/home"
    if role == "owner":
        return "/owner"
    if role == "admin":
        return "/admin"
    return ROLE_HOME.get(role, "/home")
REFERRED_FROM = [
    ("none", "Not referred"), ("community_unit", "From community unit"),
    ("other_facility", "From another facility"), ("within", "From within this facility"),
]
TB_OPTIONS = [
    ("presumed_tb", "1. Presumed TB"), ("no_signs", "2. No signs"),
    ("on_tb_treatment", "3. On TB treatment"), ("not_done", "4. Not done"),
]
MALARIA_OPTIONS = [
    ("", "Not recorded"),
    ("symptoms_not_tested", "1. Presenting with symptoms, NOT tested"),
    ("rdt_negative", "2. RDT tested (-ve)"), ("microscopy_negative", "3. Microscopy tested (-ve)"),
    ("rdt_positive", "4. RDT tested (+ve)"), ("microscopy_positive", "5. Microscopy tested (+ve)"),
]

# ------------------------------------------------------------------ Rate Limiter
_RATE_BUCKETS: Dict[str, List[float]] = {}


def check_rate_limit(key: str, limit: int, window_seconds: int = 60) -> bool:
    now = time.time()
    bucket = [t for t in _RATE_BUCKETS.get(key, []) if now - t < window_seconds]
    if len(bucket) >= limit:
        _RATE_BUCKETS[key] = bucket
        return False
    bucket.append(now)
    _RATE_BUCKETS[key] = bucket
    return True


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if fwd:
        return fwd[:64]
    return request.client.host if request.client else "unknown"


# ------------------------------------------------------------------ Database & Migrations
_MIGRATED_PATHS = set()


def get_db():
    con = cdb.get_connection(DB_PATH)
    if DB_PATH not in _MIGRATED_PATHS:
        try:
            cdb.migrate_db(con)
            _MIGRATED_PATHS.add(DB_PATH)
        except Exception:
            pass
    try:
        yield con
    finally:
        con.close()


def move(con, visit_id, frm, to, user_id, note=None):
    con.execute(
        f"INSERT INTO visit_events(visit_id, from_station, to_station, by_user_id, note, at) VALUES (?,?,?,?,?,{NOW})",
        (visit_id, frm, to, user_id, note),
    )


# ------------------------------------------------------------------ Security & Auth
def load_secret():
    env_sec = os.environ.get("HMS_SECRET", "").strip()
    if env_sec:
        return env_sec
    path = os.path.join(HERE, "secret.key")
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            f.write(secrets.token_hex(32))
    with open(path, encoding="utf-8") as f:
        return f.read().strip()


class NotLoggedIn(Exception):
    pass


class MustChangePassword(Exception):
    pass


class NeedsOnboarding(Exception):
    pass


def _ensure_csrf(request: Request) -> str:
    tok = request.session.get("csrf_token")
    if not tok:
        tok = secrets.token_urlsafe(24)
        request.session["csrf_token"] = tok
    return tok


async def verify_csrf(request: Request):
    """Validate per-session CSRF token on every browser POST (exempting /api/v1/* Bearer endpoints)."""
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return
    if request.url.path.startswith("/api/v1/"):
        return
    expected = request.session.get("csrf_token")
    if not expected:
        raise HTTPException(status_code=403, detail="Missing session security token. Reload the page and try again.")
    provided = request.headers.get("X-CSRF-Token")
    if not provided:
        ct = request.headers.get("content-type", "")
        if "application/x-www-form-urlencoded" in ct or "multipart/form-data" in ct:
            form = await request.form()
            provided = str(form.get("csrf_token") or "")
    if not provided or not secrets.compare_digest(expected, provided):
        raise HTTPException(status_code=403, detail="Security token mismatch. Reload the page and try again.")


def _module_for_path(path: str) -> Optional[str]:
    for prefix, mod in MODULE_PATHS:
        if path == prefix or path.startswith(prefix + "/"):
            return mod
    return None


def _password_expired(user_row, fac: dict) -> bool:
    try:
        max_days = int(fac.get("password_max_age_days", "90") or "0")
    except ValueError:
        max_days = 90
    if max_days <= 0:
        return False
    last_chg = user_row["last_password_change"]
    if not last_chg:
        return True
    try:
        dt = datetime.strptime(last_chg[:19], "%Y-%m-%d %H:%M:%S")
        return (datetime.now() - dt).days >= max_days
    except Exception:
        return False


def has_perm(user: dict, perm_key: str, shift_check: Optional[str] = None) -> bool:
    """Check granular sub-role permission with optional shift scope + backwards-compatible role defaults."""
    rset = set(user.get("roles") or [user.get("role", "")])
    if "admin" in rset or "owner" in rset:
        return True
    pmap = user.get("permissions") or {}
    if perm_key in pmap:
        scope = pmap[perm_key]
        if scope == "all" or shift_check is None or scope == shift_check:
            return True
    if perm_key in ("approve_requisition", "approve_pharmacy_batch", "approve_purchase") and (rset & {"incharge", "approver"}):
        return True
    if perm_key == "approve_lpo" and (rset & {"incharge", "approver", "doctor"}):
        return True
    if perm_key == "approve_void" and "finance" in rset:
        return True
    if perm_key == "manage_roster" and "incharge" in rset:
        return True
    if perm_key == "night_pharmacy_incharge" and "pharmacy" in rset:
        return True
    return False


def require(*roles, allow_pw_change: bool = False, perms: Tuple[str, ...] = ()):
    """Enforce active module, session validity, idle timeout, forced/expired password change, and multi-role + granular sub-role RBAC."""
    def dep(request: Request, con: sqlite3.Connection = Depends(get_db)):
        fac = get_facility_settings(con)
        sync_enabled_modules(con, fac)
        if fac.get("onboarding_complete") == "0":
            raise NeedsOnboarding()

        mod = _module_for_path(request.url.path)
        if mod and mod not in ENABLED:
            raise HTTPException(status_code=404, detail="This module is not enabled for this facility.")

        uid = request.session.get("user_id")
        if not uid:
            raise NotLoggedIn()

        try:
            idle_limit = max(60, int(fac.get("idle_timeout_seconds", "600") or "600"))
        except ValueError:
            idle_limit = 600

        last = request.session.get("last_seen")
        if last is None or (time.time() - last) > idle_limit:
            con.execute(f"INSERT INTO login_log(user_id, action, ip_address, at) VALUES (?,?,?,{NOW})",
                        (uid, "logout", client_ip(request)))
            con.commit()
            request.session.clear()
            flash(request, "Locked due to inactivity. Please sign in again.", "err")
            raise NotLoggedIn()
        request.session["last_seen"] = time.time()

        row = con.execute(
            "SELECT id, name, username, role, shift, reg_no, active, must_change_password, last_password_change"
            " FROM users WHERE id=? AND active=1",
            (uid,),
        ).fetchone()
        if not row:
            request.session.clear()
            raise NotLoggedIn()

        user = dict(row)
        rset = {r["role"] for r in con.execute("SELECT role FROM user_roles WHERE user_id=?", (uid,)).fetchall()}
        rset.add(user["role"])
        user["roles"] = sorted(rset)
        prows = con.execute(
            "SELECT perm_key, shift_scope FROM user_permissions WHERE user_id=?",
            (uid,),
        ).fetchall()
        user["permissions"] = {pr["perm_key"]: pr["shift_scope"] for pr in prows}

        if not allow_pw_change and (user["must_change_password"] or _password_expired(user, fac)):
            if user["must_change_password"]:
                flash(request, "You must set a new password before continuing.", "err")
            else:
                flash(request, "Your password has expired under facility security policy. Please update it.", "err")
            raise MustChangePassword()

        if roles and "*" not in roles and "admin" not in rset:
            pset = set(user["permissions"].keys())
            if not ((rset & set(roles)) or (perms and (pset & set(perms)))):
                raise HTTPException(status_code=403, detail="Your account cannot open this screen.")
        return user
    return dep


# ------------------------------------------------------------------ App Setup & Middleware
os.makedirs(STATIC_DIR, exist_ok=True)
app = FastAPI(title="LocalCare HMS", dependencies=[Depends(verify_csrf)])


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    if not request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com https://unpkg.com; "
            "style-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com; "
            "img-src 'self' data:; "
            "connect-src 'self';"
        )
    return response


app.add_middleware(
    SessionMiddleware,
    secret_key=load_secret(),
    max_age=12 * 3600,
    same_site="lax",
    https_only=os.environ.get("HMS_HTTPS_ONLY", "0") == "1",
)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
LOCAL_ASSETS = (
    os.path.exists(os.path.join(STATIC_DIR, "tailwind.js"))
    and os.path.exists(os.path.join(STATIC_DIR, "htmx.min.js"))
)


def flash(request: Request, text: str, kind: str = "ok"):
    request.session["flash"] = [kind, text]


PERM_NAV: List[Tuple[str, str, str]] = [
    ("night_pharmacy_incharge", "/pharmacy", "Pharmacy Counter"),
    ("approve_lpo", "/incharge", "In-Charge"),
    ("approve_purchase", "/incharge", "In-Charge"),
    ("approve_requisition", "/incharge", "In-Charge"),
    ("approve_pharmacy_batch", "/incharge", "In-Charge"),
    ("manage_roster", "/admin/roster", "Duty Roster"),
]

ADMIN_RAIL_CORE = {"/admin", "/admin/staff", "/admin/roster"}


def _nav_for_user(user: dict, fac: dict) -> List[Tuple[str, str]]:
    rset = set(user.get("roles") or [user["role"]])
    pset = set((user.get("permissions") or {}).keys())
    is_admin = "admin" in rset
    seen = set()
    items = []
    # Admin Hub sits first for Admins for quick categorized access without stacking 8 separate admin rail icons
    if is_admin:
        seen.add("/admin")
        items.append(("/admin", "Admin Control Hub"))
    for role, p, label in NAV:
        mod = _module_for_path(p)
        if mod and mod not in ENABLED:
            continue
        if p == "/billing" and fac.get("billing_mode") == "external" and not is_admin:
            continue
        # Consolidate secondary /admin/* links under Admin Control Hub in the compact icon rail
        if p.startswith("/admin/") and p not in ADMIN_RAIL_CORE and is_admin:
            continue
        if p == "/roster" and "/admin/roster" in seen:
            continue
        if is_admin or role == "*" or role in rset:
            if p not in seen:
                seen.add(p)
                items.append((p, label))
    for perm_k, p, label in PERM_NAV:
        if perm_k in pset and p not in seen:
            mod = _module_for_path(p)
            if mod and mod not in ENABLED:
                continue
            seen.add(p)
            items.append((p, label))
    return items


def _nav_group_name(p: str) -> str:
    if p == "/owner":
        return "Executive"
    if p == "/incharge":
        return "Approvals"
    if p.startswith("/maternity") or p.startswith("/theatre"):
        return "Maternity & Theatre"
    if p.startswith("/store"):
        return "Store"
    if p.startswith("/lab") or p.startswith("/imaging") or p.startswith("/pharmacy"):
        return "Lab & Pharmacy"
    if p.startswith("/finance") or p.startswith("/billing") or p.startswith("/prices") or p.startswith("/reports"):
        return "Billing & Reports"
    if p.startswith("/admin") or p == "/roster":
        return "Admin"
    if p.startswith("/account"):
        return "Account"
    return "Clinical"


def _nav_group_tag(group_name: str) -> str:
    return {
        "Executive": "KPI",
        "Approvals": "APR",
        "Clinical": "CLN",
        "Maternity & Theatre": "MAT",
        "Lab & Pharmacy": "LAB",
        "Billing & Reports": "BIL",
        "Store": "STR",
        "Admin": "ADM",
        "Account": "ACC",
    }.get(group_name, "")


def _nav_icon(p: str) -> Markup:
    """Return a clean 20x20 inline SVG icon for the compact 64px left icon rail."""
    paths = {
        "/owner": '<path stroke-linecap="round" stroke-linejoin="round" d="M3 13.5l5.5-5.5 4 4L21 4m0 0h-5.25M21 4v5.25"/><path stroke-linecap="round" stroke-linejoin="round" d="M4 19.5h16"/>',
        "/incharge": '<path stroke-linecap="round" stroke-linejoin="round" d="M9 12.75L11.25 15 15 9.75M12 3l7.5 4.5v5.25c0 4.2-3 7.5-7.5 8.25-4.5-.75-7.5-4.05-7.5-8.25V7.5L12 3z"/>',
        "/reception": '<path stroke-linecap="round" stroke-linejoin="round" d="M18 7.5v3m0 0v3m0-3h3m-3 0h-3M12 11.25a3.75 3.75 0 11-7.5 0 3.75 3.75 0 017.5 0zM3.75 19.5a6.75 6.75 0 0113.5 0"/>',
        "/reception/old-records": '<path stroke-linecap="round" stroke-linejoin="round" d="M20.25 7.5l-.625 10.632a2.25 2.25 0 01-2.247 2.118H6.622a2.25 2.25 0 01-2.247-2.118L3.75 7.5M10 11.25h4M3.375 7.5h17.25c.621 0 1.125-.504 1.125-1.125v-1.5c0-.621-.504-1.125-1.125-1.125H3.375c-.621 0-1.125.504-1.125 1.125v1.5c0 .621.504 1.125 1.125 1.125z"/>',
        "/triage": '<path stroke-linecap="round" stroke-linejoin="round" d="M21 8.25c0-2.485-2.099-4.5-4.688-4.5-1.935 0-3.597 1.126-4.312 2.733-.715-1.607-2.377-2.733-4.313-2.733C5.1 3.75 3 5.765 3 8.25c0 7.22 9 12 9 12s9-4.78 9-12z"/>',
        "/doctor": '<path stroke-linecap="round" stroke-linejoin="round" d="M9 12h6m-3-3v6m-6 5.25h12A2.25 2.25 0 0020.25 18V6A2.25 2.25 0 0018 3.75H6A2.25 2.25 0 003.75 6v12A2.25 2.25 0 006 20.25z"/>',
        "/wards": '<path stroke-linecap="round" stroke-linejoin="round" d="M3 7.5V19.5M21 12v7.5M3 15h18M7.5 11.25a1.5 1.5 0 100-3 1.5 1.5 0 000 3zm4.5 0h7.5A1.5 1.5 0 0121 12.75V15H12v-3.75z"/>',
        "/outreach": '<path stroke-linecap="round" stroke-linejoin="round" d="M8.25 21v-4.875c0-.621.504-1.125 1.125-1.125h5.25c.621 0 1.125.504 1.125 1.125V21m-8.25 0H4.5A2.25 2.25 0 012.25 18.75V10.5l9.75-7.5 9.75 7.5v8.25a2.25 2.25 0 01-2.25 2.25h-3.75m-6-9.75h4.5m-2.25-2.25v4.5"/>',
        "/maternity": '<path stroke-linecap="round" stroke-linejoin="round" d="M15.75 6a3.75 3.75 0 11-7.5 0 3.75 3.75 0 017.5 0zM4.5 20.25a7.5 7.5 0 0115 0"/><path stroke-linecap="round" stroke-linejoin="round" d="M12 13.5v4.5m-2.25-2.25h4.5"/>',
        "/maternity/immunisation": '<path stroke-linecap="round" stroke-linejoin="round" d="M19.5 4.5l-2.25 2.25m0 0l-9 9L5.25 18.75 4.5 19.5m12.75-12.75l2.25 2.25M9 12l3 3m-5.25 2.25l-1.5 1.5"/>',
        "/theatre": '<path stroke-linecap="round" stroke-linejoin="round" d="M12 3v3m0 0a5 5 0 00-5 5h10a5 5 0 00-5-5zm-6 9h12m-9 3l1.5 3m3-3l-1.5 3"/>',
        "/nurse": '<path stroke-linecap="round" stroke-linejoin="round" d="M19.5 4.5l-4.5 4.5m0 0l-6 6-3 3m9-9l2.25 2.25m-4.5-4.5L11.25 4.5M9 15l-4.5 4.5M15 9l4.5-4.5"/>',
        "/observation": '<path stroke-linecap="round" stroke-linejoin="round" d="M2.25 12l8.954-8.955a1.125 1.125 0 011.591 0L21.75 12M4.5 9.75v10.125A1.125 1.125 0 005.625 21H9.75v-4.875A1.125 1.125 0 0110.875 15h2.25a1.125 1.125 0 011.125 1.125V21h4.125A1.125 1.125 0 0019.5 19.875V9.75"/>',
        "/handover": '<path stroke-linecap="round" stroke-linejoin="round" d="M12 6v6h4.5m4.5 0a9 9 0 11-18 0 9 9 0 0118 0z"/>',
        "/lab": '<path stroke-linecap="round" stroke-linejoin="round" d="M9.75 3.104v5.714a2.25 2.25 0 01-.659 1.591L5 14.5M9.75 3.104c-.251.023-.501.05-.75.082m.75-.082a24.301 24.301 0 014.5 0m0 0v5.714a2.25 2.25 0 00.659 1.591L19 14.5M14.25 3.104c.251.023.501.05.75.082M5 14.5l-.94.94A2.25 2.25 0 005.652 19.25h12.696a2.25 2.25 0 001.591-3.81L19 14.5M5 14.5h14"/>',
        "/imaging": '<path stroke-linecap="round" stroke-linejoin="round" d="M4.5 4.5h15a1.5 1.5 0 011.5 1.5v12a1.5 1.5 0 01-1.5 1.5h-15A1.5 1.5 0 013 18V6a1.5 1.5 0 011.5-1.5zm4.5 4.5v6m6-6v6m-6-3h6"/>',
        "/pharmacy": '<path stroke-linecap="round" stroke-linejoin="round" d="M10.5 6.75l6.75 6.75a3.182 3.182 0 01-4.5 4.5l-6.75-6.75a3.182 3.182 0 014.5-4.5zM8.25 11.25l4.5-4.5"/>',
        "/pharmacy/drugs": '<path stroke-linecap="round" stroke-linejoin="round" d="M20.25 6.375c0 2.278-3.694 4.125-8.25 4.125S3.75 8.653 3.75 6.375m16.5 0c0-2.278-3.694-4.125-8.25-4.125S3.75 4.097 3.75 6.375m16.5 0v11.25c0 2.278-3.694 4.125-8.25 4.125s-8.25-1.847-8.25-4.125V6.375"/>',
        "/pharmacy/stock-sheet": '<path stroke-linecap="round" stroke-linejoin="round" d="M9 12h6m-6 4h6M7.5 3.75h9a2.25 2.25 0 012.25 2.25v12a2.25 2.25 0 01-2.25 2.25h-9A2.25 2.25 0 015.25 18V6A2.25 2.25 0 017.5 3.75z"/>',
        "/pharmacy/stock-take": '<path stroke-linecap="round" stroke-linejoin="round" d="M9 12.75L11.25 15 15 9.75M7.5 4.5h9A2.25 2.25 0 0118.75 6.75v10.5a2.25 2.25 0 01-2.25 2.25h-9A2.25 2.25 0 015.25 17.25V6.75A2.25 2.25 0 017.5 4.5z"/>',
        "/pharmacy/labels": '<path stroke-linecap="round" stroke-linejoin="round" d="M9.568 3H5.25A2.25 2.25 0 003 5.25v4.318c0 .597.237 1.17.659 1.591l9.581 9.581c.699.699 1.78.872 2.607.33a18.095 18.095 0 005.223-5.223c.542-.827.369-1.908-.33-2.607L11.16 3.66A2.25 2.25 0 009.568 3z"/>',
        "/finance": '<path stroke-linecap="round" stroke-linejoin="round" d="M9 12.75L11.25 15 15 9.75m-6-6h6a2.25 2.25 0 012.25 2.25v12A2.25 2.25 0 0115 19.5H9a2.25 2.25 0 01-2.25-2.25v-12A2.25 2.25 0 019 3.75z"/>',
        "/finance/pending": '<path stroke-linecap="round" stroke-linejoin="round" d="M12 9v3.75m0 3.75h.008v.008H12v-.008zM21 12a9 9 0 11-18 0 9 9 0 0118 0z"/>',
        "/billing": '<path stroke-linecap="round" stroke-linejoin="round" d="M2.25 8.25h19.5M2.25 9h19.5m-16.5 5.25h6m-6 2.25h3m-3.75 3h15a2.25 2.25 0 002.25-2.25V6.75A2.25 2.25 0 0019.5 4.5h-15a2.25 2.25 0 00-2.25 2.25v10.5A2.25 2.25 0 004.5 19.5z"/>',
        "/billing/unpaid": '<path stroke-linecap="round" stroke-linejoin="round" d="M12 6v12m-3-2.818l.879.659c1.171.879 3.07.879 4.242 0 1.172-.879 1.172-2.303 0-3.182C13.536 12.219 12.768 12 12 12c-.725 0-1.45-.22-2.003-.659-1.106-.879-1.106-2.303 0-3.182s2.9-.879 4.006 0l.415.33"/>',
        "/billing/daily": '<path stroke-linecap="round" stroke-linejoin="round" d="M3 13.125C3 12.504 3.504 12 4.125 12h2.25c.621 0 1.125.504 1.125 1.125v6.75C7.5 20.496 6.996 21 6.375 21h-2.25A1.125 1.125 0 013 19.875v-6.75zM9.75 8.625c0-.621.504-1.125 1.125-1.125h2.25c.621 0 1.125.504 1.125 1.125v11.25c0 .621-.504 1.125-1.125 1.125h-2.25a1.125 1.125 0 01-1.125-1.125V8.625zM16.5 4.125c0-.621.504-1.125 1.125-1.125h2.25C20.496 3 21 3.504 21 4.125v15.75c0 .621-.504 1.125-1.125 1.125h-2.25a1.125 1.125 0 01-1.125-1.125V4.125z"/>',
        "/billing/credits": '<path stroke-linecap="round" stroke-linejoin="round" d="M2.25 18.75a60.07 60.07 0 0115.797 2.101c.727.198 1.453-.342 1.453-1.096V18.75M3.75 4.5v.75A.75.75 0 013 6h-.75m0 0v-.375c0-.621.504-1.125 1.125-1.125H20.25M2.25 6v9m18-10.5v.75c0 .414.336.75.75.75h.75"/>',
        "/prices": '<path stroke-linecap="round" stroke-linejoin="round" d="M9.568 3H5.25A2.25 2.25 0 003 5.25v4.318c0 .597.237 1.17.659 1.591l9.581 9.581c.699.699 1.78.872 2.607.33a18.095 18.095 0 005.223-5.223c.542-.827.369-1.908-.33-2.607L11.16 3.66A2.25 2.25 0 009.568 3z"/><circle cx="7.5" cy="7.5" r="1"/>',
        "/reports/moh-sha": '<path stroke-linecap="round" stroke-linejoin="round" d="M19.5 14.25v-2.625a3.375 3.375 0 00-3.375-3.375h-1.5A1.125 1.125 0 0113.5 7.125v-1.5a3.375 3.375 0 00-3.375-3.375H8.25m0 12.75h7.5m-7.5 3H12M10.5 2.25H5.625c-.621 0-1.125.504-1.125 1.125v17.25c0 .621.504 1.125 1.125 1.125h12.75c.621 0 1.125-.504 1.125-1.125V11.25a9 9 0 00-9-9z"/>',
        "/store": '<path stroke-linecap="round" stroke-linejoin="round" d="M21 7.5l-9-5.25L3 7.5m18 0l-9 5.25m9-5.25v9l-9 5.25M3 7.5l9 5.25M3 7.5v9l9 5.25m0-9v9"/>',
        "/store/requisitions": '<path stroke-linecap="round" stroke-linejoin="round" d="M7.5 21L3 16.5m0 0L7.5 12M3 16.5h13.5m0-13.5L21 7.5m0 0L16.5 12M21 7.5H7.5"/>',
        "/store/lpos": '<path stroke-linecap="round" stroke-linejoin="round" d="M15.75 10.5V6a3.75 3.75 0 10-7.5 0v4.5m11.356-1.993l1.263 12c.07.665-.45 1.243-1.119 1.243H4.25a1.125 1.125 0 01-1.12-1.243l1.264-12A1.125 1.125 0 015.513 7.5h12.974c.576 0 1.059.435 1.119 1.007z"/>',
        "/store/equipment": '<path stroke-linecap="round" stroke-linejoin="round" d="M11.42 15.17L17.25 21A2.652 2.652 0 0021 17.25l-5.877-5.877M11.42 15.17l2.496-3.03c.317-.384.74-.626 1.208-.766M11.42 15.17l-4.655 5.653a2.548 2.548 0 11-3.586-3.586l6.837-5.63"/>',
        "/store/ledger": '<path stroke-linecap="round" stroke-linejoin="round" d="M12 6.042A8.967 8.967 0 006 3.75c-1.052 0-2.062.18-3 .512v14.25A8.987 8.987 0 016 18c2.305 0 4.408.867 6 2.292m0-14.25a8.966 8.966 0 016-2.292c1.052 0 2.062.18 3 .512v14.25A8.987 8.987 0 0018 18a8.967 8.967 0 00-6 2.292m0-14.25v14.25"/>',
        "/store/stock-take": '<path stroke-linecap="round" stroke-linejoin="round" d="M9 12.75L11.25 15 15 9.75M7.5 4.5h9A2.25 2.25 0 0118.75 6.75v10.5a2.25 2.25 0 01-2.25 2.25h-9A2.25 2.25 0 015.25 17.25V6.75A2.25 2.25 0 017.5 4.5z"/>',
        "/store/import": '<path stroke-linecap="round" stroke-linejoin="round" d="M3 16.5v2.25A2.25 2.25 0 005.25 21h13.5A2.25 2.25 0 0021 18.75V16.5m-13.5-9L12 3m0 0l4.5 4.5M12 3v13.5"/>',
        "/store/labels": '<path stroke-linecap="round" stroke-linejoin="round" d="M9.568 3H5.25A2.25 2.25 0 003 5.25v4.318c0 .597.237 1.17.659 1.591l9.581 9.581c.699.699 1.78.872 2.607.33a18.095 18.095 0 005.223-5.223c.542-.827.369-1.908-.33-2.607L11.16 3.66A2.25 2.25 0 009.568 3z"/>',
        "/store/reports": '<path stroke-linecap="round" stroke-linejoin="round" d="M10.5 6a7.5 7.5 0 107.5 7.5h-7.5V6z"/><path stroke-linecap="round" stroke-linejoin="round" d="M13.5 10.5H21A7.5 7.5 0 0013.5 3v7.5z"/>',
        "/admin": '<path stroke-linecap="round" stroke-linejoin="round" d="M3.75 6A2.25 2.25 0 016 3.75h2.25A2.25 2.25 0 0110.5 6v2.25a2.25 2.25 0 01-2.25 2.25H6a2.25 2.25 0 01-2.25-2.25V6zm9.75 0a2.25 2.25 0 012.25-2.25H18A2.25 2.25 0 0120.25 6v2.25A2.25 2.25 0 0118 10.5h-2.25a2.25 2.25 0 01-2.25-2.25V6zm-9.75 9.75A2.25 2.25 0 016 13.5h2.25a2.25 2.25 0 012.25 2.25V18a2.25 2.25 0 01-2.25 2.25H6A2.25 2.25 0 013.75 18v-2.25zm9.75 0a2.25 2.25 0 012.25-2.25H18a2.25 2.25 0 012.25 2.25V18A2.25 2.25 0 0118 20.25h-2.25a2.25 2.25 0 01-2.25-2.25v-2.25z"/>',
        "/admin/staff": '<path stroke-linecap="round" stroke-linejoin="round" d="M15 19.128a9.38 9.38 0 002.625.372 9.337 9.337 0 004.121-.952 4.125 4.125 0 00-7.533-2.493M15 19.128v-.003c0-1.113-.285-2.16-.786-3.07M15 19.128v.106A12.318 12.318 0 018.624 21c-2.331 0-4.512-.645-6.374-1.766l-.001-.109a6.375 6.375 0 0111.964-3.07M12 6.375a3.375 3.375 0 11-6.75 0 3.375 3.375 0 016.75 0zm8.25 2.25a2.625 2.625 0 11-5.25 0 2.625 2.625 0 015.25 0z"/>',
        "/admin/roster": '<path stroke-linecap="round" stroke-linejoin="round" d="M6.75 3v2.25M17.25 3v2.25M3 18.75V7.5a2.25 2.25 0 012.25-2.25h13.5A2.25 2.25 0 0121 7.5v11.25m-18 0A2.25 2.25 0 005.25 21h13.5A2.25 2.25 0 0021 18.75m-18 0v-7.5A2.25 2.25 0 015.25 9h13.5A2.25 2.25 0 0121 11.25v7.5"/>',
        "/roster": '<path stroke-linecap="round" stroke-linejoin="round" d="M6.75 3v2.25M17.25 3v2.25M3 18.75V7.5a2.25 2.25 0 012.25-2.25h13.5A2.25 2.25 0 0121 7.5v11.25m-18 0A2.25 2.25 0 005.25 21h13.5A2.25 2.25 0 0021 18.75m-18 0v-7.5A2.25 2.25 0 015.25 9h13.5A2.25 2.25 0 0121 11.25v7.5"/>',
        "/admin/modules": '<path stroke-linecap="round" stroke-linejoin="round" d="M3.75 6A2.25 2.25 0 016 3.75h2.25A2.25 2.25 0 0110.5 6v2.25a2.25 2.25 0 01-2.25 2.25H6a2.25 2.25 0 01-2.25-2.25V6zm0 9.75A2.25 2.25 0 016 13.5h2.25a2.25 2.25 0 012.25 2.25V18a2.25 2.25 0 01-2.25 2.25H6A2.25 2.25 0 013.75 18v-2.25zM13.5 6a2.25 2.25 0 012.25-2.25H18A2.25 2.25 0 0120.25 6v2.25A2.25 2.25 0 0118 10.5h-2.25a2.25 2.25 0 01-2.25-2.25V6zm0 9.75a2.25 2.25 0 012.25-2.25H18a2.25 2.25 0 012.25 2.25V18A2.25 2.25 0 0118 20.25h-2.25a2.25 2.25 0 01-2.25-2.25v-2.25z"/>',
        "/admin/compliance": '<path stroke-linecap="round" stroke-linejoin="round" d="M12 3l8.25 3.75v5.25c0 5.05-3.44 9.57-8.25 10.75-4.81-1.18-8.25-5.7-8.25-10.75V6.75L12 3z"/><path stroke-linecap="round" stroke-linejoin="round" d="M9.5 12.25l1.75 1.75 3.5-3.75"/>',
        "/admin/integrations": '<path stroke-linecap="round" stroke-linejoin="round" d="M13.19 8.688a4.5 4.5 0 011.242 7.244l-4.5 4.5a4.5 4.5 0 01-6.364-6.364l1.757-1.757m13.35-.622l1.757-1.757a4.5 4.5 0 00-6.364-6.364l-4.5 4.5a4.5 4.5 0 001.242 7.244"/>',
        "/admin/updates": '<path stroke-linecap="round" stroke-linejoin="round" d="M16.023 9.348h4.992v-.001M2.985 19.644v-4.992m0 0h4.992m-4.993 0l3.181 3.183a8.25 8.25 0 0013.803-3.7M4.031 9.865a8.25 8.25 0 0113.803-3.7l3.181 3.182m0-4.991v4.99"/>',
        "/admin/settings": '<path stroke-linecap="round" stroke-linejoin="round" d="M9.594 3.94c.09-.542.56-.94 1.11-.94h2.593c.55 0 1.02.398 1.11.94l.213 1.281c.063.374.313.686.645.87.074.04.147.083.22.127.324.196.72.257 1.075.124l1.217-.456a1.125 1.125 0 011.37.49l1.296 2.247a1.125 1.125 0 01-.26 1.431l-1.003.827c-.293.24-.438.613-.431.992a6.759 6.759 0 010 .255c-.007.378.138.75.43.99l1.005.828c.424.35.534.954.26 1.43l-1.298 2.247a1.125 1.125 0 01-1.369.491l-1.217-.456c-.355-.133-.75-.072-1.076.124a6.57 6.57 0 01-.22.128c-.331.183-.581.495-.644.869l-.213 1.28c-.09.543-.56.941-1.11.941h-2.594c-.55 0-1.02-.398-1.11-.94l-.213-1.281c-.062-.374-.312-.686-.644-.87a6.52 6.52 0 01-.22-.127c-.325-.196-.72-.257-1.076-.124l-1.217.456a1.125 1.125 0 01-1.369-.49l-1.297-2.247a1.125 1.125 0 01.26-1.431l1.004-.827c.292-.24.437-.613.43-.992a6.932 6.932 0 010-.255c.007-.378-.138-.75-.43-.99l-1.004-.828a1.125 1.125 0 01-.26-1.43l1.297-2.247a1.125 1.125 0 011.37-.491l1.216.456c.356.133.751.072 1.076-.124.072-.044.146-.087.22-.128.332-.183.582-.495.644-.869l.214-1.281z"/><circle cx="12" cy="12" r="3"/>',
        "/admin/audit": '<path stroke-linecap="round" stroke-linejoin="round" d="M12 6.042A8.967 8.967 0 006 3.75c-1.052 0-2.062.18-3 .512v14.25A8.987 8.987 0 016 18c2.305 0 4.408.867 6 2.292m0-14.25a8.966 8.966 0 016-2.292c1.052 0 2.062.18 3 .512v14.25A8.987 8.987 0 0018 18a8.967 8.967 0 00-6 2.292m0-14.25v14.25"/>',
        "/account/password": '<path stroke-linecap="round" stroke-linejoin="round" d="M15.75 5.25a3 3 0 013 3m3 0a6 6 0 01-7.029 5.912c-.563-.097-1.159.026-1.563.43L10.5 17.25H8.25v2.25H6v2.25H2.25v-2.818c0-.597.237-1.17.659-1.591l6.499-6.499c.404-.404.527-1 .43-1.563A6 6 0 1121.75 8.25z"/>',
    }
    body = paths.get(p, '<circle cx="12" cy="12" r="6"/>')
    return Markup(f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" class="w-5 h-5 shrink-0">{body}</svg>')


def _nav_groups(nav_items: List[Tuple[str, str]], current_path: str) -> Tuple[bool, List[dict]]:
    """Build grouped navigation metadata and compact icon-rail entries."""
    order = ["Executive", "Approvals", "Clinical", "Maternity & Theatre", "Lab & Pharmacy", "Billing & Reports", "Store", "Admin", "Account"]
    buckets: Dict[str, List[Tuple[str, str]]] = {k: [] for k in order}
    for p, label in nav_items:
        buckets[_nav_group_name(p)].append((p, label))
    groups = []
    for name in order:
        links = buckets[name]
        if not links:
            continue
        active = any(current_path == p or (p != "/" and current_path.startswith(p + "/")) for p, _ in links)
        groups.append({"name": name, "tag": _nav_group_tag(name), "links": links, "active": active})
    return len(nav_items) > 6, groups


def render(request: Request, template: str, user=None, status_code: int = 200, **ctx):
    con = cdb.get_connection(DB_PATH)
    try:
        fac = get_facility_settings(con)
        sync_enabled_modules(con, fac)
        sync_info = ds.check_connectivity(con) if user else None
    except Exception:
        fac = dict(cdb.DEFAULT_SETTINGS)
        sync_info = None
    finally:
        con.close()

    csrf_token = _ensure_csrf(request)
    nav = _nav_for_user(user, fac) if user else []
    nav_is_grouped, nav_groups = _nav_groups(nav, request.url.path)
    nav_items = [
        {
            "path": p,
            "label": label,
            "group": _nav_group_name(p),
            "icon": _nav_icon(p),
            "active": request.url.path == p or (p != "/" and request.url.path.startswith(p + "/")),
        }
        for p, label in nav
    ]
    try:
        fl = request.session.pop("flash", None)
    except Exception:
        fl = None
    try:
        idle_ms = max(60, int(fac.get("idle_timeout_seconds", "600") or "600")) * 1000
    except ValueError:
        idle_ms = 600_000

    html = env.get_template(template).render(
        user=user,
        nav=nav,
        nav_items=nav_items,
        nav_is_grouped=nav_is_grouped,
        nav_groups=nav_groups,
        flash=fl,
        path=request.url.path,
        local_assets=LOCAL_ASSETS,
        fac=fac,
        enabled=ENABLED,
        sync_info=sync_info,
        csrf_token=csrf_token,
        idle_ms=idle_ms,
        **ctx,
    )
    return HTMLResponse(html, status_code=status_code)


def go(url: str):
    return RedirectResponse(url, status_code=303)


@app.exception_handler(NotLoggedIn)
async def not_logged_in(request: Request, exc: NotLoggedIn):
    return go("/login")


@app.exception_handler(MustChangePassword)
async def must_change_pw(request: Request, exc: MustChangePassword):
    return go("/account/password")


@app.exception_handler(NeedsOnboarding)
async def needs_onboarding(request: Request, exc: NeedsOnboarding):
    return go("/onboarding")


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    if request.url.path.startswith("/api/v1/"):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    return render(request, "error.html", None, status_code=exc.status_code, code=exc.status_code, detail=exc.detail)


# ------------------------------------------------------------------ First-Run Onboarding Wizard
def _onboarding_open(con: sqlite3.Connection) -> bool:
    fac = get_facility_settings(con)
    has_admin = con.execute("SELECT 1 FROM users WHERE active=1 LIMIT 1").fetchone()
    return fac.get("onboarding_complete") == "0" or not has_admin


@app.get("/onboarding", response_class=HTMLResponse)
def onboarding_page(request: Request, con: sqlite3.Connection = Depends(get_db)):
    if not _onboarding_open(con):
        raise HTTPException(status_code=404, detail="Onboarding is already locked.")
    return render(request, "onboarding.html", module_presets=MODULE_PRESETS)


@app.post("/onboarding")
def onboarding_save(
    request: Request,
    facility_name: str = Form(...),
    facility_subtitle: str = Form("Outpatient & Clinical System"),
    registration_cert_no: str = Form(""),
    mfl_code: str = Form(""),
    sha_provider_code: str = Form(""),
    facility_phone: str = Form(""),
    facility_address: str = Form(""),
    opd_prefix: str = Form("OPD"),
    next_opd_no: int = Form(1),
    next_receipt_no: int = Form(1),
    billing_mode: str = Form("internal"),
    dha_env: str = Form("offline"),
    plan_tier: str = Form("core_trial"),
    module_preset: str = Form("full_hospital"),
    admin_name: str = Form(...),
    admin_username: str = Form(...),
    admin_password: str = Form(...),
    con: sqlite3.Connection = Depends(get_db),
):
    if not _onboarding_open(con):
        raise HTTPException(status_code=404, detail="Onboarding is already locked.")
    uname = admin_username.strip().lower()
    pw_err = cu.password_problem(admin_password, uname)
    if (
        not facility_name.strip() or not admin_name.strip() or len(uname) < 3
        or billing_mode not in ("internal", "external")
        or dha_env not in ("offline", "sandbox", "production")
        or plan_tier not in ("core_trial", "retainer", "modular_pro")
        or module_preset not in MODULE_PRESETS
        or next_opd_no < 1 or next_receipt_no < 1
    ):
        flash(request, "Please fill all required facility and admin fields cleanly.", "err")
        return go("/onboarding")
    if pw_err:
        flash(request, pw_err, "err")
        return go("/onboarding")

    chosen_mods = ",".join(MODULE_PRESETS[module_preset][1])
    updates = {
        "facility_name": facility_name.strip()[:120],
        "facility_subtitle": facility_subtitle.strip()[:120] or "Outpatient & Clinical System",
        "registration_cert_no": registration_cert_no.strip()[:60],
        "mfl_code": mfl_code.strip()[:30],
        "sha_provider_code": sha_provider_code.strip()[:40],
        "facility_phone": facility_phone.strip()[:40],
        "facility_address": facility_address.strip()[:120],
        "opd_prefix": (opd_prefix.strip().upper()[:10] or "OPD"),
        "next_opd_no": str(next_opd_no),
        "next_receipt_no": str(next_receipt_no),
        "billing_mode": billing_mode,
        "dha_env": dha_env,
        "plan_tier": plan_tier,
        "licensed_modules": chosen_mods,
        "onboarding_complete": "1",
        "is_demo": "0",
    }
    for k, v in updates.items():
        con.execute("INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))

    existing_admin = con.execute("SELECT id FROM users WHERE username=?", (uname,)).fetchone()
    if existing_admin:
        uid = existing_admin["id"]
        con.execute(
            f"UPDATE users SET name=?, password_hash=?, role='admin', active=1, must_change_password=0, last_password_change={NOW} WHERE id=?",
            (admin_name.strip()[:80], hash_password(admin_password), uid),
        )
    else:
        uid = con.execute(
            f"""INSERT INTO users(name, username, password_hash, role, active, must_change_password, last_password_change)
                VALUES (?,?,?,'admin',1,0,{NOW})""",
            (admin_name.strip()[:80], uname, hash_password(admin_password)),
        ).lastrowid
    con.execute("INSERT OR IGNORE INTO user_roles(user_id, role) VALUES (?, 'admin')", (uid,))
    audit(con, uid, "onboarding_complete", "settings", None, new=json.dumps({"facility": updates["facility_name"], "mfl": updates["mfl_code"]}), category="admin", ip=client_ip(request))
    con.commit()
    flash(request, f"Hospital provisioned for {updates['facility_name']}. Sign in as {uname}.")
    return go("/login")


# ------------------------------------------------------------------ Login & Sync Header
@app.get("/")
def index(request: Request, con: sqlite3.Connection = Depends(get_db)):
    if _onboarding_open(con):
        return go("/onboarding")
    uid = request.session.get("user_id")
    if not uid:
        return go("/login")
    sync_enabled_modules(con)
    row = con.execute("SELECT role FROM users WHERE id=? AND active=1", (uid,)).fetchone()
    return go(home_for_user(row["role"]) if row else "/login")


def _authenticate_staff(request: Request, username: str, password: str, con: sqlite3.Connection, tmpl: str):
    ip = client_ip(request)
    if not check_rate_limit(f"login:{ip}", limit=15, window_seconds=60):
        return None, render(request, tmpl, status_code=429, error="Too many sign-in attempts from this device. Wait a minute.")
    uname = username.strip().lower()
    user = con.execute("SELECT id, name, password_hash, role, active, must_change_password FROM users WHERE username=?", (uname,)).fetchone()
    if user:
        recent = con.execute(
            "SELECT COUNT(*) FROM login_log WHERE user_id=? AND action='failed'"
            " AND at >= datetime('now','localtime','-10 minutes')",
            (user["id"],),
        ).fetchone()[0]
        if recent >= 5:
            return None, render(request, tmpl, error="Account locked for 10 minutes after 5 failed attempts.")
    if not user or not user["active"] or not verify_password(password, user["password_hash"]):
        if user:
            con.execute(f"INSERT INTO login_log(user_id, action, ip_address, at) VALUES (?,?,?,{NOW})", (user["id"], "failed", ip))
            audit(con, user["id"], "login_failed", "users", user["id"], category="auth", ip=ip)
            con.commit()
        return None, render(request, tmpl, error="Wrong username or password.")
    return user, None


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, con: sqlite3.Connection = Depends(get_db)):
    if _onboarding_open(con):
        return go("/onboarding")
    sync_enabled_modules(con)
    return render(request, "login.html")


@app.post("/login")
def login_post(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    con: sqlite3.Connection = Depends(get_db),
):
    sync_enabled_modules(con)
    user, err_resp = _authenticate_staff(request, username, password, con, "login.html")
    if err_resp is not None or user is None:
        return err_resp
    ip = client_ip(request)
    con.execute(f"INSERT INTO login_log(user_id, action, ip_address, at) VALUES (?,?,?,{NOW})", (user["id"], "login", ip))
    audit(con, user["id"], "login_success", "users", user["id"], category="auth", ip=ip)
    con.commit()
    request.session.clear()
    request.session["user_id"] = user["id"]
    request.session["last_seen"] = time.time()
    _ensure_csrf(request)
    if user["must_change_password"]:
        return go("/account/password")
    return go(home_for_user(user["role"]))


@app.get("/logout")
def logout(request: Request, con: sqlite3.Connection = Depends(get_db)):
    uid = request.session.get("user_id")
    if uid:
        con.execute(f"INSERT INTO login_log(user_id, action, ip_address, at) VALUES (?,?,?,{NOW})", (uid, "logout", client_ip(request)))
        audit(con, uid, "logout", "users", uid, category="auth", ip=client_ip(request))
        con.commit()
    request.session.clear()
    return go("/login")


@app.get("/home", response_class=HTMLResponse)
def home(request: Request, user=Depends(require())):
    return render(request, "home.html", user)


@app.get("/sync/status", response_class=HTMLResponse)
def sync_status_partial(request: Request, user=Depends(require()), con: sqlite3.Connection = Depends(get_db)):
    info = ds.check_connectivity(con, force=True)
    return render(request, "sync_badge.html", user, info=info)


@app.post("/sync/run")
def sync_run(request: Request, user=Depends(require()), con: sqlite3.Connection = Depends(get_db)):
    res = ds.run_outbox_sync(con)
    audit(con, user["id"], "manual_outbox_sync", "sync_outbox", None, new=json.dumps(res), category="sync", ip=client_ip(request))
    con.commit()
    flash(request, f"Sync complete: {res['sent']} sent, {res['failed']} failed, {res['skipped']} skipped.")
    return go(request.headers.get("referer") or "/home")


# ------------------------------------------------------------------ Old Paper Records
@app.get("/reception/old-records", response_class=HTMLResponse)
def old_records_page(request: Request, user=Depends(require("reception")), con: sqlite3.Connection = Depends(get_db)):
    today_count = con.execute(f"SELECT COUNT(*) FROM patients WHERE from_old_file=1 AND date(created_at)={TODAY}").fetchone()[0]
    total = con.execute("SELECT COUNT(*) FROM patients WHERE from_old_file=1").fetchone()[0]
    recent = con.execute("SELECT opd_no, full_name, created_at FROM patients WHERE from_old_file=1 ORDER BY id DESC LIMIT 10").fetchall()
    return render(request, "old_records.html", user, today_count=today_count, total=total, recent=recent)


@app.post("/reception/old-records")
def old_records_save(
    request: Request,
    opd_no: str = Form(...),
    full_name: str = Form(...),
    age_years: Optional[int] = Form(None),
    sex: Optional[str] = Form(None),
    id_number: str = Form(""),
    phone: str = Form(""),
    village_landmark: str = Form(""),
    allergies: str = Form(""),
    card_no: str = Form(""),
    last_visit_date: str = Form(""),
    last_visit_summary: str = Form(""),
    user=Depends(require("reception")),
    con: sqlite3.Connection = Depends(get_db),
):
    opd_no, full_name = opd_no.strip(), full_name.strip()
    if not opd_no or not full_name or (sex and sex not in ("M", "F")):
        flash(request, "OPD number and name are required.", "err")
        return go("/reception/old-records")
    if age_years is not None and not 0 <= age_years <= 120:
        flash(request, "Age must be between 0 and 120.", "err")
        return go("/reception/old-records")
    if last_visit_summary.strip() and not last_visit_date.strip():
        flash(request, "Add the date of the last visit, or clear the summary.", "err")
        return go("/reception/old-records")
    id_enc, id_hash, _, _ = cdb.store_patient_pii(id_number)
    try:
        pid = con.execute(
            f"""INSERT INTO patients(opd_no, card_no, full_name, age_years, sex, village_landmark, phone, id_number,
                id_number_hash, allergies, from_old_file, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,1,{NOW})""",
            (opd_no, card_no.strip() or None, full_name, age_years, sex or None, village_landmark.strip() or None,
             phone.strip() or None, id_enc, id_hash, allergies.strip() or None),
        ).lastrowid
        if last_visit_date.strip():
            summary = "[old file] " + (last_visit_summary.strip() or "Earlier visit")
            con.execute(
                f"""INSERT INTO visits(patient_id, visit_date, visit_type, reason, payer, current_station, outcome,
                    created_by, created_at, closed_at) VALUES (?,?,'revisit',?,'cash','done','treated',?,{NOW},?)""",
                (pid, last_visit_date.strip(), summary, user["id"], last_visit_date.strip()),
            )
        audit(con, user["id"], "enter_old_record", "patients", pid, category="clinical_edit", ip=client_ip(request))
        con.commit()
    except sqlite3.IntegrityError:
        con.rollback()
        flash(request, f"OPD number {opd_no} is already in the system.", "err")
        return go("/reception/old-records")
    flash(request, f"Saved {full_name} ({opd_no}). Next record:")
    return go("/reception/old-records")


# ------------------------------------------------------------------ Finance: SHA Eligibility Check
@app.get("/finance", response_class=HTMLResponse)
def finance_page(request: Request, user=Depends(require("finance")), con: sqlite3.Connection = Depends(get_db)):
    rows = con.execute(
        """SELECT v.id AS visit_id, v.payer, v.reason, v.sha_preauth_code, v.created_at,
                  p.opd_no, p.full_name, p.age_years, p.sex, p.phone, p.id_number, p.sha_number,
                  p.village_landmark, v.brought_by_name
           FROM visits v JOIN patients p ON p.id = v.patient_id
           WHERE v.current_station = 'finance_eligibility' ORDER BY v.id"""
    ).fetchall()
    visits = []
    for r in rows:
        d = cdb.read_patient_pii(r)
        visits.append(d)
    return render(request, "finance.html", user, visits=visits)


@app.post("/finance/check/{visit_id}")
def finance_check(
    request: Request,
    visit_id: int,
    outcome: str = Form(...),
    id_number_checked: str = Form(""),
    sha_number: str = Form(""),
    sha_preauth_code: str = Form(""),
    note: str = Form(""),
    user=Depends(require("finance")),
    con: sqlite3.Connection = Depends(get_db),
):
    if outcome not in ("sha_eligible", "sha_not_eligible", "cash"):
        raise HTTPException(status_code=400, detail="Unknown outcome.")
    idn = id_number_checked.strip()
    if outcome != "cash" and not idn:
        flash(request, "Enter the ID or SHA number that was checked.", "err")
        return go("/finance")
    payer = "sha" if outcome == "sha_eligible" else "cash"
    old = con.execute(
        "SELECT v.payer, v.patient_id, p.id_number FROM visits v JOIN patients p ON p.id = v.patient_id WHERE v.id=?",
        (visit_id,),
    ).fetchone()
    moved = con.execute(
        "UPDATE visits SET current_station='triage', payer=?, sha_preauth_code=COALESCE(NULLIF(?,''), sha_preauth_code)"
        " WHERE id=? AND current_station='finance_eligibility'",
        (payer, sha_preauth_code.strip(), visit_id),
    ).rowcount
    if moved == 0:
        con.rollback()
        flash(request, "That patient has already been moved on.", "err")
        return go("/finance")

    default_note = {
        "sha_eligible": "SHA eligible",
        "sha_not_eligible": "SHA not eligible, pays cash",
        "cash": "Cash patient, no SHA check",
    }[outcome]
    note = note.strip()
    con.execute(
        f"INSERT INTO sha_checks(visit_id, id_number_checked, eligible, note, checked_by, checked_at) VALUES (?,?,?,?,?,{NOW})",
        (visit_id, idn, 1 if outcome == "sha_eligible" else 0, note or default_note, user["id"]),
    )
    if idn or sha_number.strip():
        id_enc, id_hash, sha_enc, sha_hash = cdb.store_patient_pii(idn, sha_number)
        if idn:
            con.execute("UPDATE patients SET id_number=?, id_number_hash=? WHERE id=?", (id_enc, id_hash, old["patient_id"]))
            old_plain = cu.decrypt_field(old["id_number"])
            if old_plain != idn:
                audit(con, user["id"], "change_patient_id", "patients", old["patient_id"], old=old_plain, new=idn, category="clinical_edit", ip=client_ip(request))
        if sha_number.strip():
            con.execute("UPDATE patients SET sha_number=?, sha_number_hash=? WHERE id=?", (sha_enc, sha_hash, old["patient_id"]))
    if old and old["payer"] != payer:
        audit(con, user["id"], "change_payer", "visits", visit_id, old=old["payer"], new=payer, category="billing", ip=client_ip(request))
    move(con, visit_id, "finance_eligibility", "triage", user["id"], f"{default_note}{': ' + note if note else ''}")
    audit(con, user["id"], "sha_check", "visits", visit_id, category="billing", ip=client_ip(request))
    con.commit()
    flash(request, "Recorded. Patient sent to Triage.")
    return go("/finance")


# ------------------------------------------------------------------ Triage Helpers & Doctor Queue
def temp_abnormal(t):
    return t is not None and (t < 36.4 or t > 37.5)


def bp_abnormal(sys_, dia):
    return (sys_ is not None and sys_ >= 140) or (dia is not None and dia >= 90)


@app.get("/doctor", response_class=HTMLResponse)
def doctor_page(request: Request, user=Depends(require("doctor")), con: sqlite3.Connection = Depends(get_db)):
    waiting = con.execute(
        """SELECT v.id AS visit_id, v.payer, v.reason, v.referred_from, p.id AS patient_id, p.opd_no, p.full_name,
                  p.age_years, p.sex, p.phone, p.allergies, p.village_landmark
           FROM visits v JOIN patients p ON p.id = v.patient_id
           WHERE v.current_station = 'doctor' ORDER BY v.id"""
    ).fetchall()
    queue = []
    for v in waiting:
        vit = con.execute(
            """SELECT vt.*, u.name AS nurse_name FROM vitals vt LEFT JOIN users u ON u.id = vt.taken_by
               WHERE vt.visit_id=? ORDER BY vt.id DESC LIMIT 1""",
            (v["visit_id"],),
        ).fetchone()
        vit = dict(vit) if vit else None
        if vit:
            vit["temp_flag"] = temp_abnormal(vit["temp_c"])
            vit["bp_flag"] = bp_abnormal(vit["bp_sys"], vit["bp_dia"])
        past = con.execute(
            """SELECT visit_date, reason, outcome FROM visits WHERE patient_id=? AND id != ?
               ORDER BY visit_date DESC, id DESC LIMIT 5""",
            (v["patient_id"], v["visit_id"]),
        ).fetchall()
        wait = con.execute(
            f"""SELECT CAST((julianday({NOW}) - julianday(at)) * 1440 AS INTEGER) FROM visit_events
                WHERE visit_id=? AND to_station='doctor' ORDER BY id DESC LIMIT 1""",
            (v["visit_id"],),
        ).fetchone()
        queue.append({"visit": v, "vitals": vit, "past": past, "wait": wait[0] if wait else None})
    return render(request, "doctor.html", user, queue=queue)


# ------------------------------------------------------------------ External System Integration Bridge (/api/v1)
def _require_api_client(request: Request, con: sqlite3.Connection, required_scope: str) -> dict:
    ip = client_ip(request)
    if not check_rate_limit(f"api:{ip}", limit=120, window_seconds=60):
        raise HTTPException(status_code=429, detail="API rate limit exceeded.")
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token.")
    raw_token = auth[7:].strip()
    thash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    client = con.execute("SELECT * FROM api_clients WHERE token_hash=? AND active=1", (thash,)).fetchone()
    if not client:
        raise HTTPException(status_code=401, detail="Invalid or revoked API token.")
    scopes = {s.strip() for s in (client["scopes"] or "").split(",") if s.strip()}
    if required_scope not in scopes and "*" not in scopes:
        raise HTTPException(status_code=403, detail=f"Token missing scope '{required_scope}'.")
    return dict(client)


@app.post("/api/v1/external/rx")
async def api_external_rx(request: Request, con: sqlite3.Connection = Depends(get_db)):
    """Inbound endpoint for an external EMR to push a patient + prescription into our Pharmacy."""
    sync_enabled_modules(con)
    if "pharmacy" not in ENABLED:
        raise HTTPException(status_code=404, detail="Pharmacy module disabled.")
    client = _require_api_client(request, con, "rx:write")
    body = await request.json()
    full_name = str(body.get("full_name") or "").strip()
    opd_no = str(body.get("opd_no") or "").strip()
    external_ref = str(body.get("external_ref") or "").strip()
    items = body.get("items") or []
    if not full_name or not items:
        raise HTTPException(status_code=400, detail="full_name and items are required.")

    fac = get_facility_settings(con)
    con.execute("BEGIN IMMEDIATE")
    try:
        pat = None
        if opd_no:
            pat = con.execute("SELECT id FROM patients WHERE opd_no=?", (opd_no,)).fetchone()
        if not pat:
            prefix = fac.get("opd_prefix") or "OPD"
            n = int(con.execute("SELECT value FROM settings WHERE key='next_opd_no'").fetchone()[0])
            gen_opd = opd_no or f"{prefix}{n}"
            if not opd_no:
                con.execute("UPDATE settings SET value=? WHERE key='next_opd_no'", (str(n + 1),))
            id_enc, id_hash, _, _ = cdb.store_patient_pii(str(body.get("id_number") or ""))
            pid = con.execute(
                f"""INSERT INTO patients(opd_no, full_name, age_years, sex, phone, id_number, id_number_hash, allergies, created_at)
                    VALUES (?,?,?,?,?,?,?,?,{NOW})""",
                (gen_opd, full_name[:120], body.get("age_years"), body.get("sex"), body.get("phone"), id_enc, id_hash, body.get("allergies")),
            ).lastrowid
        else:
            pid = pat["id"]

        billing_mode = fac.get("billing_mode", "internal")
        payer = "external" if billing_mode == "external" else "cash"
        station = "pharmacy" if (billing_mode == "external" or "billing" not in ENABLED) else "finance_billing"
        vid = con.execute(
            f"""INSERT INTO visits(patient_id, visit_date, visit_type, purpose, reason, payer, external_ref, current_station, created_at)
                VALUES (?,{TODAY},'new','external_rx',?,?,?,?,{NOW})""",
            (pid, f"External Rx ({client['name']})", payer, external_ref or None, station),
        ).lastrowid

        added_items = []
        for it in items:
            drug_id = int(it["drug_id"])
            qty = int(it["qty"])
            drug = con.execute("SELECT id, name, strength, price_per_unit, is_free FROM drugs WHERE id=? AND active=1", (drug_id,)).fetchone()
            if not drug or qty <= 0:
                raise HTTPException(status_code=400, detail=f"Invalid drug_id/qty: {it}")
            con.execute(
                "INSERT INTO prescriptions(visit_id, drug_id, dose, route, frequency, duration_days, qty, instructions)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (vid, drug_id, it.get("dose"), it.get("route", "PO"), it.get("frequency"), it.get("duration_days"), qty, it.get("instructions")),
            )
            unit_p = 0 if drug["is_free"] else drug["price_per_unit"]
            added_items.append({"drug_id": drug_id, "name": drug["name"], "qty": qty, "unit_price": unit_p, "amount": round(qty * unit_p, 2)})

        if billing_mode == "external":
            ds.enqueue_outbox(
                con,
                "external_webhook",
                "visit_charges",
                vid,
                {"event": "charge.created", "visit_id": vid, "external_ref": external_ref, "items": added_items,
                 "total": round(sum(x["amount"] for x in added_items), 2)},
                idempotency_key=f"ext-rx-charge:{vid}",
            )
        audit(con, None, f"api_external_rx:{client['name']}", "visits", vid, new=json.dumps({"external_ref": external_ref, "count": len(added_items)}), category="integration", ip=client_ip(request))
        con.commit()
    except HTTPException:
        con.rollback()
        raise
    except Exception as exc:
        con.rollback()
        raise HTTPException(status_code=400, detail=str(exc))

    return {"ok": True, "visit_id": vid, "station": station}


@app.get("/api/v1/visits/{visit_id}/charges")
def api_visit_charges(visit_id: int, request: Request, con: sqlite3.Connection = Depends(get_db)):
    _require_api_client(request, con, "billing:read")
    import slice2 as s2
    v = con.execute("SELECT id, patient_id, payer, external_ref, current_station FROM visits WHERE id=?", (visit_id,)).fetchone()
    if not v:
        raise HTTPException(status_code=404, detail="Visit not found.")
    s2.build_bill(con, visit_id, None)
    con.commit()
    bill, items, paid, balance = s2.bill_summary(con, visit_id)
    if not bill:
        return {
            "visit_id": visit_id,
            "external_ref": v["external_ref"],
            "bill_status": "open",
            "total": 0.0,
            "paid": paid,
            "balance": balance,
            "items": [],
        }
    return {
        "visit_id": visit_id,
        "external_ref": v["external_ref"],
        "bill_status": bill["status"],
        "total": bill["total"],
        "paid": paid,
        "balance": balance,
        "items": [dict(i) for i in items],
    }


@app.post("/api/v1/external/clear-payment")
async def api_external_clear(request: Request, con: sqlite3.Connection = Depends(get_db)):
    """Third-party Finance marks a visit bill as cleared so our Pharmacy can dispense."""
    client = _require_api_client(request, con, "billing:clear")
    body = await request.json()
    visit_id = int(body.get("visit_id") or 0)
    ext_receipt = str(body.get("external_receipt_no") or "").strip()
    if not visit_id or not ext_receipt:
        raise HTTPException(status_code=400, detail="visit_id and external_receipt_no are required.")
    import slice2 as s2
    s2.build_bill(con, visit_id, None)
    bill = con.execute("SELECT * FROM bills WHERE visit_id=?", (visit_id,)).fetchone()
    if not bill:
        raise HTTPException(status_code=404, detail="Bill not found.")
    con.execute("UPDATE bills SET status='external_cleared', cleared_for_pharmacy=1 WHERE id=?", (bill["id"],))
    con.execute("UPDATE visits SET external_ref=COALESCE(external_ref, ?) WHERE id=?", (ext_receipt, visit_id))
    s2.leave_billing(con, visit_id, None, f"Cleared by external finance ({client['name']}): {ext_receipt}")
    audit(con, None, f"api_clear_payment:{client['name']}", "bills", bill["id"], new=ext_receipt, category="integration", ip=client_ip(request))
    con.commit()
    return {"ok": True, "visit_id": visit_id, "status": "external_cleared"}


# ------------------------------------------------------------------ Base & Core Templates
TEMPLATES: Dict[str, str] = {
"base.html": """<!DOCTYPE html>
<html lang="en"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="csrf-token" content="{{ csrf_token }}">
<title>{{ fac.facility_name }} &middot; {{ fac.facility_subtitle }}</title>
<script>if(localStorage.getItem('hms_theme')==='dark')document.documentElement.classList.add('dark');</script>
{% if local_assets %}<script src="/static/tailwind.js"></script><script src="/static/htmx.min.js"></script>
{% else %}<script src="https://cdn.tailwindcss.com"></script><script src="https://unpkg.com/htmx.org@1.9.10"></script>{% endif %}
<style>
  input,select,textarea{font-size:16px!important}
  .tabular-nums{font-variant-numeric:tabular-nums}
  html.dark body{background-color:#0b1120;color:#e2e8f0}
  html.dark header{background-color:#064e3b;border-color:#1e293b}
  html.dark .side-rail,html.dark footer,html.dark #mobile-drawer{background-color:#111827;border-color:#1f2937}
  html.dark .bg-white{background-color:#111827;color:#e2e8f0;border-color:#1f2937}
  html.dark .bg-slate-50,html.dark .bg-slate-100{background-color:#0f172a;color:#cbd5e1;border-color:#1f2937}
  html.dark .bg-emerald-50{background-color:#052e26;color:#a7f3d0;border-color:#065f46}
  html.dark .bg-amber-50{background-color:#2b1e08;color:#fde68a;border-color:#78350f}
  html.dark .bg-red-50,html.dark .bg-red-100{background-color:#2c0b14;color:#fecaca;border-color:#7f1d1d}
  html.dark .bg-blue-50{background-color:#0b1d36;color:#bfdbfe;border-color:#1e3a8a}
  html.dark .bg-purple-50{background-color:#1e1035;color:#ddd6fe;border-color:#4c1d95}
  html.dark .border,html.dark .border-b,html.dark .border-t,html.dark .border-r{border-color:#1f2937}
  html.dark input,html.dark select,html.dark textarea{background-color:#0b1120;color:#f8fafc;border-color:#334155}
  html.dark .text-slate-400,html.dark .text-slate-500,html.dark .text-slate-600,html.dark .text-slate-700,html.dark .text-slate-800,html.dark .text-slate-900{color:#cbd5e1}
  html.dark .side-rail a:hover{background-color:#1f2937;color:#f8fafc}
  .rail-scroll{scrollbar-width:none;-ms-overflow-style:none}
  .rail-scroll::-webkit-scrollbar{display:none}
  @media print{html.dark body,html.dark .bg-white{background:#fff!important;color:#000!important}}
</style>
</head>
<body class="bg-slate-100 text-slate-900 min-h-screen flex flex-col font-sans antialiased" hx-headers='{"X-CSRF-Token": "{{ csrf_token }}"}'>
{% if fac.is_demo == '1' %}
<div class="bg-amber-400 text-amber-950 text-center text-xs font-black py-1 px-3 print:hidden">
  DEMO ENVIRONMENT &mdash; SYNTHETIC PATIENT DATA ONLY (DO NOT ENTER REAL PATIENT RECORDS)
</div>
{% endif %}
<header class="bg-emerald-800 text-white border-b border-emerald-950/20 print:hidden sticky top-0 z-40">
  <div class="w-full px-3 sm:px-5 py-2.5 flex flex-wrap justify-between items-center gap-3">
    <div class="flex items-center gap-2.5">
      {% if user and nav_items %}
      <button type="button" onclick="toggleMobileNav()" aria-label="Open menu" class="md:hidden p-2 rounded-lg bg-emerald-900/70 hover:bg-emerald-900 border border-emerald-700">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="w-5 h-5"><path stroke-linecap="round" stroke-linejoin="round" d="M3.75 6.75h16.5M3.75 12h16.5m-16.5 5.25h16.5"/></svg>
      </button>
      {% endif %}
      <div>
        <h1 class="text-base sm:text-lg font-bold leading-tight">{{ fac.facility_name }}{% if fac.mfl_code %} <span class="text-[11px] font-mono bg-emerald-900/70 px-2 py-0.5 rounded ml-1">MFL {{ fac.mfl_code }}</span>{% endif %}</h1>
        <p class="text-[11px] text-emerald-200">{{ fac.facility_subtitle }}</p>
      </div>
    </div>
    <div class="flex flex-wrap items-center gap-2 text-xs sm:text-sm">
      <button type="button" id="theme-btn" onclick="toggleTheme()" title="Switch light or dark theme" class="inline-flex items-center gap-1.5 bg-emerald-900/70 hover:bg-emerald-900 px-2.5 py-1.5 rounded-lg font-semibold text-xs border border-emerald-700">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" class="w-3.5 h-3.5"><path stroke-linecap="round" stroke-linejoin="round" d="M21.752 15.002A9.718 9.718 0 0118 15.75c-5.385 0-9.75-4.365-9.75-9.75 0-1.33.266-2.597.748-3.752A9.753 9.753 0 003 11.25C3 16.635 7.365 21 12.75 21a9.753 9.753 0 009.002-5.998z"/></svg>
        <span id="theme-label">Dark</span>
      </button>
      {% if user %}
      <div id="sync-status" hx-get="/sync/status" hx-trigger="every 45s" hx-swap="outerHTML">
        {% include "sync_badge.html" %}
      </div>
      <span class="bg-emerald-900/60 px-3 py-1 rounded-lg border border-emerald-700/60 text-xs"><b>{{ user.name }}</b> <span class="text-emerald-200">({{ user.roles | join(', ') }})</span></span>
      <a href="/logout" class="bg-red-600 hover:bg-red-700 px-3 py-1.5 rounded-lg font-semibold text-xs">Sign out</a>
      {% endif %}
    </div>
  </div>
</header>
<div class="flex flex-1 min-h-0">
  {% if user and nav_items %}
  <aside aria-label="Primary navigation" class="side-rail hidden md:flex flex-col items-center w-16 shrink-0 bg-white border-r border-slate-200 py-1.5 print:hidden z-30 sticky top-14 h-[calc(100vh-3.5rem)]">
    <button type="button" id="rail-up" onclick="scrollRail(-200)" title="Scroll navigation up" aria-label="Scroll navigation up"
            class="w-11 h-7 mb-1 rounded-lg bg-slate-100 hover:bg-emerald-100 text-slate-600 hover:text-emerald-800 flex items-center justify-center shrink-0 border border-slate-200 text-[11px] font-black transition-colors">
      &#9650;
    </button>
    <div id="rail-scroll" class="rail-scroll flex-1 min-h-0 w-full overflow-y-auto flex flex-col items-center gap-1.5 py-1">
      {% set ns = namespace(prev_group='') %}
      {% for grp in nav_groups %}
        {% if ns.prev_group %}
        <div class="w-8 h-px bg-slate-200 my-0.5 shrink-0"></div>
        {% endif %}
        {% set ns.prev_group = grp.name %}
        <span class="text-[9px] font-black uppercase tracking-wider text-slate-400 select-none shrink-0">{{ grp.tag }}</span>
        {% for p, label in grp.links %}
          {% set item_active = (path == p or (p != '/' and p != '/admin' and path.startswith(p + '/'))) %}
          <a href="{{ p }}" aria-label="{{ label }}" data-tip="{{ label }}" title="{{ label }}"
             class="rail-link w-11 h-11 shrink-0 rounded-xl flex items-center justify-center transition-colors {% if item_active %}bg-emerald-600 text-white shadow-sm{% else %}text-slate-500 hover:bg-slate-100 hover:text-slate-900{% endif %}">
            {% for ni in nav_items if ni.path == p %}{{ ni.icon }}{% endfor %}
          </a>
        {% endfor %}
      {% endfor %}
    </div>
    <button type="button" id="rail-down" onclick="scrollRail(200)" title="Scroll navigation down" aria-label="Scroll navigation down"
            class="w-11 h-7 mt-1 rounded-lg bg-slate-100 hover:bg-emerald-100 text-slate-600 hover:text-emerald-800 flex items-center justify-center shrink-0 border border-slate-200 text-[11px] font-black transition-colors">
      &#9660;
    </button>
  </aside>
  <div id="rail-tooltip" role="tooltip" class="hidden fixed pointer-events-none whitespace-nowrap bg-slate-900 text-white text-xs font-semibold px-2.5 py-1.5 rounded-lg shadow-lg z-50"></div>
  <div id="mobile-nav" class="hidden fixed inset-0 z-50 md:hidden print:hidden">
    <div onclick="toggleMobileNav()" class="absolute inset-0 bg-slate-900/50"></div>
    <div id="mobile-drawer" class="relative w-64 max-w-[80vw] h-full bg-white border-r p-4 overflow-y-auto space-y-3">
      <div class="flex items-center justify-between pb-3 border-b">
        <span class="text-xs font-black uppercase tracking-wide text-slate-500">Navigation</span>
        <button type="button" onclick="toggleMobileNav()" class="px-2 py-1 text-xs font-bold text-slate-500">Close</button>
      </div>
      {% for grp in nav_groups %}
      <div>
        <div class="text-[10px] font-black uppercase tracking-wider text-slate-400 px-2 mb-1">{{ grp.name }}</div>
        <div class="space-y-1">
          {% for p, label in grp.links %}
          {% set item_active = (path == p or (p != '/' and p != '/admin' and path.startswith(p + '/'))) %}
          <a href="{{ p }}" class="flex items-center gap-3 px-3 py-2 rounded-xl text-sm font-semibold {% if item_active %}bg-emerald-600 text-white{% else %}text-slate-700 hover:bg-slate-100{% endif %}">
            {% for ni in nav_items if ni.path == p %}{{ ni.icon }}{% endfor %}<span>{{ label }}</span>
          </a>
          {% endfor %}
        </div>
      </div>
      {% endfor %}
    </div>
  </div>
  {% endif %}
  <main class="flex-1 min-w-0 max-w-7xl w-full mx-auto px-4 sm:px-6 py-6">
    {% if flash %}<div class="mb-4 p-3 rounded-xl text-sm border {% if flash[0] == 'ok' %}bg-emerald-50 border-emerald-300 text-emerald-800{% else %}bg-red-50 border-red-300 text-red-700{% endif %}">{{ flash[1] }}</div>{% endif %}
    {% block content %}{% endblock %}
  </main>
</div>
<footer class="bg-white border-t py-3 text-center text-xs text-slate-500 print:hidden">{{ fac.facility_name }}{% if fac.facility_phone %} &middot; {{ fac.facility_phone }}{% endif %} &middot; Local-first HMS (DHA / ODPC Ready)</footer>
<script>
function _syncThemeBtn(){
  var isDark = document.documentElement.classList.contains('dark');
  var l = document.getElementById('theme-label');
  if(l) l.textContent = isDark ? 'Light' : 'Dark';
}
function toggleTheme(){
  var isDark = document.documentElement.classList.toggle('dark');
  localStorage.setItem('hms_theme', isDark ? 'dark' : 'light');
  _syncThemeBtn();
}
function toggleMobileNav(){
  var el = document.getElementById('mobile-nav');
  if(el) el.classList.toggle('hidden');
}
function scrollRail(dy){
  var rs = document.getElementById('rail-scroll');
  if(rs) rs.scrollBy({top: dy, behavior: 'smooth'});
}
(function(){
  _syncThemeBtn();
  var rs = document.getElementById('rail-scroll');
  var tip = document.getElementById('rail-tooltip');
  if(rs && tip){
    document.querySelectorAll('.rail-link').forEach(function(a){
      a.addEventListener('mouseenter', function(){
        var r = a.getBoundingClientRect();
        tip.textContent = a.getAttribute('data-tip') || '';
        tip.style.left = (r.right + 10) + 'px';
        tip.style.top = (r.top + r.height / 2) + 'px';
        tip.style.transform = 'translateY(-50%)';
        tip.classList.remove('hidden');
      });
      a.addEventListener('mouseleave', function(){ tip.classList.add('hidden'); });
    });
  }
  var tok = document.querySelector('meta[name="csrf-token"]');
  if (tok) {
    var val = tok.getAttribute('content');
    function inject(root){
      (root || document).querySelectorAll('form').forEach(function(f){
        if ((f.method || '').toUpperCase() === 'POST' && !f.querySelector('input[name="csrf_token"]')) {
          var i = document.createElement('input');
          i.type = 'hidden'; i.name = 'csrf_token'; i.value = val;
          f.appendChild(i);
        }
      });
    }
    inject(document);
    document.addEventListener('htmx:afterSwap', function(e){ inject(e.target); });
  }
  {% if user %}
  var t;
  function out(){ location.href='/logout'; }
  function r(){ clearTimeout(t); t = setTimeout(out, {{ idle_ms }}); }
  ['click','keydown','mousemove','touchstart','input'].forEach(function(e){ document.addEventListener(e, r, {passive:true}); });
  r();
  {% endif %}
})();
</script>
</body></html>""",

"sync_badge.html": """{% set si = info or sync_info %}<span id="sync-status" hx-get="/sync/status" hx-trigger="every 45s" hx-swap="outerHTML"
  class="inline-flex items-center gap-2 text-[11px] font-semibold">
  <span class="px-2 py-1 rounded-md border {% if si and si.wifi_online %}bg-emerald-900/80 border-emerald-500/70 text-emerald-100{% else %}bg-slate-800/80 border-slate-600 text-slate-200{% endif %}"
        title="{{ si.wifi_detail if si else '' }}">
    {{ si.wifi_label if si else 'Wi-Fi Offline' }}
  </span>
  <span class="px-2 py-1 rounded-md border tabular-nums {% if si and si.online %}bg-emerald-700 border-emerald-500 text-white{% elif si and si.env != 'offline' %}bg-amber-600 border-amber-500 text-white{% else %}bg-slate-700 border-slate-600 text-slate-200{% endif %}"
        title="{{ si.detail if si else '' }}">
    {{ si.label if si else 'DHA Offline' }}{% if si and si.queued_total %} ({{ si.queued_total }} queued){% endif %}
  </span>
</span>""",

"onboarding.html": """{% extends "base.html" %}{% block content %}
<div class="max-w-2xl mx-auto bg-white p-8 rounded-2xl shadow border">
  <h2 class="text-2xl font-black mb-1">Hospital Onboarding Setup</h2>
  <p class="text-sm text-slate-500 mb-6">First-run setup for field implementers. Once saved, this screen locks permanently and hands control to the Hospital Admin.</p>
  <form method="POST" action="/onboarding" class="space-y-4">
    <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
    <div class="grid md:grid-cols-2 gap-4">
      <div class="md:col-span-2"><label class="block text-xs font-bold mb-1">Facility Name*</label><input name="facility_name" required placeholder="e.g. St. Mary's Medical Centre" class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Subtitle</label><input name="facility_subtitle" value="Outpatient & Clinical System" class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Registration / KMPDC Cert No.</label><input name="registration_cert_no" placeholder="e.g. KMPDC/1234" class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">KMHFL MFL Code</label><input name="mfl_code" placeholder="e.g. 16045" class="w-full h-11 px-3 rounded-xl border font-mono"></div>
      <div><label class="block text-xs font-bold mb-1">SHA Provider Code</label><input name="sha_provider_code" placeholder="Optional" class="w-full h-11 px-3 rounded-xl border font-mono"></div>
      <div><label class="block text-xs font-bold mb-1">Facility Phone</label><input name="facility_phone" class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Address / County</label><input name="facility_address" class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">OPD Number Prefix</label><input name="opd_prefix" value="OPD" class="w-full h-11 px-3 rounded-xl border font-mono"></div>
      <div><label class="block text-xs font-bold mb-1">Starting OPD Number</label><input type="number" name="next_opd_no" min="1" value="1" class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Starting Receipt Number</label><input type="number" name="next_receipt_no" min="1" value="1" class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Billing Mode</label><select name="billing_mode" class="w-full h-11 px-3 rounded-xl border"><option value="internal">Internal Billing & Receipts</option><option value="external">External Finance System (Webhook/API)</option></select></div>
      <div><label class="block text-xs font-bold mb-1">DHA HIE Mode</label><select name="dha_env" class="w-full h-11 px-3 rounded-xl border"><option value="offline">Offline (Local Only)</option><option value="sandbox">DHA AfyaConnect Sandbox (UAT)</option><option value="production">DHA Production</option></select></div>
      <div><label class="block text-xs font-bold mb-1">License Tier</label><select name="plan_tier" class="w-full h-11 px-3 rounded-xl border"><option value="core_trial">Free Install + Core Trial</option><option value="retainer">Monthly Checkup Retainer (KES 10k)</option><option value="modular_pro">Modular Pro</option></select></div>
      <div class="md:col-span-2"><label class="block text-xs font-bold mb-1">Licensed Module Bundle</label><select name="module_preset" class="w-full h-11 px-3 rounded-xl border">{% for pk, pinfo in module_presets.items() %}<option value="{{ pk }}">{{ pinfo[0] }} ({{ pinfo[1] | join(', ') }})</option>{% endfor %}</select></div>
    </div>
    <hr class="my-4">
    <h3 class="font-black text-base">Initial Hospital Admin Account</h3>
    <div class="grid md:grid-cols-3 gap-3">
      <input name="admin_name" required placeholder="Admin Full Name" class="h-11 px-3 rounded-xl border">
      <input name="admin_username" required placeholder="Username (e.g. admin)" autocapitalize="none" class="h-11 px-3 rounded-xl border">
      <input type="password" name="admin_password" required placeholder="Password (8+ chars, letters & numbers)" class="h-11 px-3 rounded-xl border">
    </div>
    <button class="w-full h-14 bg-emerald-600 hover:bg-emerald-700 text-white font-bold text-lg rounded-xl">Complete Setup &amp; Lock Wizard</button>
  </form>
</div>{% endblock %}""",

"login.html": """{% extends "base.html" %}{% block content %}
<div class="max-w-md mx-auto mt-8 bg-white p-8 rounded-2xl shadow-sm border">
  <h2 class="text-2xl font-black mb-1">Staff sign in</h2>
  <p class="text-sm text-slate-500 mb-5">Sign in with your assigned personal account.</p>
  {% if error %}<div class="mb-4 p-3 bg-red-50 border border-red-300 text-red-700 text-sm rounded-xl">{{ error }}</div>{% endif %}
  <form method="POST" action="/login" class="space-y-4">
    <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
    <input name="username" required autofocus placeholder="Username" autocapitalize="none" class="w-full h-12 px-4 rounded-xl border">
    <input type="password" name="password" required placeholder="Password" class="w-full h-12 px-4 rounded-xl border">
    <button class="w-full h-14 bg-emerald-600 hover:bg-emerald-700 text-white font-bold text-lg rounded-xl">Sign in</button>
  </form>
  {% if fac.is_demo == '1' %}
  <div class="mt-5 p-3 bg-amber-50 border border-amber-200 rounded-xl text-xs text-amber-900">
    <div class="font-bold mb-1">Demo Usernames (use password from demo_passwords.txt or HMS_DEMO_PASSWORD):</div>
    <div class="font-mono leading-relaxed">admin &middot; owner &middot; storekeeper &middot; incharge &middot; approver &middot; reception &middot; geri &middot; nurse1 &middot; dr.a &middot; dr.b &middot; lab &middot; pharmacy</div>
  </div>
  {% endif %}
</div>{% endblock %}""",

"home.html": """{% extends "base.html" %}{% block content %}
<div class="bg-white rounded-2xl p-10 text-center shadow-sm border max-w-xl mx-auto">
  <h2 class="text-xl font-black">Welcome, {{ user.name }}</h2>
  <p class="text-slate-500 mt-2">Use the navigation rail on the left to open your assigned screens. Roles: <b>{{ user.roles | join(', ') }}</b>.</p>
</div>{% endblock %}""",

"error.html": """{% extends "base.html" %}{% block content %}
<div class="bg-white rounded-2xl p-10 text-center shadow border max-w-xl mx-auto">
  <h2 class="text-xl font-black">{{ code }}</h2><p class="text-slate-600 mt-2">{{ detail }}</p>
  <a href="/" class="inline-block mt-5 px-5 py-3 bg-emerald-600 text-white font-bold rounded-xl">Back</a>
</div>{% endblock %}""",

"old_records.html": """{% extends "base.html" %}{% block content %}
<div class="grid lg:grid-cols-3 gap-6">
<div class="lg:col-span-2 bg-white rounded-2xl shadow p-6 border">
  <div class="border-b pb-3 mb-4"><h2 class="text-xl font-black">Enter an old patient file</h2>
    <p class="text-xs text-slate-500">Copy the details from the paper file. This does not start a visit or send the patient anywhere.</p></div>
  <form method="POST" action="/reception/old-records" class="space-y-4">
    <div class="grid md:grid-cols-2 gap-4">
      <div><label class="block text-sm font-bold mb-1">OPD number on the file*</label><input name="opd_no" required class="w-full h-12 px-4 rounded-xl border"></div>
      <div><label class="block text-sm font-semibold mb-1">Card number</label><input name="card_no" class="w-full h-12 px-4 rounded-xl border"></div>
      <div class="md:col-span-2"><label class="block text-sm font-bold mb-1">Full name*</label><input name="full_name" required class="w-full h-12 px-4 rounded-xl border"></div>
      <div><label class="block text-sm font-semibold mb-1">Age (as best known)</label><input type="number" name="age_years" min="0" max="120" class="w-full h-12 px-4 rounded-xl border"></div>
      <div><label class="block text-sm font-semibold mb-1">Sex</label><select name="sex" class="w-full h-12 px-4 rounded-xl border"><option value="">Choose</option><option value="F">Female</option><option value="M">Male</option></select></div>
      <div><label class="block text-sm font-semibold mb-1">ID number</label><input name="id_number" class="w-full h-12 px-4 rounded-xl border"></div>
      <div><label class="block text-sm font-semibold mb-1">Phone</label><input name="phone" class="w-full h-12 px-4 rounded-xl border"></div>
      <div class="md:col-span-2"><label class="block text-sm font-semibold mb-1">Village / landmark</label><input name="village_landmark" class="w-full h-12 px-4 rounded-xl border"></div>
      <div class="md:col-span-2"><label class="block text-sm font-semibold mb-1">Known allergies</label><input name="allergies" class="w-full h-12 px-4 rounded-xl border"></div>
      <div><label class="block text-sm font-semibold mb-1">Date of last visit on the file</label><input type="date" name="last_visit_date" class="w-full h-12 px-4 rounded-xl border"></div>
      <div><label class="block text-sm font-semibold mb-1">Last visit: diagnosis / treatment</label><input name="last_visit_summary" class="w-full h-12 px-4 rounded-xl border"></div>
    </div>
    <button class="w-full h-14 bg-emerald-600 hover:bg-emerald-700 text-white font-bold text-lg rounded-xl">Save and enter the next file</button>
  </form>
</div>
<div class="bg-white rounded-2xl shadow p-6 border">
  <p class="text-sm text-slate-500">Entered today</p><p class="text-3xl font-black text-emerald-700">{{ today_count }}</p>
  <p class="text-sm text-slate-500 mt-3">Old files entered in total: <b>{{ total }}</b></p>
  <h3 class="font-bold mt-5 mb-2">Last 10</h3>
  {% for r in recent %}<div class="text-sm py-1 border-b last:border-0">{{ r.full_name }} <span class="text-xs text-slate-400">{{ r.opd_no }}</span></div>
  {% else %}<p class="text-sm text-slate-400">None yet.</p>{% endfor %}
</div></div>{% endblock %}""",

"finance.html": """{% extends "base.html" %}{% block content %}
<div class="mb-6 flex justify-between items-center gap-3">
  <div><h2 class="text-2xl font-black">Finance: SHA check before triage</h2>
    <p class="text-sm text-slate-500">Verify SHA eligibility, capture pre-auth if any, or confirm cash.</p></div>
  <div class="bg-blue-100 text-blue-800 font-bold px-4 py-2 rounded-xl text-sm">Waiting: {{ visits|length }}</div>
</div>
{% if not visits %}<div class="bg-white rounded-2xl p-12 text-center shadow border"><p class="text-lg font-bold text-slate-600">Nobody waiting for a check.</p></div>
{% else %}<div class="grid md:grid-cols-2 lg:grid-cols-3 gap-6">{% for v in visits %}
<div class="bg-white rounded-2xl shadow p-6 border">
  <div class="flex justify-between mb-2"><span class="font-mono text-xs font-bold bg-slate-100 px-2.5 py-1 rounded">{{ v.opd_no }}</span>
    <span class="text-xs font-black uppercase px-2.5 py-1 rounded {% if v.payer == 'sha' %}bg-purple-100 text-purple-800{% else %}bg-amber-100 text-amber-800{% endif %}">{{ v.payer }}</span></div>
  <h3 class="text-lg font-black">{{ v.full_name }}</h3>
  <p class="text-xs text-slate-500">{{ v.sex or '-' }}, {{ v.age_years if v.age_years is not none else '-' }} yrs &middot; {{ v.village_landmark or 'Village not recorded' }}</p>
  <div class="mt-3 p-3 bg-slate-50 rounded-xl text-xs space-y-1">
    <div><b>Reason:</b> {{ v.reason or 'Not recorded' }}</div>
    <div><b>ID on file:</b> <span class="font-mono">{{ v.id_number or 'none' }}</span></div>
    <div><b>SHA No.:</b> <span class="font-mono">{{ v.sha_number or 'none' }}</span></div>
    {% if v.brought_by_name %}<div><b>Brought by:</b> {{ v.brought_by_name }}</div>{% endif %}</div>
  <form method="POST" action="/finance/check/{{ v.visit_id }}" class="mt-4 pt-4 border-t space-y-2.5">
    <select name="outcome" class="w-full h-11 px-3 rounded-lg border font-bold">
      <option value="sha_eligible" {% if v.payer == 'sha' %}selected{% endif %}>SHA: eligible</option>
      <option value="sha_not_eligible">SHA: not eligible (pays cash)</option>
      <option value="cash" {% if v.payer == 'cash' %}selected{% endif %}>Cash patient (no SHA check)</option></select>
    <input name="id_number_checked" value="{{ v.id_number or '' }}" placeholder="National ID checked" class="w-full h-11 px-3 rounded-lg border font-mono">
    <input name="sha_number" value="{{ v.sha_number or '' }}" placeholder="SHA Member No. (optional)" class="w-full h-11 px-3 rounded-lg border font-mono text-sm">
    <input name="sha_preauth_code" value="{{ v.sha_preauth_code or '' }}" placeholder="SHA Pre-Auth Code (optional)" class="w-full h-11 px-3 rounded-lg border font-mono text-sm">
    <input name="note" placeholder="Note (optional)" class="w-full h-11 px-3 rounded-lg border text-sm">
    <button class="w-full h-12 bg-blue-600 hover:bg-blue-700 text-white font-bold rounded-xl">Confirm and send to Triage &rarr;</button>
  </form>
</div>{% endfor %}</div>{% endif %}{% endblock %}""",

"doctor.html": """{% extends "base.html" %}{% block content %}
<div class="mb-6 flex justify-between items-center gap-3">
  <div><h2 class="text-2xl font-black">Doctor queue</h2><p class="text-sm text-slate-500">Patients with vitals recorded</p></div>
  <div class="bg-emerald-100 text-emerald-800 font-bold px-4 py-2 rounded-xl text-sm">In queue: {{ queue|length }}</div>
</div>
{% if not queue %}<div class="bg-white rounded-2xl p-12 text-center shadow border"><p class="text-lg font-bold text-slate-600">Queue is clear.</p></div>
{% else %}<div class="grid lg:grid-cols-2 gap-6">{% for item in queue %}{% set v = item.visit %}{% set vit = item.vitals %}
<div class="bg-white rounded-2xl shadow p-6 border flex flex-col justify-between">
  <div>
    <div class="flex justify-between items-start mb-3"><div>
      <span class="font-mono text-xs font-bold bg-slate-100 px-2.5 py-1 rounded">{{ v.opd_no }}</span>
      <h3 class="text-xl font-black mt-1">{{ v.full_name }}</h3>
      <p class="text-xs text-slate-500">{{ v.sex or '-' }}, {{ v.age_years if v.age_years is not none else '-' }} yrs &middot; {{ v.phone or 'no phone' }} &middot; {{ v.village_landmark or 'village not recorded' }}</p></div>
      <span class="text-xs font-black uppercase px-3 py-1 rounded-full {% if v.payer == 'sha' %}bg-purple-100 text-purple-800{% else %}bg-amber-100 text-amber-800{% endif %}">{{ v.payer }}</span></div>
    <div class="bg-slate-50 p-3 rounded-xl mb-3 text-xs"><b>Reason:</b> {{ v.reason or 'not recorded' }}{% if item.wait is not none %} &middot; waiting {{ item.wait }} min{% endif %}</div>
    {% if v.allergies %}<div class="mb-3 p-3 bg-red-100 border border-red-300 text-red-800 rounded-xl text-xs font-bold">ALLERGIES: {{ v.allergies }}</div>{% endif %}
    {% if vit %}<div class="rounded-xl border p-4 bg-slate-50">
      <div class="flex justify-between mb-3"><h4 class="text-xs font-bold uppercase text-slate-500">Triage vitals</h4><span class="text-[10px] text-slate-400">by {{ vit.nurse_name or 'nurse' }}</span></div>
      <div class="grid grid-cols-4 gap-2 text-center text-xs">
        <div class="p-2 rounded-lg border {% if vit.temp_flag %}border-red-500 bg-red-50 text-red-700 font-bold{% else %}bg-white{% endif %}"><span class="block text-[10px] uppercase text-slate-400">Temp</span><span class="text-sm font-black">{{ vit.temp_c }}&deg;C</span></div>
        <div class="p-2 rounded-lg border {% if vit.bp_flag %}border-red-500 bg-red-50 text-red-700 font-bold{% else %}bg-white{% endif %}"><span class="block text-[10px] uppercase text-slate-400">BP</span><span class="text-sm font-black">{{ vit.bp_sys }}/{{ vit.bp_dia }}</span></div>
        <div class="p-2 rounded-lg border bg-white"><span class="block text-[10px] uppercase text-slate-400">Pulse</span><span class="text-sm font-black">{{ vit.pulse or '-' }}</span></div>
        <div class="p-2 rounded-lg border bg-white"><span class="block text-[10px] uppercase text-slate-400">BMI</span><span class="text-sm font-black">{{ vit.bmi or '-' }}</span><span class="block text-[9px] text-slate-400">{{ vit.weight_kg }}kg {{ vit.height_cm }}cm</span></div>
      </div>
      {% if vit.notes %}<p class="mt-3 text-xs text-slate-600 italic">Nurse note: {{ vit.notes }}</p>{% endif %}
    </div>{% else %}<p class="text-xs text-slate-400">No vitals recorded.</p>{% endif %}
    {% if item.past %}<div class="mt-4"><h5 class="text-xs font-bold text-slate-600 mb-1">Previous visits</h5><div class="space-y-1 text-xs">
      {% for pv in item.past %}<div class="flex justify-between p-2 bg-slate-50 rounded border"><span>{{ pv.visit_date }} &middot; {{ pv.reason or 'visit' }}</span><span class="font-bold text-slate-500 uppercase">{{ pv.outcome or '' }}</span></div>{% endfor %}
    </div></div>{% endif %}
  </div>
  <div class="mt-5 pt-4 border-t flex items-center justify-between">
    <span class="text-xs text-emerald-700 font-bold">Ready for doctor</span>
    <a href="/doctor/visit/{{ v.visit_id }}" class="h-12 px-6 inline-flex items-center bg-slate-800 hover:bg-black text-white text-sm font-bold rounded-xl">Open consultation &rarr;</a>
  </div>
</div>{% endfor %}</div>{% endif %}{% endblock %}""",
}

template_loader = DictLoader(TEMPLATES)
env = Environment(loader=template_loader, autoescape=True)
env.filters["station"] = lambda s: STATION_LABELS.get(s, s)

import slice2  # noqa: E402
app.include_router(slice2.router)
TEMPLATES.update(slice2.TEMPLATES2)
import slice3  # noqa: E402
app.include_router(slice3.router)
TEMPLATES.update(slice3.TEMPLATES3)
import slice4  # noqa: E402
app.include_router(slice4.router)
TEMPLATES.update(slice4.TEMPLATES4)
import slice4b  # noqa: E402
app.include_router(slice4b.router)
TEMPLATES.update(slice4b.TEMPLATES4B)
import slice4c  # noqa: E402
app.include_router(slice4c.router)
TEMPLATES.update(slice4c.TEMPLATES4C)
import slice4d  # noqa: E402
app.include_router(slice4d.router)
TEMPLATES.update(slice4d.TEMPLATES4D)
import slice5  # noqa: E402
app.include_router(slice5.router)
TEMPLATES.update(slice5.TEMPLATES5)
import slice6  # noqa: E402
app.include_router(slice6.router)
TEMPLATES.update(slice6.TEMPLATES6)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000)
