import { api } from './base';

export type FinanceRow = Record<string, unknown>;
export interface FinanceBatch {
  id: string | number;
  status: string;
  cutoff?: string | null;
  as_of?: string | null;
  source_version?: string | null;
  formula_version?: string | null;
  verified_at?: string | null;
  created_at?: string | null;
  verification?: { state?: string; difference_count?: number };
}

export function financeBatchReviewState(batch?: FinanceBatch | null): string {
  if (!batch) return 'empty';
  if (batch.status === 'published') return 'published';
  const review = batch.verification;
  if (['financial_blocked', 'verified_preview'].includes(review?.state || '') && review?.difference_count === 0) {
    return review!.state!;
  }
  if (['failed', 'verification_failed'].includes(review?.state || '')) return 'verification_failed';
  return review?.state === 'awaiting_feishu' ? 'awaiting_feishu' : batch.status;
}
export interface UnifiedFinanceStatus {
  mode: 'shadow';
  production_unchanged: boolean;
  active_version_id?: string | number | null;
  published_version_id?: string | number | null;
  reviewed_batch?: FinanceBatch | null;
  latest_batch?: FinanceBatch | null;
  batch?: FinanceBatch | null;
  batches?: FinanceBatch[];
  pending_notes_count?: number;
  attention_notes_count?: number;
  note_revision?: number;
  processed_note_revision?: number;
  catalog_revision?: number;
  recalculation?: { state?: string; pending?: boolean; revision?: number; completed_revision?: number;
    last_run_state?: string | null; last_batch_id?: string | number | null; error_code?: string | null };
  message?: string;
}
export interface FinanceCatalogTable {
  table_key: string;
  name: string;
  base_key: string;
  classification?: string;
  kind?: string;
  catalog_group?: string;
  dataset?: string | null;
  result_role?: string;
  source_datasets?: string[];
  source_refs?: { file: string; line: number }[];
  feishu_url?: string | null;
  retained_notes_url?: string | null;
  feishu_table_id?: string | null;
  binding_status?: string;
  read_only: boolean;
  allowed_note: boolean;
}
export interface FinanceBaseLimit {
  base_key: string;
  name: string;
  target_limit: number;
  hard_limit: number;
  planned_total: number;
}
export interface UnifiedFinanceCatalog {
  catalog_version: string;
  result_table_count: number;
  tables: FinanceCatalogTable[];
  support_tables: FinanceCatalogTable[];
  base_limits: FinanceBaseLimit[];
  directories?: { table_key: string; name?: string; feishu_url?: string | null; binding_status?: string }[];
}
export interface FinanceResults {
  batch_id: string | number;
  table_key: string;
  status: string;
  cutoff?: string | null;
  as_of?: string | null;
  rows: FinanceRow[];
  total: number;
  offset: number;
  limit: number;
  totals?: Record<string, unknown>;
  source_dates?: FinanceRow[] | Record<string, unknown>;
  verification?: { state?: string; difference_count?: number; can_publish?: boolean };
  published_version_id?: string | number | null;
  message?: string;
  dataset?: string;
  overall_incomplete?: boolean;
  known_subtotals?: Record<string, unknown>;
  missing_months?: string[];
  financial_status?: string;
  available_years?: number[];
  report_year?: number;
  selected_year?: number;
}
export interface FinanceQuery {
  table_key: string;
  offset?: number;
  limit?: number;
  from_month?: string;
  to_month?: string;
  year?: number;
  category?: string;
  review_only?: boolean;
}
export function financeResultReviewState(result?: FinanceResults | null): string {
  if (!result) return 'empty';
  // Source-specific failures must remain visible even after batch verification.
  if (result.status !== 'draft') return result.status;
  return financeBatchReviewState({ id: result.batch_id, status: result.status, verification: result.verification });
}
export interface FinanceNoteInput {
  batch_id: string;
  table_key: string;
  row_id: string;
  note: string;
  expected_row_version: number;
  force_revision?: boolean;
}

