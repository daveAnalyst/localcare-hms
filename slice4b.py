"""
Slice 4b: Main Store, Priced Donations, Selling-Price Control, May Backdating,
Pharmacy Pending-Stock Approval Queue, Internal Issue Requisitions, Numbered LPOs
(Maker-Checker) & GRN, Equipment Register, and Store Valuation Ledger.
Loaded by main.py after slice4.py.
"""
import sqlite3
import sys
from typing import Dict, Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse

import core_db as cdb
import slice2 as s2

m = sys.modules.get("main") or sys.modules["__main__"]
get_db, require, render, go, flash, audit = m.get_db, m.require, m.render, m.go, m.flash, m.audit
NOW, TODAY = m.NOW, m.TODAY
router = APIRouter()

STORE_CATEGORIES = [
    ("medicine", "Medicine"),
    ("non_pharm", "Non-pharmaceutical / Consumables"),
    ("lab_reagent", "Lab Reagents"),
    ("equipment", "Medical Equipment"),
]
STORE_SOURCES = [
    ("purchase", "Purchase"),
    ("donation", "Donation (with valuation)"),
    ("opening_balance", "Opening Balance (backdate e.g. May)"),
]
DEPARTMENTS = [
    ("pharmacy", "Pharmacy"),
    ("lab", "Laboratory"),
    ("clinical", "Clinical / Nurse / OPD"),
    ("general", "General Store"),
]
EQUIP_CONDITIONS = [
    ("good", "Good"),
    ("fair", "Fair"),
    ("needs_repair", "Needs Repair"),
    ("condemned", "Condemned"),
]
LPO_APPROVERS = ("owner", "incharge", "approver", "doctor", "admin")
DEPT_CATEGORIES = {
    "pharmacy": ("medicine", "non_pharm"),
    "lab": ("lab_reagent", "non_pharm", "equipment"),
    "clinical": ("non_pharm", "equipment"),
    "general": ("medicine", "non_pharm", "lab_reagent", "equipment"),
}


def _allowed_departments(rset: set) -> list:
    if rset & {"incharge", "approver", "owner", "admin"}:
        return list(DEPARTMENTS)
    allowed = []
    if "pharmacy" in rset:
        allowed.append(("pharmacy", "Pharmacy"))
    if "lab" in rset:
        allowed.append(("lab", "Laboratory"))
    if rset & {"nurse", "doctor"}:
        allowed.append(("clinical", "Clinical / Nurse / OPD"))
    return allowed


def _is_pure_storekeeper(rset: set) -> bool:
    return "storekeeper" in rset and not bool(rset & {"incharge", "approver", "owner", "admin", "pharmacy", "lab", "nurse", "doctor"})


def _back_from_incharge(request: Request, default_url: str) -> str:
    ref = request.headers.get("referer", "")
    return "/incharge" if ref.rstrip("/").endswith("/incharge") else default_url


def _today_str(con: sqlite3.Connection) -> str:
    return str(con.execute(f"SELECT {TODAY}").fetchone()[0])


def _valid_tx_date(con: sqlite3.Connection, d: str) -> Optional[str]:
    cleaned = (d or "").strip()
    if not cleaned:
        return _today_str(con)
    return cleaned if s2.valid_date(cleaned) else None


