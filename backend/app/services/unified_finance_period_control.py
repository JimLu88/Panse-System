"""Original-statement controls and explicit shadow-period close/restatement.

No legacy ledger writes, automatic closes, commits, network calls or notifications.
Layouts identify original cells, never supply financial control values. API callers
must obtain bytes and account binding from server-owned import archives. Missing
originals/controls remain blocking; import-job counters are not bank evidence.
"""
from __future__ import annotations

import calendar
import copy
import csv
import hashlib
import io
import json
import re
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert

from app.models.unified_finance import UnifiedFinanceBatch, UnifiedFinanceControl, UnifiedFinanceRow

TZ = timezone(timedelta(hours=8))
MONEY_FIELDS = ('revenue_cents', 'order_cost_cents', 'period_cost_cents', 'cost_cents', 'profit_cents')
CONTROL_FIELDS = ('row_count', 'income_cents', 'expense_cents', 'opening_cents', 'closing_cents')


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _month(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}', value):
        raise ValueError('invalid_month')
    first = date.fromisoformat(value + '-01')
    last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
    return first, last


def _stamp(value):
    if isinstance(value, date) and not isinstance(value, datetime):
        value = datetime.combine(value, time())
    elif not isinstance(value, datetime):
        text = str(value).strip().replace('Z', '+00:00')
        text = re.sub(r'^(\d{4})年(\d{2})月(\d{2})日', r'\1-\2-\3', text)
        value = datetime.fromisoformat(text)
    return value.replace(tzinfo=TZ) if value.tzinfo is None else value.astimezone(TZ)


def _cents(value):
    if value is None or isinstance(value, bool) or str(value).strip() == '':
        raise ValueError('missing_money')
    try:
        number = Decimal(str(value).strip().replace(',', '')) * 100
        if not number.is_finite() or number != number.to_integral_value() or abs(number) >= 10**15:
            raise ValueError('money_not_exact_fen')
        return int(number)
    except InvalidOperation as exc:
        raise ValueError('invalid_money') from exc


def _integer(value):
    if type(value) is not int or abs(value) >= 10**15:
        raise ValueError('invalid_integer_fen')
    return value


def _kind(value):
    value = str(value or '').strip()
    return '分账' if value == '交易分账' else value


def _cell(grid, selector):
    """1-based row/column, optional one-capture regex for a labelled cell."""
    if not isinstance(selector, dict):
        raise ValueError('missing_original_control_cell')
    if selector.get('operation') == 'sum_counts':
        # Add only the two literal official income/expense counts; never use
        # parsed transaction counts to fill an absent original summary.
        cells = selector.get('cells')
        if not isinstance(cells, list) or len(cells) != 2:
            raise ValueError('invalid_original_count_cells')
        values = [Decimal(str(_cell(grid, cell))) for cell in cells]
        if any(not v.is_finite() or v < 0 or v != v.to_integral_value() for v in values):
            raise ValueError('invalid_source_row_count')
        return sum(values)
    row, col = selector.get('row'), selector.get('column')
    if type(row) is not int or type(col) is not int or row < 1 or col < 1:
        raise ValueError('invalid_original_control_cell')
    try:
        value = grid[row - 1][col - 1]
    except IndexError as exc:
        raise ValueError('original_control_cell_absent') from exc
    if selector.get('pattern'):
        matches = re.findall(selector['pattern'], str(value))
        if len(matches) != 1 or not isinstance(matches[0], str):
            raise ValueError('original_control_cell_ambiguous')
        value = matches[0]
    return value


def build_statement_evidence(content, *, filename, expected_sha256, account, layout):
    """Parse archive bytes with explicit cell coordinates, preserving raw hash.

layout: {sheet?, data_start, data_end, columns:{transaction_no,date,kind,
 amount?,direction?,income?,expense?,balance?}, controls:{coverage_start,
 coverage_end,row_count,income_cents,expense_cents,opening_cents,closing_cents}}
Column numbers/cell coordinates are 1-based; monetary cells contain yuan.
No control is inferred from transaction rows. Missing controls are reported.
"""
    sha = hashlib.sha256(content).hexdigest()
    if not expected_sha256 or sha != expected_sha256:
        raise ValueError('original_file_hash_mismatch')
    if not isinstance(account, str) or not account.strip():
        raise ValueError('archive_account_binding_missing')
    if filename.lower().endswith(('.xlsx', '.xlsm')):
        import openpyxl
        workbook = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=False)
        try:
            sheet = layout.get('sheet')
            if not sheet or sheet not in workbook.sheetnames:
                raise ValueError('original_sheet_unidentified')
            grid = [list(row) for row in workbook[sheet].iter_rows(values_only=True)]
        finally:
            workbook.close()
    else:
        try:
            text = content.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = content.decode('gb18030')
        grid = list(csv.reader(io.StringIO(text)))
    issues, controls, rows = [], {}, []
    statistics = layout.get('basis') == 'transaction_statistics'
    required = CONTROL_FIELDS[:3] if statistics else CONTROL_FIELDS
    for key in ('coverage_start', 'coverage_end') + required:
        try:
            value = _cell(grid, layout.get('controls', {}).get(key))
            if key.startswith('coverage_'):
                value = _stamp(value).isoformat()
            elif key == 'row_count':
                n = Decimal(str(value))
                if not n.is_finite() or n < 0 or n != n.to_integral_value():
                    raise ValueError('invalid_source_row_count')
                value = int(n)
            else:
                value = _cents(value)
                if key == 'expense_cents' and layout.get('controls', {}).get(key, {}).get('magnitude'):
                    value = abs(value)
            controls[key] = value
        except (ValueError, TypeError, InvalidOperation):
            issues.append('missing_or_invalid_control:' + key)
    start, end = layout.get('data_start'), layout.get('data_end')
    if type(start) is not int or type(end) is not int or start < 1 or end < start - 1 or end > len(grid):
        raise ValueError('invalid_data_region')
    columns = layout.get('columns', {})
    for row_number in range(start, end + 1):
        cells = grid[row_number - 1]
        if all(v is None or str(v).strip() == '' for v in cells):
            continue
        def get(key):
            col = columns.get(key)
            if type(col) is not int or not 1 <= col <= len(cells):
                raise ValueError('missing_column:' + key)
            return cells[col - 1]
        try:
            number = str(get('transaction_no')).strip()
            # An account-opening record is counted in the official row total.
            # Its unique ledger ID is not a business transaction number.
            opening = (not number and account == '企业号' and row_number == start
                       and 'ledger_id' in columns and 'amount' not in columns
                       and str(get('kind')).strip() == '账户开户'
                       and re.fullmatch('[0-9]{15,24}', str(get('ledger_id')).strip())
                       and all(_cents(get(k)) == 0 for k in ('income', 'expense', 'balance')))
            if opening:
                number = 'opening:' + str(get('ledger_id')).strip()
            if not number or number.startswith('='):
                raise ValueError('invalid_transaction_identity')
            when = _stamp(get('date')).isoformat()
            if statistics:
                # This export describes transactions, not wallet movements.
                # Its refund column already reduces the original purchase;
                # neutral refund records must not reduce the summary twice.
                amount, refund = _cents(get('amount')), _cents(get('refund'))
                direction = str(get('direction')).strip()
                status, fund_status = str(get('status')).strip(), str(get('fund_status')).strip()
                if amount < 0 or not 0 <= refund <= amount or direction not in ('收入', '支出', '不计收支'):
                    raise ValueError('invalid_transaction_statistics')
                pending_request = (direction == '支出' and fund_status == '待支出'
                                   and status == '已申请代付' and refund == 0)
                if direction in ('收入', '支出') and fund_status != '已'+direction and not pending_request:
                    raise ValueError('unsettled_transaction_statistics')
                rows.append({'transaction_no': number, 'kind': _kind(get('kind')),
                    'timestamp': when, 'original_amount_cents': amount,
                    'refund_cents': refund, 'direction': direction,
                    'status': status, 'fund_status': fund_status,
                    'statistics_income_cents': amount-refund if direction == '收入' else 0,
                    'statistics_expense_cents': amount-refund if direction == '支出' and not pending_request else 0,
                    'original_row': row_number})
                if pending_request:
                    rows[-1]['pending_expense_cents'] = amount
                continue
            if 'amount' in columns:
                amount = _cents(get('amount'))
                if 'direction' in columns:
                    direction = str(get('direction')).strip()
                    if direction not in ('收入', '支出') or amount < 0:
                        raise ValueError('unproven_cash_direction')
                    amount *= -1 if direction == '支出' else 1
            else:
                income_raw, expense_raw = get('income'), get('expense')
                empty = lambda value: value is None or str(value).strip()==''
                if empty(income_raw) and empty(expense_raw):
                    raise ValueError('missing_income_and_expense')
                income = _cents(income_raw) if not empty(income_raw) else 0
                expense = _cents(expense_raw) if not empty(expense_raw) else 0
                if layout.get('expense_column_magnitude'):
                    expense = abs(expense)
                if income < 0 or expense < 0 or (income and expense):
                    raise ValueError('ambiguous_income_expense')
                amount = income - expense
            balance = _cents(get('balance')) if 'balance' in columns else None
            rows.append({'transaction_no': number, 'kind': _kind(get('kind')),
                'timestamp': when, 'amount_cents': amount, 'balance_cents': balance,
                'original_row': row_number})
            if opening:
                rows[-1]['opening_marker'] = True
        except (ValueError, TypeError, KeyError):
            issues.append('invalid_original_row:' + str(row_number))
    measured = {'row_count': len(rows),
        'income_cents': sum(r['statistics_income_cents'] if statistics else max(r['amount_cents'], 0) for r in rows),
        'expense_cents': sum(r['statistics_expense_cents'] if statistics else max(-r['amount_cents'], 0) for r in rows)}
    for key, value in measured.items():
        # A missing original total is already reported as missing. It is not
        # evidence of a conflicting amount and must not create a second alarm.
        if key in controls and controls[key] != value:
            issues.append('original_control_mismatch:' + key)
    if all(k in controls for k in ('opening_cents', 'income_cents', 'expense_cents', 'closing_cents')):
        if controls['opening_cents'] + controls['income_cents'] - controls['expense_cents'] != controls['closing_cents']:
            issues.append('original_balance_not_closed')
    if 'coverage_start' in controls and 'coverage_end' in controls:
        begin, finish = map(_stamp, (controls['coverage_start'], controls['coverage_end']))
        if finish < begin or any(not begin <= _stamp(r['timestamp']) <= finish for r in rows):
            issues.append('original_coverage_conflict')
    result = {'schema': 'unified.statement-evidence.v1', 'account': account, 'filename': filename,
        'sha256': sha, 'layout': copy.deepcopy(layout), 'controls': controls, 'measured': measured,
        'rows': rows, 'issues': sorted(set(issues)), 'ok': not issues}
    if statistics:
        signatures=[digest({k:v for k,v in r.items() if k!='original_row'}) for r in rows]
        if len(set(signatures)) != len(signatures):
            result['issues']=sorted(set(result['issues']+['duplicate_rows_inside_original']))
            result['ok']=False
        result.update(basis='transaction_statistics', cash_statement_verified=False,
            statistics_formula='收入/支出分别按原交易金额减该行成功退款；不计收支行保留原金额，不重复加减统计')
        pending = [r for r in rows if 'pending_expense_cents' in r]
        if pending:
            result['statistics_formula'] += ('；已申请代付待支出'+str(len(pending))+'笔，'
                +str(Decimal(sum(r['pending_expense_cents'] for r in pending))/100)+'元，仅计交易笔数，未计已付支出')
    result['evidence_hash'] = digest(result)
    return result