export type FinanceMetric = 'gross_cents' | 'refund_cents' | 'revenue_cents' | 'order_cost_cents'
  | 'period_cost_cents' | 'fixed_cost_cents' | 'rent_cents' | 'cost_cents' | 'profit_cents';
export interface FinanceDrilldownScope {
  batchId: string;
  metric: FinanceMetric;
  scope: 'month' | 'period';
  year: number;
  from_month: string;
  to_month: string;
}
export interface FinanceDrilldownRow extends FinanceRow {
  id: string; month: string; category: string | null; scope: string; order_id?: string | null;
  source_row_id: string; amount_cents: number | null; contribution_cents: number | null;
  actual_cents: number | null; reserve_cents: number | null;
  evidence_status: string; source_evidence_available: boolean;
  evidence: { stored_result: FinanceRow; input_dataset: string | null; original_input: FinanceRow | null; coverage: FinanceRow[] };
}
export interface FinanceDrilldown {
  batch_id: number; cutoff: string; metric: FinanceMetric; label: string; scope: 'month' | 'period';
  selected_year: number; from_month: string; to_month: string; months: string[];
  expected_cents: number | null; detail_total_cents: number | null; known_subtotal_cents: number;
  difference_cents: number | null; matched: boolean; unknown_amount_count: number;
  missing_datasets: string[]; missing_summary_months: string[];
  missing_months?: string[]; missing_source_evidence_count: number;
  rows: FinanceDrilldownRow[]; total: number; offset: number; limit: number; note: string;
}

/** Capture the clicked batch and range; later background refreshes cannot change this source. */
export function financeDrilldownScope(batchId: string, metric: FinanceMetric, year: number | undefined,
  from = '', to = '', month?: string): FinanceDrilldownScope | undefined {
  if (!batchId || !Number.isInteger(year) || year! < 2000 || year! > 9999) return undefined;
  const first = month || from || `${year}-01`;
  const last = month || to || `${year}-12`;
  if (![first, last].every(value => /^\d{4}-(0[1-9]|1[0-2])$/.test(value) && Number(value.slice(0, 4)) === year)
    || first > last) return undefined;
  return { batchId, metric, scope: month ? 'month' : 'period', year: year!, from_month: first, to_month: last };
}

export function financeDrilldownStatus(result: FinanceDrilldown): { type: 'success' | 'warning'; message: string } {
  if (!result.months.length) return { type: 'warning', message: '本批在所选范围没有月度结果，不能按零元解释。' };
  if (result.missing_datasets.length || result.missing_summary_months?.length || result.unknown_amount_count || result.expected_cents === null || result.detail_total_cents === null)
    return { type: 'warning', message: '仍有待核金额或缺少本批来源，已知小计不代表完整合计。' };
  if (!result.matched) return { type: 'warning', message: '逐笔合计与原总数不一致，差额已保留，未新增平账记录。' };
  return { type: result.missing_source_evidence_count ? 'warning' : 'success',
    message: result.missing_source_evidence_count ? '金额合计相等，但有计算输入未存档。' : '逐笔合计与原总数相等。凭证核实状态仍以具体依据为准。' };
}

export const getUnifiedFinanceStatus = () => api.get<UnifiedFinanceStatus>('/api/unified-finance/status').then(r => r.data);
export const getUnifiedFinanceBatches = () => api.get<{ batches: FinanceBatch[] }>('/api/unified-finance/batches').then(r => r.data);
export const getUnifiedFinanceArchive = (batchId: string) =>
  api.get<Blob>(`/api/unified-finance/batches/${encodeURIComponent(batchId)}/archive`, { responseType: 'blob' }).then(r => r.data);