def _sync_medicine_to_drug(
    con: sqlite3.Connection,
    name: str,
    strength: str,
    form: str,
    unit: str,
    selling_price: Optional[float],
    reorder_level: int,
    drug_category: str,
    group_name: str,
    user_id: int,
    ip: str,
) -> int:
    """Find or create a matching drugs row and return its id."""
    n = name.strip()[:80]
    st = strength.strip()[:40]
    fm = (form.strip() or "unit")[:30]
    un = unit.strip()[:20]
    existing = con.execute(
        "SELECT id, price_per_unit, is_free FROM drugs WHERE LOWER(name)=LOWER(?) AND COALESCE(LOWER(strength),'')=LOWER(?) AND COALESCE(LOWER(form),'')=LOWER(?)",
        (n, st, fm),
    ).fetchone()
    if existing:
        if selling_price is not None and selling_price >= 0:
            old_p = float(existing["price_per_unit"])
            new_p = float(selling_price)
            if abs(old_p - new_p) > 1e-6:
                con.execute(
                    "UPDATE drugs SET price_per_unit=?, is_free=? WHERE id=?",
                    (new_p, 1 if new_p == 0 else 0, existing["id"]),
                )
                con.execute(
                    f"INSERT INTO price_history(item_type, item_id, old_price, new_price, changed_by, at) VALUES ('drug',?,?,?,?,{NOW})",
                    (existing["id"], old_p, new_p, user_id),
                )
                audit(
                    con, user_id, "store_update_selling_price", "drugs", existing["id"],
                    old=str(old_p), new=str(new_p), category="store", ip=ip,
                )
        return int(existing["id"])

    price = float(selling_price) if (selling_price is not None and selling_price >= 0) else 0.0
    did = con.execute(
        """INSERT INTO drugs(name, strength, form, unit, price_per_unit, is_free, reorder_level, category, group_name)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (n, st, fm, un, price, 1 if price == 0 else 0, reorder_level, drug_category.strip()[:40] or "General", group_name.strip()[:30] or "Orals"),
    ).lastrowid
    assert did is not None
    audit(con, user_id, "store_add_drug", "drugs", int(did), new=f"{n} {st} price={price}", category="store", ip=ip)
    return int(did)


def _update_drug_selling_price(
    con: sqlite3.Connection,
    drug_id: int,
    new_price: float,
    user_id: int,
    ip: str,
) -> None:
    row = con.execute("SELECT id, price_per_unit FROM drugs WHERE id=?", (drug_id,)).fetchone()
    if not row:
        return
    old_p = float(row["price_per_unit"])
    if abs(old_p - new_price) > 1e-6:
        con.execute(
            "UPDATE drugs SET price_per_unit=?, is_free=? WHERE id=?",
            (new_price, 1 if new_price == 0 else 0, drug_id),
        )
        con.execute(
            f"INSERT INTO price_history(item_type, item_id, old_price, new_price, changed_by, at) VALUES ('drug',?,?,?,?,{NOW})",
            (drug_id, old_p, new_price, user_id),
        )
        audit(con, user_id, "store_update_selling_price", "drugs", drug_id, old=str(old_p), new=str(new_price), category="store", ip=ip)


def _issue_store_batch_to_pharmacy(
    con: sqlite3.Connection,
    store_item,
    store_batch_id: int,
    qty_to_issue: int,
    batch_no: Optional[str],
    expiry_date: Optional[str],
    source: str,
    unit_cost: float,
    donor_or_supplier: Optional[str],
    tx_date: str,
    user_id: int,
    note: str,
) -> Optional[int]:
    """Deduct from a specific store_batch and credit an approved drug_batch in Pharmacy."""
    if not store_item["drug_id"] or qty_to_issue <= 0:
        return None
    con.execute("UPDATE store_batches SET qty_remaining = qty_remaining - ? WHERE id=?", (qty_to_issue, store_batch_id))
    con.execute(
        f"""INSERT INTO store_movements(item_id, batch_id, change_units, reason, transaction_date, note, user_id, at)
            VALUES (?,?,?,'issue_pharmacy',?,?,?,{NOW})""",
        (store_item["id"], store_batch_id, -qty_to_issue, tx_date, note, user_id),
    )
    dbid = con.execute(
        f"""INSERT INTO drug_batches(drug_id, batch_no, expiry_date, qty_received, qty_remaining, source,
            unit_cost, donor_or_supplier, transaction_date, approval_status, approved_by, approved_at,
            store_batch_id, received_by, received_at)
            VALUES (?,?,?,?,?,?,?,?,?, 'approved', ?, {NOW}, ?, ?, {NOW})""",
        (
            store_item["drug_id"], batch_no, expiry_date, qty_to_issue, qty_to_issue, source,
            unit_cost, donor_or_supplier, tx_date, user_id, store_batch_id, user_id,
        ),
    ).lastrowid
    assert dbid is not None
    con.execute(
        f"""INSERT INTO stock_movements(drug_id, batch_id, change_units, reason, transaction_date, note, user_id, at)
            VALUES (?,?,?,'receive',?,?,?,{NOW})""",
        (store_item["drug_id"], int(dbid), qty_to_issue, tx_date, f"Issued from Main Store ({note})", user_id),
    )
    return int(dbid)


def _take_store_fifo(
    con: sqlite3.Connection,
    item_id: int,
    qty: int,
    reason: str,
    tx_date: str,
    note: str,
    user_id: int,
) -> tuple[int, float]:
    """FEFO deduct up to qty from non-expired store_batches. Returns (actual_qty_issued, weighted_avg_unit_cost)."""
    left = qty
    issued = 0
    cost_sum = 0.0
    batches = con.execute(
        f"""SELECT id, qty_remaining, unit_cost, batch_no, expiry_date
            FROM store_batches
            WHERE item_id=? AND qty_remaining > 0 AND (expiry_date IS NULL OR expiry_date >= {TODAY})
            ORDER BY (expiry_date IS NULL), expiry_date, id""",
        (item_id,),
    ).fetchall()
    for b in batches:
        if left <= 0:
            break
        take = min(left, int(b["qty_remaining"]))
        con.execute("UPDATE store_batches SET qty_remaining = qty_remaining - ? WHERE id=?", (take, b["id"]))
        con.execute(
            f"""INSERT INTO store_movements(item_id, batch_id, change_units, reason, transaction_date, note, user_id, at)
                VALUES (?,?,?,?,?,?,?,{NOW})""",
            (item_id, b["id"], -take, reason, tx_date, note, user_id),
        )
        left -= take
        issued += take
        cost_sum += take * float(b["unit_cost"] or 0)
    avg_cost = round(cost_sum / issued, 2) if issued > 0 else 0.0
    return issued, avg_cost


# ------------------------------------------------------------------ Main Store Hub
@router.get("/store", response_class=HTMLResponse)
def store_hub(request: Request, user=Depends(require("storekeeper", "incharge", "owner")), con: sqlite3.Connection = Depends(get_db)):
    items = con.execute(
        f"""SELECT si.*, d.price_per_unit AS selling_price, d.is_free,
                   COALESCE((SELECT SUM(sb.qty_remaining) FROM store_batches sb
                             WHERE sb.item_id = si.id AND (sb.expiry_date IS NULL OR sb.expiry_date >= {TODAY})), 0) AS stock,
                   COALESCE((SELECT SUM(sb.qty_remaining * sb.unit_cost) FROM store_batches sb
                             WHERE sb.item_id = si.id AND sb.qty_remaining > 0), 0) AS stock_value
            FROM store_items si LEFT JOIN drugs d ON d.id = si.drug_id
            WHERE si.active=1 ORDER BY si.category, si.name"""
    ).fetchall()

    batches = con.execute(
        f"""SELECT sb.*, si.name AS item_name, si.category, si.unit, si.drug_id,
                   (sb.expiry_date IS NOT NULL AND sb.expiry_date < {TODAY}) AS expired,
                   (sb.expiry_date IS NOT NULL AND sb.expiry_date >= {TODAY}
                    AND sb.expiry_date <= date('now','localtime','+90 days')) AS soon
            FROM store_batches sb JOIN store_items si ON si.id = sb.item_id
            WHERE sb.qty_remaining > 0
            ORDER BY sb.expiry_date IS NULL, sb.expiry_date, sb.id DESC LIMIT 120"""
    ).fetchall()

    val_row = con.execute(
        """SELECT
             COALESCE(SUM(CASE WHEN source='purchase' THEN qty_remaining * unit_cost ELSE 0 END), 0) AS purchased_val,
             COALESCE(SUM(CASE WHEN source='donation' THEN qty_remaining * unit_cost ELSE 0 END), 0) AS donated_val,
             COALESCE(SUM(CASE WHEN source='opening_balance' THEN qty_remaining * unit_cost ELSE 0 END), 0) AS opening_val,
             COALESCE(SUM(qty_remaining * unit_cost), 0) AS total_val
           FROM store_batches WHERE qty_remaining > 0"""
    ).fetchone()

    pending_pharm = con.execute(
        """SELECT db.*, d.name AS drug_name, d.strength, d.unit, d.price_per_unit, u.name AS who
           FROM drug_batches db JOIN drugs d ON d.id = db.drug_id LEFT JOIN users u ON u.id = db.received_by
           WHERE db.approval_status = 'pending' ORDER BY db.id DESC"""
    ).fetchall()

    low = [i for i in items if i["stock"] <= i["reorder_level"]]
    soon = [b for b in batches if b["soon"]]
    expired = [b for b in batches if b["expired"]]
    today = _today_str(con)

    return render(
        request, "store_hub.html", user,
        items=items, batches=batches, val=val_row, pending_pharm=pending_pharm,
        low=low, soon=soon, expired=expired, today=today,
        categories=STORE_CATEGORIES, sources=STORE_SOURCES,
    )


@router.post("/store/items/add")
def store_add_item(
    request: Request,
    name: str = Form(...),
    category: str = Form("medicine"),
    unit: str = Form("tablet"),
    reorder_level: int = Form(0),
    default_unit_cost: float = Form(0),
    strength: str = Form(""),
    form: str = Form("tablet"),
    selling_price: Optional[float] = Form(None),
    drug_category: str = Form("General"),
    group_name: str = Form("Orals"),
    user=Depends(require("storekeeper", "incharge", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    n = name.strip()[:80]
    un = unit.strip()[:20]
    if not n or not un or category not in dict(STORE_CATEGORIES) or reorder_level < 0 or default_unit_cost < 0:
        flash(request, "Check item name, category, unit, reorder level and cost.", "err")
        return go("/store")
    if selling_price is not None and selling_price < 0:
        flash(request, "Selling price cannot be negative.", "err")
        return go("/store")

    ip = m.client_ip(request)
    drug_id: Optional[int] = None
    store_name = n
    if category == "medicine":
        drug_id = _sync_medicine_to_drug(
            con, n, strength, form, un, selling_price, reorder_level, drug_category, group_name, user["id"], ip
        )
        store_name = f"{n} {strength.strip()}".strip() if strength.strip() else n

    try:
        sid = con.execute(
            """INSERT INTO store_items(name, category, unit, reorder_level, default_unit_cost, drug_id)
               VALUES (?,?,?,?,?,?)""",
            (store_name, category, un, reorder_level, default_unit_cost, drug_id),
        ).lastrowid
    except sqlite3.IntegrityError:
        flash(request, f"Store item '{store_name}' ({category}, {un}) already exists.", "err")
        return go("/store")

    audit(con, user["id"], "store_add_item", "store_items", sid, new=f"{store_name} ({category})", category="store", ip=ip)
    con.commit()
    flash(request, f"Added '{store_name}' to Main Store" + (" and Pharmacy catalog." if drug_id else "."))
    return go("/store")


@router.post("/store/receive")
def store_receive(
    request: Request,
    item_id: int = Form(...),
    source: str = Form("purchase"),
    transaction_date: str = Form(""),
    qty: int = Form(...),
    unit_cost: float = Form(0),
    selling_price: Optional[str] = Form(None),
    donor_or_supplier: str = Form(""),
    invoice_or_ref: str = Form(""),
    batch_no: str = Form(""),
    expiry_date: str = Form(""),
    issue_to_pharmacy: Optional[str] = Form(None),
    issue_qty: Optional[str] = Form(None),
    user=Depends(require("storekeeper", "incharge", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    item = con.execute("SELECT * FROM store_items WHERE id=? AND active=1", (item_id,)).fetchone()
    tx_date = _valid_tx_date(con, transaction_date)
    exp = expiry_date.strip()
    if (
        not item or source not in dict(STORE_SOURCES) or tx_date is None
        or not 1 <= qty <= 1_000_000 or unit_cost < 0 or (exp and not s2.valid_date(exp))
    ):
        flash(request, "Check item, source, date (YYYY-MM-DD), quantity, and unit cost.", "err")
        return go("/store")

    sell_val: Optional[float] = None
    if selling_price is not None and selling_price.strip() != "":
        try:
            sell_val = float(selling_price.strip())
            if sell_val < 0:
                raise ValueError("negative")
        except ValueError:
            flash(request, "Selling price must be a valid non-negative number.", "err")
            return go("/store")

    direct_issue = 0
    if issue_to_pharmacy:
        if not item["drug_id"]:
            flash(request, "Only medicine items linked to Pharmacy can be issued straight to Pharmacy.", "err")
            return go("/store")
        if issue_qty and issue_qty.strip():
            try:
                direct_issue = int(issue_qty.strip())
            except ValueError:
                flash(request, "Issue to Pharmacy quantity must be a whole number.", "err")
                return go("/store")
        else:
            direct_issue = qty
        if not 1 <= direct_issue <= qty:
            flash(request, f"Issue to Pharmacy quantity must be between 1 and {qty}.", "err")
            return go("/store")

    ip = m.client_ip(request)
    total_val = round(qty * float(unit_cost), 2)
    sb_id = con.execute(
        f"""INSERT INTO store_batches(item_id, batch_no, expiry_date, qty_received, qty_remaining, source,
            unit_cost, total_value, selling_price_set, donor_or_supplier, invoice_or_ref, transaction_date, received_by, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,{NOW})""",
        (
            item_id, batch_no.strip()[:40] or None, exp or None, qty, qty, source,
            float(unit_cost), total_val, sell_val,
            donor_or_supplier.strip()[:120] or None, invoice_or_ref.strip()[:80] or None,
            tx_date, user["id"],
        ),
    ).lastrowid
    assert sb_id is not None

    mv_reason = "opening" if source == "opening_balance" else "receive"
    note_txt = f"{source} from {donor_or_supplier.strip() or '-'} ref {invoice_or_ref.strip() or '-'}".strip()
    con.execute(
        f"""INSERT INTO store_movements(item_id, batch_id, change_units, reason, transaction_date, note, user_id, at)
            VALUES (?,?,?,?,?,?,?,{NOW})""",
        (item_id, int(sb_id), qty, mv_reason, tx_date, note_txt[:200], user["id"]),
    )
    if float(unit_cost) > 0:
        con.execute("UPDATE store_items SET default_unit_cost=? WHERE id=?", (float(unit_cost), item_id))
    if sell_val is not None and item["drug_id"]:
        _update_drug_selling_price(con, int(item["drug_id"]), sell_val, user["id"], ip)

    extra_msg = ""
    if direct_issue > 0:
        _issue_store_batch_to_pharmacy(
            con, item, int(sb_id), direct_issue, batch_no.strip()[:40] or None, exp or None,
            source, float(unit_cost), donor_or_supplier.strip()[:120] or None,
            tx_date, user["id"], f"Direct issue on receipt ({tx_date})",
        )
        extra_msg = f" and issued {direct_issue} {item['unit']} straight to Pharmacy."

    audit(
        con, user["id"], "store_receive", "store_batches", int(sb_id),
        new=f"{item['name']} qty={qty} src={source} cost={unit_cost} tx_date={tx_date} direct_pharm={direct_issue}",
        category="store", ip=ip,
    )
    con.commit()
    flash(request, f"Received {qty} {item['unit']} of {item['name']} (Value: {total_val:,.2f}, Date: {tx_date}){extra_msg}")
    return go("/store")


@router.post("/store/batch/{batch_id}/adjust")
def store_batch_adjust(
    request: Request,
    batch_id: int,
    reason: str = Form(...),
    change: int = Form(...),
    transaction_date: str = Form(""),
    note: str = Form(""),
    user=Depends(require("storekeeper", "incharge", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    b = con.execute("SELECT * FROM store_batches WHERE id=?", (batch_id,)).fetchone()
    tx_date = _valid_tx_date(con, transaction_date)
    if not b or reason not in ("adjust", "expired", "damaged") or change == 0 or tx_date is None:
        flash(request, "Check reason, quantity and date.", "err")
        return go("/store")
    delta = -abs(change) if reason in ("expired", "damaged") else change
    if b["qty_remaining"] + delta < 0:
        flash(request, f"Only {b['qty_remaining']} left in that store batch.", "err")
        return go("/store")
    con.execute("UPDATE store_batches SET qty_remaining = qty_remaining + ? WHERE id=?", (delta, batch_id))
    con.execute(
        f"""INSERT INTO store_movements(item_id, batch_id, change_units, reason, transaction_date, note, user_id, at)
            VALUES (?,?,?,?,?,?,?,{NOW})""",
        (b["item_id"], batch_id, delta, reason, tx_date, note.strip()[:200] or reason, user["id"]),
    )
    audit(
        con, user["id"], f"store_{reason}", "store_batches", batch_id,
        old=b["qty_remaining"], new=b["qty_remaining"] + delta, category="store", ip=m.client_ip(request),
    )
    con.commit()
    flash(request, "Store batch adjusted.")
    return go("/store")


@router.post("/store/pharmacy-batch/{batch_id}/decide")
def store_decide_pharmacy_batch(
    request: Request,
    batch_id: int,
    decision: str = Form(...),
    approval_note: str = Form(""),
    user=Depends(require("storekeeper", "incharge", "approver", "owner", perms=("approve_pharmacy_batch", "approve_purchase"))),
    con: sqlite3.Connection = Depends(get_db),
):
    back = _back_from_incharge(request, "/store")
    if decision not in ("approved", "rejected"):
        flash(request, "Invalid approval decision.", "err")
        return go(back)
    b = con.execute(
        """SELECT db.*, d.name AS drug_name FROM drug_batches db JOIN drugs d ON d.id = db.drug_id WHERE db.id=?""",
        (batch_id,),
    ).fetchone()
    if not b or b["approval_status"] != "pending":
        flash(request, "That Pharmacy stock entry is already reviewed or missing.", "err")
        return go(back)

    note_clean = approval_note.strip()[:200] or decision
    con.execute(
        f"UPDATE drug_batches SET approval_status=?, approved_by=?, approved_at={NOW}, approval_note=? WHERE id=?",
        (decision, user["id"], note_clean, batch_id),
    )
    if decision == "rejected" and int(b["qty_remaining"]) > 0:
        rem = int(b["qty_remaining"])
        con.execute("UPDATE drug_batches SET qty_remaining = 0 WHERE id=?", (batch_id,))
        con.execute(
            f"""INSERT INTO stock_movements(drug_id, batch_id, change_units, reason, transaction_date, note, user_id, at)
                VALUES (?,?,?,'adjust',?,?,?,{NOW})""",
            (b["drug_id"], batch_id, -rem, b["transaction_date"] or _today_str(con), f"Rejected by {user['name']}: {note_clean}", user["id"]),
        )
    audit(
        con, user["id"], f"pharmacy_batch_{decision}", "drug_batches", batch_id,
        old="pending", new=f"{decision}: {note_clean}", category="store", ip=m.client_ip(request),
    )
    con.commit()
    flash(request, f"Pharmacy direct stock for {b['drug_name']} marked as {decision.upper()}.")
    return go(back)


# ------------------------------------------------------------------ Internal Issue Requisitions
@router.get("/store/requisitions", response_class=HTMLResponse)
def requisitions_page(
    request: Request,
    user=Depends(require("storekeeper", "incharge", "approver", "owner", "pharmacy", "lab", "nurse", "doctor", perms=("approve_requisition",))),
    con: sqlite3.Connection = Depends(get_db),
):
    reqs = con.execute(
        """SELECT r.*, u1.name AS req_by_name, u2.name AS issued_by_name,
                  u3.name AS conf_by_name, u4.name AS app_by_name
           FROM issue_requisitions r
           LEFT JOIN users u1 ON u1.id = r.requested_by
           LEFT JOIN users u2 ON u2.id = r.issued_by
           LEFT JOIN users u3 ON u3.id = r.confirmed_by
           LEFT JOIN users u4 ON u4.id = r.approved_by
           ORDER BY CASE r.status WHEN 'requested' THEN 0 WHEN 'approved' THEN 1 WHEN 'issued' THEN 2 ELSE 3 END, r.id DESC LIMIT 60"""
    ).fetchall()
    lines = {}
    for r in reqs:
        lines[r["id"]] = con.execute(
            f"""SELECT iri.*, si.name AS item_name, si.unit, si.category, si.drug_id,
                       COALESCE((SELECT SUM(sb.qty_remaining) FROM store_batches sb
                                 WHERE sb.item_id = si.id AND (sb.expiry_date IS NULL OR sb.expiry_date >= {TODAY})), 0) AS store_stock
                FROM issue_requisition_items iri JOIN store_items si ON si.id = iri.item_id
                WHERE iri.requisition_id=?""",
            (r["id"],),
        ).fetchall()
    items = con.execute(
        f"""SELECT si.*, COALESCE((SELECT SUM(sb.qty_remaining) FROM store_batches sb
                                 WHERE sb.item_id = si.id AND (sb.expiry_date IS NULL OR sb.expiry_date >= {TODAY})), 0) AS stock
            FROM store_items si WHERE si.active=1 ORDER BY si.category, si.name"""
    ).fetchall()
    rset = set(user.get("roles") or [user["role"]])
    can_approve = m.has_perm(user, "approve_requisition")
    can_issue = bool(rset & {"storekeeper", "owner", "admin"})
    can_request = not _is_pure_storekeeper(rset)
    allowed_depts = _allowed_departments(rset)
    return render(
        request, "store_requisitions.html", user,
        reqs=reqs, lines=lines, items=items, departments=allowed_depts,
        dept_categories=DEPT_CATEGORIES, can_approve=can_approve,
        can_issue=can_issue, can_request=can_request, today=_today_str(con),
    )


@router.post("/store/requisitions/new")
def requisition_create(
    request: Request,
    department: str = Form(...),
    item_id: int = Form(...),
    qty_requested: int = Form(...),
    transaction_date: str = Form(""),
    note: str = Form(""),
    user=Depends(require("incharge", "approver", "owner", "pharmacy", "lab", "nurse", "doctor")),
    con: sqlite3.Connection = Depends(get_db),
):
    back = _back_from_incharge(request, "/store/requisitions")
    rset = set(user.get("roles") or [user["role"]])
    if _is_pure_storekeeper(rset):
        flash(request, "Storekeepers fulfill approved requisitions rather than submitting self-requisitions.", "err")
        return go(back)
    allowed_depts = dict(_allowed_departments(rset))
    if department not in allowed_depts:
        flash(request, "Your role may only submit requisitions for your own department.", "err")
        return go(back)

    item = con.execute("SELECT id, name, category FROM store_items WHERE id=? AND active=1", (item_id,)).fetchone()
    tx_date = _valid_tx_date(con, transaction_date)
    if not item or not 1 <= qty_requested <= 100_000 or tx_date is None:
        flash(request, "Check department, item, quantity and date.", "err")
        return go(back)
    if item["category"] not in DEPT_CATEGORIES.get(department, ()):
        flash(request, f"Item '{item['name']}' ({item['category']}) cannot be requested under {department}.", "err")
        return go(back)

    con.execute("BEGIN IMMEDIATE")
    n = int(con.execute("SELECT value FROM settings WHERE key='next_req_no'").fetchone()[0])
    req_no = f"REQ-{n:04d}"
    con.execute("UPDATE settings SET value=? WHERE key='next_req_no'", (str(n + 1),))
    rid = con.execute(
        f"""INSERT INTO issue_requisitions(req_no, department, status, transaction_date, requested_by, requested_at, note)
            VALUES (?,?,'requested',?,?,{NOW},?)""",
        (req_no, department, tx_date, user["id"], note.strip()[:200] or None),
    ).lastrowid
    assert rid is not None
    con.execute(
        "INSERT INTO issue_requisition_items(requisition_id, item_id, qty_requested) VALUES (?,?,?)",
        (int(rid), item_id, qty_requested),
    )
    audit(con, user["id"], "create_requisition", "issue_requisitions", int(rid), new=f"{req_no} {department} {item['name']} x{qty_requested}", category="store", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Requisition {req_no} submitted for {item['name']} ({qty_requested}) and awaiting In-Charge approval.")
    return go(back)


@router.post("/store/requisitions/{req_id}/approve")
def requisition_approve(
    request: Request,
    req_id: int,
    approval_note: str = Form(""),
    user=Depends(require("incharge", "approver", "owner", perms=("approve_requisition",))),
    con: sqlite3.Connection = Depends(get_db),
):
    back = _back_from_incharge(request, "/store/requisitions")
    req = con.execute("SELECT * FROM issue_requisitions WHERE id=?", (req_id,)).fetchone()
    if not req or req["status"] != "requested":
        flash(request, "Requisition is not awaiting approval.", "err")
        return go(back)
    note_clean = approval_note.strip()[:200] or None
    con.execute(
        f"UPDATE issue_requisitions SET status='approved', approved_by=?, approved_at={NOW}, approval_note=? WHERE id=? AND status='requested'",
        (user["id"], note_clean, req_id),
    )
    audit(con, user["id"], "approve_requisition", "issue_requisitions", req_id, old="requested", new=f"approved ({note_clean or 'ok'})", category="store", ip=m.client_ip(request))
    con.commit()
    flash(request, f"{req['req_no']} approved and sent to Storekeeper for issue.")
    return go(back)


@router.post("/store/requisitions/{req_id}/issue")
def requisition_issue(
    request: Request,
    req_id: int,
    qty_issued: int = Form(...),
    transaction_date: str = Form(""),
    user=Depends(require("storekeeper", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    req = con.execute("SELECT * FROM issue_requisitions WHERE id=?", (req_id,)).fetchone()
    tx_date = _valid_tx_date(con, transaction_date or (req["transaction_date"] if req else ""))
    if not req or tx_date is None:
        flash(request, "Requisition not found or invalid date.", "err")
        return go("/store/requisitions")
    if req["status"] != "approved":
        flash(request, "Requisition must be approved by an In-Charge or Approver before Storekeeper can issue stock.", "err")
        return go("/store/requisitions")
    line = con.execute("SELECT * FROM issue_requisition_items WHERE requisition_id=? LIMIT 1", (req_id,)).fetchone()
    if not line or qty_issued < 1 or qty_issued > line["qty_requested"]:
        flash(request, "Issue quantity must be between 1 and requested quantity.", "err")
        return go("/store/requisitions")

    reason_map = {"pharmacy": "issue_pharmacy", "lab": "issue_lab"}
    mv_reason = reason_map.get(req["department"], "issue_ward")
    actual, _ = _take_store_fifo(con, line["item_id"], qty_issued, mv_reason, tx_date, f"{req['req_no']} -> {req['department']}", user["id"])
    if actual <= 0:
        flash(request, "No non-expired stock available in Main Store for this item.", "err")
        return go("/store/requisitions")

    con.execute("UPDATE issue_requisition_items SET qty_issued=? WHERE id=?", (actual, line["id"]))
    con.execute(
        f"UPDATE issue_requisitions SET status='issued', issued_by=?, issued_at={NOW}, transaction_date=? WHERE id=?",
        (user["id"], tx_date, req_id),
    )
    audit(con, user["id"], "issue_requisition", "issue_requisitions", req_id, old="approved", new=f"issued={actual}", category="store", ip=m.client_ip(request))
    con.commit()
    flash(request, f"{req['req_no']} issued ({actual} units). Awaiting {req['department']} receipt confirmation.")
    return go("/store/requisitions")


@router.post("/store/requisitions/{req_id}/confirm")
def requisition_confirm(
    request: Request,
    req_id: int,
    qty_confirmed: int = Form(...),
    shortfall_note: str = Form(""),
    user=Depends(require("incharge", "approver", "owner", "pharmacy", "lab", "nurse", "doctor", "storekeeper")),
    con: sqlite3.Connection = Depends(get_db),
):
    req = con.execute("SELECT * FROM issue_requisitions WHERE id=?", (req_id,)).fetchone()
    if not req or req["status"] != "issued":
        flash(request, "Requisition is not awaiting confirmation.", "err")
        return go("/store/requisitions")
    line = con.execute(
        "SELECT iri.*, si.drug_id, si.default_unit_cost, si.name AS item_name FROM issue_requisition_items iri JOIN store_items si ON si.id = iri.item_id WHERE iri.requisition_id=? LIMIT 1",
        (req_id,),
    ).fetchone()
    if not line or qty_confirmed < 0 or qty_confirmed > line["qty_issued"]:
        flash(request, f"Confirmed quantity must be between 0 and {line['qty_issued'] if line else 0}.", "err")
        return go("/store/requisitions")

    con.execute(
        "UPDATE issue_requisition_items SET qty_confirmed=?, shortfall_note=? WHERE id=?",
        (qty_confirmed, shortfall_note.strip()[:200] or None, line["id"]),
    )
    con.execute(
        f"UPDATE issue_requisitions SET status='confirmed', confirmed_by=?, confirmed_at={NOW} WHERE id=?",
        (user["id"], req_id),
    )

    extra = ""
    if req["department"] == "pharmacy" and line["drug_id"] and qty_confirmed > 0:
        tx_date = req["transaction_date"] or _today_str(con)
        last_sb = con.execute(
            "SELECT batch_id FROM store_movements WHERE item_id=? AND reason='issue_pharmacy' ORDER BY id DESC LIMIT 1",
            (line["item_id"],),
        ).fetchone()
        sb_row = con.execute("SELECT batch_no, expiry_date, source, unit_cost, donor_or_supplier FROM store_batches WHERE id=?", (last_sb["batch_id"],)).fetchone() if (last_sb and last_sb["batch_id"]) else None
        dbid = con.execute(
            f"""INSERT INTO drug_batches(drug_id, batch_no, expiry_date, qty_received, qty_remaining, source,
                unit_cost, donor_or_supplier, transaction_date, approval_status, approved_by, approved_at,
                store_batch_id, received_by, received_at)
                VALUES (?,?,?,?,?,?,?,?,?,'approved',?,{NOW},?,?,{NOW})""",
            (
                line["drug_id"],
                sb_row["batch_no"] if sb_row else req["req_no"],
                sb_row["expiry_date"] if sb_row else None,
                qty_confirmed,
                qty_confirmed,
                sb_row["source"] if sb_row else "purchase",
                float(sb_row["unit_cost"] if sb_row else line["default_unit_cost"] or 0),
                sb_row["donor_or_supplier"] if sb_row else "Main Store",
                tx_date,
                user["id"],
                last_sb["batch_id"] if last_sb else None,
                user["id"],
            ),
        ).lastrowid
        con.execute(
            f"""INSERT INTO stock_movements(drug_id, batch_id, change_units, reason, transaction_date, note, user_id, at)
                VALUES (?,?,?,'receive',?,?,?,{NOW})""",
            (line["drug_id"], dbid, qty_confirmed, tx_date, f"Confirmed {req['req_no']} from Main Store", user["id"]),
        )
        extra = f" Pharmacy shelf stock credited +{qty_confirmed}."

    audit(con, user["id"], "confirm_requisition", "issue_requisitions", req_id, old="issued", new=f"confirmed={qty_confirmed}", category="store", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Receipt confirmed for {req['req_no']}.{extra}")
    return go("/store/requisitions")


@router.post("/store/requisitions/{req_id}/reject")
def requisition_reject(
    request: Request, req_id: int, user=Depends(require("incharge", "approver", "owner", perms=("approve_requisition",))), con: sqlite3.Connection = Depends(get_db)
):
    back = _back_from_incharge(request, "/store/requisitions")
    req = con.execute("SELECT status FROM issue_requisitions WHERE id=?", (req_id,)).fetchone()
    if req and req["status"] in ("requested", "approved"):
        con.execute("UPDATE issue_requisitions SET status='rejected', approved_by=? WHERE id=?", (user["id"], req_id))
        audit(con, user["id"], "reject_requisition", "issue_requisitions", req_id, old=req["status"], new="rejected", category="store", ip=m.client_ip(request))
        con.commit()
        flash(request, "Requisition rejected.")
    return go(back)


# ------------------------------------------------------------------ Purchase Requisitions, Numbered LPOs & GRN
@router.get("/store/lpos", response_class=HTMLResponse)
def lpos_page(
    request: Request,
    user=Depends(require("storekeeper", "incharge", "owner", perms=("approve_lpo", "approve_purchase"))),
    con: sqlite3.Connection = Depends(get_db),
):
    lpos = con.execute(
        """SELECT p.*, u1.name AS req_by_name, u2.name AS app_by_name, u3.name AS rec_by_name
           FROM purchase_requisitions p
           LEFT JOIN users u1 ON u1.id = p.requested_by
           LEFT JOIN users u2 ON u2.id = p.approved_by
           LEFT JOIN users u3 ON u3.id = p.received_by
           ORDER BY CASE p.status WHEN 'pending_approval' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END, p.id DESC LIMIT 60"""
    ).fetchall()
    lines = {}
    for p in lpos:
        lines[p["id"]] = con.execute(
            """SELECT pri.*, si.name AS item_name, si.unit, si.drug_id, d.price_per_unit AS selling_price
               FROM purchase_requisition_items pri JOIN store_items si ON si.id = pri.item_id
               LEFT JOIN drugs d ON d.id = si.drug_id
               WHERE pri.purchase_id=?""",
            (p["id"],),
        ).fetchall()
    items = con.execute("SELECT id, name, unit, default_unit_cost, drug_id FROM store_items WHERE active=1 ORDER BY category, name").fetchall()
    can_approve = m.has_perm(user, "approve_lpo")
    return render(
        request, "store_lpos.html", user,
        lpos=lpos, lines=lines, items=items, can_approve=can_approve, today=_today_str(con),
    )


@router.post("/store/lpos/new")
def lpo_create(
    request: Request,
    supplier_name: str = Form(...),
    item_id: int = Form(...),
    qty_ordered: int = Form(...),
    unit_cost: float = Form(...),
    transaction_date: str = Form(""),
    note: str = Form(""),
    user=Depends(require("storekeeper", "incharge", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    sup = supplier_name.strip()[:120]
    item = con.execute("SELECT id, name FROM store_items WHERE id=? AND active=1", (item_id,)).fetchone()
    tx_date = _valid_tx_date(con, transaction_date)
    if not sup or not item or not 1 <= qty_ordered <= 1_000_000 or unit_cost < 0 or tx_date is None:
        flash(request, "Check supplier, item, quantity, unit cost and date.", "err")
        return go("/store/lpos")

    total = round(qty_ordered * float(unit_cost), 2)
    pid = con.execute(
        f"""INSERT INTO purchase_requisitions(supplier_name, status, transaction_date, total_cost, requested_by, requested_at, note)
            VALUES (?,'pending_approval',?,?,?,{NOW},?)""",
        (sup, tx_date, total, user["id"], note.strip()[:200] or None),
    ).lastrowid
    assert pid is not None
    con.execute(
        "INSERT INTO purchase_requisition_items(purchase_id, item_id, qty_ordered, unit_cost) VALUES (?,?,?,?)",
        (int(pid), item_id, qty_ordered, float(unit_cost)),
    )
    audit(con, user["id"], "create_lpo_draft", "purchase_requisitions", int(pid), new=f"{sup} {item['name']} x{qty_ordered} total={total}", category="store", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Purchase requisition #{pid} created (pending Maker-Checker approval by another Owner/In-charge).")
    return go("/store/lpos")


@router.post("/store/lpos/{pid}/approve")
def lpo_approve(
    request: Request,
    pid: int,
    user=Depends(require(*LPO_APPROVERS, perms=("approve_lpo",))),
    con: sqlite3.Connection = Depends(get_db),
):
    lpo = con.execute("SELECT * FROM purchase_requisitions WHERE id=?", (pid,)).fetchone()
    back = _back_from_incharge(request, "/store/lpos")
    if not lpo or lpo["status"] != "pending_approval":
        flash(request, "Purchase requisition is not awaiting approval.", "err")
        return go(back)
    if lpo["requested_by"] == user["id"]:
        flash(request, "Maker-Checker rule: you cannot approve an LPO you requested. Another Owner, In-charge, or Approver must approve.", "err")
        return go(back)

    con.execute("BEGIN IMMEDIATE")
    n = int(con.execute("SELECT value FROM settings WHERE key='next_lpo_no'").fetchone()[0])
    year = (_today_str(con))[:4]
    lpo_no = f"LPO-{year}-{n:04d}"
    con.execute("UPDATE settings SET value=? WHERE key='next_lpo_no'", (str(n + 1),))
    con.execute(
        f"UPDATE purchase_requisitions SET lpo_no=?, status='approved', approved_by=?, approved_at={NOW} WHERE id=?",
        (lpo_no, user["id"], pid),
    )
    audit(con, user["id"], "approve_lpo", "purchase_requisitions", pid, old="pending_approval", new=lpo_no, category="store", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Approved and issued {lpo_no}.")
    return go(back)


@router.post("/store/lpos/{pid}/reject")
def lpo_reject(
    request: Request,
    pid: int,
    user=Depends(require(*LPO_APPROVERS, perms=("approve_lpo",))),
    con: sqlite3.Connection = Depends(get_db),
):
    back = _back_from_incharge(request, "/store/lpos")
    moved = con.execute("UPDATE purchase_requisitions SET status='rejected' WHERE id=? AND status='pending_approval'", (pid,)).rowcount
    if moved:
        audit(con, user["id"], "reject_lpo", "purchase_requisitions", pid, old="pending_approval", new="rejected", category="store", ip=m.client_ip(request))
        con.commit()
        flash(request, "Purchase requisition rejected.")
    return go(back)


@router.get("/store/lpos/{pid}/print", response_class=HTMLResponse)
def lpo_print(
    request: Request,
    pid: int,
    user=Depends(require("storekeeper", "incharge", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    lpo = con.execute(
        """SELECT p.*, u1.name AS req_by_name, u2.name AS app_by_name
           FROM purchase_requisitions p
           LEFT JOIN users u1 ON u1.id = p.requested_by
           LEFT JOIN users u2 ON u2.id = p.approved_by
           WHERE p.id=?""",
        (pid,),
    ).fetchone()
    if not lpo:
        raise HTTPException(status_code=404, detail="LPO not found.")
    lines = con.execute(
        """SELECT pri.*, si.name AS item_name, si.unit FROM purchase_requisition_items pri
           JOIN store_items si ON si.id = pri.item_id WHERE pri.purchase_id=?""",
        (pid,),
    ).fetchall()
    return render(request, "lpo_print.html", user, lpo=lpo, lines=lines)


@router.post("/store/lpos/{pid}/receive")
def lpo_receive_grn(
    request: Request,
    pid: int,
    delivery_note_no: str = Form(...),
    qty_received: int = Form(...),
    unit_cost: float = Form(...),
    transaction_date: str = Form(""),
    batch_no: str = Form(""),
    expiry_date: str = Form(""),
    selling_price: Optional[str] = Form(None),
    user=Depends(require("storekeeper", "incharge", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    lpo = con.execute("SELECT * FROM purchase_requisitions WHERE id=?", (pid,)).fetchone()
    tx_date = _valid_tx_date(con, transaction_date)
    exp = expiry_date.strip()
    dnote = delivery_note_no.strip()[:80]
    if not lpo or lpo["status"] != "approved" or not dnote or not 1 <= qty_received <= 1_000_000 or unit_cost < 0 or tx_date is None or (exp and not s2.valid_date(exp)):
        flash(request, "Check LPO status, delivery note no., quantity, cost, and dates.", "err")
        return go("/store/lpos")

    line = con.execute(
        "SELECT pri.*, si.drug_id, si.name AS item_name FROM purchase_requisition_items pri JOIN store_items si ON si.id = pri.item_id WHERE pri.purchase_id=? LIMIT 1",
        (pid,),
    ).fetchone()
    if not line:
        flash(request, "No line items found on LPO.", "err")
        return go("/store/lpos")

    sell_val: Optional[float] = None
    if selling_price is not None and selling_price.strip() != "":
        try:
            sell_val = float(selling_price.strip())
            if sell_val < 0:
                raise ValueError("negative")
        except ValueError:
            flash(request, "Selling price must be non-negative.", "err")
            return go("/store/lpos")

    ip = m.client_ip(request)
    total_val = round(qty_received * float(unit_cost), 2)
    sb_id = con.execute(
        f"""INSERT INTO store_batches(item_id, batch_no, expiry_date, qty_received, qty_remaining, source,
            unit_cost, total_value, selling_price_set, donor_or_supplier, invoice_or_ref, transaction_date, received_by, created_at)
            VALUES (?,?,?,?,?,'purchase',?,?,?,?,?,?,?,{NOW})""",
        (
            line["item_id"], batch_no.strip()[:40] or None, exp or None,
            qty_received, qty_received, float(unit_cost), total_val, sell_val,
            lpo["supplier_name"], f"{lpo['lpo_no']} / DN {dnote}", tx_date, user["id"],
        ),
    ).lastrowid
    con.execute(
        f"""INSERT INTO store_movements(item_id, batch_id, change_units, reason, transaction_date, note, user_id, at)
            VALUES (?,?,?,'receive',?,?,?,{NOW})""",
        (line["item_id"], sb_id, qty_received, tx_date, f"GRN {lpo['lpo_no']} ({dnote})", user["id"]),
    )
    con.execute("UPDATE purchase_requisition_items SET qty_received=? WHERE id=?", (qty_received, line["id"]))
    con.execute(
        f"UPDATE purchase_requisitions SET status='received', delivery_note_no=?, received_by=?, received_at={NOW} WHERE id=?",
        (dnote, user["id"], pid),
    )
    if sell_val is not None and line["drug_id"]:
        _update_drug_selling_price(con, int(line["drug_id"]), sell_val, user["id"], ip)

    audit(con, user["id"], "receive_grn", "purchase_requisitions", pid, old="approved", new=f"received qty={qty_received} DN={dnote}", category="store", ip=ip)
    con.commit()
    flash(request, f"GRN recorded for {lpo['lpo_no']}: {qty_received} units added to Main Store.")
    return go("/store/lpos")


# ------------------------------------------------------------------ Equipment Register
@router.get("/store/equipment", response_class=HTMLResponse)
def equipment_page(request: Request, user=Depends(require("storekeeper", "incharge", "owner")), con: sqlite3.Connection = Depends(get_db)):
    rows = con.execute("SELECT * FROM equipment_register ORDER BY id DESC").fetchall()
    total_val = sum(float(r["unit_cost"] or 0) for r in rows if r["condition"] != "condemned")
    return render(
        request, "store_equipment.html", user,
        rows=rows, total_val=total_val, conditions=EQUIP_CONDITIONS,
        sources=STORE_SOURCES, today=_today_str(con),
    )


@router.post("/store/equipment/add")
def equipment_add(
    request: Request,
    asset_tag: str = Form(...),
    name: str = Form(...),
    category: str = Form("Medical"),
    location: str = Form(""),
    condition: str = Form("good"),
    serial_no: str = Form(""),
    unit_cost: float = Form(0),
    acquired_date: str = Form(""),
    source: str = Form("purchase"),
    note: str = Form(""),
    user=Depends(require("storekeeper", "incharge", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    tag = asset_tag.strip().upper()[:40]
    nm = name.strip()[:120]
    acq = _valid_tx_date(con, acquired_date)
    if not tag or not nm or condition not in dict(EQUIP_CONDITIONS) or source not in dict(STORE_SOURCES) or unit_cost < 0 or acq is None:
        flash(request, "Check asset tag, name, condition, cost and date.", "err")
        return go("/store/equipment")
    try:
        eid = con.execute(
            f"""INSERT INTO equipment_register(asset_tag, name, category, location, condition, serial_no, unit_cost, acquired_date, source, note, recorded_by, created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,{NOW})""",
            (tag, nm, category.strip()[:40] or None, location.strip()[:60] or None, condition,
             serial_no.strip()[:60] or None, float(unit_cost), acq, source, note.strip()[:200] or None, user["id"]),
        ).lastrowid
    except sqlite3.IntegrityError:
        flash(request, f"Asset tag {tag} already exists.", "err")
        return go("/store/equipment")
    audit(con, user["id"], "add_equipment", "equipment_register", eid, new=f"{tag} {nm} ({source})", category="store", ip=m.client_ip(request))
    con.commit()
    flash(request, f"Registered equipment {tag}: {nm}.")
    return go("/store/equipment")


@router.post("/store/equipment/{eid}/condition")
def equipment_condition(
    request: Request, eid: int, condition: str = Form(...), user=Depends(require("storekeeper", "incharge", "owner")), con: sqlite3.Connection = Depends(get_db)
):
    if condition not in dict(EQUIP_CONDITIONS):
        return go("/store/equipment")
    row = con.execute("SELECT condition, asset_tag FROM equipment_register WHERE id=?", (eid,)).fetchone()
    if row:
        con.execute("UPDATE equipment_register SET condition=? WHERE id=?", (condition, eid))
        audit(con, user["id"], "equipment_condition", "equipment_register", eid, old=row["condition"], new=condition, category="store", ip=m.client_ip(request))
        con.commit()
        flash(request, f"Updated {row['asset_tag']} condition to {condition}.")
    return go("/store/equipment")


# ------------------------------------------------------------------ Store Valuation & Movement Ledger
@router.get("/store/ledger", response_class=HTMLResponse)
def store_ledger(
    request: Request,
    from_date: str = "",
    to_date: str = "",
    category: str = "",
    source: str = "",
    user=Depends(require("storekeeper", "incharge", "owner")),
    con: sqlite3.Connection = Depends(get_db),
):
    today = _today_str(con)
    if not s2.valid_date(from_date):
        from_date = f"{today[:4]}-05-01"
    if not s2.valid_date(to_date):
        to_date = today

    clauses = ["sb.transaction_date >= ?", "sb.transaction_date <= ?"]
    params: list = [from_date, to_date]
    if category and category in dict(STORE_CATEGORIES):
        clauses.append("si.category = ?")
        params.append(category)
    if source and source in dict(STORE_SOURCES):
        clauses.append("sb.source = ?")
        params.append(source)
    where_sql = " AND ".join(clauses)

    batches = con.execute(
        f"""SELECT sb.*, si.name AS item_name, si.category, si.unit, u.name AS who
            FROM store_batches sb JOIN store_items si ON si.id = sb.item_id LEFT JOIN users u ON u.id = sb.received_by
            WHERE {where_sql} ORDER BY sb.transaction_date DESC, sb.id DESC LIMIT 200""",
        params,
    ).fetchall()

    totals = con.execute(
        f"""SELECT
              COALESCE(SUM(CASE WHEN sb.source='purchase' THEN sb.total_value ELSE 0 END), 0) AS purchased,
              COALESCE(SUM(CASE WHEN sb.source='donation' THEN sb.total_value ELSE 0 END), 0) AS donated,
              COALESCE(SUM(CASE WHEN sb.source='opening_balance' THEN sb.total_value ELSE 0 END), 0) AS opening,
              COALESCE(SUM(sb.total_value), 0) AS grand
            FROM store_batches sb JOIN store_items si ON si.id = sb.item_id WHERE {where_sql}""",
        params,
    ).fetchone()

    movements = con.execute(
        """SELECT sm.*, si.name AS item_name, si.unit, u.name AS who
           FROM store_movements sm JOIN store_items si ON si.id = sm.item_id LEFT JOIN users u ON u.id = sm.user_id
           WHERE sm.transaction_date >= ? AND sm.transaction_date <= ?
           ORDER BY sm.transaction_date DESC, sm.id DESC LIMIT 200""",
        (from_date, to_date),
    ).fetchall()

    return render(
        request, "store_ledger.html", user,
        from_date=from_date, to_date=to_date, category=category, source=source,
        batches=batches, totals=totals, movements=movements,
        categories=STORE_CATEGORIES, sources=STORE_SOURCES,
    )


# ------------------------------------------------------------------ Templates & Wiring
TEMPLATES4B: Dict[str, str] = {
"store_hub.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3">
  <div><h2 class="text-2xl font-black">Main Store &amp; Valuation</h2>
    <p class="text-sm text-slate-500">Purchases, priced donations, May backdated opening stock, direct Pharmacy issue, and counter-purchase approvals.</p></div>
  <div class="flex flex-wrap gap-2">
    <a href="/store/requisitions" class="px-3.5 py-2 bg-white border rounded-xl text-sm font-bold hover:bg-slate-50">Requisitions</a>
    <a href="/store/lpos" class="px-3.5 py-2 bg-white border rounded-xl text-sm font-bold hover:bg-slate-50">LPOs &amp; GRN</a>
    <a href="/store/stock-take" class="px-3.5 py-2 bg-white border rounded-xl text-sm font-bold hover:bg-slate-50">Stock-take</a>
    <a href="/store/import" class="px-3.5 py-2 bg-white border rounded-xl text-sm font-bold hover:bg-slate-50">CSV Import</a>
    <a href="/store/labels" class="px-3.5 py-2 bg-white border rounded-xl text-sm font-bold hover:bg-slate-50">Shelf Labels</a>
    <a href="/store/reports" class="px-3.5 py-2 bg-white border rounded-xl text-sm font-bold hover:bg-slate-50">Reports</a>
    <a href="/store/equipment" class="px-3.5 py-2 bg-white border rounded-xl text-sm font-bold hover:bg-slate-50">Equipment</a>
    <a href="/store/ledger" class="px-3.5 py-2 bg-emerald-600 text-white rounded-xl text-sm font-bold">Valuation Ledger</a>
  </div>
</div>

<div class="grid grid-cols-2 lg:grid-cols-4 gap-4 mb-6">
  <div class="bg-white rounded-2xl border p-4 shadow-sm"><p class="text-xs uppercase text-slate-500">Purchased Stock On Hand</p><p class="text-2xl font-black text-emerald-700 mt-1">{{ fac.currency_code }} {{ val.purchased_val | money }}</p></div>
  <div class="bg-white rounded-2xl border p-4 shadow-sm"><p class="text-xs uppercase text-slate-500">Donated Stock Valuation</p><p class="text-2xl font-black text-purple-700 mt-1">{{ fac.currency_code }} {{ val.donated_val | money }}</p></div>
  <div class="bg-white rounded-2xl border p-4 shadow-sm"><p class="text-xs uppercase text-slate-500">Opening Balance Stock</p><p class="text-2xl font-black text-blue-700 mt-1">{{ fac.currency_code }} {{ val.opening_val | money }}</p></div>
  <div class="bg-white rounded-2xl border p-4 shadow-sm"><p class="text-xs uppercase text-slate-500">Total Store Valuation</p><p class="text-2xl font-black mt-1">{{ fac.currency_code }} {{ val.total_val | money }}</p></div>
</div>

{% if low or soon or expired %}
<div class="mb-6 grid md:grid-cols-3 gap-3 text-sm">
  <div class="bg-red-50 border border-red-200 rounded-2xl p-4 text-red-900"><b>Low stock ({{ low|length }})</b>{% for i in low %}<div class="text-xs">{{ i.name }}: {{ i.stock }} {{ i.unit }}</div>{% endfor %}</div>
  <div class="bg-amber-50 border border-amber-200 rounded-2xl p-4 text-amber-900"><b>Expiring in 90 days ({{ soon|length }})</b>{% for b in soon %}<div class="text-xs">{{ b.item_name }}: {{ b.qty_remaining }} ({{ b.expiry_date }})</div>{% endfor %}</div>
  <div class="bg-slate-100 border rounded-2xl p-4"><b>Expired in store ({{ expired|length }})</b>{% for b in expired %}<div class="text-xs">{{ b.item_name }}: {{ b.qty_remaining }} ({{ b.expiry_date }})</div>{% endfor %}</div>
</div>
{% endif %}

{% if pending_pharm %}
<div class="bg-amber-50 border border-amber-300 rounded-2xl p-5 mb-6">
  <div class="flex justify-between items-center mb-3">
    <div><h3 class="font-black text-amber-950">Pending Pharmacy Direct Purchases ({{ pending_pharm|length }})</h3>
      <p class="text-xs text-amber-800">Stock received directly at the Pharmacy counter awaiting Storekeeper / Owner verification.</p></div>
  </div>
  <div class="space-y-2">
    {% for p in pending_pharm %}
    <form method="POST" action="/store/pharmacy-batch/{{ p.id }}/decide" class="bg-white rounded-xl border p-3 flex flex-wrap items-center gap-2 text-sm">
      <div class="flex-1 min-w-[14rem]">
        <b>{{ p.drug_name }} {{ p.strength or '' }}</b> &middot; Qty <b>{{ p.qty_received }}</b> {{ p.unit }} ({{ p.source }})
        <div class="text-xs text-slate-500">Date: {{ p.transaction_date }} &middot; Cost/unit: {{ fac.currency_code }} {{ p.unit_cost | money }} &middot; Supplier: {{ p.donor_or_supplier or '-' }} &middot; Entered by {{ p.who or 'Staff' }}</div>
      </div>
      <input name="approval_note" placeholder="Verification note" class="h-10 px-3 rounded-lg border text-xs w-44">
      <button name="decision" value="approved" class="px-4 h-10 bg-emerald-600 text-white font-bold text-xs rounded-lg">Approve</button>
      <button name="decision" value="rejected" class="px-4 h-10 bg-red-600 text-white font-bold text-xs rounded-lg">Reject</button>
    </form>
    {% endfor %}
  </div>
</div>
{% endif %}

<div class="grid lg:grid-cols-2 gap-6 mb-6">
  <form method="POST" action="/store/receive" class="bg-white rounded-2xl shadow border p-5 space-y-3">
    <div><h3 class="font-black text-lg">Receive Stock / Priced Donation / Opening Stock</h3>
      <p class="text-xs text-slate-500">Donations and purchases both record unit cost valuation. Backdate transaction date to May if needed.</p></div>
    <div>
      <label class="block text-xs font-bold mb-1">Store Item*</label>
      <select name="item_id" class="w-full h-11 px-3 rounded-xl border">
        {% for i in items %}<option value="{{ i.id }}">[{{ i.category }}] {{ i.name }} ({{ i.unit }}){% if i.drug_id %} &mdash; Sell {{ fac.currency_code }} {{ i.selling_price | money }}{% endif %}</option>{% endfor %}
      </select>
    </div>
    <div class="grid grid-cols-2 gap-3">
      <div><label class="block text-xs font-bold mb-1">Source*</label>
        <select name="source" class="w-full h-11 px-2 rounded-xl border">{% for k, lbl in sources %}<option value="{{ k }}">{{ lbl }}</option>{% endfor %}</select></div>
      <div><label class="block text-xs font-bold mb-1">Transaction Date (Backdatable)</label>
        <input type="date" name="transaction_date" value="{{ today }}" class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Quantity*</label>
        <input type="number" name="qty" min="1" required placeholder="e.g. 500" class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Unit Cost / Donation Value ({{ fac.currency_code }})</label>
        <input type="number" step="0.01" min="0" name="unit_cost" value="0" class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Update Selling Price (Medicines)</label>
        <input type="number" step="0.5" min="0" name="selling_price" placeholder="Leave blank to keep" class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Supplier / Donor Name</label>
        <input name="donor_or_supplier" placeholder="e.g. MEDS / County Donation" class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Batch No.</label>
        <input name="batch_no" placeholder="Optional" class="w-full h-11 px-3 rounded-xl border font-mono"></div>
      <div><label class="block text-xs font-bold mb-1">Expiry Date</label>
        <input type="date" name="expiry_date" class="w-full h-11 px-3 rounded-xl border"></div>
      <div class="col-span-2"><label class="block text-xs font-bold mb-1">Invoice / Delivery Note / Donation Ref</label>
        <input name="invoice_or_ref" placeholder="e.g. INV-2026-051" class="w-full h-11 px-3 rounded-xl border"></div>
    </div>
    <div class="bg-emerald-50 border border-emerald-200 rounded-xl p-3 flex flex-wrap items-center gap-3 text-sm">
      <label class="flex items-center gap-2 font-semibold text-emerald-950">
        <input type="checkbox" name="issue_to_pharmacy" value="1" class="w-5 h-5">
        <span>Issue straight to Pharmacy shelf</span>
      </label>
      <input type="number" name="issue_qty" min="1" placeholder="Issue qty (default = all)" class="h-9 px-3 rounded-lg border text-xs w-44 bg-white">
    </div>
    <button class="w-full h-12 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Save Receipt to Store</button>
  </form>

  <form method="POST" action="/store/items/add" class="bg-white rounded-2xl shadow border p-5 space-y-3">
    <div><h3 class="font-black text-lg">Add Store Catalog Item</h3>
      <p class="text-xs text-slate-500">Adding a <b>Medicine</b> automatically syncs it to the Pharmacy drug catalog too.</p></div>
    <div class="grid grid-cols-2 gap-3">
      <div class="col-span-2"><label class="block text-xs font-bold mb-1">Item Name*</label>
        <input name="name" required placeholder="e.g. Azithromycin or Examination Gloves" class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Category*</label>
        <select name="category" class="w-full h-11 px-2 rounded-xl border">{% for k, lbl in categories %}<option value="{{ k }}">{{ lbl }}</option>{% endfor %}</select></div>
      <div><label class="block text-xs font-bold mb-1">Unit*</label>
        <input name="unit" required placeholder="tablet / box / kit / piece" class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Reorder Level</label>
        <input type="number" name="reorder_level" min="0" value="10" class="w-full h-11 px-3 rounded-xl border"></div>
      <div><label class="block text-xs font-bold mb-1">Default Unit Cost</label>
        <input type="number" step="0.01" min="0" name="default_unit_cost" value="0" class="w-full h-11 px-3 rounded-xl border"></div>
    </div>
    <div class="bg-slate-50 border rounded-xl p-3 space-y-2">
      <div class="text-xs font-bold text-slate-600">Medicine Catalog Details (used when Category = Medicine)</div>
      <div class="grid grid-cols-2 gap-2">
        <input name="strength" placeholder="Strength (e.g. 500mg)" class="h-10 px-3 rounded-lg border text-sm">
        <input name="form" value="tablet" placeholder="Form (tablet, syrup)" class="h-10 px-3 rounded-lg border text-sm">
        <input type="number" step="0.5" min="0" name="selling_price" placeholder="Patient Selling Price ({{ fac.currency_code }})" class="h-10 px-3 rounded-lg border text-sm">
        <select name="group_name" class="h-10 px-2 rounded-lg border text-sm"><option>Orals</option><option>Injectables</option><option>Other</option></select>
      </div>
    </div>
    <button class="w-full h-12 bg-slate-800 hover:bg-black text-white font-bold rounded-xl">Add to Store Catalog</button>
  </form>
</div>

<div class="bg-white rounded-2xl shadow border p-5 mb-6">
  <h3 class="font-black mb-3">Active Store Batches</h3>
  <div class="space-y-2">
    {% for b in batches %}
    <form method="POST" action="/store/batch/{{ b.id }}/adjust" class="flex flex-wrap items-center gap-2 py-2 border-b last:border-0 text-sm">
      <div class="flex-1 min-w-[14rem]">
        <b>{{ b.item_name }}</b> <span class="text-xs px-1.5 py-0.5 rounded bg-slate-100">{{ b.source }}</span>
        <div class="text-xs text-slate-500">Tx: {{ b.transaction_date }} &middot; Batch {{ b.batch_no or '-' }} &middot; Exp {{ b.expiry_date or '-' }} &middot; Cost {{ fac.currency_code }} {{ b.unit_cost | money }} &middot; {{ b.donor_or_supplier or '-' }}</div>
      </div>
      <b class="w-16 text-right">{{ b.qty_remaining }} {{ b.unit }}</b>
      <input type="date" name="transaction_date" value="{{ today }}" class="h-9 px-2 rounded border text-xs">
      <select name="reason" class="h-9 px-1 rounded border text-xs"><option value="expired">Expired</option><option value="damaged">Damaged</option><option value="adjust">Count correction (+/-)</option></select>
      <input type="number" name="change" required placeholder="Qty" class="w-20 h-9 px-2 rounded border text-xs">
      <button class="px-3 h-9 bg-slate-800 text-white text-xs font-bold rounded">Adjust</button>
    </form>
    {% else %}<p class="text-sm text-slate-400">No active store batches yet.</p>{% endfor %}
  </div>
</div>

<div class="bg-white rounded-2xl shadow border p-5">
  <h3 class="font-black mb-3">Store Catalog &amp; Balances</h3>
  <div class="overflow-x-auto"><table class="w-full text-sm"><thead><tr class="text-left text-xs uppercase text-slate-500 border-b"><th class="p-2">Item</th><th>Category</th><th>Stock</th><th>Selling Price</th><th>Valuation</th></tr></thead><tbody>
    {% for i in items %}
    <tr class="border-b last:border-0">
      <td class="p-2 font-semibold">{{ i.name }}</td>
      <td><span class="text-xs bg-slate-100 px-2 py-0.5 rounded">{{ i.category }}</span></td>
      <td class="font-bold {% if i.stock <= i.reorder_level %}text-red-600{% endif %}">{{ i.stock }} {{ i.unit }}</td>
      <td>{% if i.drug_id %}{{ fac.currency_code }} {{ i.selling_price | money }}{% else %}-{% endif %}</td>
      <td>{{ fac.currency_code }} {{ i.stock_value | money }}</td>
    </tr>
    {% endfor %}
  </tbody></table></div>
</div>
{% endblock %}""",

"store_requisitions.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3">
  <div><h2 class="text-2xl font-black">Department Stock Requisitions</h2>
    <p class="text-sm text-slate-500">1. Department requests &rarr; 2. In-Charge / Approver approves &rarr; 3. Storekeeper issues FEFO stock &rarr; 4. Department confirms receipt.</p></div>
  <div class="flex gap-2">
    {% if can_approve %}<a href="/incharge" class="px-4 py-2 bg-emerald-600 text-white rounded-xl text-sm font-bold">In-Charge Hub</a>{% endif %}
    {% if can_issue %}<a href="/store" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold">&larr; Store Hub</a>{% endif %}
  </div>
</div>

{% if can_request %}
<form method="POST" action="/store/requisitions/new" class="bg-white rounded-2xl shadow border p-5 mb-6 space-y-3">
  <h3 class="font-black">New Stock Requisition</h3>
  <div class="grid md:grid-cols-5 gap-3">
    <div><label class="block text-xs font-bold mb-1">Department*</label>
      <select name="department" id="req-dept" onchange="filterDeptItems()" class="w-full h-11 px-2 rounded-xl border">{% for k, lbl in departments %}<option value="{{ k }}">{{ lbl }}</option>{% endfor %}</select></div>
    <div class="md:col-span-2"><label class="block text-xs font-bold mb-1">Store Item (filtered by department)*</label>
      <select name="item_id" id="req-item" class="w-full h-11 px-2 rounded-xl border">{% for i in items %}<option value="{{ i.id }}" data-cat="{{ i.category }}">[{{ i.category }}] {{ i.name }} (In store: {{ i.stock }} {{ i.unit }})</option>{% endfor %}</select></div>
    <div><label class="block text-xs font-bold mb-1">Qty Requested*</label>
      <input type="number" name="qty_requested" min="1" required class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Date</label>
      <input type="date" name="transaction_date" value="{{ today }}" class="w-full h-11 px-3 rounded-xl border"></div>
  </div>
  <div class="flex flex-wrap gap-3">
    <input name="note" placeholder="Optional note" class="flex-1 h-11 px-3 rounded-xl border">
    <button class="px-6 h-11 bg-emerald-600 hover:bg-emerald-700 text-white font-bold rounded-xl">Submit Requisition</button>
  </div>
</form>
<script>
var _deptCats = {{ dept_categories | tojson }};
function filterDeptItems(){
  var deptEl = document.getElementById('req-dept');
  var itemEl = document.getElementById('req-item');
  if(!deptEl || !itemEl) return;
  var allowed = _deptCats[deptEl.value] || [];
  var firstVis = null;
  Array.from(itemEl.options).forEach(function(opt){
    var ok = allowed.indexOf(opt.getAttribute('data-cat')) > -1;
    opt.hidden = !ok;
    opt.disabled = !ok;
    if(ok && !firstVis) firstVis = opt;
  });
  if(itemEl.selectedOptions.length && itemEl.selectedOptions[0].disabled && firstVis){
    firstVis.selected = true;
  }
}
filterDeptItems();
</script>
{% else %}
<div class="mb-6 p-4 bg-slate-50 border rounded-2xl text-xs text-slate-600">
  Storekeepers fulfill requisitions once approved by an <b>In-Charge</b> or <b>Approver</b>. Use <b>Purchase Orders (LPO)</b> to replenish Main Store stock.
</div>
{% endif %}

<div class="space-y-4">
  {% for r in reqs %}
  <div class="bg-white rounded-2xl shadow border p-5">
    <div class="flex flex-wrap justify-between items-center gap-2 border-b pb-3 mb-3">
      <div>
        <span class="font-mono text-xs font-bold bg-slate-100 px-2.5 py-1 rounded">{{ r.req_no }}</span>
        <b class="ml-2 uppercase text-sm">{{ r.department }}</b>
        <span class="text-xs text-slate-500 ml-2">Date {{ r.transaction_date }} &middot; By {{ r.req_by_name or '-' }}{% if r.app_by_name %} &middot; Approved by {{ r.app_by_name }}{% endif %}{% if r.issued_by_name %} &middot; Issued by {{ r.issued_by_name }}{% endif %}</span>
      </div>
      <span class="text-xs font-bold uppercase px-2.5 py-1 rounded-full
        {% if r.status == 'confirmed' %}bg-emerald-100 text-emerald-800
        {% elif r.status == 'issued' %}bg-blue-100 text-blue-800
        {% elif r.status == 'approved' %}bg-indigo-100 text-indigo-800
        {% elif r.status == 'rejected' %}bg-red-100 text-red-700
        {% else %}bg-amber-100 text-amber-800{% endif %}">{{ r.status }}</span>
    </div>
    {% for l in lines[r.id] %}
    <div class="flex flex-wrap items-center justify-between gap-3 text-sm py-1">
      <div><b>{{ l.item_name }}</b> &middot; Requested: <b>{{ l.qty_requested }} {{ l.unit }}</b>
        {% if r.status in ('issued','confirmed') %} &middot; Issued: <b>{{ l.qty_issued }}</b>{% endif %}
        {% if r.status == 'confirmed' %} &middot; Confirmed: <b>{{ l.qty_confirmed }}</b>{% endif %}
        {% if l.shortfall_note %}<span class="text-xs text-red-600 ml-2">({{ l.shortfall_note }})</span>{% endif %}
      </div>
      {% if r.status == 'requested' %}
        {% if can_approve %}
        <div class="flex flex-wrap gap-2 items-center">
          <form method="POST" action="/store/requisitions/{{ r.id }}/approve" class="flex gap-2 items-center">
            <input name="approval_note" placeholder="Approval note" class="h-9 px-2 rounded border text-xs w-36">
            <button class="px-4 h-9 bg-emerald-600 text-white font-bold text-xs rounded-lg">Approve</button>
          </form>
          <form method="POST" action="/store/requisitions/{{ r.id }}/reject"><button class="px-3 h-9 bg-red-100 text-red-700 font-bold text-xs rounded-lg">Reject</button></form>
        </div>
        {% else %}
        <span class="text-xs text-amber-700 font-semibold">Awaiting In-Charge / Approver</span>
        {% endif %}
      {% elif r.status == 'approved' %}
        {% if can_issue %}
        <div class="flex flex-wrap gap-2 items-center">
          <form method="POST" action="/store/requisitions/{{ r.id }}/issue" class="flex gap-2 items-center">
            <input type="date" name="transaction_date" value="{{ r.transaction_date }}" class="h-9 px-2 rounded border text-xs">
            <input type="number" name="qty_issued" min="1" max="{{ l.qty_requested }}" value="{{ l.qty_requested if l.store_stock >= l.qty_requested else (l.store_stock if l.store_stock > 0 else 1) }}" class="w-20 h-9 px-2 rounded border text-xs">
            <button class="px-4 h-9 bg-emerald-600 text-white font-bold text-xs rounded-lg">Issue Stock</button>
          </form>
          {% if can_approve %}<form method="POST" action="/store/requisitions/{{ r.id }}/reject"><button class="px-3 h-9 bg-red-100 text-red-700 font-bold text-xs rounded-lg">Reject</button></form>{% endif %}
        </div>
        {% else %}
        <span class="text-xs text-indigo-700 font-semibold">Approved &mdash; awaiting Storekeeper issue</span>
        {% endif %}
      {% elif r.status == 'issued' %}
      <form method="POST" action="/store/requisitions/{{ r.id }}/confirm" class="flex flex-wrap gap-2 items-center">
        <input type="number" name="qty_confirmed" min="0" max="{{ l.qty_issued }}" value="{{ l.qty_issued }}" class="w-20 h-9 px-2 rounded border text-xs">
        <input name="shortfall_note" placeholder="Shortfall note (optional)" class="h-9 px-2 rounded border text-xs w-44">
        <button class="px-4 h-9 bg-blue-600 text-white font-bold text-xs rounded-lg">Confirm Receipt</button>
      </form>
      {% endif %}
    </div>
    {% endfor %}
  </div>
  {% else %}<div class="bg-white rounded-2xl border p-8 text-center text-slate-400">No requisitions yet.</div>{% endfor %}
</div>
{% endblock %}""",

"store_lpos.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3">
  <div><h2 class="text-2xl font-black">Purchase Requisitions, LPOs &amp; GRN</h2>
    <p class="text-sm text-slate-500">Maker-Checker workflow: Storekeeper drafts &rarr; another Owner/In-charge approves LPO &rarr; Store records GRN on delivery.</p></div>
  <a href="/store" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold">&larr; Store Hub</a>
</div>

<form method="POST" action="/store/lpos/new" class="bg-white rounded-2xl shadow border p-5 mb-6 space-y-3">
  <h3 class="font-black">Draft Purchase Requisition (LPO)</h3>
  <div class="grid md:grid-cols-5 gap-3">
    <div class="md:col-span-2"><label class="block text-xs font-bold mb-1">Supplier Name*</label>
      <input name="supplier_name" required placeholder="e.g. MEDS / KEMSA / Cosmos" class="w-full h-11 px-3 rounded-xl border"></div>
    <div class="md:col-span-2"><label class="block text-xs font-bold mb-1">Store Item*</label>
      <select name="item_id" class="w-full h-11 px-2 rounded-xl border">{% for i in items %}<option value="{{ i.id }}">{{ i.name }} ({{ i.unit }})</option>{% endfor %}</select></div>
    <div><label class="block text-xs font-bold mb-1">Date</label>
      <input type="date" name="transaction_date" value="{{ today }}" class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Qty Ordered*</label>
      <input type="number" name="qty_ordered" min="1" required class="w-full h-11 px-3 rounded-xl border"></div>
    <div><label class="block text-xs font-bold mb-1">Unit Cost ({{ fac.currency_code }})*</label>
      <input type="number" step="0.01" min="0" name="unit_cost" required class="w-full h-11 px-3 rounded-xl border"></div>
    <div class="md:col-span-2"><label class="block text-xs font-bold mb-1">Note</label>
      <input name="note" placeholder="Justification / tender note" class="w-full h-11 px-3 rounded-xl border"></div>
    <div class="flex items-end"><button class="w-full h-11 bg-slate-800 hover:bg-black text-white font-bold rounded-xl">Submit Draft</button></div>
  </div>
</form>

<div class="space-y-4">
  {% for p in lpos %}
  <div class="bg-white rounded-2xl shadow border p-5">
    <div class="flex flex-wrap justify-between items-center gap-2 border-b pb-3 mb-3">
      <div>
        <span class="font-mono text-xs font-bold bg-slate-100 px-2.5 py-1 rounded">{{ p.lpo_no or ('DRAFT #' ~ p.id) }}</span>
        <b class="ml-2">{{ p.supplier_name }}</b>
        <span class="text-xs text-slate-500 ml-2">{{ p.transaction_date }} &middot; Total {{ fac.currency_code }} {{ p.total_cost | money }} &middot; By {{ p.req_by_name or '-' }}</span>
      </div>
      <div class="flex items-center gap-2">
        {% if p.lpo_no %}<a href="/store/lpos/{{ p.id }}/print" class="px-3 py-1 bg-slate-100 rounded-lg text-xs font-bold">Print LPO</a>{% endif %}
        <span class="text-xs font-bold uppercase px-2.5 py-1 rounded-full
          {% if p.status == 'received' %}bg-emerald-100 text-emerald-800
          {% elif p.status == 'approved' %}bg-blue-100 text-blue-800
          {% elif p.status == 'rejected' %}bg-red-100 text-red-700
          {% else %}bg-amber-100 text-amber-800{% endif %}">{{ p.status }}</span>
      </div>
    </div>
    {% for l in lines[p.id] %}
    <div class="text-sm mb-2"><b>{{ l.item_name }}</b>: Ordered {{ l.qty_ordered }} {{ l.unit }} @ {{ fac.currency_code }} {{ l.unit_cost | money }}
      {% if p.status == 'received' %} &middot; Received <b>{{ l.qty_received }}</b> (DN: {{ p.delivery_note_no }}){% endif %}</div>
    {% if p.status == 'pending_approval' and can_approve %}
      <div class="flex flex-wrap gap-2 items-center mt-2">
        {% if p.requested_by != user.id %}
        <form method="POST" action="/store/lpos/{{ p.id }}/approve"><button class="px-4 h-10 bg-emerald-600 text-white font-bold text-xs rounded-lg">Approve &amp; Issue LPO</button></form>
        {% else %}<span class="text-xs text-amber-700 font-semibold">Maker-Checker: awaiting approval by another Owner/In-charge</span>{% endif %}
        <form method="POST" action="/store/lpos/{{ p.id }}/reject"><button class="px-3 h-10 bg-red-100 text-red-700 font-bold text-xs rounded-lg">Reject</button></form>
      </div>
    {% elif p.status == 'approved' %}
      <form method="POST" action="/store/lpos/{{ p.id }}/receive" class="bg-slate-50 border rounded-xl p-3 mt-2 grid md:grid-cols-6 gap-2 items-end text-xs">
        <div><label class="block font-bold mb-1">Delivery Note*</label><input name="delivery_note_no" required placeholder="DN No." class="w-full h-9 px-2 rounded border bg-white"></div>
        <div><label class="block font-bold mb-1">Qty Recv*</label><input type="number" name="qty_received" min="1" value="{{ l.qty_ordered }}" required class="w-full h-9 px-2 rounded border bg-white"></div>
        <div><label class="block font-bold mb-1">Unit Cost*</label><input type="number" step="0.01" min="0" name="unit_cost" value="{{ l.unit_cost }}" required class="w-full h-9 px-2 rounded border bg-white"></div>
        <div><label class="block font-bold mb-1">Batch / Expiry</label><div class="flex gap-1"><input name="batch_no" placeholder="Batch" class="w-1/2 h-9 px-1 rounded border bg-white"><input type="date" name="expiry_date" class="w-1/2 h-9 px-1 rounded border bg-white"></div></div>
        <div><label class="block font-bold mb-1">Tx Date{% if l.drug_id %} / Sell{% endif %}</label><div class="flex gap-1"><input type="date" name="transaction_date" value="{{ today }}" class="w-full h-9 px-1 rounded border bg-white">{% if l.drug_id %}<input type="number" step="0.5" min="0" name="selling_price" placeholder="Sell" class="w-16 h-9 px-1 rounded border bg-white">{% endif %}</div></div>
        <button class="h-9 bg-blue-600 text-white font-bold rounded-lg">Record GRN</button>
      </form>
    {% endif %}
    {% endfor %}
  </div>
  {% else %}<div class="bg-white rounded-2xl border p-8 text-center text-slate-400">No purchase orders yet.</div>{% endfor %}
</div>
{% endblock %}""",

"lpo_print.html": """{% extends "base.html" %}{% block content %}
<div class="mb-4 flex justify-between print:hidden">
  <a href="/store/lpos" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold">&larr; Back to LPOs</a>
  <button type="button" onclick="window.print()" class="px-5 py-2 bg-emerald-600 text-white font-bold rounded-xl text-sm">Print LPO</button>
</div>
<div class="bg-white rounded-2xl border p-8 max-w-3xl mx-auto">
  <div class="flex justify-between items-start border-b pb-4 mb-4">
    <div><h1 class="text-2xl font-black">{{ fac.facility_name }}</h1>
      <p class="text-xs text-slate-500">{{ fac.facility_address or '' }} {% if fac.facility_phone %}&middot; {{ fac.facility_phone }}{% endif %}</p></div>
    <div class="text-right"><div class="text-xs uppercase text-slate-500">Local Purchase Order</div>
      <div class="text-xl font-black font-mono">{{ lpo.lpo_no or ('DRAFT-' ~ lpo.id) }}</div></div>
  </div>
  <div class="grid grid-cols-2 gap-4 text-sm mb-6">
    <div><b>Supplier:</b> {{ lpo.supplier_name }}</div>
    <div class="text-right"><b>Order Date:</b> {{ lpo.transaction_date }}</div>
    <div><b>Requested by:</b> {{ lpo.req_by_name or '-' }}</div>
    <div class="text-right"><b>Approved by:</b> {{ lpo.app_by_name or 'Pending' }}</div>
  </div>
  <table class="w-full text-sm border mb-6"><thead><tr class="bg-slate-100 text-left text-xs uppercase"><th class="p-2 border">Item</th><th class="p-2 border">Unit</th><th class="p-2 border">Qty</th><th class="p-2 border">Unit Cost</th><th class="p-2 border">Total</th></tr></thead><tbody>
    {% for l in lines %}<tr><td class="p-2 border">{{ l.item_name }}</td><td class="p-2 border">{{ l.unit }}</td><td class="p-2 border">{{ l.qty_ordered }}</td><td class="p-2 border">{{ l.unit_cost | money }}</td><td class="p-2 border font-bold">{{ (l.qty_ordered * l.unit_cost) | money }}</td></tr>{% endfor %}
  </tbody></table>
  <div class="text-right text-lg font-black mb-8">Grand Total: {{ fac.currency_code }} {{ lpo.total_cost | money }}</div>
  {% if lpo.note %}<p class="text-xs text-slate-600 mb-6"><b>Notes:</b> {{ lpo.note }}</p>{% endif %}
  <div class="grid grid-cols-2 gap-8 pt-8 border-t text-xs text-slate-500">
    <div>Prepared by: _______________________</div>
    <div class="text-right">Authorized Signature &amp; Stamp: _______________________</div>
  </div>
</div>
{% endblock %}""",

"store_equipment.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3">
  <div><h2 class="text-2xl font-black">Equipment &amp; Fixed Asset Register</h2>
    <p class="text-sm text-slate-500">Active equipment valuation: <b>{{ fac.currency_code }} {{ total_val | money }}</b></p></div>
  <a href="/store" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold">&larr; Store Hub</a>
</div>

<form method="POST" action="/store/equipment/add" class="bg-white rounded-2xl shadow border p-5 mb-6 space-y-3">
  <h3 class="font-black">Register Equipment</h3>
  <div class="grid md:grid-cols-4 gap-3">
    <input name="asset_tag" required placeholder="Asset Tag (e.g. EQ-001)*" class="h-11 px-3 rounded-xl border font-mono">
    <input name="name" required placeholder="Equipment Name*" class="md:col-span-2 h-11 px-3 rounded-xl border">
    <input name="category" value="Medical" placeholder="Category" class="h-11 px-3 rounded-xl border">
    <input name="location" placeholder="Location (Lab, Triage, OPD)" class="h-11 px-3 rounded-xl border">
    <input name="serial_no" placeholder="Serial No." class="h-11 px-3 rounded-xl border font-mono">
    <select name="source" class="h-11 px-2 rounded-xl border">{% for k, lbl in sources %}<option value="{{ k }}">{{ lbl }}</option>{% endfor %}</select>
    <input type="number" step="0.01" min="0" name="unit_cost" value="0" placeholder="Cost / Valuation" class="h-11 px-3 rounded-xl border">
    <input type="date" name="acquired_date" value="{{ today }}" class="h-11 px-3 rounded-xl border">
    <select name="condition" class="h-11 px-2 rounded-xl border">{% for k, lbl in conditions %}<option value="{{ k }}">{{ lbl }}</option>{% endfor %}</select>
    <input name="note" placeholder="Note" class="md:col-span-2 h-11 px-3 rounded-xl border">
  </div>
  <button class="px-6 h-11 bg-emerald-600 text-white font-bold rounded-xl">Register Asset</button>
</form>

<div class="bg-white rounded-2xl shadow border overflow-x-auto">
  <table class="w-full text-sm"><thead><tr class="text-left text-xs uppercase text-slate-500 border-b"><th class="p-3">Tag</th><th>Name</th><th>Location</th><th>Source / Date</th><th>Value</th><th>Condition</th></tr></thead><tbody>
    {% for r in rows %}
    <tr class="border-b last:border-0">
      <td class="p-3 font-mono font-bold">{{ r.asset_tag }}</td>
      <td><b>{{ r.name }}</b><div class="text-xs text-slate-400">{{ r.serial_no or '' }} {{ r.category or '' }}</div></td>
      <td>{{ r.location or '-' }}</td>
      <td class="text-xs">{{ r.source }} &middot; {{ r.acquired_date }}</td>
      <td>{{ fac.currency_code }} {{ r.unit_cost | money }}</td>
      <td class="p-2">
        <form method="POST" action="/store/equipment/{{ r.id }}/condition" class="flex gap-1">
          <select name="condition" class="h-8 px-2 rounded border text-xs">{% for k, lbl in conditions %}<option value="{{ k }}" {% if r.condition == k %}selected{% endif %}>{{ lbl }}</option>{% endfor %}</select>
          <button class="px-2 h-8 bg-slate-800 text-white text-xs rounded">Save</button>
        </form>
      </td>
    </tr>
    {% else %}<tr><td colspan="6" class="p-6 text-center text-slate-400">No equipment registered yet.</td></tr>{% endfor %}
  </tbody></table>
</div>
{% endblock %}""",

"store_ledger.html": """{% extends "base.html" %}{% block content %}
<div class="mb-5 flex flex-wrap justify-between items-center gap-3">
  <div><h2 class="text-2xl font-black">Store Valuation &amp; Movement Ledger</h2>
    <p class="text-sm text-slate-500">Filter purchases, priced donations, and May backdated entries by transaction date.</p></div>
  <div class="flex gap-2 print:hidden">
    <a href="/store" class="px-4 py-2 bg-white border rounded-xl text-sm font-bold">&larr; Store Hub</a>
    <button type="button" onclick="window.print()" class="px-4 py-2 bg-emerald-600 text-white rounded-xl text-sm font-bold">Print</button>
  </div>
</div>

<form method="GET" class="bg-white rounded-2xl border p-4 mb-6 flex flex-wrap gap-3 items-end print:hidden">
  <div><label class="block text-xs font-bold mb-1">From Date</label><input type="date" name="from_date" value="{{ from_date }}" class="h-10 px-3 rounded-lg border"></div>
  <div><label class="block text-xs font-bold mb-1">To Date</label><input type="date" name="to_date" value="{{ to_date }}" class="h-10 px-3 rounded-lg border"></div>
  <div><label class="block text-xs font-bold mb-1">Category</label><select name="category" class="h-10 px-2 rounded-lg border"><option value="">All</option>{% for k, lbl in categories %}<option value="{{ k }}" {% if category == k %}selected{% endif %}>{{ lbl }}</option>{% endfor %}</select></div>
  <div><label class="block text-xs font-bold mb-1">Source</label><select name="source" class="h-10 px-2 rounded-lg border"><option value="">All</option>{% for k, lbl in sources %}<option value="{{ k }}" {% if source == k %}selected{% endif %}>{{ lbl }}</option>{% endfor %}</select></div>
  <button class="px-5 h-10 bg-slate-800 text-white font-bold rounded-lg">Filter</button>
</form>

<div class="grid grid-cols-2 lg:grid-cols-4 gap-4 mb-6">
  <div class="bg-white rounded-2xl border p-4"><p class="text-xs uppercase text-slate-500">Purchased ({{ from_date }}..{{ to_date }})</p><p class="text-xl font-black text-emerald-700">{{ fac.currency_code }} {{ totals.purchased | money }}</p></div>
  <div class="bg-white rounded-2xl border p-4"><p class="text-xs uppercase text-slate-500">Donated Value</p><p class="text-xl font-black text-purple-700">{{ fac.currency_code }} {{ totals.donated | money }}</p></div>
  <div class="bg-white rounded-2xl border p-4"><p class="text-xs uppercase text-slate-500">Opening Balance Value</p><p class="text-xl font-black text-blue-700">{{ fac.currency_code }} {{ totals.opening | money }}</p></div>
  <div class="bg-white rounded-2xl border p-4"><p class="text-xs uppercase text-slate-500">Total Received Value</p><p class="text-xl font-black">{{ fac.currency_code }} {{ totals.grand | money }}</p></div>
</div>

<div class="bg-white rounded-2xl border p-5 mb-6 overflow-x-auto">
  <h3 class="font-black mb-3">Receipts &amp; Priced Donations</h3>
  <table class="w-full text-xs"><thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-2">Tx Date</th><th>Item</th><th>Source</th><th>Supplier / Donor</th><th>Qty Recv</th><th>Left</th><th>Unit Cost</th><th>Total Value</th><th>Logged At</th></tr></thead><tbody>
    {% for b in batches %}
    <tr class="border-b last:border-0">
      <td class="p-2 font-mono font-bold">{{ b.transaction_date }}</td>
      <td><b>{{ b.item_name }}</b> ({{ b.category }})</td>
      <td>{{ b.source }}</td>
      <td>{{ b.donor_or_supplier or '-' }}</td>
      <td>{{ b.qty_received }} {{ b.unit }}</td>
      <td>{{ b.qty_remaining }}</td>
      <td>{{ b.unit_cost | money }}</td>
      <td class="font-bold">{{ b.total_value | money }}</td>
      <td class="text-slate-400">{{ b.created_at }}</td>
    </tr>
    {% else %}<tr><td colspan="9" class="p-4 text-center text-slate-400">No batches in selected range.</td></tr>{% endfor %}
  </tbody></table>
</div>

<div class="bg-white rounded-2xl border p-5 overflow-x-auto">
  <h3 class="font-black mb-3">Stock Movements (Chronological)</h3>
  <table class="w-full text-xs"><thead><tr class="text-left uppercase text-slate-500 border-b"><th class="p-2">Tx Date</th><th>Item</th><th>Reason</th><th>Change</th><th>Note</th><th>By</th></tr></thead><tbody>
    {% for mv in movements %}
    <tr class="border-b last:border-0">
      <td class="p-2 font-mono">{{ mv.transaction_date }}</td>
      <td>{{ mv.item_name }}</td>
      <td>{{ mv.reason }}</td>
      <td class="font-bold {% if mv.change_units < 0 %}text-red-600{% else %}text-emerald-700{% endif %}">{{ mv.change_units }} {{ mv.unit }}</td>
      <td>{{ mv.note or '' }}</td>
      <td>{{ mv.who or '' }}</td>
    </tr>
    {% else %}<tr><td colspan="6" class="p-4 text-center text-slate-400">No movements in range.</td></tr>{% endfor %}
  </tbody></table>
</div>
{% endblock %}""",
}

if "money" not in m.env.filters:
    m.env.filters["money"] = s2.money

m.NAV.extend([
    ("storekeeper", "/store", "Main Store"),
    ("owner", "/store", "Main Store"),
    ("storekeeper", "/store/requisitions", "Requisitions"),
    ("owner", "/store/requisitions", "Requisitions"),
    ("pharmacy", "/store/requisitions", "Store requests"),
    ("lab", "/store/requisitions", "Store requests"),
    ("nurse", "/store/requisitions", "Store requests"),
    ("doctor", "/store/requisitions", "Store requests"),
    ("storekeeper", "/store/lpos", "Purchase orders (LPO)"),
    ("owner", "/store/lpos", "Purchase orders (LPO)"),
    ("storekeeper", "/store/equipment", "Equipment"),
    ("owner", "/store/equipment", "Equipment"),
    ("storekeeper", "/store/ledger", "Store ledger"),
    ("owner", "/store/ledger", "Store ledger"),
])
