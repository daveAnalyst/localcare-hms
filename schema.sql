-- LocalCare HMS Schema v3.1 (SQLite WAL)
-- Multi-hospital, Kenya DHA / ODPC compliant, modular outpatient core with
-- AfyaConnect (SHA) sync, External Integrations, Store & Requisitions (Phase B1),
-- Priced Donations, May Backdating, and Inpatient/Imaging hooks.
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;

-- ---------- Settings (Facility Identity, Counters, Security & DHA Config) ----------
CREATE TABLE settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- ---------- Staff & RBAC ----------
CREATE TABLE users (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  username TEXT NOT NULL UNIQUE,
  password_hash TEXT,
  role TEXT NOT NULL CHECK (role IN
    ('reception','finance','nurse','doctor','lab','radiographer','pharmacy','storekeeper','incharge','approver','owner','admin')),
  shift TEXT CHECK (shift IN ('day','night','both')),
  reg_no TEXT,                         -- KMPDC / NCK / COC / PPB regulatory number (DHA HWR)
  active INTEGER NOT NULL DEFAULT 1,
  must_change_password INTEGER NOT NULL DEFAULT 0,
  last_password_change TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE user_roles (
  user_id INTEGER NOT NULL REFERENCES users(id),
  role TEXT NOT NULL CHECK (role IN
    ('reception','finance','nurse','doctor','lab','radiographer','pharmacy','storekeeper','incharge','approver','owner','admin')),
  PRIMARY KEY (user_id, role)
);

CREATE TABLE login_log (
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  action TEXT NOT NULL CHECK (action IN ('login','logout','failed')),
  ip_address TEXT,
  at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- ---------- Patients (MOH 204B + DHA Client Registry / ODPC Consent) ----------
CREATE TABLE patients (
  id INTEGER PRIMARY KEY,
  opd_no TEXT UNIQUE,
  card_no TEXT,
  full_name TEXT NOT NULL,
  dob TEXT,
  age_years INTEGER,
  sex TEXT CHECK (sex IN ('M','F')),
  county_subcounty TEXT,
  village_landmark TEXT,
  phone TEXT,
  id_number TEXT,                      -- stored encrypted if HMS_FIELD_KEY is configured
  id_number_hash TEXT,                 -- HMAC-SHA256 blind index for duplicate lookup
  sha_number TEXT,                     -- SHA Member Number (encrypted if HMS_FIELD_KEY set)
  sha_number_hash TEXT,
  nupi TEXT,                           -- Kenya National Unique Patient Identifier
  caregiver_name TEXT,
  caregiver_id_number TEXT,
  allergies TEXT,
  hie_consent INTEGER NOT NULL DEFAULT 0,
  hie_consent_at TEXT,
  merged_into_patient_id INTEGER REFERENCES patients(id),
  is_unknown INTEGER NOT NULL DEFAULT 0,
  from_old_file INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX idx_patients_name ON patients(full_name);
CREATE INDEX idx_patients_phone ON patients(phone);
CREATE INDEX idx_patients_id ON patients(id_number);
CREATE INDEX idx_patients_id_hash ON patients(id_number_hash);
CREATE INDEX idx_patients_nupi ON patients(nupi);

-- ---------- Visits (Outpatient + Observation + Future Inpatient/External Hooks) ----------
CREATE TABLE visits (
  id INTEGER PRIMARY KEY,
  patient_id INTEGER NOT NULL REFERENCES patients(id),
  visit_date TEXT NOT NULL DEFAULT (date('now','localtime')),
  visit_type TEXT NOT NULL DEFAULT 'new' CHECK (visit_type IN ('new','revisit')),
  care_setting TEXT NOT NULL DEFAULT 'outpatient' CHECK (care_setting IN ('outpatient','observation','inpatient')),
  purpose TEXT NOT NULL DEFAULT 'consultation'
    CHECK (purpose IN ('consultation','checkup','nurse_only','course_dose','external_rx')),
  referred_from TEXT NOT NULL DEFAULT 'none'
    CHECK (referred_from IN ('community_unit','other_facility','within','none')),
  reason TEXT,
  payer TEXT NOT NULL DEFAULT 'cash' CHECK (payer IN ('cash','sha','external')),
  external_ref TEXT,                   -- correlation ID for external EMR / Finance systems
  sha_preauth_code TEXT,               -- SHA pre-authorization code
  sha_case_code TEXT,                  -- SHA case / package code
  disposition TEXT CHECK (disposition IN ('treated','admitted','referred_out','left','deceased')),
  brought_by_name TEXT,
  brought_by_phone TEXT,
  brought_by_relation TEXT,
  current_station TEXT NOT NULL DEFAULT 'finance_eligibility' CHECK (current_station IN
    ('reception','finance_eligibility','triage','doctor','lab','imaging','nurse','ward',
     'finance_billing','pharmacy','observation','done')),
  outcome TEXT CHECK (outcome IN ('treated','admitted','referred_out','left','deceased')),
  preferred_ward_id INTEGER,
  admission_note TEXT,
  next_checkup_date TEXT,
  created_by INTEGER REFERENCES users(id),
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  closed_at TEXT
);
CREATE INDEX idx_visits_station ON visits(current_station);
CREATE INDEX idx_visits_date ON visits(visit_date);
CREATE INDEX idx_visits_patient ON visits(patient_id);

CREATE TABLE visit_events (
  id INTEGER PRIMARY KEY,
  visit_id INTEGER NOT NULL REFERENCES visits(id),
  from_station TEXT,
  to_station TEXT NOT NULL,
  by_user_id INTEGER REFERENCES users(id),
  note TEXT,
  at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX idx_events_visit ON visit_events(visit_id);

CREATE TABLE sha_checks (
  id INTEGER PRIMARY KEY,
  visit_id INTEGER NOT NULL REFERENCES visits(id),
  id_number_checked TEXT NOT NULL,
  eligible INTEGER NOT NULL CHECK (eligible IN (0,1)),
  note TEXT,
  checked_by INTEGER REFERENCES users(id),
  checked_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- ---------- Triage ----------
CREATE TABLE vitals (
  id INTEGER PRIMARY KEY,
  visit_id INTEGER NOT NULL REFERENCES visits(id),
  weight_kg REAL, height_cm REAL, bmi REAL,
  temp_c REAL, bp_sys INTEGER, bp_dia INTEGER, pulse INTEGER,
  visual_acuity_re TEXT, visual_acuity_le TEXT,
  tb_screening TEXT CHECK (tb_screening IN
    ('presumed_tb','no_signs','on_tb_treatment','not_done')),
  malaria_status TEXT CHECK (malaria_status IN
    ('symptoms_not_tested','rdt_negative','microscopy_negative','rdt_positive','microscopy_positive')),
  notes TEXT,
  taken_by INTEGER REFERENCES users(id),
  taken_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX idx_vitals_visit ON vitals(visit_id);

-- ---------- Doctor (ICD-11 Primary + ICD-10 + IDSR Notifiable Flag) ----------
CREATE TABLE diagnoses (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  code TEXT,                           -- legacy display code (prefers ICD-11)
  icd11_code TEXT,                     -- primary WHO ICD-11 code (DHA / SHA standard)
  icd10_code TEXT,                     -- optional ICD-10 mapping
  is_notifiable INTEGER NOT NULL DEFAULT 0 -- IDSR priority notifiable condition flag
);

CREATE TABLE consultations (
  id INTEGER PRIMARY KEY,
  visit_id INTEGER NOT NULL REFERENCES visits(id),
  doctor_id INTEGER REFERENCES users(id),
  complaint TEXT, history TEXT, examination TEXT,
  nutrition_intervention TEXT,
  referral_to TEXT NOT NULL DEFAULT 'none'
    CHECK (referral_to IN ('community_unit','other_facility','within','none')),
  referral_facility TEXT,
  remarks TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX idx_consult_visit ON consultations(visit_id);

CREATE TABLE consultation_diagnoses (
  consultation_id INTEGER NOT NULL REFERENCES consultations(id),
  diagnosis_id INTEGER NOT NULL REFERENCES diagnoses(id),
  PRIMARY KEY (consultation_id, diagnosis_id)
);

-- ---------- Prices ----------
CREATE TABLE services (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  category TEXT,
  price REAL NOT NULL,
  active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE price_history (
  id INTEGER PRIMARY KEY,
  item_type TEXT NOT NULL CHECK (item_type IN ('service','lab_test','drug','imaging_study')),
  item_id INTEGER NOT NULL,
  old_price REAL,
  new_price REAL NOT NULL,
  changed_by INTEGER REFERENCES users(id),
  at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- ---------- Lab ----------
CREATE TABLE lab_tests (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  loinc_code TEXT,                     -- optional LOINC code for FHIR DiagnosticReport/Observation
  price REAL NOT NULL,
  turnaround_mins INTEGER,
  result_type TEXT NOT NULL DEFAULT 'posneg' CHECK (result_type IN ('posneg','value','text')),
  active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE lab_requests (
  id INTEGER PRIMARY KEY,
  visit_id INTEGER NOT NULL REFERENCES visits(id),
  test_id INTEGER NOT NULL REFERENCES lab_tests(id),
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','done','cancelled')),
  requested_by INTEGER REFERENCES users(id),
  requested_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX idx_labreq_status ON lab_requests(status);

CREATE TABLE lab_results (
  id INTEGER PRIMARY KEY,
  request_id INTEGER NOT NULL REFERENCES lab_requests(id),
  result_text TEXT NOT NULL,
  unit TEXT,
  comment TEXT,
  attachment_path TEXT,
  entered_by INTEGER REFERENCES users(id),
  entered_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- ---------- Pharmacy and Stock ----------
CREATE TABLE drugs (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  strength TEXT,
  form TEXT,
  unit TEXT NOT NULL,
  pack_size INTEGER,
  price_per_unit REAL NOT NULL,
  is_free INTEGER NOT NULL DEFAULT 0,
  reorder_level INTEGER NOT NULL DEFAULT 0,
  category TEXT,
  group_name TEXT,
  active INTEGER NOT NULL DEFAULT 1,
  UNIQUE (name, strength, form)
);

CREATE TABLE drug_batches (
  id INTEGER PRIMARY KEY,
  drug_id INTEGER NOT NULL REFERENCES drugs(id),
  batch_no TEXT,
  expiry_date TEXT,
  qty_received INTEGER NOT NULL,
  qty_remaining INTEGER NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('purchase','donation','opening_balance')),
  unit_cost REAL NOT NULL DEFAULT 0,
  donor_or_supplier TEXT,
  transaction_date TEXT NOT NULL DEFAULT (date('now','localtime')),
  approval_status TEXT NOT NULL DEFAULT 'approved' CHECK (approval_status IN ('pending','approved','rejected')),
  approved_by INTEGER REFERENCES users(id),
  approved_at TEXT,
  approval_note TEXT,
  store_batch_id INTEGER,
  received_by INTEGER REFERENCES users(id),
  received_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX idx_batches_drug ON drug_batches(drug_id, expiry_date);

CREATE TABLE stock_movements (
  id INTEGER PRIMARY KEY,
  drug_id INTEGER NOT NULL REFERENCES drugs(id),
  batch_id INTEGER REFERENCES drug_batches(id),
  change_units INTEGER NOT NULL,
  reason TEXT NOT NULL CHECK (reason IN ('receive','dispense','adjust','expired','damaged')),
  transaction_date TEXT NOT NULL DEFAULT (date('now','localtime')),
  note TEXT,
  visit_id INTEGER REFERENCES visits(id),
  user_id INTEGER REFERENCES users(id),
  at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE prescriptions (
  id INTEGER PRIMARY KEY,
  visit_id INTEGER NOT NULL REFERENCES visits(id),
  drug_id INTEGER NOT NULL REFERENCES drugs(id),
  dose TEXT,
  route TEXT NOT NULL DEFAULT 'PO' CHECK (route IN ('PO','IM','IV','SC','topical','other')),
  frequency TEXT CHECK (frequency IN ('OD','BD','TDS','QID','stat','PRN','nocte')),
  duration_days INTEGER,
  qty INTEGER NOT NULL,
  instructions TEXT,
  given_in_clinic INTEGER NOT NULL DEFAULT 0,
  doses_total INTEGER NOT NULL DEFAULT 1,
  doses_given INTEGER NOT NULL DEFAULT 0,
  qty_dispensed INTEGER,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending','given','dispensed','cancelled')),
  prescribed_by INTEGER REFERENCES users(id),
  dispensed_by INTEGER REFERENCES users(id),
  dispensed_at TEXT
);
CREATE INDEX idx_rx_visit ON prescriptions(visit_id);

-- ---------- Main Store, Priced Donations, Requisitions, LPOs & Equipment (Slice 4b) ----------
CREATE TABLE store_items (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  category TEXT NOT NULL CHECK (category IN ('medicine','non_pharm','lab_reagent','equipment')),
  unit TEXT NOT NULL,
  reorder_level INTEGER NOT NULL DEFAULT 0,
  default_unit_cost REAL NOT NULL DEFAULT 0,
  drug_id INTEGER REFERENCES drugs(id),
  active INTEGER NOT NULL DEFAULT 1,
  UNIQUE (name, category, unit)
);

CREATE TABLE store_batches (
  id INTEGER PRIMARY KEY,
  item_id INTEGER NOT NULL REFERENCES store_items(id),
  batch_no TEXT,
  expiry_date TEXT,
  qty_received INTEGER NOT NULL,
  qty_remaining INTEGER NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('purchase','donation','opening_balance')),
  unit_cost REAL NOT NULL DEFAULT 0,
  total_value REAL NOT NULL DEFAULT 0,
  selling_price_set REAL,
  donor_or_supplier TEXT,
  invoice_or_ref TEXT,
  transaction_date TEXT NOT NULL DEFAULT (date('now','localtime')),
  received_by INTEGER REFERENCES users(id),
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX idx_store_batches_item ON store_batches(item_id, expiry_date);

CREATE TABLE store_movements (
  id INTEGER PRIMARY KEY,
  item_id INTEGER NOT NULL REFERENCES store_items(id),
  batch_id INTEGER REFERENCES store_batches(id),
  change_units INTEGER NOT NULL,
  reason TEXT NOT NULL CHECK (reason IN ('receive','issue_pharmacy','issue_lab','issue_ward','opening','adjust','expired','damaged')),
  transaction_date TEXT NOT NULL DEFAULT (date('now','localtime')),
  note TEXT,
  user_id INTEGER REFERENCES users(id),
  at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE issue_requisitions (
  id INTEGER PRIMARY KEY,
  req_no TEXT NOT NULL UNIQUE,
  department TEXT NOT NULL CHECK (department IN ('pharmacy','lab','clinical','general')),
  status TEXT NOT NULL DEFAULT 'requested' CHECK (status IN ('requested','approved','issued','confirmed','rejected')),
  transaction_date TEXT NOT NULL DEFAULT (date('now','localtime')),
  requested_by INTEGER REFERENCES users(id),
  requested_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  approved_by INTEGER REFERENCES users(id),
  approved_at TEXT,
  approval_note TEXT,
  issued_by INTEGER REFERENCES users(id),
  issued_at TEXT,
  confirmed_by INTEGER REFERENCES users(id),
  confirmed_at TEXT,
  note TEXT
);

CREATE TABLE issue_requisition_items (
  id INTEGER PRIMARY KEY,
  requisition_id INTEGER NOT NULL REFERENCES issue_requisitions(id),
  item_id INTEGER NOT NULL REFERENCES store_items(id),
  qty_requested INTEGER NOT NULL,
  qty_issued INTEGER NOT NULL DEFAULT 0,
  qty_confirmed INTEGER NOT NULL DEFAULT 0,
  shortfall_note TEXT
);

CREATE TABLE purchase_requisitions (
  id INTEGER PRIMARY KEY,
  lpo_no TEXT UNIQUE,
  supplier_name TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending_approval' CHECK (status IN ('pending_approval','approved','received','rejected')),
  transaction_date TEXT NOT NULL DEFAULT (date('now','localtime')),
  total_cost REAL NOT NULL DEFAULT 0,
  requested_by INTEGER REFERENCES users(id),
  requested_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  approved_by INTEGER REFERENCES users(id),
  approved_at TEXT,
  delivery_note_no TEXT,
  received_by INTEGER REFERENCES users(id),
  received_at TEXT,
  note TEXT
);

CREATE TABLE purchase_requisition_items (
  id INTEGER PRIMARY KEY,
  purchase_id INTEGER NOT NULL REFERENCES purchase_requisitions(id),
  item_id INTEGER NOT NULL REFERENCES store_items(id),
  qty_ordered INTEGER NOT NULL,
  unit_cost REAL NOT NULL DEFAULT 0,
  qty_received INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE equipment_register (
  id INTEGER PRIMARY KEY,
  asset_tag TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  category TEXT,
  location TEXT,
  condition TEXT NOT NULL DEFAULT 'good' CHECK (condition IN ('good','fair','needs_repair','condemned')),
  serial_no TEXT,
  unit_cost REAL NOT NULL DEFAULT 0,
  acquired_date TEXT NOT NULL DEFAULT (date('now','localtime')),
  source TEXT NOT NULL DEFAULT 'purchase' CHECK (source IN ('purchase','donation','opening_balance')),
  note TEXT,
  recorded_by INTEGER REFERENCES users(id),
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE stock_takes (
  id INTEGER PRIMARY KEY,
  take_no TEXT NOT NULL UNIQUE,
  location TEXT NOT NULL CHECK (location IN ('store','pharmacy')),
  take_date TEXT NOT NULL DEFAULT (date('now','localtime')),
  status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','posted','cancelled')),
  note TEXT,
  created_by INTEGER REFERENCES users(id),
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  posted_by INTEGER REFERENCES users(id),
  posted_at TEXT
);

CREATE TABLE stock_take_items (
  id INTEGER PRIMARY KEY,
  stock_take_id INTEGER NOT NULL REFERENCES stock_takes(id),
  store_item_id INTEGER REFERENCES store_items(id),
  drug_id INTEGER REFERENCES drugs(id),
  item_name TEXT NOT NULL,
  unit TEXT NOT NULL,
  system_qty INTEGER NOT NULL,
  counted_qty INTEGER NOT NULL,
  variance_qty INTEGER NOT NULL,
  unit_cost REAL NOT NULL DEFAULT 0,
  variance_value REAL NOT NULL DEFAULT 0,
  reason TEXT
);

-- ---------- Nurse Procedures & Doctor Orders ----------
CREATE TABLE nurse_records (
  id INTEGER PRIMARY KEY,
  visit_id INTEGER NOT NULL REFERENCES visits(id),
  record_type TEXT NOT NULL CHECK (record_type IN ('injection','dressing','observation','other')),
  detail TEXT,
  prescription_id INTEGER REFERENCES prescriptions(id),
  service_id INTEGER REFERENCES services(id),
  qty REAL NOT NULL DEFAULT 1,
  done_by INTEGER REFERENCES users(id),
  done_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE procedure_orders (
  id INTEGER PRIMARY KEY,
  visit_id INTEGER NOT NULL REFERENCES visits(id),
  service_id INTEGER NOT NULL REFERENCES services(id),
  qty REAL NOT NULL DEFAULT 1,
  note TEXT,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','done','cancelled')),
  ordered_by INTEGER REFERENCES users(id),
  ordered_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  done_by INTEGER REFERENCES users(id),
  done_at TEXT
);
CREATE INDEX idx_orders_visit ON procedure_orders(visit_id);

-- ---------- Billing & Non-Destructive Receipts ----------
CREATE TABLE bills (
  id INTEGER PRIMARY KEY,
  visit_id INTEGER NOT NULL UNIQUE REFERENCES visits(id),
  payer TEXT NOT NULL CHECK (payer IN ('cash','sha','external')),
  total REAL NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'open'
    CHECK (status IN ('open','paid','owing','waived','sha_pending','sha_paid','external_pending','external_cleared')),
  cleared_for_pharmacy INTEGER NOT NULL DEFAULT 0,
  waived_by INTEGER REFERENCES users(id),
  created_by INTEGER REFERENCES users(id),
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX idx_bills_status ON bills(status);

CREATE TABLE bill_items (
  id INTEGER PRIMARY KEY,
  bill_id INTEGER NOT NULL REFERENCES bills(id),
  item_type TEXT NOT NULL CHECK (item_type IN ('service','lab_test','drug','imaging','bed_day','other')),
  item_ref_id INTEGER,
  description TEXT NOT NULL,
  qty REAL NOT NULL DEFAULT 1,
  unit_price REAL NOT NULL,
  amount REAL NOT NULL,
  is_auto INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE receipts (
  id INTEGER PRIMARY KEY,
  receipt_no INTEGER NOT NULL UNIQUE,
  bill_id INTEGER NOT NULL REFERENCES bills(id),
  received_from TEXT NOT NULL,
  amount REAL NOT NULL,
  amount_in_words TEXT,
  being_payment_of TEXT,
  card_no TEXT,
  method TEXT NOT NULL CHECK (method IN ('cash','mpesa','cheque','sha','external')),
  mpesa_ref TEXT,
  cheque_no TEXT,
  etims_ref TEXT,                      -- optional KRA eTIMS invoice reference
  status TEXT NOT NULL DEFAULT 'valid' CHECK (status IN ('valid','voided')),
  void_reason TEXT,
  voided_by INTEGER REFERENCES users(id),
  voided_at TEXT,
  received_by INTEGER REFERENCES users(id),
  paid_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- ---------- Tamper-Evident Audit Log (DHA 20-year immutable chain) ----------
CREATE TABLE audit_log (
  id INTEGER PRIMARY KEY,
  user_id INTEGER REFERENCES users(id),
  event_category TEXT NOT NULL DEFAULT 'general',
  action TEXT NOT NULL,
  table_name TEXT,
  record_id INTEGER,
  old_value TEXT,
  new_value TEXT,
  ip_address TEXT,
  prev_hash TEXT,
  entry_hash TEXT,
  at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- ---------- Store-and-Forward Sync Outbox (DHA AfyaConnect & External Webhooks) ----------
CREATE TABLE sync_outbox (
  id INTEGER PRIMARY KEY,
  target TEXT NOT NULL CHECK (target IN ('dha_hie','external_webhook','kra_etims')),
  entity_type TEXT NOT NULL,
  entity_id INTEGER,
  fhir_resource_type TEXT,
  idempotency_key TEXT UNIQUE,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','sent','acknowledged','failed')),
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  next_retry_at TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  sent_at TEXT
);
CREATE INDEX idx_outbox_status ON sync_outbox(status, target);

-- ---------- External System Integration Clients (/api/v1) ----------
CREATE TABLE api_clients (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  token_prefix TEXT NOT NULL,
  token_hash TEXT NOT NULL UNIQUE,
  scopes TEXT NOT NULL DEFAULT 'rx:write,billing:read,billing:clear',
  webhook_url TEXT,
  webhook_secret TEXT,
  active INTEGER NOT NULL DEFAULT 1,
  created_by INTEGER REFERENCES users(id),
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- Daily stock sheet view (chronological by transaction_date so May backdates reconcile cleanly)
CREATE VIEW v_stock_daily AS
WITH daily AS (
  SELECT drug_id, COALESCE(transaction_date, date(at)) AS day,
         SUM(CASE WHEN reason='receive' THEN change_units ELSE 0 END) AS received,
         SUM(CASE WHEN reason='dispense' THEN -change_units ELSE 0 END) AS dispensed,
         SUM(CASE WHEN reason IN ('adjust','expired','damaged') THEN change_units ELSE 0 END) AS adjusted,
         SUM(change_units) AS net
  FROM stock_movements GROUP BY drug_id, COALESCE(transaction_date, date(at))
)
SELECT drug_id, day, received, dispensed, adjusted,
       SUM(net) OVER (PARTITION BY drug_id ORDER BY day) - net AS opening,
       SUM(net) OVER (PARTITION BY drug_id ORDER BY day) AS closing
FROM daily;

-- ---------- Inpatient Wards, Beds, Admissions, Transfers, Rounds & MAR (Phase B4) ----------
CREATE TABLE wards (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  ward_type TEXT NOT NULL DEFAULT 'general'
    CHECK (ward_type IN ('general','male','female','paediatric','maternity','icu','isolation','private')),
  default_daily_rate REAL NOT NULL DEFAULT 600,
  active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE beds (
  id INTEGER PRIMARY KEY,
  ward_id INTEGER NOT NULL REFERENCES wards(id),
  bed_code TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'available' CHECK (status IN ('available','occupied','cleaning','maintenance')),
  daily_rate REAL,
  active INTEGER NOT NULL DEFAULT 1,
  UNIQUE (ward_id, bed_code)
);
CREATE INDEX idx_beds_ward_status ON beds(ward_id, status);

CREATE TABLE admissions (
  id INTEGER PRIMARY KEY,
  visit_id INTEGER NOT NULL UNIQUE REFERENCES visits(id),
  ward_id INTEGER NOT NULL REFERENCES wards(id),
  bed_id INTEGER NOT NULL REFERENCES beds(id),
  admitting_doctor_id INTEGER REFERENCES users(id),
  admitted_by INTEGER REFERENCES users(id),
  admission_reason TEXT,
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','discharged')),
  admitted_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  discharged_at TEXT,
  discharged_by INTEGER REFERENCES users(id),
  discharge_outcome TEXT CHECK (discharge_outcome IN ('treated','referred_out','left','deceased')),
  discharge_summary TEXT,
  discharge_instructions TEXT,
  follow_up_date TEXT
);
CREATE INDEX idx_admissions_status ON admissions(status);

CREATE TABLE bed_transfers (
  id INTEGER PRIMARY KEY,
  admission_id INTEGER NOT NULL REFERENCES admissions(id),
  from_bed_id INTEGER REFERENCES beds(id),
  to_bed_id INTEGER NOT NULL REFERENCES beds(id),
  daily_rate REAL NOT NULL,
  started_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  ended_at TEXT,
  reason TEXT,
  by_user_id INTEGER REFERENCES users(id)
);
CREATE INDEX idx_bed_transfers_adm ON bed_transfers(admission_id);

CREATE TABLE ward_rounds (
  id INTEGER PRIMARY KEY,
  admission_id INTEGER NOT NULL REFERENCES admissions(id),
  visit_id INTEGER NOT NULL REFERENCES visits(id),
  round_type TEXT NOT NULL DEFAULT 'doctor_round' CHECK (round_type IN ('doctor_round','nurse_note','handoff')),
  subjective_objective TEXT,
  assessment TEXT,
  plan_note TEXT,
  recorded_by INTEGER REFERENCES users(id),
  recorded_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX idx_ward_rounds_adm ON ward_rounds(admission_id);

CREATE TABLE inpatient_med_admins (
  id INTEGER PRIMARY KEY,
  visit_id INTEGER NOT NULL REFERENCES visits(id),
  prescription_id INTEGER NOT NULL REFERENCES prescriptions(id),
  dose_number INTEGER NOT NULL,
  note TEXT,
  given_by INTEGER REFERENCES users(id),
  given_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX idx_ipd_mar_visit ON inpatient_med_admins(visit_id, prescription_id);

-- ---------- Radiology & Imaging (Phase B4) ----------
CREATE TABLE imaging_studies (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  modality TEXT NOT NULL DEFAULT 'X-Ray'
    CHECK (modality IN ('X-Ray','Ultrasound','CT','MRI','ECG','Echo','Other')),
  body_part TEXT,
  loinc_code TEXT,
  price REAL NOT NULL DEFAULT 0,
  turnaround_mins INTEGER,
  active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE imaging_requests (
  id INTEGER PRIMARY KEY,
  visit_id INTEGER NOT NULL REFERENCES visits(id),
  study_id INTEGER NOT NULL REFERENCES imaging_studies(id),
  urgency TEXT NOT NULL DEFAULT 'routine' CHECK (urgency IN ('routine','urgent')),
  clinical_indication TEXT,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','in_progress','reported','cancelled')),
  requested_by INTEGER REFERENCES users(id),
  requested_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX idx_img_req_visit ON imaging_requests(visit_id, status);

CREATE TABLE imaging_reports (
  id INTEGER PRIMARY KEY,
  request_id INTEGER NOT NULL UNIQUE REFERENCES imaging_requests(id),
  findings TEXT NOT NULL,
  impression TEXT NOT NULL,
  critical_flag INTEGER NOT NULL DEFAULT 0,
  attachment_path TEXT,
  reported_by INTEGER REFERENCES users(id),
  reported_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