def _cash_projection(row, account):
    identity = row.get('id')
    if identity is None or not str(identity):
        raise ValueError('missing_cash_source_identity')
    return {'id': 'alipay:' + str(identity), 'account_id': 'account:' + account,
        'date': _stamp(row.get('transaction_time')).date().isoformat(), 'amount_cents': _cents(row.get('amount'))}


def cash_digest(rows):
    items = [{key: r[key] for key in ('id', 'account_id', 'date', 'amount_cents')} for r in rows]
    return digest(sorted(items, key=lambda x: x['id']))


def reconcile_account_month(*, account, month, documents, cash_rows, as_of=None):
    """Compare original monthly files with raw ERP cash, retaining both signs.

Each accepted document must cover exactly the requested calendar month. Multiple
identical exports are deduplicated; different full exports must agree entirely.
Partial/daily exports remain pending until an actual complete monthly statement
or an explicitly supported coverage adapter is supplied. No guessed boundaries.
"""
    first, last = _month(month)
    target = datetime.combine(last,time(23,59,59),TZ)
    if as_of is not None:
        cutoff = _stamp(as_of)
        if isinstance(as_of, str) and len(as_of)==10:
            cutoff = cutoff.replace(hour=23,minute=59,second=59)
        target = min(target,cutoff)
    if target.date()<first:raise ValueError('cutoff_before_requested_month')
    issues, accepted, source, statistics = [], [], None, []
    fragments = {}
    for document in documents:
        if document.get('account') != account:
            continue
        if document.get('evidence_hash') != digest({k: v for k, v in document.items() if k != 'evidence_hash'}):
            issues.append('statement_evidence_changed'); continue
        c = document['controls']
        try:
            begin, end = _stamp(c['coverage_start']), _stamp(c['coverage_end'])
        except (KeyError, ValueError, TypeError):
            issues.append('statement_coverage_missing'); continue
        # Preserve partial original evidence without treating it as full-month balances.
        if (document.get('basis') != 'transaction_statistics' and begin <= target
                and end >= datetime.combine(first,time(),TZ)
                and not set(document.get('issues',[])).difference({
                    'missing_or_invalid_control:opening_cents','missing_or_invalid_control:closing_cents'})
                and all(type(c.get(k)) is int and c[k] == document.get('measured',{}).get(k)
                        for k in ('row_count','income_cents','expense_cents'))
                and c['row_count'] == len(document.get('rows',[]))):
            for r in document['rows']:
                if r.get('opening_marker'):
                    continue
                when = _stamp(r['timestamp'])
                if (begin <= when <= min(end,target) and when.date() >= first
                        and type(r.get('amount_cents')) is int and r.get('transaction_no')):
                    key=(r['transaction_no'],r['kind'],when.isoformat(),r['amount_cents'],r.get('balance_cents'))
                    fragments.setdefault(key,set()).add(document['sha256'])
        # Alipay enterprise statements can end at the exclusive midnight
        # boundary. Retain the literal header and reject any spillover row.
        exclusive_end = (account == '企业号' and document.get('parser') == 'automatic-alipay-v1'
            and document.get('layout', {}).get('expense_column_magnitude') is True
            and document.get('basis') != 'transaction_statistics'
            and target == datetime.combine(last, time(23, 59, 59), TZ)
            and end == target + timedelta(seconds=1)
            and all(begin <= _stamp(r['timestamp']) <= target for r in document['rows']))
        if begin.date() != first or begin.time() != time() or (end != target and not exclusive_end):
            continue
        if document.get('basis') == 'transaction_statistics':
            statistics.append({'sha256':document['sha256'], 'ok':document.get('ok') is True,
                'issues':list(document.get('issues', [])), 'controls':c, 'measured':document['measured']})
            continue
        if not document.get('ok') or document.get('issues'):
            issues.extend(document.get('issues') or ['statement_not_verified'])
        signature = [(r['transaction_no'], r['kind'], r['timestamp'], r['amount_cents'], r['balance_cents']) for r in document['rows'] if not r.get('opening_marker')]
        if len(set(signature)) != len(signature):
            issues.append('duplicate_rows_inside_original')
        current = {'rows': sorted(signature), 'controls': c, 'opening_markers':len(document['rows'])-len(signature)}
        if source is not None and source != current:
            issues.append('conflicting_full_month_statements')
        source = current
        accepted.append(document)
    if not accepted:
        issues.append('full_month_original_statement_missing')
        if statistics:
            issues.append('transaction_statistics_not_cash_statement')
    observed, projections, seen_ids = [], [], set()
    for row in cash_rows:
        if row.get('account') != account:
            continue
        try:
            when = _stamp(row.get('transaction_time'))
            if not datetime.combine(first,time(),TZ) <= when <= target:
                continue
            projected = _cash_projection(row, account)
            if projected['id'] in seen_ids:
                raise ValueError('duplicate_cash_identity')
            seen_ids.add(projected['id']); projections.append(projected)
            observed.append((str(row['transaction_no']).strip(), _kind(row.get('transaction_type')),
                when.isoformat(), projected['amount_cents'], _cents(row['balance']) if row.get('balance') is not None else None))
        except (ValueError, TypeError, KeyError):
            issues.append('invalid_or_undated_erp_cash')
    source_rows = source['rows'] if source else []
    # A source without per-transaction balances still has independent opening/
    # closing controls. Do not falsely reject ERP's additional balance evidence.
    use_balance = bool(source_rows) and all(r[4] is not None for r in source_rows)
    keys = lambda rows: Counter(tuple(r if use_balance else r[:4]) for r in rows)
    # No accepted original is an unavailable comparison, not a zero statement.
    # Keep ERP amounts visible without labelling every real row an extra entry.
    missing, extra = (keys(source_rows) - keys(observed), keys(observed) - keys(source_rows)) if source is not None else (Counter(), Counter())
    if missing: issues.append('original_rows_missing_or_changed_in_erp')
    if extra: issues.append('erp_rows_absent_from_original')
    totals = {'row_count': len(observed), 'income_cents': sum(max(r[3],0) for r in observed),
        'expense_cents': sum(max(-r[3],0) for r in observed)}
    c = source['controls'] if source else {}
    for key, value in totals.items():
        if key == 'row_count' and source:
            value += source['opening_markers']
        if key in c and c[key] is not None and c[key] != value:
            issues.append('erp_control_mismatch:' + key)
    result = {'account': account, 'month': month, 'as_of':target.isoformat(),
        'full_month':target==datetime.combine(last,time(23,59,59),TZ),
        'ok': not issues, 'issues': sorted(set(issues)),
        'documents': sorted(set(d['sha256'] for d in accepted)), 'source_controls': c,
        'erp_controls': totals, 'missing_rows': sum(missing.values()) if source is not None else None,
        'extra_rows': sum(extra.values()) if source is not None else None,
        'cash_digest': cash_digest(projections), 'cash_ids': sorted(seen_ids)}
    if fragments:
        # One original movement can appear in overlapping exports. Never
        # certify the balance or allocate an ambiguous duplicate.
        count = Counter(observed)
        matched = [key for key in fragments if count[key] == 1]
        result['fragment_check'] = dict(original_rows=len(fragments), matched_rows=len(matched),
            unmatched_rows=len(fragments)-len(matched), erp_without_unique_match=len(observed)-len(matched),
            matched_net_cents=sum(key[3] for key in matched),
            document_hashes=sorted(set().union(*fragments.values())))
    if statistics:
        result['transaction_statistics'] = statistics
    # The bank includes its zero-value account-opening marker in its control
    # count. Only actual movements are compared against the cash ledger.
    result['movements_verified'] = bool(accepted) and not missing and not extra and all(
        c.get(k) == v + (source['opening_markers'] if k == 'row_count' else 0)
        for k, v in totals.items()) and set(issues) <= {
            'missing_or_invalid_control:opening_cents', 'missing_or_invalid_control:closing_cents'}
    result['control_hash'] = digest(result)
    return result


