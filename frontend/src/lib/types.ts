export type RbacRole = 'admin' | 'member' | 'guest' | 'former_tenant';
export type VacancyPolicy = 'absorb_by_active' | 'charge_house_fund' | 'charge_landlord';
export type SplitStrategy =
  | 'equal'
  | 'room_weight'
  | 'fixed_plus_remainder'
  | 'percentage_bps'
  | 'hybrid_supply_plus_usage'
  | 'ha_submeter_kwh'
  | 'itemized_lines';

export type BillCategory =
  | 'electricity'
  | 'gas'
  | 'water'
  | 'internet'
  | 'rent'
  | 'council_rates'
  | 'insurance'
  | 'streaming'
  | 'consumables'
  | 'other';

export type BillStatus =
  | 'DRAFT'
  | 'NEEDS_REVIEW'
  | 'REJECTED'
  | 'APPROVED'
  | 'PAID_ZERO'
  | 'DISPUTED'
  | 'VOIDED_AMENDED'
  | 'PARTIALLY_PAID'
  | 'PAID';

export type TrustLevel =
  | 'authoritative_api'
  | 'authoritative_file'
  | 'verified_dkim_email'
  | 'tentative_push'
  | 'unverified_quarantine';

export interface AuthMeResponse {
  resident_id: string;
  display_name: string;
  role: RbacRole;
  ha_user_id: string | null;
  auth_channel: string;
  expires_at: string | null;
  is_active: boolean;
  pending_confirmations_count: number;
  csrf_token: string | null;
}

export interface PendingActionItem {
  id: string;
  resident_id: string;
  domain: string;
  entity_id: string;
  entity_version: number;
  notification_tag: string;
  title: string;
  message: string;
  actions: Array<{ action: string; title: string }>;
  status: 'PENDING' | 'RESOLVED' | 'EXPIRED' | 'DISMISSED';
  resolved_action_id: string | null;
  resolved_at: string | null;
  created_at: string;
}

export interface SystemInfoResponse {
  version: string;
  slug: string;
  default_currency: string;
  timezone: string;
  backup_mode: 'cold' | 'hot';
  raw_artifact_retention: '0d' | '90d' | '1y' | '7y';
  mqtt_connected: boolean;
  vault_locked: boolean;
  external_portal_enabled: boolean;
}

export interface HouseSettings {
  house_id: string;
  house_name: string;
  property_address?: string | null;
  property_postcode?: string | null;
  default_currency: string;
  timezone: string;
  vacancy_policy: VacancyPolicy;
  total_vacancy_fallback?: 'charge_house_fund' | 'charge_landlord';
  late_fee_policy: 'shared_equal' | 'proportional_to_delinquent_arrears' | 'custom_hitl_override';
  kitty_low_threshold_cents: number;
  kitty_move_out_policy: 'non_refundable_pool' | 'pro_rata_refund';
  max_overpayment_cents?: number;
  raw_artifact_retention: '0d' | '90d' | '1y' | '7y';
  former_tenant_grace_days?: number;
  away_mode_prompt_days?: number;
  default_split_strategy: SplitStrategy;
  settlement_mode: 'house_pool' | 'peer_to_peer';
  peer_approve_bills_enabled?: boolean;
  cloud_llm_enabled?: boolean;
  house_payid_type?: 'email' | 'phone' | 'abn' | 'org_id' | null;
  house_payid_value?: string | null;
  house_bsb?: string | null;
  house_account_number?: string | null;
  ha_todo_entity_id?: string | null;
  ha_calendar_entity_id?: string | null;
  bin_schedule?: Array<Record<string, unknown>>;
  wifi_ssid?: string | null;
  wifi_security?: 'WPA' | 'WPA2' | 'WPA3' | 'nopass' | null;
  landlord_name?: string | null;
  landlord_email?: string | null;
  landlord_phone?: string | null;
  property_manager_agency?: string | null;
}

export interface Room {
  id: string;
  name: string;
  weight_milli: number;
  base_rent_cents?: number | null;
  ha_submeter_entity_id?: string | null;
  is_active: boolean;
}

