"""
Kenya DHA (AfyaConnect) Sandbox / HIE Sync, Online/Offline Connectivity Probe,
Kenya Core FHIR R4 Bundle Mapper, and Store-and-Forward Outbox Engine.
"""
import hashlib
import hmac
import ipaddress
import json
import os
import socket
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import core_db as cdb

_PROBE_CACHE: Dict[str, Any] = {"ts": 0.0, "online": False, "detail": "Not checked", "env": "offline"}
_WIFI_CACHE: Dict[str, Any] = {"ts": 0.0, "online": False, "detail": "Not checked"}
_TOKEN_CACHE: Dict[str, Any] = {"token": "", "expires_at": 0.0}


def validate_outbound_url(url: str, allow_lan: bool = False) -> Tuple[bool, str]:
    """Validate outbound HTTP(S) URLs and block cloud metadata / dangerous targets."""
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        return False, "Invalid URL."
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False, "URL must start with http:// or https:// and include a host."
    host = parsed.hostname.lower()
    if host in ("metadata.google.internal", "169.254.169.254"):
        return False, "Blocked metadata host."
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local or ip.is_multicast:
            return False, "Blocked link-local or multicast IP."
        if not allow_lan and (ip.is_private or ip.is_loopback):
            return False, "Public HTTPS host required."
    except ValueError:
        if not allow_lan and host in ("localhost",):
            return False, "Localhost blocked for external HIE endpoints."
    return True, ""


def outbox_stats(con: sqlite3.Connection) -> Dict[str, int]:
    rows = con.execute("SELECT status, COUNT(*) AS n FROM sync_outbox GROUP BY status").fetchall()
    counts = {r["status"]: r["n"] for r in rows}
    return {
        "pending": counts.get("pending", 0),
        "failed": counts.get("failed", 0),
        "sent": counts.get("sent", 0) + counts.get("acknowledged", 0),
        "queued_total": counts.get("pending", 0) + counts.get("failed", 0),
    }


def _check_wifi_connectivity(force: bool = False) -> Tuple[bool, str]:
    """Check whether clinic Wi-Fi / internet is reachable (independent of DHA HIE config)."""
    if os.environ.get("HMS_WIFI_CHECK_DISABLE", "") == "1":
        return False, "Internet check disabled"
    now = time.time()
    if not force and _WIFI_CACHE["ts"] > 0 and (now - _WIFI_CACHE["ts"]) < 20:
        return bool(_WIFI_CACHE["online"]), str(_WIFI_CACHE["detail"])

    targets: List[Tuple[str, int]] = []
    override = os.environ.get("HMS_WIFI_CHECK_HOST", "").strip()
    if override and ":" in override:
        h, p_s = override.rsplit(":", 1)
        try:
            targets.append((h.strip(), int(p_s)))
        except ValueError:
            pass
    if not targets:
        targets = [("1.1.1.1", 53), ("8.8.8.8", 53)]

    online = False
    detail = "No Wi-Fi / internet connection"
    for host, port in targets:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                online = True
                detail = f"Wi-Fi / Internet reachable ({host})"
                break
        except OSError:
            continue
    _WIFI_CACHE.update({"ts": now, "online": online, "detail": detail})
    return online, detail