def auto_statement_evidence(content, *, filename, expected_sha256, account):
    """Identify existing personal/enterprise Alipay headers and original totals.

Missing bank opening/closing values are kept missing. Transaction sums are never
inserted into absent official summary cells to manufacture a successful control.
"""
    from app.services import tabular
    if filename.lower().endswith(('.xlsx','.xlsm')):
        import openpyxl
        workbook=openpyxl.load_workbook(io.BytesIO(content),read_only=True,data_only=False)
        try:
            populated=0
            for sheet in workbook:
                has_data=False
                for row in sheet.iter_rows(values_only=True):
                    has_data |= any(v is not None for v in row)
                    if any(isinstance(v,str) and v.startswith('=') for v in row):
                        raise ValueError('formula_valued_original_statement')
                populated += int(has_data)
            if populated!=1:raise ValueError('ambiguous_original_statement_sheets')
        finally:workbook.close()
    # tabular already handles retained CSV ZIPs and XLSX; SHA always binds the
    # original archived bytes, while the generated layout names original cells.
    text = tabular.to_csv_text(content,filename)
    grid=list(csv.reader(io.StringIO(text)))
    header_index=None
    for i,row in enumerate(grid):
        joined=','.join(str(v) for v in row)
        if ('账务流水号' in joined and '账户余额' in joined) or ('收/支' in joined and ('交易号' in joined or '交易订单号' in joined)) or ('交易流水号' in joined and '收支金额' in joined):
            header_index=i;break
    if header_index is None:raise ValueError('unrecognized_original_alipay_header')
    header=[str(v).strip() for v in grid[header_index]]
    enterprise=any('账务流水号' in h for h in header)
    aliases={'transaction_no':('业务流水号',) if enterprise else ('交易号','交易订单号','交易流水号'),
        'date':('发生时间','交易创建时间','交易时间'),'kind':('业务类型','交易类型','类型','交易分类'),
        'amount':('收支金额','金额（元）','金额(元)','金额'),'income':('收入金额',),
        'expense':('支出金额',),'direction':('收/支',),'balance':('账户余额','余额'),
        'refund':('成功退款（元）','成功退款(元)'), 'status':('交易状态',), 'fund_status':('资金状态',)}
    columns={}
    for key,labels in aliases.items():
        for label in labels:
            candidates=[i+1 for i,h in enumerate(header) if h==label or h.startswith(label+'(') or h.startswith(label+'（')]
            if len(candidates)==1:columns[key]=candidates[0];break
    if enterprise:
        columns.pop('amount',None)
        if header.count('账务流水号') == 1:
            columns['ledger_id'] = header.index('账务流水号') + 1
    for key in ('transaction_no','date','kind'):
        if key not in columns:raise ValueError('original_required_column_missing:'+key)
    data_indices=[]
    for i in range(header_index+1,len(grid)):
        row=grid[i]
        # XLSX pads footer cells to the table width. These literal official
        # summary/separator labels still belong outside the transaction region.
        first_cell=str(row[0]).strip() if row else ''
        if re.match(r'^[#\s]*(?:-{3,}|账务明细列表结束|(?:共计|总共|总计|共)\s*\d+\s*(?:笔|条)|(?:已收入|已支出|待收入|待支出|收入合计|支出合计|期初余额|期末余额|起始余额|结束余额|导出时间)\s*[:：])',first_cell):
            continue
        # Official business IDs may contain |, _R, or letters. Bound the data
        # region by the complete row shape, not a numeric-only ID: otherwise
        # valid first/last rows disappear before validation and reconciliation.
        # Keep malformed identities/dates inside the region so the parser above
        # reports them instead of silently turning an invalid row into no row.
        if len(row)>=max(columns.values()) and any(
                str(row[columns[key]-1]).strip() for key in ('transaction_no','date','kind')):
            data_indices.append(i)
    first=data_indices[0]+1 if data_indices else header_index+2
    last=data_indices[-1]+1 if data_indices else first-1
    layout={'data_start':first,'data_end':last,'columns':columns,'controls':{},'expense_column_magnitude':enterprise}
    if not enterprise and 'balance' not in columns and all(k in columns for k in ('direction','refund','status','fund_status')):
        layout['basis'] = 'transaction_statistics'
    outside=[(r+1,c+1,str(value)) for r,row in enumerate(grid) for c,value in enumerate(row)
        if r<header_index or r+1>last]
    date_pattern=r'(20\d{2}(?:-\d{2}-\d{2}|年\d{2}月\d{2}日)(?:[ T]\d{2}:\d{2}:\d{2})?)'
    date_selectors=[]
    for r,c,value in outside:
        if not any(x in value for x in ('起始','终止','开始','结束','起止','统计时间','查询时间')):continue
        matches=list(re.finditer(date_pattern,value))
        for match in matches:
            # Exact escaped context before/after selects one occurrence even
            # when a single original header cell contains both endpoints.
            prefix=re.escape(value[:match.start()]);suffix=re.escape(value[match.end():])
            date_selectors.append({'row':r,'column':c,'pattern':'^'+prefix+date_pattern+suffix+'$'})
    if len(date_selectors)==2:
        layout['controls'].update(coverage_start=date_selectors[0],coverage_end=date_selectors[1])
    patterns={
        'row_count':r'(?:共计|总共|总计|总记录数|交易记录数|交易笔数|共)\s*[:：]?\s*(\d+)\s*(?:笔|条|$)',
        'income_cents':r'(?:已收入|收入合计|总收入|收入总额|收入金额合计)\s*(?:\([^)]*\)|（[^）]*）)?\s*[:：]?\s*([+-]?\d+(?:\.\d+)?)\s*(?:元|$)',
        'expense_cents':r'(?:已支出|支出合计|总支出|支出总额|支出金额合计)\s*(?:\([^)]*\)|（[^）]*）)?\s*[:：]?\s*([+-]?\d+(?:\.\d+)?)\s*(?:元|$)',
        'opening_cents':r'(?:期初余额|起始余额)\s*(?:\([^)]*\)|（[^）]*）)?\s*[:：]?\s*([+-]?\d+(?:\.\d+)?)\s*(?:元|$)',
        'closing_cents':r'(?:期末余额|结束余额)\s*(?:\([^)]*\)|（[^）]*）)?\s*[:：]?\s*([+-]?\d+(?:\.\d+)?)\s*(?:元|$)'}
    for key,pattern in patterns.items():
        candidates=[{'row':r,'column':c,'pattern':pattern} for r,c,value in outside if len(re.findall(pattern,value))==1]
        # CSV/XLSX exports also split a summary label and its literal value
        # across adjacent cells. The value must physically exist in that cell.
        label_pattern=pattern.split(r'\s*')[0]
        for r,c,value in outside:
            if re.fullmatch(r'[#\s]*'+label_pattern+r'\s*[:：]?\s*',value):
                if c<len(grid[r-1]) and str(grid[r-1][c]).strip():
                    candidates.append({'row':r,'column':c+1})
        if len(candidates)==1:layout['controls'][key]=candidates[0]
    # Actual retained Alipay exports use "收入合计：5笔，共23032.21元"
    # or two cells "已收入:5笔,100000.00元". Preserve cell provenance and
    # reject duplicate labels instead of choosing one convenient total.
    official_counts={}
    for key,label in (('income_cents',r'(?:已收入|收入合计)'),
                      ('expense_cents',r'(?:已支出|支出合计)')):
        candidates=[]
        counts=[]
        prefix=r'^[#\s]*'+label+r'\s*[:：]\s*'
        count_pattern=prefix+r'(\d+)\s*笔(?:\s*[,，]\s*共.*|\s*)$'
        amount_pattern=prefix+r'\d+\s*笔\s*[,，]\s*共\s*([+-]?\d+(?:\.\d+)?)\s*元\s*$'
        for r,c,value in outside:
            if re.fullmatch(count_pattern,value):
                counts.append({'row':r,'column':c,'pattern':count_pattern})
            if re.fullmatch(amount_pattern,value):
                candidates.append({'row':r,'column':c,'pattern':amount_pattern})
            elif re.fullmatch(prefix+r'\d+\s*笔\s*',value) and c<len(grid[r-1]):
                next_value=str(grid[r-1][c])
                money_pattern=r'^\s*([+-]?\d+(?:\.\d+)?)\s*元\s*$'
                if re.fullmatch(money_pattern,next_value):
                    candidates.append({'row':r,'column':c+1,'pattern':money_pattern})
        if len(counts)==1:official_counts[key]=counts[0]
        if candidates:
            if key in layout['controls'] or len(candidates)!=1:
                layout['controls'].pop(key,None)
            else:
                layout['controls'][key]=candidates[0]
                if enterprise and key=='expense_cents':
                    layout['controls'][key]['magnitude']=True
    if enterprise and 'row_count' not in layout['controls'] and len(official_counts)==2:
        layout['controls']['row_count']={'operation':'sum_counts',
            'cells':[official_counts['income_cents'],official_counts['expense_cents']]}
    # Parse converted cells, then bind the evidence to original archive bytes.
    converted=text.encode('utf-8')
    result=build_statement_evidence(converted,filename='normalized.csv',
        expected_sha256=hashlib.sha256(converted).hexdigest(),account=account,layout=layout)
    original_hash=hashlib.sha256(content).hexdigest()
    if not expected_sha256 or original_hash!=expected_sha256:raise ValueError('original_file_hash_mismatch')
    result.update(filename=filename,sha256=original_hash,parser='automatic-alipay-v1',
        converted_sha256=hashlib.sha256(converted).hexdigest())
    result['evidence_hash']=digest({k:v for k,v in result.items() if k!='evidence_hash'})
    return result