export const getUnifiedFinanceCatalog = () => api.get<UnifiedFinanceCatalog>('/api/unified-finance/catalog').then(r => r.data);
export const getFinanceParameters = (batchId:string) =>
  api.get<{ rules: Record<string, number> | null; master?: {url:string; version:string; rent:number; rent_start:string}; cost_switches?: Record<string,boolean>;
    fee_rows?: Array<{规则:string;设置:string;处理说明:string}>;
    coupon_windows?: Array<{start_date:string;end_date:string;estimate_rate:string;mode:string}>;
    costs?: Array<{id:string;order_id:string;month:string;rule:string;category:string;status:string;
      before_cents:number;target_cents:number;effective_cents:number|null;basis:string}>;
    orders: Array<{id:string;order_date:string;gross_cents:number|null;income_deferred:boolean}> }>(
    `/api/unified-finance/batches/${encodeURIComponent(batchId)}/parameters`).then(r=>r.data);
export const getUnifiedFinanceResults = (batchId: string, params: FinanceQuery) =>
  api.get<FinanceResults>(`/api/unified-finance/batches/${encodeURIComponent(batchId)}/results`, { params }).then(r => r.data);
export const getFinanceDrilldown = ({ batchId, ...scope }: FinanceDrilldownScope, offset = 0, limit = 50) =>
  api.get<FinanceDrilldown>(`/api/unified-finance/batches/${encodeURIComponent(batchId)}/drilldown`,
    { params: { ...scope, offset, limit } }).then(r => r.data);
export const saveUnifiedFinanceNote = (body: FinanceNoteInput) =>
  api.post<{ note_id: string; status: string; row_version?: string | number }>('/api/unified-finance/notes', body).then(r => r.data);

export interface FinanceAccountControl {
  account: string; month: string; ok: boolean; full_month: boolean; movements_verified?: boolean;
  fragment_check?: {matched_rows:number; original_rows:number; erp_without_unique_match:number};
  source_controls: Record<string, unknown>; erp_controls: Record<string, unknown>;
  issue_messages?: string[]; missing_rows: number; extra_rows: number; as_of?: string;
}
export interface FinancePeriodState {
  month: string; status: 'open' | 'closed'; revision: number;
  original_batch_id?: number | null; restated_batch_id?: number | null;
  events: { batch_id: number; operation: string; actor: string; reason: string; recorded_at: string;
    month_result: FinanceRow; delta_cents?: FinanceRow | null }[];
  readiness?: { can_close: boolean; can_restate: boolean; reasons: { code: string; message: string }[] };
}
export interface FinancePeriodAction { batch_id: number; expected_revision: number; reason: string; request_id: string }
/** NAS may use ordinary HTTP, where randomUUID is unavailable. Keep the returned ID for retries. */
export function createFinancePeriodRequestId(): string {
  return typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID()
    : `${Date.now()}-${Math.random()}`;
}
export const getFinanceAccountControls = (batchId: string) => api.get<{
  batch_id: number; months: { month: string; controls: Record<string, FinanceAccountControl> }[]; all_verified: boolean;
}>(`/api/unified-finance/batches/${encodeURIComponent(batchId)}/account-controls`).then(r => r.data);
export const getFinancePeriodStatus = () => api.get<{ periods: Omit<FinancePeriodState, 'events'>[] }>('/api/unified-finance/periods').then(r => r.data);
export const getFinancePeriod = (month: string, batchId: string) => api.get<FinancePeriodState>(
  `/api/unified-finance/periods/${encodeURIComponent(month)}`, { params: { batch_id: batchId } }).then(r => r.data);
export const getFinancePeriodReport = (month: string, view: 'original' | 'restated') => api.get<{
  view: string; months: FinanceRow[]; missing_months: string[]; totals: FinanceRow;
}>('/api/unified-finance/periods/report', { params: { from_month: month, to_month: month, view } }).then(r => r.data);
export const changeFinancePeriod = (month: string, operation: 'close' | 'restate', body: FinancePeriodAction) =>
  api.post<FinancePeriodState>(`/api/unified-finance/periods/${encodeURIComponent(month)}/${operation}`, body).then(r => r.data);