def check_connectivity(con: sqlite3.Connection, force: bool = False) -> Dict[str, Any]:
    """Server-side reachability check (cached) for both Clinic Wi-Fi and DHA HIE availability."""
    fac = cdb.get_facility_settings(con)
    env = fac.get("dha_env", "offline")
    base_url = (fac.get("dha_base_url") or "https://api-uat.dha.go.ke").strip()
    stats = outbox_stats(con)
    wifi_online, wifi_detail = _check_wifi_connectivity(force=force)
    wifi_label = "Wi-Fi Online" if wifi_online else "Wi-Fi Offline"

    if env == "offline":
        return {
            "env": "offline",
            "online": False,
            "label": "DHA Offline (Local Only)",
            "detail": "Configured for local-only DHA mode.",
            "wifi_online": wifi_online,
            "wifi_label": wifi_label,
            "wifi_detail": wifi_detail,
            **stats,
        }

    now = time.time()
    if not force and _PROBE_CACHE["env"] == env and (now - _PROBE_CACHE["ts"]) < 30:
        online = _PROBE_CACHE["online"]
        detail = _PROBE_CACHE["detail"]
    else:
        online = False
        detail = "Unreachable"
        ok, err = validate_outbound_url(base_url, allow_lan=False)
        if not ok:
            detail = err
        else:
            try:
                parsed = urllib.parse.urlparse(base_url)
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
                with socket.create_connection((parsed.hostname, port), timeout=2.5):
                    online = True
                    detail = f"Connected to {parsed.hostname}"
            except OSError as exc:
                detail = f"DHA HIE unreachable ({exc.__class__.__name__})"
        _PROBE_CACHE.update({"ts": now, "online": online, "detail": detail, "env": env})

    env_label = "DHA Sandbox" if env == "sandbox" else "DHA Prod"
    label = f"{env_label} Online" if online else f"{env_label} Queued"
    return {
        "env": env,
        "online": online,
        "label": label,
        "detail": detail,
        "wifi_online": wifi_online,
        "wifi_label": wifi_label,
        "wifi_detail": wifi_detail,
        **stats,
    }