def legacy_enterprise_archives(tables, read_archive=None):
    """Re-bind unlabeled Alipay originals by exact header, never by file name alone.

    Store archive hashes and ERP row references only. Never publish the account.
    """
    from app.services import tabular
    from collections import defaultdict
    from zipfile import BadZipFile
    records = [f for f in tables.get('imported_files', []) if f.get('kind') == 'alipay'
               and re.fullmatch(r'账单_signcustomer_\d{4}-\d{2}(?:-\d{2})?\.zip|企业号_资金明细_\d{4}-\d{2}\.csv',
                                f.get('original_filename') or '')]
    def label(f):
        s = f.get('row_summary')
        return s.get('account') if isinstance(s, dict) else None
    if not any(not label(f) for f in records):
        return {}
    if read_archive is None:
        from app.services.import_storage import read as read_archive
    anchors, unbound = defaultdict(list), []
    for f in records:
        try:
            payload = read_archive(f['stored_path'])
            if hashlib.sha256(payload).hexdigest() != f['file_hash']:
                continue
            lines = tabular.to_csv_text(payload, f['original_filename']).splitlines()
            tags = [v.strip() for v in lines if v.strip().startswith('#账号')]
            if (not lines or lines[0].strip() != '#支付宝账务明细查询' or len(tags) != 1
                    or not re.fullmatch(r'#账号：\[[0-9]{20}\]', tags[0])):
                continue
            if label(f):
                anchors[tags[0]].append(f)
            else:
                unbound.append((tags[0], f, payload))
        except (KeyError, OSError, ValueError, TypeError, BadZipFile):
            continue
    bound, originals = [], defaultdict(list)
    for tag, f, payload in unbound:
        if {label(a) for a in anchors[tag]} != {'企业号'}:
            continue
        anchor = min(anchors[tag], key=lambda a: a['id'])
        try:
            doc = auto_statement_evidence(payload, filename=f['original_filename'],
                expected_sha256=f['file_hash'], account='企业号')
        except (KeyError, OSError, ValueError, TypeError, BadZipFile):
            continue
        c = doc['controls']
        if (doc.get('basis') == 'transaction_statistics' or
                set(doc['issues']) - {'missing_or_invalid_control:opening_cents','missing_or_invalid_control:closing_cents'}
                or c.get('row_count') != len(doc['rows'])
                or any(type(c.get(k)) is not int or c[k] != doc['measured'].get(k) for k in CONTROL_FIELDS[:3])):
            continue
        bound.append([f['id'], f['file_hash'], anchor['id'], anchor['file_hash']])
        for r in doc['rows']:
            stamp = _stamp(r['timestamp'])
            if (r.get('transaction_no') and type(r.get('balance_cents')) is int
                    and _stamp(c['coverage_start']) <= stamp < _stamp(c['coverage_end'])):
                key = (r['transaction_no'], r['kind'], r['amount_cents'], r['balance_cents'])
                originals[key].append([stamp.isoformat(), f['id'], r['original_row']])
    if not bound:
        return {}
    dates = []
    for key, rows in _enterprise_keys(tables).items():
        candidates = originals.get(key, [])
        # Identical overlapping exports repeat a line, not the movement.
        if (len(rows) != 1 or len({a[0] for a in candidates}) != 1
                or len({a[1] for a in candidates}) != len(candidates)):
            continue
        original, fid, pos = min(candidates)
        r = rows[0]
        if r.get('transaction_time') and _stamp(r['transaction_time']) == _stamp(original) + timedelta(hours=8):
            dates.append([r['id'], digest(key), r['transaction_time'], original, fid, pos])
    receipt = dict(bindings=sorted(bound), dates=sorted(dates))
    return dict(receipt, digest=digest(receipt))