export interface Occupancy {
  id: string;
  room_id: string;
  move_in_date: string;
  move_out_date?: string | null;
  bond_amount_cents: number;
  bond_custodian: 'statutory_authority' | 'landlord_agent' | 'head_tenant_sublease';
  bond_lodgement_ref?: string | null;
  prepaid_rent_cents: number;
}

export interface Resident {
  id: string;
  ha_user_id: string | null;
  display_name: string;
  full_name: string;
  email?: string | null;
  role: RbacRole;
  is_active: boolean;
  expires_at?: string | null;
  bank_sender_aliases?: string[];
  calendar_color_hex?: string | null;
  occupancies: Occupancy[];
}

export interface BillAnomaly {
  code: string;
  severity: 'info' | 'warn' | 'error';
  message: string;
}

export interface BillLineItem {
  description: string;
  charge_type: string;
  quantity?: number | null;
  unit?: string | null;
  amount_cents: number;
  gst_applicable?: boolean | null;
  allocation_mode?: 'house_split' | 'subset_split' | 'personal_excluded' | null;
  assigned_resident_ids?: string[] | null;
}

export interface ExtractedBill {
  schema_version: string;
  vendor_name: string;
  category: BillCategory;
  currency: string;
  issue_date: string;
  due_date: string | null;
  period_start: string | null;
  period_end: string | null;
  new_charges_cents: number;
  previous_balance_cents: number;
  payments_received_cents: number;
  adjustments_credits_cents: number;
  tax_cents: number;
  total_amount_due_cents: number;
  meter_read_type: 'actual' | 'estimated' | 'not_applicable';
  payment_method: 'manual' | 'autopay' | 'direct_debit' | 'payto';
  extraction_tier: 'template' | 'qr_deterministic' | 'local_llm' | 'cloud_llm' | 'manual';
  confidence_score: number;
  validation_status: 'PASS' | 'WARN' | 'FAIL';
  payment_refs: {
    bpay_biller_code?: string | null;
    bpay_crn?: string | null;
    bpay_crn_type?: 'fixed' | 'variable' | null;
    bsb?: string | null;
    account_number?: string | null;
    payid_type?: string | null;
    payid_value?: string | null;
  };
  utility_identifiers?: {
    nmi?: string | null;
    mirn_dpi?: string | null;
    account_ref?: string | null;
    invoice_number?: string | null;
  } | null;
  usage?: { quantity: number; unit: string } | null;
  line_items?: BillLineItem[] | null;
  anomalies?: BillAnomaly[] | null;
  notes?: string | null;
}

export interface BillShare {
  id: string;
  target_type: 'RESIDENT' | 'HOUSE_FUND' | 'LANDLORD';
  resident_id: string | null;
  occupied_days?: number;
  total_period_days?: number;
  share_cents: number;
  paid_cents: number;
  cent_debt_delta_micro_units: number;
  status: 'OPEN' | 'PARTIALLY_PAID' | 'PAID' | 'DISPUTED' | 'VOIDED';
}

export interface BillComment {
  id: string;
  bill_id: string;
  author_resident_id: string;
  body: string;
  created_at: string;
}

export interface BillDetail {
  id: string;
  status: BillStatus;
  vendor_id?: string | null;
  recurring_schedule_id?: string | null;
  supersedes_bill_id?: string | null;
  personal_excluded_cents?: number;
  splittable_principal_cents: number;
  overdue_carryover_cents: number;
  base_currency?: string;
  pdf_password_required?: boolean;
  extracted: ExtractedBill;
  shares: BillShare[];
  comments?: BillComment[];
}

export type MeterKind = 'energy_kwh' | 'power_w';