/** Poll the small status payload; unchanged status must not reload result pages. */
export function financeStatusFingerprint(status?: UnifiedFinanceStatus): string {
  if (!status) return '';
  const latest = status.latest_batch || status.batch;
  return JSON.stringify([latest?.id, latest?.status, latest?.source_version, latest?.formula_version,
    latest?.verified_at, latest?.verification?.state, latest?.verification?.difference_count,
    status.active_version_id, status.published_version_id,
    status.note_revision, status.processed_note_revision, status.catalog_revision,
    status.pending_notes_count, status.attention_notes_count]);
}

/** A draft keeps the original source and optimistic revision even after a refresh. */
export function editFinanceNoteDraft(previous: FinanceNoteInput | undefined, source: FinanceNoteInput, note: string): FinanceNoteInput {
  return { ...(previous || source), note };
}

export function restoreFinanceNoteDrafts(raw: string | null): Record<string, FinanceNoteInput> {
  if (!raw) return {};
  try {
    const stored = JSON.parse(raw);
    if (!Array.isArray(stored)) return {};
    const drafts: Record<string, FinanceNoteInput> = {};
    for (const item of stored) {
      if (!item || !['batch_id', 'table_key', 'row_id', 'note'].every(key => typeof item[key] === 'string')
        || !item.batch_id || !item.table_key || !item.row_id || item.note.length > 4000
        || !Number.isSafeInteger(item.expected_row_version) || item.expected_row_version < 0
        || typeof item.force_revision !== 'boolean') continue;
      const draft: FinanceNoteInput = { batch_id: item.batch_id, table_key: item.table_key, row_id: item.row_id,
        note: item.note, expected_row_version: item.expected_row_version, force_revision: item.force_revision };
      drafts[JSON.stringify([draft.batch_id, draft.table_key, draft.row_id])] = draft;
    }
    return drafts;
  } catch { return {}; }
}

/** No floating-point money calculations: the API supplies integral cents. */
export function firstFinanceAmount(row: FinanceRow, ...keys: string[]): unknown {
  // An explicit null means unknown; a smaller reserve is not a substitute total.
  for (const key of keys) if (row[key] !== undefined) return row[key];
  return undefined;
}

/** Display the stored forecast, never calculate it again in the browser. */
export function financeAccountAmount(row: FinanceRow): unknown {
  return firstFinanceAmount(row, 'forecast_cents', 'remaining_cash_cents', 'balance_cents',
    'amount_cents', 'reserve_cents', 'cost_cents');
}

export function financeAccountLabel(row: FinanceRow): string {
  for (const key of ['name', 'account', 'item']) {
    if (row[key] !== undefined && row[key] !== null && row[key] !== '') return String(row[key]);
  }
  if (typeof row.account_id === 'string') return row.account_id.replace(/^account:/, '');
  if (row.id === 'forecast-total') return '预计剩余现金';
  return String(row.category ?? row.id ?? '—');
}

export function financeCashFormulaText(value: string): string {
  return value === 'available_cents+receivable_cents-outstanding_cents-refund_due_cents'
    ? '可用现金 ＋ 待收净额 − 仍欠费用 − 待退款 ＝ 预计剩余现金' : value;
}

export function formatFinanceCents(value: unknown): string {
  if (typeof value !== 'number' || !Number.isSafeInteger(value)) return '待核金额';
  const negative = value < 0;
  const digits = Math.abs(value).toString().padStart(3, '0');
  const yuan = digits.slice(0, -2).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  return `${negative ? '−' : ''}¥${yuan}.${digits.slice(-2)}`;
}

export function safeFinanceLink(value?: string | null): string | undefined {
  if (!value) return undefined;
  try {
    const url = new URL(value);
    const allowed = ['feishu.cn', 'larksuite.com'].some(domain => url.hostname === domain || url.hostname.endsWith(`.${domain}`));
    return url.protocol === 'https:' && allowed && !url.username && !url.password ? url.href : undefined;
  } catch { return undefined; }
}