def _enterprise_keys(tables):
    from collections import defaultdict
    keys = defaultdict(list)
    for r in tables.get('alipay_flows', []):
        if r.get('account') != '企业号' or not r.get('transaction_no') or r.get('balance') is None:
            continue
        try:
            key = (r['transaction_no'], _kind(r['transaction_type']), _cents(r['amount']), _cents(r['balance']))
        except (KeyError, TypeError, ValueError):
            continue
        keys[key].append(r)
    return keys


def archive_time_facts(tables, evidence):
    proof = (evidence or {}).get('enterprise_archive')
    if proof is None:
        return {}, {}
    if proof.get('digest') != digest({k:v for k,v in proof.items() if k != 'digest'}):
        raise ValueError('enterprise_archive_digest')
    docs = {f['id']: f for f in tables['imported_files'] if f.get('kind') == 'alipay'}
    aliases, dates, positions = {}, {}, set()
    for fid, sha, aid, anchor in proof['bindings']:
        if (fid in aliases or fid == aid or not re.fullmatch('[0-9a-f]{64}', sha)
                or not re.fullmatch('[0-9a-f]{64}', anchor) or sha == anchor
                or docs.get(fid, {}).get('file_hash') != sha or docs.get(aid, {}).get('file_hash') != anchor
                or (docs[fid].get('row_summary') or {}).get('account')
                or (docs[aid].get('row_summary') or {}).get('account') != '企业号'):
            raise ValueError('enterprise_archive_binding')
        aliases[fid] = sha
    unique = {digest(k):rows[0] for k,rows in _enterprise_keys(tables).items() if len(rows) == 1}
    for key, identity, stamp, corrected, fid, pos in proof['dates']:
        row = unique.get(identity, {})
        if (key in dates or fid not in aliases or (fid, pos) in positions or row.get('id') != key
                or not stamp or row.get('transaction_time') != stamp or type(pos) is not int or pos < 1
                or _stamp(stamp) != _stamp(corrected) + timedelta(hours=8)):
            raise ValueError('enterprise_archive_time_conflict')
        positions.add((fid, pos))
        dates[key] = dict(row=pos, original_erp_transaction_time=stamp, transaction_time=corrected[:10],
            original_timestamp=corrected, document_sha256=aliases[fid], archive_id=fid,
            scope='enterprise_original_beijing_time')
    return aliases, dates


def recover_statement_rows(documents, cash, cutoff):
    """Project only provably distinct legacy four-key collisions. No ERP inserts.

    Require original controls, a different posted balance *and* time, and
    a positive identity of the already imported peer. Never infer a sale,
    expense, refund or settlement from the missing movement alone.
    """
    from collections import defaultdict
    known = defaultdict(list)
    for row in cash:
        if row.get('account') != '企业号':
            continue
        try:
            k = (str(row['transaction_no']).strip(), _kind(row['transaction_type']), _cents(row['amount']))
            known[k].append((_stamp(row['transaction_time']).isoformat(), _cents(row['balance'])))
        except (ValueError, TypeError, KeyError):
            if row.get('transaction_no') and row.get('amount') is not None:
                try:
                    known[(str(row['transaction_no']).strip(), _kind(row.get('transaction_type')), _cents(row['amount']))].append((None,None))
                except ValueError:
                    pass
    candidates = defaultdict(set)
    by_stamp = defaultdict(set)
    by_balance = defaultdict(set)
    for doc in documents:
        if (doc.get('account') != '企业号' or doc.get('parser')!='automatic-alipay-v1'
                or type(doc.get('archive_id')) is not int
                or doc.get('basis')=='transaction_statistics'
                or not re.fullmatch('[a-f0-9]{64}',doc.get('sha256') or '')
                or doc.get('evidence_hash') != digest({k:v for k,v in doc.items() if k!='evidence_hash'})
                or set(doc.get('issues',[]))-{'missing_or_invalid_control:opening_cents','missing_or_invalid_control:closing_cents'}):
            continue
        c=doc['controls']
        if (c.get('row_count') != len(doc['rows']) or any(type(c.get(k)) is not int
                or c[k]!=doc['measured'].get(k) for k in ('row_count','income_cents','expense_cents'))):
            continue
        for r in doc['rows']:
            if type(r.get('balance_cents')) is not int or not r.get('transaction_no'):
                continue
            when=_stamp(r['timestamp'])
            if not (_stamp(c['coverage_start'])<=when<=_stamp(c['coverage_end']) and when.date().isoformat()<=cutoff):
                continue
            k=(r['transaction_no'],r['kind'],r['amount_cents'])
            stamp=when.isoformat();balance=r['balance_cents']
            by_stamp[k,stamp].add(balance)
            by_balance[k,balance].add(stamp)
            candidates[k,stamp,balance].add((doc['sha256'],doc['archive_id']))
    restored=[]
    for (k,stamp,balance),proofs in sorted(candidates.items()):
        peers=known.get(k,[])
        if (not peers or not k[2] or len(by_stamp[k,stamp])!=1 or len(by_balance[k,balance])!=1
                or any(not ts or ts==stamp or bal is None or bal==balance for ts,bal in peers)):
            continue
        identity='original-'+digest(['企业号',k,stamp,balance])
        receipt=[dict(sha256=h,archive_id=i) for h,i in sorted(proofs)]
        restored.append(dict(id=identity,account='企业号',transaction_no=k[0],transaction_type=k[1],
            transaction_time=stamp,amount=str(Decimal(k[2])/100),balance=str(Decimal(balance)/100),
            archive_proof=receipt))
    return restored