export interface ResidentPowerMeter {
  id: string;
  resident_id: string;
  resident_name: string;
  ha_entity_id: string;
  device_label: string;
  meter_kind: MeterKind;
  unit_of_measurement: string | null;
  attribution_pct_bps: number;
  is_active: boolean;
  created_by_resident_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface HaPowerMeterAttribution {
  meter_id: string;
  resident_id: string;
  resident_name: string;
  attribution_pct_bps: number;
}

export interface HaPowerMeterCandidate {
  entity_id: string;
  friendly_name: string;
  device_class: string | null;
  state_class: string | null;
  unit_of_measurement: string | null;
  current_state: string | null;
  suggested_meter_kind: MeterKind;
  already_attributed_to: HaPowerMeterAttribution[];
}

export interface HaPowerMetersDiscoveryResponse {
  available: boolean;
  reason: string | null;
  entities: HaPowerMeterCandidate[];
}

export interface SubmeterDeviceBreakdown {
  entity_id: string;
  device_label: string;
  resident_id: string;
  resident_name: string;
  meter_kind: MeterKind;
  attribution_pct_bps: number;
  wh: number;
  coverage_pct: number | null;
  max_gap_hours: number | null;
  source: string;
}

export interface SplitPreviewResponse {
  bill_id: string;
  splittable_principal_cents: number;
  personal_excluded_cents?: number;
  currency: string;
  vacancy_absorbed_cents?: number;
  shares: BillShare[];
  flags?: string[];
  submeter_breakdown?: SubmeterDeviceBreakdown[];
}

export interface RecurringSchedule {
  id: string;
  vendor_id?: string | null;
  title: string;
  category: BillCategory;
  cadence: 'weekly' | 'fortnightly' | 'monthly' | 'quarterly' | 'annual';
  rrule: string;
  next_run_date: string;
  amount_cents: number;
  currency: string;
  split_strategy: SplitStrategy;
  vacancy_policy: VacancyPolicy;
  payment_method: 'manual' | 'autopay' | 'direct_debit' | 'payto';
  auto_post: boolean;
  is_active: boolean;
}

export interface LedgerBalancesResponse {
  currency: string;
  virtual_house_pool_cents: number;
  house_kitty_cents: number;
  kitty_low: boolean;
  total_unpaid_vendor_payables_cents: number;
  residents: Array<{
    resident_id: string;
    display_name: string;
    operational_receivable_cents: number;
    bond_held_cents: number;
    prepaid_rent_cents: number;
    holdback_cents: number;
    cent_debt_micro_units: number;
  }>;
}

export interface DebtSimplificationResponse {
  mode: 'house_pool' | 'peer_to_peer';
  currency: string;
  transfers: Array<{
    from_resident_id: string;
    to_target_type: 'HOUSE_POOL' | 'RESIDENT';
    to_target_id: string;
    amount_cents: number;
    recommended_osko_memo: string;
    payment_destination?: {
      payee_display_name: string;
      payid_type?: string | null;
      payid_value?: string | null;
      bsb?: string | null;
      account_number?: string | null;
    } | null;
  }>;
}

export interface PaymentRecordResponse {
  payment_id: string;
  payment_type: 'resident_inflow' | 'vendor_payment' | 'peer_settlement';
  status: 'PENDING_CONFIRMATION' | 'CONFIRMED' | 'REJECTED';
  amount_cents: number;
  currency: string;
  resident_id?: string | null;
  counterparty_resident_id?: string | null;
  bill_ids?: string[];
  osko_reference?: string | null;
  effective_date: string;
  journal_entry_id?: string | null;
  rejection_reason?: string | null;
}

export interface KittySummaryResponse {
  currency: string;
  cash_balance_cents: number;
  reserve_equity_cents: number;
  low_threshold_cents: number;
  is_low: boolean;
  move_out_policy: 'non_refundable_pool' | 'pro_rata_refund';
}

export interface MoveOutSettlement {
  id: string;
  resident_id: string;
  move_out_date: string;
  currency: string;
  settlement_mode: 'final_clean_break' | 'holdback_and_trueup';
  bond_custodian: 'statutory_authority' | 'landlord_agent' | 'head_tenant_sublease';
  open_receivable_cents: number;
  prorated_final_rent_cents: number;
  prepaid_rent_refund_cents: number;
  accrued_utility_cents: number;
  holdback_buffer_cents?: number;
  kitty_refund_cents: number;
  bond_held_cents: number;
  cash_bond_refund_cents: number;
  net_cash_to_resident_cents: number;
  osko_settlement_memo?: string | null;
  status: 'DRAFT' | 'PENDING_CONFIRMATION' | 'HOLDING_UTILITY_TRUEUP' | 'SETTLED' | 'CANCELLED';
}

export interface BankAccount {
  id: string;
  bank_connection_id: string;
  owner_resident_id: string;
  display_name: string;
  account_type: string;
  ownership_type: string;
  account_mode: 'MIXED_PERSONAL' | 'DEDICATED_HOUSE';
  is_mixed_account: boolean;
  currency: string;
  bsb?: string | null;
  account_number_masked?: string | null;
  payid_type?: string | null;
  payid_value?: string | null;
  csv_bank_preset?: string | null;
  balance_cents?: number | null;
  is_active: boolean;
}

export interface BankConnection {
  id: string;
  source_adapter: string;
  institution_name: string;
  label: string;
  connection_owner_id: string;
  status: string;
  accounts: BankAccount[];
  last_sync_at?: string | null;
  cdr_consent_expires_at?: string | null;
  cdr_renewal_url?: string | null;
  last_consent_reminder_stage?: string | null;
}

export interface BankTransactionEvent {
  event_id: string;
  source_adapter: string;
  trust_level: TrustLevel;
  status: 'HELD' | 'PENDING_TENTATIVE' | 'SETTLED' | 'DELETED';
  account_id: string;
  direction: 'credit' | 'debit';
  amount_cents: number;
  currency: string;
  occurred_at: string;
  settled_at: string | null;
  running_balance_cents: number | null;
  counterparty_name: string | null;
  description: string;
  payment_rail: string;
  bpay_biller_code: string | null;
  bpay_crn: string | null;
  osko_reference: string | null;
  visibility_scope: 'PRIVATE_QUARANTINE' | 'SHARED_HOUSE';
}

export interface ReconciliationCandidate {
  transaction: BankTransactionEvent;
  candidate_bill_ids: string[];
  candidate_resident_id?: string | null;
  match_confidence: number;
  reason: string;
}

export interface CashflowForecastResponse {
  currency: string;
  horizon_days: number;
  starting_pool_cents: number;
  projected_lowest_cents: number;
  lowest_balance_date: string;
  shortfall_cents: number;
  daily_points: Array<{
    date: string;
    projected_balance_cents: number;
    inflows_cents: number;
    outflows_cents: number;
  }>;
  at_risk_bills: Array<{
    bill_id: string;
    vendor_name: string;
    due_date: string;
    amount_cents: number;
  }>;
}

export interface BankTransactionRule {
  id: string;
  name: string;
  priority: number;
  match_regex: string;
  action_type: 'auto_promote_shared' | 'auto_dismiss_private' | 'tag_vendor' | 'tag_resident';
  is_active: boolean;
}

export interface BankTransactionSplit {
  id: string;
  bank_tx_event_id: string;
  split_label: string;
  amount_cents: number;
  visibility_scope: 'PRIVATE_QUARANTINE' | 'SHARED_HOUSE';
  bill_id?: string | null;
  resident_id?: string | null;
  created_at: string;
}

export interface ChoreDefinition {
  id: string;
  name: string;
  description?: string | null;
  effort_points: number;
  assignment_mode: 'round_robin' | 'effort_normalized_least_done' | 'claimable_pool';
  recurrence_rrule?: string | null;
  schedule_type?: string;
  nfc_tag_id?: string | null;
  is_active: boolean;
}

export interface ChoreOccurrence {
  id: string;
  chore_id: string;
  chore_name: string;
  assigned_resident_id?: string | null;
  due_at: string;
  effort_points_snapshot: number;
  status:
    | 'SCHEDULED'
    | 'SKIPPED_AWAY'
    | 'DUE'
    | 'SNOOZED'
    | 'SWAP_REQUESTED'
    | 'SWAPPED'
    | 'OVERDUE_GENTLE'
    | 'COMPLETED';
  completed_at?: string | null;
  acknowledgements?: Array<{
    id: string;
    from_resident_id: string;
    emoji: string;
    note?: string | null;
    created_at: string;
  }>;
}

export interface ConsumableItem {
  id: string;
  name: string;
  category?: string | null;
  quantity?: number | null;
  unit?: string | null;
  urgency?: 'low' | 'normal' | 'urgent';
  preferred_store?: string | null;
  stock_qty?: number | null;
  min_stock_qty?: number | null;
  barcode_ean?: string | null;
  cost_mode: 'bought_it_auto_split' | 'who_bought_last';
  funding_source?: 'equal_split' | 'house_kitty';
  status: 'NEEDED' | 'IN_STOCK' | 'ARCHIVED';
  last_bought_by_resident_id?: string | null;
  next_turn_resident_id?: string | null;
}

export interface MaintenanceTicket {
  id: string;
  title: string;
  description: string;
  category: string;
  location: string;
  severity: 'urgent' | 'high' | 'normal' | 'low';
  status: string;
  reported_by_resident_id: string;
  timeline: Array<{
    id: string;
    note: string;
    author_resident_id: string;
    created_at: string;
  }>;
  created_at: string;
}

export interface Poll {
  id: string;
  title: string;
  description?: string | null;
  ballot_type: 'named' | 'anonymous_ballot';
  quorum_bps: number;
  tie_break_rule: 'status_quo_wins' | 'reopen_discussion';
  status: 'OPEN' | 'CLOSED' | 'QUORUM_NOT_MET' | 'CANCELLED';
  closes_at: string;
  participation_count: number;
  has_voted: boolean;
  quorum_met: boolean;
  winning_option_id?: string | null;
  options: Array<{ option_id: string; label: string; vote_count: number }>;
}

export interface CalendarEvent {
  id: string;
  title: string;
  description?: string | null;
  event_type: string;
  starts_at: string;
  ends_at: string;
  all_day: boolean;
  visibility: 'PUBLIC_GUEST' | 'HOUSE';
  color_token?: string | null;
}

export interface CalendarSubscription {
  id: string;
  resident_id: string;
  include_bills: boolean;
  include_chores: boolean;
  include_meals: boolean;
  is_active: boolean;
  last_accessed_at?: string | null;
  created_at: string;
}

export interface CalendarSubscriptionCreateResponse {
  subscription: CalendarSubscription;
  feed_url: string;
}

export type AttachmentPurpose =
  | 'asset_receipt'
  | 'asset_manual'
  | 'condition_photo'
  | 'inspection_photo'
  | 'payment_proof'
  | 'consumable_receipt'
  | 'maintenance_photo';

export interface AttachmentMetadata {
  id: string;
  filename: string;
  detected_mime_type: string;
  byte_size: number;
  content_sha256: string;
  created_at: string;
}

export type ConditionReportType =
  | 'entry_condition'
  | 'routine_inspection'
  | 'exit_condition'
  | 'damage_evidence';

export type ConditionStatus =
  | 'clean_undamaged'
  | 'fair_wear'
  | 'pre_existing_defect'
  | 'needs_repair';

export interface ConditionReport {
  id: string;
  report_type: ConditionReportType;
  room_id?: string | null;
  area_label: string;
  condition_status: ConditionStatus;
  notes?: string | null;
  photo_attachment_id?: string | null;
  reported_by_resident_id: string;
  observed_at: string;
}

export interface InspectionChecklistItem {
  id: string;
  area_name: string;
  task_description: string;
  effort_points: number;
  claimed_by_resident_id?: string | null;
  is_done: boolean;
  completed_at?: string | null;
  photo_attachment_id?: string | null;
}

export interface InspectionChecklist {
  id: string;
  title: string;
  scheduled_at?: string | null;
  calendar_event_id?: string | null;
  status: 'OPEN' | 'IN_PROGRESS' | 'COMPLETED';
  items: InspectionChecklistItem[];
}

export interface MealPlan {
  id: string;
  meal_date: string;
  meal_slot: 'breakfast' | 'lunch' | 'dinner' | 'prep';
  title: string;
  cook_resident_id?: string | null;
  participant_resident_ids: string[];
  ingredients: string[];
  recipe_url?: string | null;
  notes?: string | null;
}

export interface HouseholdAsset {
  id: string;
  name: string;
  category: string;
  ownership_scope: 'SHARED_HOUSE' | 'PERSONAL_BORROWABLE' | 'PERSONAL_DO_NOT_USE' | 'LANDLORD_FIXTURE';
  owner_resident_id?: string | null;
  borrowing_policy: 'open_shared' | 'ask_first' | 'no_borrowing';
  location?: string | null;
  purchase_cost_cents?: number | null;
  currency: string;
  warranty_expires_at?: string | null;
  shutoff_notes?: string | null;
  buyout_rule: string;
}

export interface HouseRulesDocument {
  id: string;
  version: number;
  title: string;
  body_markdown: string;
  is_current: boolean;
  created_at: string;
  acknowledgements: Array<{ resident_id: string; acknowledged_at: string }>;
}

export interface Announcement {
  id: string;
  title: string;
  body_markdown: string;
  is_pinned: boolean;
  show_on_kiosk: boolean;
  author_display_name: string;
  created_at: string;
}

export interface KioskSummaryResponse {
  house_name: string;
  privacy_lock_active: boolean;
  tonights_bins?: string[];
  todays_chores: ChoreOccurrence[];
  needed_consumables: ConsumableItem[];
  announcements: Announcement[];
  upcoming_calendar_7d: CalendarEvent[];
  urgent_maintenance_count: number;
  next_bill_aggregate?: {
    category: BillCategory;
    days_until_due: number;
    total_amount_cents: number;
    currency: string;
  } | null;
}

export interface AuditEvent {
  id: number;
  timestamp_utc: string;
  actor_ha_user_id?: string | null;
  actor_resident_id?: string | null;
  actor_display_name: string;
  auth_channel: string;
  action: string;
  entity_type: string;
  entity_id: string;
  diff_json: string;
  prev_hash: string;
  event_hash: string;
}

export interface AuditVerifyResponse {
  valid: boolean;
  checked_rows: number;
  head_hash: string;
  first_broken_id?: number | null;
}

export interface VaultSecretMetadata {
  id: string;
  category: string;
  label: string;
  masked_hint: string;
  has_secret: boolean;
  key_version: number;
  expires_at?: string | null;
  updated_at: string;
}

export interface EmailAccount {
  id: string;
  label: string;
  channel_type: string;
  email_address: string;
  imap_host?: string | null;
  imap_port?: number | null;
  poll_interval_minutes: number;
  monitored_folders?: string[];
  status: string;
  last_sync_at?: string | null;
  oauth_refresh_expires_at?: string | null;
}

export type PaymentMethod = 'manual' | 'autopay' | 'direct_debit' | 'payto';

export interface VendorProfile {
  id: string;
  vendor_slug: string;
  vendor_name: string;
  category: BillCategory;
  default_currency: string;
  bpay_biller_code?: string | null;
  bpay_crn_type?: 'fixed' | 'variable' | null;
  expected_bpay_crn?: string | null;
  sender_domains?: string[];
  dkim_domains?: string[];
  bank_biller_aliases?: string[];
  default_payment_method: PaymentMethod | string;
  default_paid_by_resident_id?: string | null;
  default_split_rule?: Record<string, unknown>;
  auto_approve_enabled: boolean;
  auto_approve_threshold?: number;
  pdf_password_vault_secret_id?: string | null;
  template_id?: string | null;
}

export interface SensorBinding {
  entity_id: string;
  domain: string;
  purpose: string;
  retention_policy: string;
  opt_in_owner_resident_id: string | null;
  device_label?: string | null;
  resident_name?: string | null;
  meter_kind?: MeterKind | null;
  attribution_pct_bps?: number | null;
  source?: string | null;
}

export interface SensorTransparencyResponse {
  bindings: SensorBinding[];
}

export interface ResidentPrivacySettings {
  resident_id: string;
  presence_away_opt_in: boolean;
  ha_person_entity_id?: string | null;
  presence_status: 'HOME' | 'AWAY';
  away_since_date?: string | null;
  submeter_attribution_opt_in: boolean;
  ha_submeter_entity_ids?: string[];
}