# ------------------------------------------------------------------ Kenya Core FHIR R4 Mapper
def build_fhir_bundle(con: sqlite3.Connection, visit_id: int) -> Dict[str, Any]:
    """Build a Kenya Core FHIR R4 Collection Bundle for a visit (Patient, Coverage, Encounter, Vitals, Conditions, Rx, Labs, Claim)."""
    fac = cdb.get_facility_settings(con)
    v = con.execute(
        """SELECT v.*, p.opd_no, p.card_no, p.full_name, p.dob, p.age_years, p.sex, p.phone,
                  p.id_number, p.sha_number, p.nupi, p.village_landmark, p.county_subcounty, p.hie_consent
           FROM visits v JOIN patients p ON p.id = v.patient_id WHERE v.id=?""",
        (visit_id,),
    ).fetchone()
    if not v:
        raise ValueError("Visit not found.")
    pii = cdb.read_patient_pii(v)
    mfl = fac.get("mfl_code") or "UNASSIGNED"
    org_id = f"org-{mfl}"
    pat_id = f"pat-{v['patient_id']}"
    enc_id = f"enc-{visit_id}"

    entries: List[Dict[str, Any]] = []

    # 1. Organization (Facility)
    entries.append({
        "fullUrl": f"urn:uuid:{org_id}",
        "resource": {
            "resourceType": "Organization",
            "id": org_id,
            "identifier": [
                {"system": "https://kmhfl.health.go.ke/mfl", "value": mfl},
                *([{"system": "https://sha.go.ke/provider", "value": fac["sha_provider_code"]}] if fac.get("sha_provider_code") else []),
            ],
            "name": fac.get("facility_name", "Health Facility"),
        },
    })

    # 2. Patient (Kenya Client Registry compatible identifiers)
    identifiers = [{"system": f"urn:hms:{mfl}:opd", "value": v["opd_no"] or str(v["patient_id"])}]
    if v["nupi"]:
        identifiers.append({"system": "https://cr.dha.go.ke/nupi", "value": v["nupi"]})
    if pii["id_number"] and pii["id_number"] != "[encrypted]":
        identifiers.append({"system": "https://cr.dha.go.ke/national-id", "value": pii["id_number"]})
    if pii["sha_number"] and pii["sha_number"] != "[encrypted]":
        identifiers.append({"system": "https://sha.go.ke/member", "value": pii["sha_number"]})

    name_parts = (v["full_name"] or "Unknown").strip().split()
    gender = {"M": "male", "F": "female"}.get(v["sex"], "unknown")
    pat_res: Dict[str, Any] = {
        "resourceType": "Patient",
        "id": pat_id,
        "identifier": identifiers,
        "name": [{"text": v["full_name"], "family": name_parts[-1], "given": name_parts[:-1] or [name_parts[0]]}],
        "gender": gender,
        "managingOrganization": {"reference": f"urn:uuid:{org_id}"},
    }
    if v["dob"]:
        pat_res["birthDate"] = v["dob"]
    if v["phone"]:
        pat_res["telecom"] = [{"system": "phone", "value": v["phone"]}]
    if v["county_subcounty"] or v["village_landmark"]:
        pat_res["address"] = [{"text": ", ".join(x for x in (v["village_landmark"], v["county_subcounty"]) if x)}]
    entries.append({"fullUrl": f"urn:uuid:{pat_id}", "resource": pat_res})

    # 3. Coverage (SHA or Cash)
    cov_id = f"cov-{visit_id}"
    entries.append({
        "fullUrl": f"urn:uuid:{cov_id}",
        "resource": {
            "resourceType": "Coverage",
            "id": cov_id,
            "status": "active",
            "type": {
                "coding": [{
                    "system": "http://terminology.hl7.org/CodeSystem/v3-ActCode",
                    "code": "PUBLICPOL" if v["payer"] == "sha" else "pay",
                    "display": "Social Health Authority (SHA)" if v["payer"] == "sha" else "Self-pay / External",
                }]
            },
            "subscriberId": pii["sha_number"] if pii["sha_number"] and pii["sha_number"] != "[encrypted]" else None,
            "beneficiary": {"reference": f"urn:uuid:{pat_id}"},
            "payor": [{"display": "Social Health Authority (SHA)" if v["payer"] == "sha" else "Patient / Cash"}],
        },
    })

    # 4. Encounter
    enc_class = {"inpatient": "IMP", "observation": "OBSENC"}.get(v["care_setting"], "AMB")
    enc_res: Dict[str, Any] = {
        "resourceType": "Encounter",
        "id": enc_id,
        "status": "finished" if v["current_station"] == "done" else "in-progress",
        "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": enc_class},
        "subject": {"reference": f"urn:uuid:{pat_id}"},
        "serviceProvider": {"reference": f"urn:uuid:{org_id}"},
        "period": {"start": (v["created_at"] or "").replace(" ", "T")},
    }
    if v["closed_at"]:
        enc_res["period"]["end"] = v["closed_at"].replace(" ", "T")
    if v["reason"]:
        enc_res["reasonCode"] = [{"text": v["reason"]}]
    adm = con.execute(
        """SELECT a.*, w.name AS ward_name, b.bed_code FROM admissions a
           JOIN wards w ON w.id = a.ward_id JOIN beds b ON b.id = a.bed_id
           WHERE a.visit_id=?""",
        (visit_id,),
    ).fetchone()
    if adm:
        enc_res["class"] = {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "IMP"}
        enc_res["location"] = [{"location": {"display": f"{adm['ward_name']} / Bed {adm['bed_code']}"}}]
        if adm["discharge_outcome"]:
            enc_res["hospitalization"] = {"dischargeDisposition": {"text": adm["discharge_outcome"]}}
    entries.append({"fullUrl": f"urn:uuid:{enc_id}", "resource": enc_res})

    # 5. Vitals Observations (LOINC)
    vit = con.execute("SELECT * FROM vitals WHERE visit_id=? ORDER BY id DESC LIMIT 1", (visit_id,)).fetchone()
    if vit:
        loinc_vitals = [
            ("29463-7", "Body weight", vit["weight_kg"], "kg"),
            ("8302-2", "Body height", vit["height_cm"], "cm"),
            ("39156-5", "Body mass index (BMI)", vit["bmi"], "kg/m2"),
            ("8310-5", "Body temperature", vit["temp_c"], "Cel"),
            ("8867-4", "Heart rate", vit["pulse"], "/min"),
        ]
        for code, disp, val, unit in loinc_vitals:
            if val is not None:
                entries.append({
                    "fullUrl": f"urn:uuid:obs-{visit_id}-{code}",
                    "resource": {
                        "resourceType": "Observation",
                        "status": "final",
                        "category": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/observation-category", "code": "vital-signs"}]}],
                        "code": {"coding": [{"system": "http://loinc.org", "code": code, "display": disp}]},
                        "subject": {"reference": f"urn:uuid:{pat_id}"},
                        "encounter": {"reference": f"urn:uuid:{enc_id}"},
                        "valueQuantity": {"value": val, "unit": unit},
                    },
                })
        if vit["bp_sys"] is not None and vit["bp_dia"] is not None:
            entries.append({
                "fullUrl": f"urn:uuid:obs-{visit_id}-85354-9",
                "resource": {
                    "resourceType": "Observation",
                    "status": "final",
                    "category": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/observation-category", "code": "vital-signs"}]}],
                    "code": {"coding": [{"system": "http://loinc.org", "code": "85354-9", "display": "Blood pressure panel"}]},
                    "subject": {"reference": f"urn:uuid:{pat_id}"},
                    "encounter": {"reference": f"urn:uuid:{enc_id}"},
                    "component": [
                        {"code": {"coding": [{"system": "http://loinc.org", "code": "8480-6", "display": "Systolic BP"}]},
                         "valueQuantity": {"value": vit["bp_sys"], "unit": "mmHg"}},
                        {"code": {"coding": [{"system": "http://loinc.org", "code": "8462-4", "display": "Diastolic BP"}]},
                         "valueQuantity": {"value": vit["bp_dia"], "unit": "mmHg"}},
                    ],
                },
            })

    # 6. Conditions (Primary ICD-11 + ICD-10)
    cons = con.execute("SELECT * FROM consultations WHERE visit_id=? ORDER BY id DESC LIMIT 1", (visit_id,)).fetchone()
    dx_rows = []
    if cons:
        dx_rows = con.execute(
            """SELECT d.* FROM consultation_diagnoses cd JOIN diagnoses d ON d.id = cd.diagnosis_id
               WHERE cd.consultation_id=?""",
            (cons["id"],),
        ).fetchall()
        for d in dx_rows:
            codings = []
            if d["icd11_code"]:
                codings.append({"system": "http://id.who.int/icd/release/11/mms", "code": d["icd11_code"], "display": d["name"]})
            i10 = d["icd10_code"] or d["code"]
            if i10:
                codings.append({"system": "http://hl7.org/fhir/sid/icd-10", "code": i10, "display": d["name"]})
            entries.append({
                "fullUrl": f"urn:uuid:cond-{visit_id}-{d['id']}",
                "resource": {
                    "resourceType": "Condition",
                    "clinicalStatus": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/condition-clinical", "code": "active"}]},
                    "code": {"coding": codings, "text": d["name"]},
                    "subject": {"reference": f"urn:uuid:{pat_id}"},
                    "encounter": {"reference": f"urn:uuid:{enc_id}"},
                },
            })

    # 7. DiagnosticReport (Lab results)
    for lr in con.execute(
        """SELECT lr.id, lt.name, lt.loinc_code, res.result_text, res.unit, res.comment, res.entered_at
           FROM lab_requests lr JOIN lab_tests lt ON lt.id = lr.test_id
           JOIN lab_results res ON res.request_id = lr.id
           WHERE lr.visit_id=? AND lr.status='done'""",
        (visit_id,),
    ).fetchall():
        code_obj: Dict[str, Any] = {"text": lr["name"]}
        if lr["loinc_code"]:
            code_obj["coding"] = [{"system": "http://loinc.org", "code": lr["loinc_code"], "display": lr["name"]}]
        entries.append({
            "fullUrl": f"urn:uuid:diag-{lr['id']}",
            "resource": {
                "resourceType": "DiagnosticReport",
                "status": "final",
                "code": code_obj,
                "subject": {"reference": f"urn:uuid:{pat_id}"},
                "encounter": {"reference": f"urn:uuid:{enc_id}"},
                "conclusion": f"{lr['result_text']} {lr['unit'] or ''}".strip(),
                "effectiveDateTime": (lr["entered_at"] or "").replace(" ", "T"),
            },
        })

    # 7b. DiagnosticReport (Radiology & Imaging)
    for ir in con.execute(
        """SELECT ir.id, st.name, st.modality, st.loinc_code, rp.findings, rp.impression, rp.critical_flag, rp.reported_at
           FROM imaging_requests ir
           JOIN imaging_studies st ON st.id = ir.study_id
           JOIN imaging_reports rp ON rp.request_id = ir.id
           WHERE ir.visit_id=? AND ir.status='reported'""",
        (visit_id,),
    ).fetchall():
        code_obj = {"text": f"{ir['name']} ({ir['modality']})"}
        if ir["loinc_code"]:
            code_obj["coding"] = [{"system": "http://loinc.org", "code": ir["loinc_code"], "display": ir["name"]}]
        crit = " [CRITICAL]" if ir["critical_flag"] else ""
        entries.append({
            "fullUrl": f"urn:uuid:img-{ir['id']}",
            "resource": {
                "resourceType": "DiagnosticReport",
                "status": "final",
                "category": [{"coding": [{"system": "http://terminology.hl7.org/CodeSystem/v2-0074", "code": "RAD", "display": "Radiology"}]}],
                "code": code_obj,
                "subject": {"reference": f"urn:uuid:{pat_id}"},
                "encounter": {"reference": f"urn:uuid:{enc_id}"},
                "conclusion": f"{ir['impression']}{crit} — {ir['findings']}".strip(),
                "effectiveDateTime": (ir["reported_at"] or "").replace(" ", "T"),
            },
        })

    # 8. MedicationRequest (Prescriptions)
    for pr in con.execute(
        """SELECT pr.*, d.name AS drug_name, d.strength, d.form FROM prescriptions pr
           JOIN drugs d ON d.id = pr.drug_id WHERE pr.visit_id=? AND pr.status != 'cancelled'""",
        (visit_id,),
    ).fetchall():
        entries.append({
            "fullUrl": f"urn:uuid:rx-{pr['id']}",
            "resource": {
                "resourceType": "MedicationRequest",
                "status": "completed" if pr["status"] in ("dispensed", "given") else "active",
                "intent": "order",
                "medicationCodeableConcept": {"text": f"{pr['drug_name']} {pr['strength'] or ''}".strip()},
                "subject": {"reference": f"urn:uuid:{pat_id}"},
                "encounter": {"reference": f"urn:uuid:{enc_id}"},
                "dosageInstruction": [{
                    "text": f"{pr['dose'] or ''} {pr['route']} {pr['frequency'] or ''} x {pr['duration_days'] or ''}d".strip(),
                }],
                "dispenseRequest": {"quantity": {"value": pr["qty"]}},
            },
        })

    # 9. SHA Claim (when SHA payer & bill exists)
    bill = con.execute("SELECT * FROM bills WHERE visit_id=?", (visit_id,)).fetchone()
    if bill and v["payer"] == "sha":
        items = con.execute("SELECT * FROM bill_items WHERE bill_id=?", (bill["id"],)).fetchall()
        entries.append({
            "fullUrl": f"urn:uuid:claim-{bill['id']}",
            "resource": {
                "resourceType": "Claim",
                "status": "active",
                "type": {"coding": [{"system": "http://terminology.hl7.org/CodeSystem/claim-type", "code": "institutional" if enc_class == "IMP" else "professional"}]},
                "use": "claim",
                "patient": {"reference": f"urn:uuid:{pat_id}"},
                "created": (bill["created_at"] or "").replace(" ", "T"),
                "provider": {"reference": f"urn:uuid:{org_id}"},
                "priority": {"coding": [{"code": "normal"}]},
                "insurance": [{"sequence": 1, "focal": True, "coverage": {"reference": f"urn:uuid:{cov_id}"},
                               **({"preAuthRef": [v["sha_preauth_code"]]} if v["sha_preauth_code"] else {})}],
                "diagnosis": [
                    {
                        "sequence": idx + 1,
                        "diagnosisCodeableConcept": {
                            "coding": [{"system": "http://id.who.int/icd/release/11/mms",
                                        "code": d["icd11_code"] or d["icd10_code"] or d["code"] or "UNK",
                                        "display": d["name"]}]
                        },
                    }
                    for idx, d in enumerate(dx_rows)
                ],
                "item": [
                    {
                        "sequence": idx + 1,
                        "productOrService": {"text": it["description"]},
                        "quantity": {"value": it["qty"]},
                        "unitPrice": {"value": it["unit_price"], "currency": fac.get("currency_code", "KES")},
                        "net": {"value": it["amount"], "currency": fac.get("currency_code", "KES")},
                    }
                    for idx, it in enumerate(items)
                ],
                "total": {"value": bill["total"], "currency": fac.get("currency_code", "KES")},
            },
        })

    return {
        "resourceType": "Bundle",
        "id": f"hms-visit-{visit_id}",
        "meta": {
            "lastUpdated": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "profile": ["https://fhir.dha.go.ke/StructureDefinition/kenya-core-bundle"],
        },
        "type": "collection",
        "entry": entries,
    }