def capture_archive_controls(source, *, as_of, read_archive=None, months=None, account_aliases=None,
                             supplemental_events=None):
    """Read server-owned imported_files archives; no SQL writes or downloads.

Returns explicit missing-original/boundary gaps, never synthetic successful
proofs based on import counters or account_balances' legacy default zeros.
"""
    if read_archive is None:
        from app.services.import_storage import read as read_archive
    tables=source.get('tables',source)
    if account_aliases is None:
        from app.services.unified_finance_source import ACCOUNT_ALIASES
        account_aliases=ACCOUNT_ALIASES
    documents,archive_issues=[],[]
    aliases, archive_dates = archive_time_facts(tables, source.get('cash_direction_evidence'))
    for record in tables.get('imported_files',[]):
        if record.get('kind')!='alipay':continue
        summary=record.get('row_summary') or {}
        account=summary.get('account') if isinstance(summary,dict) else None
        filename=record.get('original_filename') or ''
        if not account and record.get('id') in aliases:
            account='企业号'
        if not account and filename.startswith('alipay_main_'):account='主力号'
        if not account:
            archive_issues.append({'file_id':record.get('id'),'code':'archive_account_binding_missing'});continue
        account=account_aliases.get(account,account)
        try:
            document=auto_statement_evidence(read_archive(record['stored_path']),filename=filename,
                expected_sha256=record.get('file_hash'),account=account)
            document['archive_id']=record['id']
            document['evidence_hash']=digest({k:v for k,v in document.items() if k!='evidence_hash'})
            documents.append(document)
            for issue in document['issues']:
                archive_issues.append({'file_id':record['id'],'account':account,'code':issue})
        except (ValueError,TypeError,KeyError,OSError) as exc:
            archive_issues.append({'file_id':record.get('id'),'account':account,'code':'archive_unverified:'+type(exc).__name__})
    cash=[{**r,'account':account_aliases.get(r.get('account'),r.get('account'))} for r in tables.get('alipay_flows',[])]
    canonical=source.get('normalized',{}).get('cash_events')
    canonical_by_id={str(r.get('source_id')):r for r in canonical or []}
    normalization_issues={}
    recovered={}
    direction_recovered={}
    from app.services.unified_finance_cash_direction import repayment_corrections
    corrections, _ = repayment_corrections(tables, source.get('cash_direction_evidence'))
    from app.services.unified_finance_cash_direction import migration_facts
    credits, dates, mirrors = migration_facts(tables,source.get("cash_direction_evidence"),source.get("date_evidence"))
    if archive_dates:
        # Match each frozen correction back to its physical source row.
        parsed = {(d['archive_id'], r['original_row']): r for d in documents
                  if d['archive_id'] in aliases for r in d['rows']}
        cash_by_id = {r['id']:r for r in cash}
        for key, item in archive_dates.items():
            line = parsed.get((item["archive_id"], item["row"]))
            if (not line or line['timestamp'] != item['original_timestamp']
                    or (line['transaction_no'], line['kind'], line['amount_cents'], line['balance_cents'])
                    != (cash_by_id[key]['transaction_no'], _kind(cash_by_id[key]['transaction_type']),
                        _cents(cash_by_id[key]['amount']), _cents(cash_by_id[key]['balance']))):
                raise ValueError('enterprise_archive_row_changed')
    # Earlier migration documents verified the day but had no clock.
    # Require the same date, transaction, type, amount and posted balance.
    day_only = {}
    for doc in documents:
        if doc['archive_id'] not in aliases:
            continue
        for line in doc['rows']:
            k = (line['transaction_no'], line['kind'], line['amount_cents'], line['balance_cents'], line['timestamp'][:10])
            day_only.setdefault(k, set()).add(line['timestamp'])
    dates.update(archive_dates)
    from app.services.unified_finance_cash_direction import phone_time_facts
    phone_dates = phone_time_facts(tables, source.get('cash_direction_evidence'))
    if phone_dates.keys() & (dates.keys() | mirrors.keys()):
        raise ValueError('phone_date_overlap')
    dates.update(phone_dates)
    corrections.update({str(k):v for k,v in credits.items()})
    for excluded, retained in mirrors.items():
        if ("alipay_flows:"+str(excluded) in canonical_by_id or "alipay_flows:"+str(retained) not in canonical_by_id):
            raise ValueError("migration_mirror_not_retained")
    for row in cash:
        event=canonical_by_id.get('alipay_flows:'+str(row.get('id')))
        if not event:continue
        account=row['account']
        def problem(code):normalization_issues.setdefault(account,set()).add(code)
        try:
            correction=corrections.get(str(row.get('id')))
            if correction and event.get('direction_basis') == correction and event.get('amount_cents') == correction['amount_cents']:
                # Only this private comparison copy follows revalidated original
                # evidence. The imported row and its wrong sign remain archived.
                if correction.get("basis") == "balance_withdrawal":
                    if event.get('date') != correction['transaction_time'][:10]:
                        problem('raw_normalized_cash_date_conflict')
                        continue
                    row['transaction_time'] = correction['transaction_time']
                row['amount']=str(Decimal(correction['amount_cents'])/100)
                direction_recovered.setdefault(account,[]).append({'source_id':event['source_id'],
                    'date':event['date'], 'direction_basis':copy.deepcopy(correction)})
            if _cents(row.get('amount'))!=event.get('amount_cents') or event.get('account_id')!='account:'+account:
                problem('raw_normalized_cash_identity_or_amount_conflict');continue
            if not row.get('transaction_time'):
                basis=event.get('date_basis') or {}
                stamp=basis.get('transaction_time')
                if (not isinstance(stamp,str) or 'T' not in stamp or len(stamp)<19
                    or not re.fullmatch(r'[0-9a-f]{64}',str(basis.get('document_sha256') or ''))
                    or basis.get('original_transaction_no')!=row.get('transaction_no')
                    or basis.get('original_transaction_type')!=row.get('transaction_type')
                    or basis.get('expected_amount_cents')!=(correction['original_amount_cents'] if correction else event.get('amount_cents'))
                    or _stamp(stamp).date().isoformat()!=event.get('date')
                    or _stamp(basis.get('original_transaction_time'))!=_stamp(stamp)):
                    problem('normalized_cash_date_lacks_exact_original_time');continue
                # This is a private copy. The raw source and its original null
                # stay intact; the upstream hash-bound workbook proof is kept.
                row['transaction_time']=stamp
                recovered.setdefault(account,[]).append({'source_id':event['source_id'],
                    'original_erp_transaction_time':None,'date_basis':copy.deepcopy(basis)})
            elif row.get("id") in dates and event.get("date_basis")==dates[row["id"]] and event.get("date")==dates[row["id"]]["transaction_time"]:
                recovered.setdefault(account,[]).append({"source_id":event["source_id"],
                    "original_erp_transaction_time":row["transaction_time"],"date_basis":copy.deepcopy(event["date_basis"])})
                row["transaction_time"]=dates[row["id"]].get("original_timestamp",event["date"])
                if account == '企业号' and event['date_basis'].get('scope') == 'statement_day_only':
                    kind = _kind(row['transaction_type'])
                    if kind == '退款（交易 退款）':
                        kind = '交易退款'
                    key = (row['transaction_no'], kind, _cents(row['amount']), _cents(row['balance']), event['date'])
                    times = day_only.get(key, set())
                    if len(times) == 1:
                        row['transaction_time'] = next(iter(times))
                        row['transaction_type'] = kind
            elif _stamp(row['transaction_time']).date().isoformat()!=event.get('date'):
                problem('raw_normalized_cash_date_conflict')
        except (ValueError,TypeError):problem('raw_normalized_cash_unverified')
    recovered_rows=[]
    if supplemental_events is not None and canonical is not None:
        if supplemental_events:
            raise ValueError('supplemental_target_must_be_empty')
        recovered_rows=recover_statement_rows(documents,cash,str(as_of)[:10])
        for r in recovered_rows:
            event=_cash_projection(r,r['account'])
            if any(e.get('id')==event['id'] for e in canonical):
                raise ValueError('duplicate_statement_recovery')
            event.update(source_id='statement:'+r['id'],transaction_no=r['transaction_no'],
                kind='unclassified',source_category=None,related_order_id=None,
                name='原件补回 · '+r['transaction_type']+' · 仅核资金，归属另核',
                original_evidence=r['archive_proof'],original_balance_cents=_cents(r['balance']),
                original_timestamp=r['transaction_time'])
            supplemental_events.append(event)
        cash.extend(recovered_rows)
        canonical=[*canonical,*supplemental_events]
    account_set={str(r.get('account')) for r in cash if r.get('account')}|{d['account'] for d in documents}
    account_set|={str(r['id']).removeprefix('account:') for r in source.get('normalized',{}).get('accounts',[]) if r.get('id')}
    account_set|={str(account_aliases.get(r['account_name'],r['account_name']))
        for r in tables.get('account_balances',[]) if r.get('account_name')}
    accounts=sorted(account_set)
    exclusions = []
    undated = {}
    if canonical is not None:
        # Require the same independent raw proof and a retained canonical credit.
        from app.services.unified_finance_source import transfer_pairs
        original = tables.get("alipay_flows", [])
        by_id = {r.get('id'):r for r in original}
        dates = {r['id']: canonical_by_id.get(f"alipay_flows:{r['id']}",{}).get('date_basis',{}).get('transaction_time')
                 for r in original if r.get('id') is not None and not r.get('transaction_time')}
        verified,_ = transfer_pairs(original, str(as_of)[:10],
            lambda r:r.get('transaction_time') or dates.get(r.get('id')), corrections, dates, lambda *a,**kw:None)
        verified.update(mirrors)
        decisions = {(x.get('excluded_source_id'),x.get('retained_source_id'))
            for x in source['normalized'].get('manual_decisions',[]) if x.get('decision') in ('same_transfer_two_exports','original_statement_refund_mirror')}
        filtered=[]
        for r in cash:
            i=r.get('id'); peer=verified.get(i)
            pair=(f'alipay_flows:{i}',f'alipay_flows:{peer}')
            if (peer is not None and pair in decisions and pair[0] not in canonical_by_id
                    and pair[1] in canonical_by_id and len(by_id)==len(original)
                    and pair[1]==canonical_by_id[pair[1]].get('source_id')
                    and canonical_by_id[pair[1]].get('id')==f'alipay:{peer}'
                    and canonical_by_id[pair[1]].get('amount_cents')==_cents(r['amount'])):
                exclusions.append({'excluded':pair[0],'retained':pair[1],
                    'account':r['account'],'month':str(r['transaction_time'])[:7],'cents':_cents(r['amount'])})
                continue
            if not r.get('transaction_time') and pair[0] not in canonical_by_id:
                undated.setdefault(r['account'],[]).append(pair[0])
                continue
            filtered.append(r)
        cash=filtered
    selected=sorted(set(months or [str(as_of)[:7]]))
    controls=[reconcile_account_month(account=a,month=m,documents=documents,cash_rows=cash,as_of=as_of)
        for m in selected for a in accounts if m<=str(as_of)[:7]]
    if canonical is not None:
        for control in controls:
            a,m=control['account'],control['month']
            rows=[r for r in canonical if r.get('account_id')=='account:'+a and str(r.get('date',''))[:7]==m]
            raw_digest=control['cash_digest'];bound_digest=cash_digest(rows)
            issues=set(control['issues'])|normalization_issues.get(a,set())
            if raw_digest!=bound_digest:issues.add('raw_normalized_cash_scope_difference')
            if undated.get(a):
                # Keep the close gate closed, without 15 independent copies of one missing-date issue.
                control['undated_account_hold']=len(undated[a])
                control['movements_verified']=False
            if recovered_rows and a=='企业号':
                control['statement_recovery_ids']=['alipay:'+r['id'] for r in recovered_rows if r['transaction_time'][:7]==m]
            if exclusions:
                control['excluded_mirrors']=[x for x in exclusions if x['account']==a and x['month']==m]
            control.update(raw_cash_digest=raw_digest,cash_digest=bound_digest,
                date_recoveries=[r for r in recovered.get(a,[]) if r['date_basis']['transaction_time'][:7]==m],
                direction_recoveries=[r for r in direction_recovered.get(a,[]) if r['date'][:7]==m],
                issues=sorted(issues),ok=not issues and not undated.get(a))
            if normalization_issues.get(a) or raw_digest!=bound_digest:control['movements_verified']=False
            control['control_hash']=digest({k:v for k,v in control.items() if k!='control_hash'})
    return {'documents':documents,'controls':controls,'archive_issues':archive_issues,
        'undated_by_account':undated,
        'expected_accounts':accounts,'as_of':str(as_of),'all_controls_verified':bool(controls) and all(c['ok'] for c in controls)}


