"""
Slice 4c (Phase B2):
- Physical Stock-Take (Main Store & Pharmacy shelf, backdatable e.g. May 1st, variance preview & reconciliation)
- Bulk CSV Catalog & Opening Stock Import (dry-run validation preview + atomic commit)
- Plain Printable A4 Shelf & Batch Labels (NO QR codes: clear text, selling price, batch, expiry)
- Store Valuation, Near-Expiry, Low-Stock & Requisitions/LPO Reports + Safe CSV Export
Loaded by main.py after slice4b.py.
"""
import csv
import io
import sqlite3
import sys
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response

import slice2 as s2
import slice4b as s4b

m = sys.modules.get("main") or sys.modules["__main__"]
get_db, require, render, go, flash, audit = m.get_db, m.require, m.render, m.go, m.flash, m.audit
NOW, TODAY = m.NOW, m.TODAY
router = APIRouter()

VALID_CATEGORIES = ("medicine", "non_pharm", "lab_reagent", "equipment")
VALID_SOURCES = ("purchase", "donation", "opening_balance")
MAX_CSV_BYTES = 2 * 1024 * 1024
MAX_CSV_ROWS = 2000


def _csv_safe(val: Any) -> str:
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def _next_take_no(con: sqlite3.Connection) -> str:
    row = con.execute("SELECT value FROM settings WHERE key='next_stock_take_no'").fetchone()
    n = int(row[0]) if row else 101
    con.execute(
        "INSERT INTO settings(key, value) VALUES ('next_stock_take_no', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(n + 1),),
    )
    return f"ST-{n:04d}"


# ------------------------------------------------------------------ 1. Physical Stock-Take (Store & Pharmacy)
def _render_stock_take_page(
    request: Request,
    user: dict,
    con: sqlite3.Connection,
    st_id: Optional[int] = None,
    locked_location: Optional[str] = None,
    base_url: str = "/store/stock-take",
):
    where_loc = "WHERE st.location=?" if locked_location else ""
    params: Tuple[Any, ...] = (locked_location,) if locked_location else ()
    takes = con.execute(
        f"""SELECT st.*, u1.name AS created_name, u2.name AS posted_name,
                   (SELECT COUNT(*) FROM stock_take_items WHERE stock_take_id=st.id) AS item_count,
                   (SELECT COALESCE(SUM(variance_value), 0) FROM stock_take_items WHERE stock_take_id=st.id) AS net_val
            FROM stock_takes st
            LEFT JOIN users u1 ON u1.id = st.created_by
            LEFT JOIN users u2 ON u2.id = st.posted_by
            {where_loc}
            ORDER BY st.id DESC LIMIT 20""",
        params,
    ).fetchall()

    active_take = None
    items = []
    target_id = st_id
    if not target_id and takes:
        draft = next((t for t in takes if t["status"] == "draft"), None)
        target_id = int(draft["id"]) if draft else int(takes[0]["id"])
    if target_id:
        active_take = con.execute(
            """SELECT st.*, u1.name AS created_name, u2.name AS posted_name
               FROM stock_takes st
               LEFT JOIN users u1 ON u1.id = st.created_by
               LEFT JOIN users u2 ON u2.id = st.posted_by
               WHERE st.id=?""",
            (target_id,),
        ).fetchone()
        if active_take and (not locked_location or active_take["location"] == locked_location):
            items = con.execute(
                "SELECT * FROM stock_take_items WHERE stock_take_id=? ORDER BY id",
                (target_id,),
            ).fetchall()
        else:
            active_take = None

    can_post_store = bool(set(user.get("roles", [])) & {"storekeeper", "incharge", "owner", "admin"})
    can_post_pharm = can_post_store or ("pharmacy" in set(user.get("roles", [])))
    can_post = False
    if active_take:
        can_post = can_post_pharm if active_take["location"] == "pharmacy" else can_post_store

    return render(
        request,
        "stock_take.html",
        user,
        takes=takes,
        active_take=active_take,
        items=items,
        today=s4b._today_str(con),
        locked_location=locked_location,
        base_url=base_url,
        can_post=can_post,
    )


@router.get("/store/stock-take", response_class=HTMLResponse)
def store_stock_take_page(
    request: Request,
    st_id: Optional[int] = None,
    user=Depends(require("storekeeper", "incharge", "owner", "pharmacy")),
    con: sqlite3.Connection = Depends(get_db),
):
    return _render_stock_take_page(request, user, con, st_id=st_id, locked_location=None, base_url="/store/stock-take")