# ------------------------------------------------------------------ Store-and-Forward Outbox
def enqueue_outbox(
    con: sqlite3.Connection,
    target: str,
    entity_type: str,
    entity_id: Optional[int],
    payload: Dict[str, Any],
    fhir_resource_type: Optional[str] = None,
    idempotency_key: Optional[str] = None,
) -> Optional[int]:
    key = idempotency_key or f"{target}:{entity_type}:{entity_id}:{int(time.time())}"
    cur = con.execute(
        f"""INSERT OR IGNORE INTO sync_outbox(target, entity_type, entity_id, fhir_resource_type, idempotency_key,
            payload_json, status, created_at) VALUES (?,?,?,?,?,?,'pending',{cdb.NOW})""",
        (target, entity_type, entity_id, fhir_resource_type, key, json.dumps(payload)),
    )
    return cur.lastrowid if cur.rowcount else None


def _get_dha_token() -> Tuple[Optional[str], str]:
    now = time.time()
    if _TOKEN_CACHE["token"] and now < _TOKEN_CACHE["expires_at"] - 30:
        return _TOKEN_CACHE["token"], ""
    cid = os.environ.get("HMS_DHA_CLIENT_ID", "").strip()
    csec = os.environ.get("HMS_DHA_CLIENT_SECRET", "").strip()
    token_url = os.environ.get("HMS_DHA_TOKEN_URL", "https://api-uat.dha.go.ke/oauth/token").strip()
    if not cid or not csec:
        return None, "HMS_DHA_CLIENT_ID / HMS_DHA_CLIENT_SECRET not configured in environment."
    ok, err = validate_outbound_url(token_url, allow_lan=False)
    if not ok:
        return None, f"Token URL invalid: {err}"
    data = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": cid, "client_secret": csec}).encode("utf-8")
    req = urllib.request.Request(token_url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            tok = body.get("access_token")
            if not tok:
                return None, "OAuth response missing access_token."
            _TOKEN_CACHE["token"] = tok
            _TOKEN_CACHE["expires_at"] = now + int(body.get("expires_in", 300))
            return tok, ""
    except Exception as exc:
        return None, f"AfyaConnect OAuth error: {exc}"


def _post_json(url: str, payload_bytes: bytes, headers: Dict[str, str]) -> Tuple[bool, str]:
    req = urllib.request.Request(url, data=payload_bytes, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if 200 <= resp.status < 300:
                return True, f"HTTP {resp.status}"
            return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}: {exc.reason}"
    except Exception as exc:
        return False, str(exc)[:200]


def run_outbox_sync(con: sqlite3.Connection, limit: int = 25) -> Dict[str, int]:
    """Dispatch pending outbox items to DHA AfyaConnect (if online) and external webhooks."""
    fac = cdb.get_facility_settings(con)
    dha_env = fac.get("dha_env", "offline")
    base_url = (fac.get("dha_base_url") or "https://api-uat.dha.go.ke").rstrip("/")

    rows = con.execute(
        f"""SELECT * FROM sync_outbox
            WHERE status IN ('pending','failed')
              AND (next_retry_at IS NULL OR next_retry_at <= {cdb.NOW})
            ORDER BY id LIMIT ?""",
        (limit,),
    ).fetchall()

    sent = 0
    failed = 0
    skipped = 0

    for r in rows:
        target = r["target"]
        if target == "dha_hie":
            if dha_env == "offline":
                skipped += 1
                continue
            ok_url, err_url = validate_outbound_url(base_url, allow_lan=False)
            if not ok_url:
                _mark_retry(con, r["id"], r["attempts"], err_url)
                failed += 1
                continue
            tok, err_tok = _get_dha_token()
            if not tok:
                _mark_retry(con, r["id"], r["attempts"], err_tok)
                failed += 1
                continue
            endpoint = f"{base_url}/fhir/r4/Bundle"
            ok, msg = _post_json(
                endpoint,
                r["payload_json"].encode("utf-8"),
                {
                    "Content-Type": "application/fhir+json",
                    "Authorization": f"Bearer {tok}",
                    "X-Idempotency-Key": r["idempotency_key"] or str(r["id"]),
                },
            )
            if ok:
                con.execute(f"UPDATE sync_outbox SET status='sent', attempts=attempts+1, last_error=NULL, sent_at={cdb.NOW} WHERE id=?", (r["id"],))
                sent += 1
            else:
                _mark_retry(con, r["id"], r["attempts"], msg)
                failed += 1

        elif target == "external_webhook":
            clients = con.execute("SELECT webhook_url, webhook_secret FROM api_clients WHERE active=1 AND webhook_url IS NOT NULL AND webhook_url != ''").fetchall()
            if not clients:
                skipped += 1
                continue
            all_ok = True
            last_msg = ""
            payload_bytes = r["payload_json"].encode("utf-8")
            for cl in clients:
                ok_url, err_url = validate_outbound_url(cl["webhook_url"], allow_lan=True)
                if not ok_url:
                    all_ok = False
                    last_msg = err_url
                    continue
                sig = hmac.new((cl["webhook_secret"] or "").encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
                ok, msg = _post_json(
                    cl["webhook_url"],
                    payload_bytes,
                    {"Content-Type": "application/json", "X-HMS-Signature": sig, "X-Idempotency-Key": r["idempotency_key"] or str(r["id"])},
                )
                if not ok:
                    all_ok = False
                    last_msg = msg
            if all_ok:
                con.execute(f"UPDATE sync_outbox SET status='sent', attempts=attempts+1, last_error=NULL, sent_at={cdb.NOW} WHERE id=?", (r["id"],))
                sent += 1
            else:
                _mark_retry(con, r["id"], r["attempts"], last_msg)
                failed += 1

        elif target == "kra_etims":
            if fac.get("etims_enabled") != "1" or not (fac.get("etims_api_url") or "").strip():
                skipped += 1
                continue
            etims_url = fac.get("etims_api_url", "").strip()
            ok_url, err_url = validate_outbound_url(etims_url, allow_lan=True)
            if not ok_url:
                _mark_retry(con, r["id"], r["attempts"], err_url)
                failed += 1
                continue
            ok, msg = _post_json(
                etims_url,
                r["payload_json"].encode("utf-8"),
                {
                    "Content-Type": "application/json",
                    "X-Idempotency-Key": r["idempotency_key"] or str(r["id"]),
                    "X-eTIMS-TIN": fac.get("etims_pin", ""),
                    "X-eTIMS-BHF": fac.get("etims_bhf_id", "00"),
                },
            )
            if ok:
                con.execute(f"UPDATE sync_outbox SET status='sent', attempts=attempts+1, last_error=NULL, sent_at={cdb.NOW} WHERE id=?", (r["id"],))
                sent += 1
            else:
                _mark_retry(con, r["id"], r["attempts"], msg)
                failed += 1

    con.commit()
    return {"sent": sent, "failed": failed, "skipped": skipped}


def build_etims_payload(con: sqlite3.Connection, receipt_no: int) -> Dict[str, Any]:
    """Build KRA eTIMS / VSCU / OSCU tax invoice payload for an issued payment receipt."""
    fac = cdb.get_facility_settings(con)
    r = con.execute(
        """SELECT r.*, b.visit_id, b.total AS bill_total, p.opd_no, p.full_name
           FROM receipts r JOIN bills b ON b.id = r.bill_id
           JOIN visits v ON v.id = b.visit_id JOIN patients p ON p.id = v.patient_id
           WHERE r.receipt_no=?""",
        (receipt_no,),
    ).fetchone()
    if not r:
        raise ValueError("Receipt not found.")
    items = con.execute("SELECT item_type, description, qty, unit_price, amount FROM bill_items WHERE bill_id=?", (r["bill_id"],)).fetchall()
    return {
        "schema": "kra.etims.oscu.v1",
        "tin": fac.get("etims_pin") or "",
        "bhfId": fac.get("etims_bhf_id") or "00",
        "facilityName": fac.get("facility_name") or "",
        "invcNo": receipt_no,
        "rcptTyCd": "S",
        "pmtTyCd": {"cash": "01", "mpesa": "06", "cheque": "04"}.get(r["method"], "01"),
        "salesDt": (r["paid_at"] or "")[:10].replace("-", ""),
        "custNm": r["received_from"],
        "custNo": r["opd_no"],
        "currency": fac.get("currency_code") or "KES",
        "totAmt": round(float(r["amount"]), 2),
        "billTotal": round(float(r["bill_total"]), 2),
        "etimsRef": r["etims_ref"],
        "itemList": [
            {
                "itemSeq": idx,
                "itemNm": it["description"],
                "qty": float(it["qty"]),
                "prc": float(it["unit_price"]),
                "totAmt": float(it["amount"]),
                "taxTyCd": "D",  # Exempt healthcare supplies by default; configurable at VSCU
            }
            for idx, it in enumerate(items, 1)
        ],
    }


def _mark_retry(con: sqlite3.Connection, row_id: int, attempts: int, err: str) -> None:
    delay_mins = min(60, 2 ** min(attempts, 5))
    next_try = (datetime.now() + timedelta(minutes=delay_mins)).strftime("%Y-%m-%d %H:%M:%S")
    con.execute(
        "UPDATE sync_outbox SET status='failed', attempts=attempts+1, last_error=?, next_retry_at=? WHERE id=?",
        (err[:300], next_try, row_id),
    )


def test_sandbox_connection(con: sqlite3.Connection) -> Dict[str, Any]:
    """Run diagnostic check against configured DHA AfyaConnect environment."""
    conn = check_connectivity(con, force=True)
    if conn["env"] == "offline":
        return {"ok": False, "stage": "config", "message": "DHA mode is set to Offline. Switch to Sandbox in Settings to test."}
    if not conn["online"]:
        return {"ok": False, "stage": "network", "message": conn["detail"]}
    tok, err = _get_dha_token()
    if not tok:
        return {"ok": False, "stage": "oauth", "message": f"Network reachable, but OAuth failed: {err}"}
    return {"ok": True, "stage": "ready", "message": f"Authenticated with {conn['env'].upper()} AfyaConnect successfully."}


def sandbox_lookup_patient(con: sqlite3.Connection, identifier: str) -> Dict[str, Any]:
    """Query DHA Client Registry (Sandbox/Prod) by National ID or NUPI."""
    fac = cdb.get_facility_settings(con)
    if fac.get("dha_env", "offline") == "offline":
        return {"ok": False, "message": "System is in Offline mode."}
    base_url = (fac.get("dha_base_url") or "https://api-uat.dha.go.ke").rstrip("/")
    ok_url, err_url = validate_outbound_url(base_url, allow_lan=False)
    if not ok_url:
        return {"ok": False, "message": err_url}
    tok, err_tok = _get_dha_token()
    if not tok:
        return {"ok": False, "message": err_tok}
    q = urllib.parse.urlencode({"identifier": identifier.strip()})
    req = urllib.request.Request(
        f"{base_url}/fhir/r4/Patient?{q}",
        headers={"Authorization": f"Bearer {tok}", "Accept": "application/fhir+json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return {"ok": True, "data": json.loads(resp.read().decode("utf-8"))}
    except Exception as exc:
        return {"ok": False, "message": str(exc)[:200]}