def _shadow(db):
    if db.get_bind().dialect.name != 'sqlite':
        raise ValueError('shadow_sqlite_required')
    # The helper must never accept the legacy database even on SQLite.
    from sqlalchemy import inspect
    names = set(inspect(db.connection()).get_table_names())
    if names - {'unified_finance_batches','unified_finance_rows','unified_finance_control','unified_finance_notes'}:
        raise ValueError('refusing_legacy_database')


def _rowset(db, batch, key):
    records = list(db.scalars(select(UnifiedFinanceRow).where(UnifiedFinanceRow.batch_id == batch.id,
        UnifiedFinanceRow.table_key == key)))
    pairs = []
    for row in records:
        if digest(row.payload) != row.content_hash:
            raise ValueError('stored_result_tampered')
        pairs.append((row.row_id,row.content_hash))
    if digest(sorted(pairs)) != batch.source_manifest.get('row_sets',{}).get(key):
        raise ValueError('stored_row_set_incomplete:' + key)
    return [copy.deepcopy(r.payload) for r in records]


def record_account_controls(db, *, batch_id, month, controls, expected_accounts):
    """Server-side only. Bind checks to the sealed batch's actual cash row set."""
    _shadow(db); _month(month)
    batch = db.get(UnifiedFinanceBatch, batch_id)
    if not batch: raise ValueError('batch_missing')
    cash = _rowset(db,batch,'input_cash_events')
    account_rows = _rowset(db,batch,'input_accounts')
    required = {str(r['id']).removeprefix('account:') for r in account_rows}
    required |= {str(r['account_id']).removeprefix('account:') for r in cash}
    if not expected_accounts or required - set(expected_accounts):
        raise ValueError('account_scope_incomplete')
    supplied = {}
    for control in controls:
        if control.get('control_hash') != digest({k:v for k,v in control.items() if k != 'control_hash'}):
            raise ValueError('account_control_changed')
        account = control['account']
        if control.get('month') != month or account in supplied:
            raise ValueError('account_control_scope_conflict')
        rows = [r for r in cash if r['account_id'] == 'account:' + account and r['date'][:7] == month]
        if control['cash_digest'] != cash_digest(rows):
            raise ValueError('account_control_not_bound_to_batch_cash')
        supplied[account] = copy.deepcopy(control)
    issues = ['missing_account_control:' + a for a in sorted(set(expected_accounts)-set(supplied))]
    if set(supplied)-set(expected_accounts): raise ValueError('unexpected_account_control')
    issues += ['unverified_account:' + a for a,c in supplied.items() if c.get('ok') is not True or c.get('issues')]
    payload = {'batch_id':batch_id,'month':month,'source_fingerprint':batch.source_manifest['fingerprint'],
        'cash_row_set':batch.source_manifest['row_sets']['input_cash_events'],
        'expected_accounts':sorted(set(expected_accounts)),'controls':supplied,'issues':issues,'ok':not issues}
    payload['receipt_hash']=digest(payload)
    key=f'period-controls:{batch_id}:{month}'
    # Preserve each check receipt, including unsuccessful checks. Restoring an
    # archived file can improve proof without changing the batch's cash values.
    # A separate monotonic index points to the last check; old receipts stay.
    db.execute(insert(UnifiedFinanceControl).values(key=key,revision=0,payload={}).on_conflict_do_nothing(index_elements=['key']))
    db.execute(update(UnifiedFinanceControl).where(UnifiedFinanceControl.key==key).values(revision=UnifiedFinanceControl.revision))
    existing=db.get(UnifiedFinanceControl,key,populate_existing=True)
    proof_key=f'period-proof:{batch_id}:{month}:'+payload['receipt_hash']
    db.execute(insert(UnifiedFinanceControl).values(key=proof_key,revision=1,payload=payload).on_conflict_do_nothing(index_elements=['key']))
    if existing.payload != payload:
        existing.payload=payload;existing.revision+=1;db.flush()
    return copy.deepcopy(payload)