@router.get("/pharmacy/stock-take", response_class=HTMLResponse)
def pharmacy_stock_take_page(
    request: Request,
    st_id: Optional[int] = None,
    user=Depends(require("pharmacy", "storekeeper", "incharge", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    return _render_stock_take_page(request, user, con, st_id=st_id, locked_location="pharmacy", base_url="/pharmacy/stock-take")


def _start_stock_take(
    request: Request,
    user: dict,
    con: sqlite3.Connection,
    location: str,
    take_date: str,
    note: str,
    redirect_base: str,
):
    if location not in ("store", "pharmacy"):
        flash(request, "Invalid stock-take location.", "err")
        return go(redirect_base)
    if location == "store" and not (set(user.get("roles", [])) & {"storekeeper", "incharge", "owner", "admin"}):
        raise HTTPException(status_code=403, detail="Only Storekeeper, In-charge, or Owner can start a Main Store stock-take.")
    tx_d = s4b._valid_tx_date(con, take_date)
    if not tx_d:
        flash(request, "Invalid stock-take date.", "err")
        return go(redirect_base)

    con.execute("BEGIN IMMEDIATE")
    try:
        take_no = _next_take_no(con)
        st_id = con.execute(
            f"INSERT INTO stock_takes(take_no, location, take_date, status, note, created_by, created_at) VALUES (?,?,?,'draft',?,?,{NOW})",
            (take_no, location, tx_d, note.strip()[:200] or None, user["id"]),
        ).lastrowid
        assert st_id is not None

        if location == "store":
            rows = con.execute(
                """SELECT si.id AS store_item_id, si.drug_id, si.name, si.unit, si.default_unit_cost,
                          COALESCE((SELECT SUM(qty_remaining) FROM store_batches WHERE item_id=si.id AND qty_remaining > 0), 0) AS sys_qty,
                          COALESCE((SELECT AVG(NULLIF(unit_cost, 0)) FROM store_batches WHERE item_id=si.id AND qty_remaining > 0), si.default_unit_cost) AS avg_cost
                   FROM store_items si WHERE si.active=1 ORDER BY si.name"""
            ).fetchall()
            for r in rows:
                sys_q = int(r["sys_qty"] or 0)
                ucost = round(float(r["avg_cost"] or r["default_unit_cost"] or 0), 2)
                con.execute(
                    """INSERT INTO stock_take_items(stock_take_id, store_item_id, drug_id, item_name, unit, system_qty, counted_qty, variance_qty, unit_cost, variance_value)
                       VALUES (?,?,?,?,?,?,?,?,?,0)""",
                    (int(st_id), int(r["store_item_id"]), r["drug_id"], r["name"], r["unit"], sys_q, sys_q, 0, ucost),
                )
        else:
            rows = con.execute(
                """SELECT d.id AS drug_id, d.name, d.strength, d.unit, d.price_per_unit,
                          COALESCE((SELECT SUM(qty_remaining) FROM drug_batches WHERE drug_id=d.id AND qty_remaining > 0 AND approval_status != 'rejected'), 0) AS sys_qty,
                          COALESCE((SELECT AVG(NULLIF(unit_cost, 0)) FROM drug_batches WHERE drug_id=d.id AND qty_remaining > 0), ROUND(d.price_per_unit * 0.55, 2)) AS avg_cost
                   FROM drugs d WHERE d.active=1 ORDER BY d.name"""
            ).fetchall()
            for r in rows:
                sys_q = int(r["sys_qty"] or 0)
                ucost = round(float(r["avg_cost"] or 0), 2)
                dname = f"{r['name']} {r['strength'] or ''}".strip()
                con.execute(
                    """INSERT INTO stock_take_items(stock_take_id, store_item_id, drug_id, item_name, unit, system_qty, counted_qty, variance_qty, unit_cost, variance_value)
                       VALUES (?,NULL,?,?,?,?,?,?,?,0)""",
                    (int(st_id), int(r["drug_id"]), dname, r["unit"], sys_q, sys_q, 0, ucost),
                )

        audit(con, user["id"], "start_stock_take", "stock_takes", int(st_id), new=f"{take_no} {location} {tx_d}", category="store", ip=m.client_ip(request))
        con.commit()
    except Exception as exc:
        con.rollback()
        flash(request, f"Could not create stock-take: {exc}", "err")
        return go(redirect_base)

    flash(request, f"Draft stock-take {take_no} started for {location.title()} ({tx_d}). Key physical counts and save.")
    return go(f"{redirect_base}?st_id={st_id}")


@router.post("/store/stock-take/start")
def store_stock_take_start(
    request: Request,
    location: str = Form("store"),
    take_date: str = Form(""),
    note: str = Form(""),
    user=Depends(require("storekeeper", "incharge", "owner", "pharmacy")),
    con: sqlite3.Connection = Depends(get_db),
):
    return _start_stock_take(request, user, con, location, take_date, note, "/store/stock-take")


@router.post("/pharmacy/stock-take/start")
def pharmacy_stock_take_start(
    request: Request,
    take_date: str = Form(""),
    note: str = Form(""),
    user=Depends(require("pharmacy", "storekeeper", "incharge", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    return _start_stock_take(request, user, con, "pharmacy", take_date, note, "/pharmacy/stock-take")


async def _save_stock_take_draft(request: Request, st_id: int, user: dict, con: sqlite3.Connection, redirect_base: str):
    st = con.execute("SELECT * FROM stock_takes WHERE id=?", (st_id,)).fetchone()
    if not st or st["status"] != "draft":
        flash(request, "Only draft stock-takes can be edited.", "err")
        return go(redirect_base)
    if st["location"] == "store" and not (set(user.get("roles", [])) & {"storekeeper", "incharge", "owner", "admin"}):
        raise HTTPException(status_code=403, detail="Insufficient permissions for Store stock-take.")

    form = await request.form()
    lines = con.execute("SELECT * FROM stock_take_items WHERE stock_take_id=?", (st_id,)).fetchall()
    for ln in lines:
        lid = int(ln["id"])
        raw_c = form.get(f"counted_{lid}")
        if raw_c is None:
            continue
        try:
            counted = max(0, int(str(raw_c).strip()))
        except ValueError:
            counted = int(ln["system_qty"])
        reason = str(form.get(f"reason_{lid}") or "").strip()[:120] or None
        var_q = counted - int(ln["system_qty"])
        var_val = round(var_q * float(ln["unit_cost"] or 0), 2)
        con.execute(
            "UPDATE stock_take_items SET counted_qty=?, variance_qty=?, variance_value=?, reason=? WHERE id=?",
            (counted, var_q, var_val, reason, lid),
        )
    audit(con, user["id"], "save_stock_take_draft", "stock_takes", st_id, category="store", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Saved counts and refreshed variances for {st['take_no']}.")
    return go(f"{redirect_base}?st_id={st_id}")


@router.post("/store/stock-take/{st_id}/save")
async def store_stock_take_save(
    request: Request,
    st_id: int,
    user=Depends(require("storekeeper", "incharge", "owner", "pharmacy")),
    con: sqlite3.Connection = Depends(get_db),
):
    return await _save_stock_take_draft(request, st_id, user, con, "/store/stock-take")


@router.post("/pharmacy/stock-take/{st_id}/save")
async def pharmacy_stock_take_save(
    request: Request,
    st_id: int,
    user=Depends(require("pharmacy", "storekeeper", "incharge", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    return await _save_stock_take_draft(request, st_id, user, con, "/pharmacy/stock-take")


def _post_stock_take(request: Request, st_id: int, user: dict, con: sqlite3.Connection, redirect_base: str):
    con.execute("BEGIN IMMEDIATE")
    try:
        st = con.execute("SELECT * FROM stock_takes WHERE id=?", (st_id,)).fetchone()
        if not st or st["status"] != "draft":
            con.rollback()
            flash(request, "Stock-take is already posted or missing.", "err")
            return go(redirect_base)
        if st["location"] == "store" and not (set(user.get("roles", [])) & {"storekeeper", "incharge", "owner", "admin"}):
            con.rollback()
            raise HTTPException(status_code=403, detail="Insufficient permissions to post Main Store stock-take.")

        tx_d = st["take_date"]
        lines = con.execute("SELECT * FROM stock_take_items WHERE stock_take_id=?", (st_id,)).fetchall()
        adjusted_count = 0
        for ln in lines:
            var_q = int(ln["variance_qty"])
            if var_q == 0:
                continue
            adjusted_count += 1
            note = f"Stock-take {st['take_no']}" + (f" ({ln['reason']})" if ln["reason"] else "")
            if st["location"] == "store" and ln["store_item_id"]:
                iid = int(ln["store_item_id"])
                ucost = float(ln["unit_cost"] or 0)
                if var_q > 0:
                    bid = con.execute(
                        f"""INSERT INTO store_batches(item_id, batch_no, qty_received, qty_remaining, source, unit_cost, total_value,
                            donor_or_supplier, invoice_or_ref, transaction_date, received_by, created_at)
                            VALUES (?,?,?,?,'opening_balance',?,?,'Stock-Take Reconciliation',?,?,?,{NOW})""",
                        (iid, st["take_no"], var_q, var_q, ucost, round(var_q * ucost, 2), st["take_no"], tx_d, user["id"]),
                    ).lastrowid
                    con.execute(
                        f"INSERT INTO store_movements(item_id, batch_id, change_units, reason, transaction_date, note, user_id, at) VALUES (?,?,?,'adjust',?,?,?,{NOW})",
                        (iid, bid, var_q, tx_d, note, user["id"]),
                    )
                else:
                    need = abs(var_q)
                    batches = con.execute(
                        "SELECT id, qty_remaining FROM store_batches WHERE item_id=? AND qty_remaining > 0 ORDER BY COALESCE(expiry_date,'9999-12-31'), id",
                        (iid,),
                    ).fetchall()
                    for b in batches:
                        if need <= 0:
                            break
                        take = min(need, int(b["qty_remaining"]))
                        con.execute("UPDATE store_batches SET qty_remaining = qty_remaining - ? WHERE id=?", (take, b["id"]))
                        con.execute(
                            f"INSERT INTO store_movements(item_id, batch_id, change_units, reason, transaction_date, note, user_id, at) VALUES (?,?,?,'adjust',?,?,?,{NOW})",
                            (iid, b["id"], -take, tx_d, note, user["id"]),
                        )
                        need -= take
            elif st["location"] == "pharmacy" and ln["drug_id"]:
                did = int(ln["drug_id"])
                ucost = float(ln["unit_cost"] or 0)
                if var_q > 0:
                    dbid = con.execute(
                        f"""INSERT INTO drug_batches(drug_id, batch_no, qty_received, qty_remaining, source, unit_cost, donor_or_supplier,
                            transaction_date, approval_status, approved_by, approved_at, received_by, received_at)
                            VALUES (?,?,?,?,'opening_balance',?,'Stock-Take Reconciliation',?,'approved',?,{NOW},?,{NOW})""",
                        (did, st["take_no"], var_q, var_q, ucost, tx_d, user["id"], user["id"]),
                    ).lastrowid
                    con.execute(
                        f"INSERT INTO stock_movements(drug_id, batch_id, change_units, reason, transaction_date, note, user_id, at) VALUES (?,?,?,'adjust',?,?,?,{NOW})",
                        (did, dbid, var_q, tx_d, note, user["id"]),
                    )
                else:
                    need = abs(var_q)
                    batches = con.execute(
                        "SELECT id, qty_remaining FROM drug_batches WHERE drug_id=? AND qty_remaining > 0 AND approval_status != 'rejected' ORDER BY COALESCE(expiry_date,'9999-12-31'), id",
                        (did,),
                    ).fetchall()
                    for b in batches:
                        if need <= 0:
                            break
                        take = min(need, int(b["qty_remaining"]))
                        con.execute("UPDATE drug_batches SET qty_remaining = qty_remaining - ? WHERE id=?", (take, b["id"]))
                        con.execute(
                            f"INSERT INTO stock_movements(drug_id, batch_id, change_units, reason, transaction_date, note, user_id, at) VALUES (?,?,?,'adjust',?,?,?,{NOW})",
                            (did, b["id"], -take, tx_d, note, user["id"]),
                        )
                        need -= take

        con.execute(
            f"UPDATE stock_takes SET status='posted', posted_by=?, posted_at={NOW} WHERE id=?",
            (user["id"], st_id),
        )
        audit(
            con, user["id"], "post_stock_take", "stock_takes", st_id,
            new=f"{st['take_no']} adjusted={adjusted_count} date={tx_d}",
            category="store", ip=m.client_ip(request),
        )
        con.commit()
    except HTTPException:
        raise
    except Exception as exc:
        con.rollback()
        flash(request, f"Failed to post stock-take: {exc}", "err")
        return go(f"{redirect_base}?st_id={st_id}")

    flash(request, f"Stock-take {st['take_no']} posted & reconciled ({adjusted_count} item adjustment(s) logged).")
    return go(f"{redirect_base}?st_id={st_id}")


@router.post("/store/stock-take/{st_id}/post")
def store_stock_take_post(
    request: Request,
    st_id: int,
    user=Depends(require("storekeeper", "incharge", "owner", "pharmacy")),
    con: sqlite3.Connection = Depends(get_db),
):
    return _post_stock_take(request, st_id, user, con, "/store/stock-take")


@router.post("/pharmacy/stock-take/{st_id}/post")
def pharmacy_stock_take_post(
    request: Request,
    st_id: int,
    user=Depends(require("pharmacy", "storekeeper", "incharge", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    return _post_stock_take(request, st_id, user, con, "/pharmacy/stock-take")


# ------------------------------------------------------------------ 2. Bulk CSV Import (Store Catalog & Opening Stock)
def _parse_store_csv(con: sqlite3.Connection, raw_text: str) -> Tuple[List[dict], List[dict]]:
    valid: List[dict] = []
    errors: List[dict] = []
    text = raw_text.lstrip("\ufeff").strip()
    if not text:
        return [], [{"row": 0, "error": "CSV input is empty."}]
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return [], [{"row": 0, "error": "Missing CSV header row."}]
    norm_fields = {f.strip().lower(): f for f in reader.fieldnames if f}
    if not {"name", "category", "unit"} <= set(norm_fields):
        return [], [{"row": 0, "error": "CSV must include columns: name, category, unit."}]

    today = s4b._today_str(con)
    for idx, raw_row in enumerate(reader, start=2):
        if idx > MAX_CSV_ROWS + 1:
            errors.append({"row": idx, "error": f"Exceeded maximum {MAX_CSV_ROWS} rows per import."})
            break
        row = {k.strip().lower(): (v or "").strip() for k, v in raw_row.items() if k}
        name = row.get("name", "")[:80]
        cat = row.get("category", "").lower()
        unit = row.get("unit", "")[:20]
        if not name or cat not in VALID_CATEGORIES or not unit:
            errors.append({"row": idx, "error": f"Row {idx}: name, valid category ({'/'.join(VALID_CATEGORIES)}), and unit are required."})
            continue
        try:
            qty = int(row.get("qty") or "0")
            ucost = float(row.get("unit_cost") or "0")
            reorder = int(row.get("reorder_level") or "10")
            sp_raw = row.get("selling_price", "")
            selling_price = float(sp_raw) if sp_raw != "" else None
        except ValueError:
            errors.append({"row": idx, "error": f"Row {idx}: qty, unit_cost, reorder_level, and selling_price must be numeric."})
            continue
        if qty < 0 or ucost < 0 or reorder < 0 or (selling_price is not None and selling_price < 0):
            errors.append({"row": idx, "error": f"Row {idx}: quantities and prices cannot be negative."})
            continue
        src = (row.get("source") or "opening_balance").lower()
        if src not in VALID_SOURCES:
            errors.append({"row": idx, "error": f"Row {idx}: invalid source '{src}'."})
            continue
        tx_date = row.get("transaction_date") or today
        if not s2.valid_date(tx_date):
            errors.append({"row": idx, "error": f"Row {idx}: invalid transaction_date '{tx_date}' (use YYYY-MM-DD)."})
            continue
        exp = row.get("expiry_date") or ""
        if exp and not s2.valid_date(exp):
            errors.append({"row": idx, "error": f"Row {idx}: invalid expiry_date '{exp}' (use YYYY-MM-DD)."})
            continue

        valid.append({
            "row": idx,
            "name": name,
            "category": cat,
            "unit": unit,
            "strength": row.get("strength", "")[:40],
            "form": (row.get("form") or "unit")[:30],
            "selling_price": selling_price,
            "reorder_level": reorder,
            "qty": qty,
            "unit_cost": round(ucost, 2),
            "source": src,
            "transaction_date": tx_date,
            "batch_no": row.get("batch_no", "")[:40] or None,
            "expiry_date": exp or None,
            "supplier_or_donor": row.get("supplier_or_donor", "")[:100] or None,
        })
    return valid, errors


@router.get("/store/import", response_class=HTMLResponse)
def store_import_page(request: Request, user=Depends(require("storekeeper", "incharge", "owner")), con: sqlite3.Connection = Depends(get_db)):
    return render(
        request,
        "store_import.html",
        user,
        csv_text="",
        preview=None,
        errors=None,
        today=s4b._today_str(con),
    )


@router.get("/store/import/template.csv")
def store_import_template(user=Depends(require("storekeeper", "incharge", "owner")), con: sqlite3.Connection = Depends(get_db)):
    may_d = f"{datetime.now().year}-05-01"
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["name", "category", "unit", "strength", "form", "selling_price", "reorder_level", "qty", "unit_cost", "source", "transaction_date", "batch_no", "expiry_date", "supplier_or_donor"])
    w.writerow(["Amoxyl", "medicine", "capsule", "500mg", "capsule", "15", "50", "500", "8.50", "opening_balance", may_d, "AMX-MAY", f"{datetime.now().year + 1}-12-31", "May Stock-Take"])
    w.writerow(["Examination Gloves", "non_pharm", "box", "", "", "", "10", "30", "650", "donation", may_d, "GLV-DON", "", "County Health"])
    return Response(
        buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="store_import_template.csv"'},
    )


@router.post("/store/import/preview", response_class=HTMLResponse)
async def store_import_preview(
    request: Request,
    csv_text: str = Form(""),
    csv_file: Optional[UploadFile] = File(None),
    user=Depends(require("storekeeper", "incharge", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    raw = csv_text
    if csv_file and csv_file.filename:
        data = await csv_file.read(MAX_CSV_BYTES + 1)
        if len(data) > MAX_CSV_BYTES:
            flash(request, "CSV file exceeds 2 MB limit.", "err")
            return go("/store/import")
        raw = data.decode("utf-8", errors="replace")
    valid, errors = _parse_store_csv(con, raw)
    return render(
        request,
        "store_import.html",
        user,
        csv_text=raw,
        preview=valid,
        errors=errors,
        today=s4b._today_str(con),
    )


@router.post("/store/import/commit")
def store_import_commit(
    request: Request,
    csv_text: str = Form(...),
    user=Depends(require("storekeeper", "incharge", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    if len(csv_text.encode("utf-8")) > MAX_CSV_BYTES:
        flash(request, "CSV payload exceeds 2 MB limit.", "err")
        return go("/store/import")
    valid, errors = _parse_store_csv(con, csv_text)
    if errors or not valid:
        flash(request, f"Import blocked: {len(errors)} error(s) found. Fix CSV rows and preview again.", "err")
        return go("/store/import")

    ip = m.client_ip(request)
    con.execute("BEGIN IMMEDIATE")
    try:
        items_added = 0
        batches_added = 0
        for row in valid:
            drug_id: Optional[int] = None
            display_name = row["name"]
            if row["category"] == "medicine":
                drug_id = s4b._sync_medicine_to_drug(
                    con, row["name"], row["strength"], row["form"], row["unit"],
                    row["selling_price"], row["reorder_level"], "General", "Orals", user["id"], ip,
                )
                if row["strength"]:
                    display_name = f"{row['name']} {row['strength']}".strip()

            existing = con.execute(
                "SELECT id FROM store_items WHERE LOWER(name)=LOWER(?) AND category=? AND LOWER(unit)=LOWER(?)",
                (display_name, row["category"], row["unit"]),
            ).fetchone()
            if existing:
                item_id = int(existing["id"])
            else:
                item_id = int(con.execute(
                    "INSERT INTO store_items(name, category, unit, reorder_level, default_unit_cost, drug_id) VALUES (?,?,?,?,?,?)",
                    (display_name, row["category"], row["unit"], row["reorder_level"], row["unit_cost"], drug_id),
                ).lastrowid or 0)
                items_added += 1

            if row["qty"] > 0:
                total_v = round(row["qty"] * row["unit_cost"], 2)
                bid = con.execute(
                    f"""INSERT INTO store_batches(item_id, batch_no, expiry_date, qty_received, qty_remaining, source, unit_cost,
                        total_value, selling_price_set, donor_or_supplier, invoice_or_ref, transaction_date, received_by, created_at)
                        VALUES (?,?,?,?,?,?,?,?,?,?,'CSV-IMPORT',?,?,{NOW})""",
                    (item_id, row["batch_no"], row["expiry_date"], row["qty"], row["qty"], row["source"],
                     row["unit_cost"], total_v, row["selling_price"], row["supplier_or_donor"], row["transaction_date"], user["id"]),
                ).lastrowid
                mv_reason = "opening" if row["source"] == "opening_balance" else "receive"
                con.execute(
                    f"INSERT INTO store_movements(item_id, batch_id, change_units, reason, transaction_date, note, user_id, at) VALUES (?,?,?,?,?,?,?,{NOW})",
                    (item_id, bid, row["qty"], mv_reason, row["transaction_date"], f"CSV import ({row['source']})", user["id"]),
                )
                batches_added += 1

        audit(con, user["id"], "bulk_csv_import", "store_batches", None,
              new=f"rows={len(valid)} new_items={items_added} batches={batches_added}", category="store", ip=ip)
        con.commit()
    except Exception as exc:
        con.rollback()
        flash(request, f"CSV import failed: {exc}", "err")
        return go("/store/import")

    flash(request, f"CSV import complete: {len(valid)} rows processed ({items_added} new catalog items, {batches_added} batches posted).")
    return go("/store")


# ------------------------------------------------------------------ 3. Plain Printable A4 Shelf & Batch Labels (No QR Codes)
def _render_labels_page(
    request: Request,
    user: dict,
    con: sqlite3.Connection,
    location: str,
    q: str,
    category: str,
    back_href: str,
):
    today = s4b._today_str(con)
    soon_cutoff = (datetime.strptime(today, "%Y-%m-%d") + timedelta(days=90)).strftime("%Y-%m-%d")
    labels: List[dict] = []
    if location == "store":
        where = ["sb.qty_remaining > 0"]
        params: List[Any] = []
        if category:
            where.append("si.category = ?")
            params.append(category)
        if q.strip():
            where.append("(LOWER(si.name) LIKE ? OR LOWER(COALESCE(sb.batch_no,'')) LIKE ?)")
            like = f"%{q.strip().lower()}%"
            params.extend([like, like])
        rows = con.execute(
            f"""SELECT si.name, si.category, si.unit, d.price_per_unit AS selling_price, d.is_free,
                       sb.batch_no, sb.expiry_date, sb.qty_remaining, sb.source, sb.unit_cost, sb.transaction_date
                FROM store_batches sb
                JOIN store_items si ON si.id = sb.item_id
                LEFT JOIN drugs d ON d.id = si.drug_id
                WHERE {' AND '.join(where)}
                ORDER BY si.name, sb.expiry_date""",
            params,
        ).fetchall()
        for r in rows:
            labels.append({
                "area": "MAIN STORE",
                "title": r["name"],
                "sub": r["category"].replace("_", " ").title(),
                "unit": r["unit"],
                "selling_price": r["selling_price"],
                "is_free": r["is_free"],
                "unit_cost": r["unit_cost"],
                "source": r["source"],
                "batch_no": r["batch_no"] or "NO BATCH",
                "expiry_date": r["expiry_date"] or "N/A",
                "expiring_soon": bool(r["expiry_date"] and r["expiry_date"] <= soon_cutoff),
                "qty": r["qty_remaining"],
                "tx_date": r["transaction_date"],
            })
    else:
        where = ["db.qty_remaining > 0", "db.approval_status != 'rejected'"]
        params = []
        if q.strip():
            where.append("(LOWER(d.name) LIKE ? OR LOWER(COALESCE(db.batch_no,'')) LIKE ?)")
            like = f"%{q.strip().lower()}%"
            params.extend([like, like])
        rows = con.execute(
            f"""SELECT d.name, d.strength, d.form, d.unit, d.price_per_unit AS selling_price, d.is_free,
                       db.batch_no, db.expiry_date, db.qty_remaining, db.source, db.unit_cost, db.transaction_date
                FROM drug_batches db
                JOIN drugs d ON d.id = db.drug_id
                WHERE {' AND '.join(where)}
                ORDER BY d.name, db.expiry_date""",
            params,
        ).fetchall()
        for r in rows:
            labels.append({
                "area": "PHARMACY SHELF",
                "title": f"{r['name']} {r['strength'] or ''}".strip(),
                "sub": r["form"] or "Medicine",
                "unit": r["unit"],
                "selling_price": r["selling_price"],
                "is_free": r["is_free"],
                "unit_cost": r["unit_cost"],
                "source": r["source"],
                "batch_no": r["batch_no"] or "NO BATCH",
                "expiry_date": r["expiry_date"] or "N/A",
                "expiring_soon": bool(r["expiry_date"] and r["expiry_date"] <= soon_cutoff),
                "qty": r["qty_remaining"],
                "tx_date": r["transaction_date"],
            })

    return render(
        request,
        "labels_print.html",
        user,
        labels=labels,
        location=location,
        q=q,
        category=category,
        categories=VALID_CATEGORIES,
        back_href=back_href,
        can_switch_store=("store" in m.ENABLED and bool(set(user.get("roles", [])) & {"storekeeper", "incharge", "owner", "admin"})),
        can_switch_pharm=("pharmacy" in m.ENABLED),
    )


@router.get("/store/labels", response_class=HTMLResponse)
def store_labels_page(
    request: Request,
    location: str = "store",
    q: str = "",
    category: str = "",
    user=Depends(require("storekeeper", "incharge", "owner", "pharmacy")),
    con: sqlite3.Connection = Depends(get_db),
):
    loc = location if location in ("store", "pharmacy") else "store"
    if loc == "pharmacy" and "pharmacy" not in m.ENABLED:
        loc = "store"
    return _render_labels_page(request, user, con, loc, q, category, "/store")


@router.get("/pharmacy/labels", response_class=HTMLResponse)
def pharmacy_labels_page(
    request: Request,
    q: str = "",
    user=Depends(require("pharmacy", "storekeeper", "incharge", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    return _render_labels_page(request, user, con, "pharmacy", q, "", "/pharmacy/drugs")


# ------------------------------------------------------------------ 4. Store Valuation, Expiry, Low-Stock & Requisition Reports
def _collect_reports(con: sqlite3.Connection) -> Dict[str, Any]:
    today = s4b._today_str(con)
    d90 = (datetime.strptime(today, "%Y-%m-%d") + timedelta(days=90)).strftime("%Y-%m-%d")

    val_rows = con.execute(
        """SELECT si.category, sb.source,
                  COALESCE(SUM(sb.qty_remaining), 0) AS units,
                  COALESCE(SUM(sb.qty_remaining * sb.unit_cost), 0) AS value_kes
           FROM store_batches sb JOIN store_items si ON si.id = sb.item_id
           WHERE sb.qty_remaining > 0
           GROUP BY si.category, sb.source
           ORDER BY si.category, sb.source"""
    ).fetchall()

    pharm_val = con.execute(
        """SELECT source, COALESCE(SUM(qty_remaining), 0) AS units,
                  COALESCE(SUM(qty_remaining * unit_cost), 0) AS value_kes
           FROM drug_batches WHERE qty_remaining > 0 AND approval_status != 'rejected'
           GROUP BY source"""
    ).fetchall()

    expiring_store = con.execute(
        """SELECT 'Main Store' AS area, si.name, si.unit, sb.batch_no, sb.expiry_date, sb.qty_remaining AS qty,
                  ROUND(sb.qty_remaining * sb.unit_cost, 2) AS val_kes
           FROM store_batches sb JOIN store_items si ON si.id = sb.item_id
           WHERE sb.qty_remaining > 0 AND sb.expiry_date IS NOT NULL AND sb.expiry_date <= ?
           ORDER BY sb.expiry_date""",
        (d90,),
    ).fetchall()

    expiring_pharm = con.execute(
        """SELECT 'Pharmacy' AS area, d.name || ' ' || COALESCE(d.strength,'') AS name, d.unit,
                  db.batch_no, db.expiry_date, db.qty_remaining AS qty,
                  ROUND(db.qty_remaining * db.unit_cost, 2) AS val_kes
           FROM drug_batches db JOIN drugs d ON d.id = db.drug_id
           WHERE db.qty_remaining > 0 AND db.approval_status != 'rejected'
             AND db.expiry_date IS NOT NULL AND db.expiry_date <= ?
           ORDER BY db.expiry_date""",
        (d90,),
    ).fetchall()

    low_store = con.execute(
        """SELECT si.name, si.category, si.unit, si.reorder_level,
                  COALESCE((SELECT SUM(qty_remaining) FROM store_batches WHERE item_id=si.id AND qty_remaining > 0), 0) AS qty
           FROM store_items si
           WHERE si.active=1 AND COALESCE((SELECT SUM(qty_remaining) FROM store_batches WHERE item_id=si.id AND qty_remaining > 0), 0) <= si.reorder_level
           ORDER BY qty, si.name"""
    ).fetchall()

    req_stats = con.execute(
        "SELECT status, COUNT(*) AS cnt FROM issue_requisitions GROUP BY status ORDER BY status"
    ).fetchall()
    lpo_stats = con.execute(
        "SELECT status, COUNT(*) AS cnt, COALESCE(SUM(total_cost), 0) AS total_kes FROM purchase_requisitions GROUP BY status ORDER BY status"
    ).fetchall()
    equip_val = con.execute("SELECT COALESCE(SUM(unit_cost), 0) FROM equipment_register WHERE condition != 'condemned'").fetchone()[0]

    return {
        "today": today,
        "d90": d90,
        "val_rows": val_rows,
        "pharm_val": pharm_val,
        "expiring": list(expiring_store) + list(expiring_pharm),
        "low_store": low_store,
        "req_stats": req_stats,
        "lpo_stats": lpo_stats,
        "equip_val": float(equip_val or 0),
    }


@router.get("/store/reports", response_class=HTMLResponse)
def store_reports_page(request: Request, user=Depends(require("storekeeper", "incharge", "owner")), con: sqlite3.Connection = Depends(get_db)):
    data = _collect_reports(con)
    return render(request, "store_reports.html", user, **data)


@router.get("/store/reports/export.csv")
def store_reports_export(request: Request, user=Depends(require("storekeeper", "incharge", "owner")), con: sqlite3.Connection = Depends(get_db)):
    data = _collect_reports(con)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Section", "Area/Category", "Source/Status", "Name", "Qty/Count", "Value (KES)", "Date/Detail"])
    for r in data["val_rows"]:
        w.writerow([_csv_safe("Store Valuation"), _csv_safe(r["category"]), _csv_safe(r["source"]), "", r["units"], round(r["value_kes"], 2), ""])
    for r in data["pharm_val"]:
        w.writerow([_csv_safe("Pharmacy Valuation"), "pharmacy", _csv_safe(r["source"]), "", r["units"], round(r["value_kes"], 2), ""])
    for r in data["expiring"]:
        w.writerow([_csv_safe("Expiring <=90d"), _csv_safe(r["area"]), _csv_safe(r["batch_no"]), _csv_safe(r["name"]), r["qty"], r["val_kes"], _csv_safe(r["expiry_date"])])
    for r in data["low_store"]:
        w.writerow([_csv_safe("Low Stock"), _csv_safe(r["category"]), "", _csv_safe(r["name"]), r["qty"], "", f"Reorder <= {r['reorder_level']} {r['unit']}"])
    audit(con, user["id"], "export_store_reports_csv", "store_items", None, category="data_export", ip=m.client_ip(request))
    con.commit()
    return Response(
        buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="store_valuation_expiry_report.csv"'},
    )


# ------------------------------------------------------------------ Templates & Navigation
TEMPLATES4C = {
"stock_take.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3">
  <div><h2 class="text-2xl font-black">Physical Stock-Take &amp; Opening Counts</h2>
    <p class="text-sm text-slate-500">Enter physical counts (backdate to May 1st if needed), review variance values, then post reconciliation.</p></div>
  <div class="flex gap-2">
    <a href="{% if locked_location == 'pharmacy' %}/pharmacy/drugs{% else %}/store{% endif %}" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold">&larr; Back</a>
  </div>
</div>

<form method="POST" action="{{ base_url }}/start" class="bg-white rounded-2xl shadow border p-5 mb-6 grid md:grid-cols-4 gap-3 items-end">
  {% if not locked_location %}
  <div><label class="block text-xs font-bold mb-1">Location*</label>
    <select name="location" class="w-full h-11 px-3 rounded-xl border"><option value="store">Main Store</option><option value="pharmacy">Pharmacy Shelf</option></select></div>
  {% endif %}
  <div><label class="block text-xs font-bold mb-1">Count Date (Backdatable)</label>
    <input type="date" name="take_date" value="{{ today }}" class="w-full h-11 px-3 rounded-xl border"></div>
  <div class="{% if locked_location %}md:col-span-2{% endif %}"><label class="block text-xs font-bold mb-1">Note</label>
    <input name="note" placeholder="e.g. May 1st opening stock count" class="w-full h-11 px-3 rounded-xl border"></div>
  <button class="h-11 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Start New Stock-Take</button>
</form>

<div class="grid lg:grid-cols-4 gap-6 items-start">
  <div class="bg-white rounded-2xl border p-4 space-y-2">
    <h3 class="font-black text-sm uppercase text-slate-500">Recent Counts</h3>
    {% for t in takes %}
    <a href="{{ base_url }}?st_id={{ t.id }}" class="block p-3 rounded-xl border text-xs {% if active_take and active_take.id == t.id %}bg-emerald-50 border-emerald-400{% else %}hover:bg-slate-50{% endif %}">
      <div class="flex justify-between font-bold">
        <span class="font-mono">{{ t.take_no }}</span>
        <span class="uppercase {% if t.status == 'posted' %}text-emerald-700{% else %}text-amber-700{% endif %}">{{ t.status }}</span>
      </div>
      <div class="text-slate-500 mt-1">{{ t.location | title }} &middot; {{ t.take_date }}</div>
      <div class="text-slate-400">{{ t.item_count }} items &middot; Var {{ fac.currency_code }} {{ t.net_val | money }}</div>
    </a>
    {% else %}<p class="text-xs text-slate-400">No stock-takes started yet.</p>{% endfor %}
  </div>

  <div class="lg:col-span-3 bg-white rounded-2xl shadow border p-5">
    {% if active_take %}
      <div class="flex flex-wrap justify-between items-center gap-3 border-b pb-3 mb-4">
        <div>
          <h3 class="font-black text-lg">{{ active_take.take_no }} &middot; {{ active_take.location | title }} ({{ active_take.take_date }})</h3>
          <p class="text-xs text-slate-500">Status: <b class="uppercase">{{ active_take.status }}</b>{% if active_take.note %} &middot; {{ active_take.note }}{% endif %}</p>
        </div>
        {% if active_take.status == 'draft' and can_post %}
        <form method="POST" action="{{ base_url }}/{{ active_take.id }}/post">
          <button class="px-5 h-10 bg-slate-900 hover:bg-black text-white font-bold rounded-xl text-xs">Post &amp; Reconcile Variances</button>
        </form>
        {% endif %}
      </div>

      {% if active_take.status == 'draft' %}
      <form method="POST" action="{{ base_url }}/{{ active_take.id }}/save" class="space-y-4">
      {% endif %}
        <div class="overflow-x-auto">
          <table class="w-full text-sm">
            <thead><tr class="text-left text-xs uppercase text-slate-500 border-b"><th class="p-2">Item</th><th>System Qty</th><th>Physical Count</th><th>Variance</th><th>Var Value</th><th>Reason</th></tr></thead>
            <tbody>
              {% for ln in items %}
              <tr class="border-b last:border-0">
                <td class="p-2 font-semibold">{{ ln.item_name }} <span class="text-xs font-normal text-slate-400">({{ ln.unit }})</span></td>
                <td class="font-mono">{{ ln.system_qty }}</td>
                <td class="p-2">
                  {% if active_take.status == 'draft' %}
                  <input type="number" min="0" name="counted_{{ ln.id }}" value="{{ ln.counted_qty }}" class="w-24 h-9 px-2 rounded-lg border font-mono">
                  {% else %}<span class="font-mono font-bold">{{ ln.counted_qty }}</span>{% endif %}
                </td>
                <td class="font-mono font-bold {% if ln.variance_qty < 0 %}text-red-600{% elif ln.variance_qty > 0 %}text-emerald-700{% else %}text-slate-400{% endif %}">
                  {% if ln.variance_qty > 0 %}+{% endif %}{{ ln.variance_qty }}
                </td>
                <td class="font-mono text-xs">{{ fac.currency_code }} {{ ln.variance_value | money }}</td>
                <td class="p-2">
                  {% if active_take.status == 'draft' %}
                  <input name="reason_{{ ln.id }}" value="{{ ln.reason or '' }}" placeholder="Optional note" class="w-full h-9 px-2 rounded-lg border text-xs">
                  {% else %}<span class="text-xs text-slate-500">{{ ln.reason or '-' }}</span>{% endif %}
                </td>
              </tr>
              {% endfor %}
            </tbody>
          </table>
        </div>
      {% if active_take.status == 'draft' %}
        <div class="flex justify-end pt-2">
          <button class="px-6 h-11 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl text-sm">Save Draft &amp; Preview Variances</button>
        </div>
      </form>
      {% endif %}
    {% else %}
      <p class="text-sm text-slate-400 py-8 text-center">Start a new Stock-Take above or select one from the list.</p>
    {% endif %}
  </div>
</div>
{% endblock %}""",

"store_import.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3">
  <div><h2 class="text-2xl font-black">Bulk CSV Catalog &amp; Opening Stock Import</h2>
    <p class="text-sm text-slate-500">Preview and validate May opening stock, priced donations, or new medicines before committing.</p></div>
  <div class="flex gap-2">
    <a href="/store/import/template.csv" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold">Download CSV Template</a>
    <a href="/store" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold">&larr; Store Hub</a>
  </div>
</div>

<form method="POST" action="/store/import/preview" enctype="multipart/form-data" class="bg-white rounded-2xl shadow border p-5 mb-6 space-y-4">
  <div>
    <label class="block text-xs font-bold mb-1">Upload CSV File (Optional)</label>
    <input type="file" name="csv_file" accept=".csv,text/csv" class="block text-sm">
  </div>
  <div>
    <label class="block text-xs font-bold mb-1">Or Paste CSV Text</label>
    <textarea name="csv_text" rows="6" placeholder="name,category,unit,strength,form,selling_price,reorder_level,qty,unit_cost,source,transaction_date,batch_no,expiry_date,supplier_or_donor" class="w-full p-3 rounded-xl border font-mono text-xs">{{ csv_text }}</textarea>
  </div>
  <button class="px-6 h-11 bg-slate-800 hover:bg-black text-white font-bold rounded-xl text-sm">Validate &amp; Preview CSV</button>
</form>

{% if errors %}
<div class="bg-red-50 border border-red-300 text-red-800 rounded-2xl p-4 mb-6 text-xs space-y-1">
  <div class="font-bold">Validation Errors (fix before importing):</div>
  {% for e in errors %}<div>{{ e.error }}</div>{% endfor %}
</div>
{% endif %}

{% if preview %}
<div class="bg-white rounded-2xl shadow border p-5">
  <div class="flex flex-wrap justify-between items-center gap-3 mb-4">
    <h3 class="font-black">Validated Preview ({{ preview | length }} rows ready)</h3>
    {% if not errors %}
    <form method="POST" action="/store/import/commit">
      <input type="hidden" name="csv_text" value="{{ csv_text }}">
      <button class="px-6 h-11 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl text-sm">Commit Import to Store</button>
    </form>
    {% endif %}
  </div>
  <div class="overflow-x-auto"><table class="w-full text-xs">
    <thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-2">Name</th><th>Category</th><th>Qty</th><th>Unit Cost</th><th>Sell Price</th><th>Source</th><th>Tx Date</th><th>Batch / Expiry</th></tr></thead>
    <tbody>
      {% for r in preview %}
      <tr class="border-b last:border-0">
        <td class="p-2 font-bold">{{ r.name }} {{ r.strength }}</td>
        <td>{{ r.category }}</td>
        <td class="font-mono">{{ r.qty }} {{ r.unit }}</td>
        <td class="font-mono">{{ r.unit_cost | money }}</td>
        <td class="font-mono">{{ r.selling_price if r.selling_price is not none else '-' }}</td>
        <td>{{ r.source }}</td>
        <td class="font-mono">{{ r.transaction_date }}</td>
        <td>{{ r.batch_no or '-' }} / {{ r.expiry_date or '-' }}</td>
      </tr>
      {% endfor %}
    </tbody>
  </table></div>
</div>
{% endif %}
{% endblock %}""",

"labels_print.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3 print:hidden">
  <div><h2 class="text-2xl font-black">Plain Printable A4 Shelf &amp; Batch Labels</h2>
    <p class="text-sm text-slate-500">Clean, high-contrast paper labels for clinic shelves and boxes (print on A4 paper).</p></div>
  <div class="flex flex-wrap gap-2">
    <a href="{{ back_href }}" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold">&larr; Back</a>
    {% if can_switch_store %}<a href="/store/labels?location=store" class="px-4 py-2 rounded-xl text-sm font-bold border {% if location == 'store' %}bg-emerald-600 text-white{% else %}bg-white{% endif %}">Main Store</a>{% endif %}
    {% if can_switch_pharm %}<a href="/store/labels?location=pharmacy" class="px-4 py-2 rounded-xl text-sm font-bold border {% if location == 'pharmacy' %}bg-emerald-600 text-white{% else %}bg-white{% endif %}">Pharmacy Shelf</a>{% endif %}
    <button type="button" onclick="window.print()" class="px-5 py-2 bg-slate-900 text-white font-bold rounded-xl text-sm">Print A4 Labels</button>
  </div>
</div>

<form method="GET" class="bg-white rounded-2xl border p-4 mb-6 flex flex-wrap gap-3 items-end print:hidden">
  <input type="hidden" name="location" value="{{ location }}">
  <div class="flex-1 min-w-[12rem]"><label class="block text-xs font-bold mb-1">Filter Name or Batch</label>
    <input name="q" value="{{ q }}" placeholder="Search item or batch no." class="w-full h-10 px-3 rounded-lg border text-sm"></div>
  {% if location == 'store' %}
  <div><label class="block text-xs font-bold mb-1">Category</label>
    <select name="category" class="h-10 px-2 rounded-lg border text-sm"><option value="">All</option>{% for c in categories %}<option value="{{ c }}" {% if category == c %}selected{% endif %}>{{ c }}</option>{% endfor %}</select></div>
  {% endif %}
  <button class="h-10 px-5 bg-slate-800 text-white font-bold rounded-lg text-sm">Filter</button>
</form>

<div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 print:grid-cols-3 gap-3">
  {% for l in labels %}
  <div class="bg-white border-2 border-slate-800 rounded-xl p-3 flex flex-col justify-between break-inside-avoid">
    <div>
      <div class="flex justify-between items-center text-[10px] font-bold uppercase text-slate-500 border-b pb-1 mb-1.5">
        <span>{{ l.area }} &middot; {{ l.sub }}</span>
        <span>{{ l.source }}</span>
      </div>
      <div class="font-black text-base leading-tight">{{ l.title }}</div>
      <div class="text-xs text-slate-600 mt-1">
        {% if l.selling_price is not none %}
          <b>Sell: {% if l.is_free %}FREE{% else %}{{ fac.currency_code }} {{ l.selling_price | money }} / {{ l.unit }}{% endif %}</b>
        {% else %}
          <b>Unit Cost: {{ fac.currency_code }} {{ l.unit_cost | money }} / {{ l.unit }}</b>
        {% endif %}
      </div>
    </div>
    <div class="mt-2 pt-1.5 border-t text-xs font-mono flex justify-between items-center">
      <span>Batch: <b>{{ l.batch_no }}</b></span>
      <span class="{% if l.expiring_soon %}text-red-700 font-black{% endif %}">Exp: {{ l.expiry_date }}</span>
    </div>
    <div class="text-[10px] text-slate-500 flex justify-between mt-1">
      <span>Stock: {{ l.qty }} {{ l.unit }}</span>
      <span>Date: {{ l.tx_date }}</span>
    </div>
  </div>
  {% else %}<div class="col-span-3 bg-white rounded-2xl border p-8 text-center text-slate-400">No active batches match this filter.</div>{% endfor %}
</div>
{% endblock %}""",

"store_reports.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3 print:hidden">
  <div><h2 class="text-2xl font-black">Store Valuation, Expiry &amp; Operations Reports</h2>
    <p class="text-sm text-slate-500">Purchased vs. Donated stock value, 90-day expiry alerts, reorder items, and requisition/LPO totals.</p></div>
  <div class="flex gap-2">
    <a href="/store" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold">&larr; Store Hub</a>
    <a href="/store/reports/export.csv" class="px-4 py-2 bg-emerald-600 text-white rounded-xl text-sm font-bold">Download CSV</a>
    <button type="button" onclick="window.print()" class="px-4 py-2 bg-slate-800 text-white rounded-xl text-sm font-bold">Print</button>
  </div>
</div>

<div class="grid md:grid-cols-2 gap-6 mb-6">
  <div class="bg-white rounded-2xl border p-5">
    <h3 class="font-black mb-3">Main Store Valuation (By Category &amp; Source)</h3>
    <table class="w-full text-xs"><thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-2">Category</th><th>Source</th><th>Units Left</th><th>Valuation</th></tr></thead><tbody>
      {% for r in val_rows %}
      <tr class="border-b last:border-0"><td class="p-2 font-semibold">{{ r.category }}</td><td>{{ r.source }}</td><td class="font-mono">{{ r.units }}</td><td class="font-mono font-bold">{{ fac.currency_code }} {{ r.value_kes | money }}</td></tr>
      {% else %}<tr><td colspan="4" class="p-4 text-center text-slate-400">No active Main Store stock.</td></tr>{% endfor %}
    </tbody></table>
    <div class="mt-3 pt-3 border-t text-xs text-slate-600">Active Equipment Asset Register Total: <b>{{ fac.currency_code }} {{ equip_val | money }}</b></div>
  </div>

  <div class="bg-white rounded-2xl border p-5">
    <h3 class="font-black mb-3">Pharmacy Shelf Valuation &amp; Requisition Summary</h3>
    <table class="w-full text-xs mb-4"><thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-2">Source</th><th>Units Left</th><th>Cost Valuation</th></tr></thead><tbody>
      {% for r in pharm_val %}
      <tr class="border-b last:border-0"><td class="p-2 font-semibold">{{ r.source }}</td><td class="font-mono">{{ r.units }}</td><td class="font-mono font-bold">{{ fac.currency_code }} {{ r.value_kes | money }}</td></tr>
      {% else %}<tr><td colspan="3" class="p-4 text-center text-slate-400">No active Pharmacy batches.</td></tr>{% endfor %}
    </tbody></table>
    <div class="grid grid-cols-2 gap-3 text-xs pt-2 border-t">
      <div><div class="font-bold text-slate-500 uppercase mb-1">Issue Requisitions</div>{% for r in req_stats %}<div>{{ r.status }}: <b>{{ r.cnt }}</b></div>{% else %}<div class="text-slate-400">None</div>{% endfor %}</div>
      <div><div class="font-bold text-slate-500 uppercase mb-1">Purchase LPOs</div>{% for r in lpo_stats %}<div>{{ r.status }}: <b>{{ r.cnt }}</b> ({{ fac.currency_code }} {{ r.total_kes | money }})</div>{% else %}<div class="text-slate-400">None</div>{% endfor %}</div>
    </div>
  </div>
</div>

<div class="grid md:grid-cols-2 gap-6">
  <div class="bg-white rounded-2xl border p-5">
    <h3 class="font-black mb-3">Expiring Within 90 Days / Expired (&le; {{ d90 }})</h3>
    <table class="w-full text-xs"><thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-2">Area</th><th>Item</th><th>Batch</th><th>Expiry</th><th>Qty</th><th>Value</th></tr></thead><tbody>
      {% for e in expiring %}
      <tr class="border-b last:border-0"><td class="p-2">{{ e.area }}</td><td class="font-semibold">{{ e.name }}</td><td class="font-mono">{{ e.batch_no or '-' }}</td><td class="font-mono font-bold text-red-700">{{ e.expiry_date }}</td><td class="font-mono">{{ e.qty }} {{ e.unit }}</td><td class="font-mono">{{ e.val_kes | money }}</td></tr>
      {% else %}<tr><td colspan="6" class="p-4 text-center text-slate-400">No batches expiring within 90 days.</td></tr>{% endfor %}
    </tbody></table>
  </div>

  <div class="bg-white rounded-2xl border p-5">
    <h3 class="font-black mb-3">Low Stock / Reorder Alerts</h3>
    <table class="w-full text-xs"><thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-2">Item</th><th>Category</th><th>On Hand</th><th>Reorder At</th></tr></thead><tbody>
      {% for l in low_store %}
      <tr class="border-b last:border-0"><td class="p-2 font-semibold">{{ l.name }}</td><td>{{ l.category }}</td><td class="font-mono font-bold text-amber-700">{{ l.qty }} {{ l.unit }}</td><td class="font-mono">{{ l.reorder_level }}</td></tr>
      {% else %}<tr><td colspan="4" class="p-4 text-center text-slate-400">All Store items above reorder levels.</td></tr>{% endfor %}
    </tbody></table>
  </div>
</div>
{% endblock %}""",
}

m.NAV.extend([
    ("storekeeper", "/store/stock-take", "Stock-take"),
    ("incharge", "/store/stock-take", "Stock-take"),
    ("owner", "/store/stock-take", "Stock-take"),
    ("storekeeper", "/store/import", "CSV import"),
    ("owner", "/store/import", "CSV import"),
    ("storekeeper", "/store/labels", "Shelf labels"),
    ("owner", "/store/labels", "Shelf labels"),
    ("storekeeper", "/store/reports", "Store reports"),
    ("incharge", "/store/reports", "Store reports"),
    ("owner", "/store/reports", "Store reports"),
    ("pharmacy", "/pharmacy/stock-take", "Shelf stock-take"),
    ("pharmacy", "/pharmacy/labels", "Shelf labels"),
])