def _candidate(db, month, batch_id):
    batch=db.get(UnifiedFinanceBatch,batch_id)
    if not batch or batch.status != 'published' or not batch.verified_at or batch.verification.get('state') != 'passed' or batch.verification.get('difference_count') != 0:
        raise ValueError('verified_published_batch_required')
    if date.fromisoformat(batch.cutoff[:10]) < _month(month)[1]:
        raise ValueError('month_not_complete_at_batch_cutoff')
    # Guard after publication too, including notes arriving since its verification.
    publication=db.get(UnifiedFinanceControl,'publication')
    if not publication or publication.revision != batch.note_revision:
        raise ValueError('notes_changed_since_batch_verification')
    if publication.payload.get('batch_id')!=batch_id:
        raise ValueError('current_published_batch_required')
    receipt=db.get(UnifiedFinanceControl,f'period-controls:{batch_id}:{month}')
    if not receipt: raise ValueError('account_controls_missing')
    proof=receipt.payload
    if proof.get('receipt_hash') != digest({k:v for k,v in proof.items() if k!='receipt_hash'}) or proof.get('ok') is not True or proof.get('issues') or proof.get('source_fingerprint') != batch.source_manifest['fingerprint']:
        raise ValueError('account_controls_not_verified')
    if not proof.get('controls') or not all(c.get('full_month') is True for c in proof['controls'].values()):
        raise ValueError('full_month_controls_required_to_close')
    if proof.get('cash_row_set') != batch.source_manifest['row_sets'].get('input_cash_events'):
        raise ValueError('account_control_cash_version_changed')
    _rowset(db,batch,'input_cash_events')
    key='historical_months' if 'historical_months' in batch.source_manifest['row_sets'] else 'months'
    matches=[r for r in _rowset(db,batch,key) if r.get('month')==month]
    if len(matches)!=1: raise ValueError('month_result_missing_or_duplicate')
    row=matches[0]
    for key in MONEY_FIELDS:_integer(row.get(key))
    if row['cost_cents'] != row['order_cost_cents']+row['period_cost_cents'] or row['profit_cents'] != row['revenue_cents']-row['cost_cents']:
        raise ValueError('month_result_arithmetic_mismatch')
    return {'batch_id':batch.id,'source_fingerprint':batch.source_manifest['fingerprint'],
        'result_hash':batch.result_hash,'month_result':row,'controls_hash':proof['receipt_hash']}


def _change_period(db, *, month, batch_id, expected_revision, actor, reason, request_id, operation):
    _shadow(db);_month(month)
    if not all(isinstance(x,str) and x.strip() for x in (actor,reason,request_id)):
        raise ValueError('explicit_actor_reason_request_required')
    key='period:'+month
    db.execute(insert(UnifiedFinanceControl).values(key=key,revision=0,payload={}).on_conflict_do_nothing(index_elements=['key']))
    # A real SQLite write serializes concurrent period changes within caller txn.
    db.execute(update(UnifiedFinanceControl).where(UnifiedFinanceControl.key==key).values(revision=UnifiedFinanceControl.revision))
    state=db.get(UnifiedFinanceControl,key,populate_existing=True)
    payload=copy.deepcopy(state.payload)
    events=payload.get('events',[])
    replay=next((e for e in events if e['request_id']==request_id),None)
    if replay:
        if (replay['operation'],replay['batch_id'],replay['actor'],replay['reason']) != (operation,batch_id,actor,reason):
            raise ValueError('request_id_reused_with_changed_input')
        return copy.deepcopy(payload)
    if type(expected_revision) is not int or state.revision!=expected_revision:
        raise ValueError('period_revision_conflict')
    if operation=='close' and events:raise ValueError('period_already_closed')
    if operation=='restate' and not events:raise ValueError('period_not_closed')
    if events and batch_id<=events[-1]['batch_id']:raise ValueError('restatement_requires_newer_batch')
    candidate=_candidate(db,month,batch_id)
    prior=events[-1]['month_result'] if events else None
    delta={k:candidate['month_result'][k]-prior[k] for k in MONEY_FIELDS} if prior else None
    event={**candidate,'operation':operation,'request_id':request_id,'actor':actor,'reason':reason,
        'recorded_at':datetime.now(timezone.utc).isoformat(),'delta_cents':delta,
        'adjustment_is_already_in_restated_month':True}
    event['event_hash']=digest(event)
    events.append(event)
    value={'month':month,'status':'closed','revision':state.revision+1,'events':events,
        'original_batch_id':events[0]['batch_id'],'restated_batch_id':events[-1]['batch_id']}
    changed=db.execute(update(UnifiedFinanceControl).where(UnifiedFinanceControl.key==key,
        UnifiedFinanceControl.revision==expected_revision).values(revision=expected_revision+1,payload=value))
    if changed.rowcount!=1:raise ValueError('period_revision_conflict')
    db.expire(state);db.flush()
    return copy.deepcopy(value)


def close_period(db, **kwargs):
    return _change_period(db,operation='close',**kwargs)


def restate_period(db, **kwargs):
    return _change_period(db,operation='restate',**kwargs)


def period_report(db, *, months, view='original'):
    """Choose exactly one saved version per month; never add delta a second time."""
    if view not in ('original','restated'):raise ValueError('invalid_period_view')
    if len(set(months))!=len(months):raise ValueError('duplicate_report_month')
    rows,missing=[],[]
    for month in sorted(months):
        _month(month)
        state=db.get(UnifiedFinanceControl,'period:'+month)
        if not state or not state.payload.get('events'):
            missing.append(month);continue
        event=state.payload['events'][0 if view=='original' else -1]
        if event.get('event_hash')!=digest({k:v for k,v in event.items() if k!='event_hash'}):
            raise ValueError('closed_period_record_changed')
        rows.append({'month':month,'batch_id':event['batch_id'],**copy.deepcopy(event['month_result'])})
    return {'view':view,'months':rows,'missing_months':missing,
        'totals':{k:None if missing else sum(r[k] for r in rows) for k in MONEY_FIELDS},
        'delta_added_again':False}


def get_period(db, month):
    """Read-only state; requesting an unclosed month never creates a row."""
    _month(month)
    state=db.get(UnifiedFinanceControl,'period:'+month)
    if not state or not state.payload:
        return {'month':month,'status':'open','revision':0,'events':[],
            'original_batch_id':None,'restated_batch_id':None}
    result=copy.deepcopy(state.payload)
    for event in result.get('events',[]):
        if event.get('event_hash')!=digest({k:v for k,v in event.items() if k!='event_hash'}):
            raise ValueError('closed_period_record_changed')
    return result


def period_status(db, month=None):
    if month is not None:return get_period(db,month)
    states=db.scalars(select(UnifiedFinanceControl).where(UnifiedFinanceControl.key.like('period:%')).order_by(UnifiedFinanceControl.key)).all()
    return {'periods':[{k:v for k,v in get_period(db,state.key.removeprefix('period:')).items() if k!='events'} for state in states],
        'legacy_periods_modified':False,'automatic_close':False}


def list_account_controls(db, batch_id):
    records=db.scalars(select(UnifiedFinanceControl).where(UnifiedFinanceControl.key.like(f'period-controls:{int(batch_id)}:%')).order_by(UnifiedFinanceControl.key)).all()
    result=[]
    for record in records:
        payload=record.payload
        if payload.get('receipt_hash')!=digest({k:v for k,v in payload.items() if k!='receipt_hash'}):
            raise ValueError('account_control_receipt_changed')
        result.append(copy.deepcopy(payload))
    return {'batch_id':batch_id,'months':result,'all_verified':bool(result) and all(r['ok'] for r in result)}
