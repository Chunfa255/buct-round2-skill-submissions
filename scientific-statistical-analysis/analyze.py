"""Auditable independent-group and paired-sample statistical analysis, Python >=3.9."""
import argparse
import csv
import hashlib
import itertools
import json
import math
import platform
import re
import shutil
import sqlite3
import sys
from pathlib import Path
from xml.sax.saxutils import escape

import numpy as np
import scipy
from scipy import stats

sys.path.insert(0, str(Path(__file__).resolve().parent))
import digest_manifest  # noqa: E402


class GrainProtectionBlock(Exception):
    """Raised internally when SQLite join fan-out lacks an explicit aggregation policy."""


def save(path, data):
    path.write_text(
        json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + '\n',
        encoding='utf8',
    )


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _quote_ident(name):
    return '"' + str(name).replace('"', '""') + '"'


def _is_sqlite_cfg(cfg):
    return bool(cfg.get('table') or cfg.get('sql_query'))


def _is_constant_array(arr, ref_scale=None):
    if len(arr) <= 1:
        return False
    ptp = float(np.max(arr) - np.min(arr))
    if ptp == 0.0:
        return True
    scale = float(np.max(np.abs(arr)))
    if ref_scale is not None:
        scale = max(scale, float(ref_scale))
    return ptp <= (4.0 * np.finfo(float).eps) * scale


def _safe_sd(arr, ref_scale=None):
    n = len(arr)
    if n <= 1:
        return None
    if _is_constant_array(arr, ref_scale=ref_scale):
        return 0.0
    return float(arr.std(ddof=1))


def _safe_var(arr, ref_scale=None):
    sd = _safe_sd(arr, ref_scale=ref_scale)
    if sd is None:
        return None
    return 0.0 if sd == 0.0 else float(arr.var(ddof=1))


def _holm_bonferroni(p_values):
    m = len(p_values)
    if m == 0:
        return []
    indexed = sorted(enumerate(p_values), key=lambda pair: pair[1])
    adjusted = [0.0] * m
    running_max = 0.0
    for rank, (orig_idx, p) in enumerate(indexed):
        val = min(1.0, float(p) * (m - rank))
        running_max = max(running_max, val)
        adjusted[orig_idx] = running_max
    return adjusted


def _validate_readonly_sql(sql_text):
    if not isinstance(sql_text, str) or not sql_text.strip():
        raise ValueError('sql_query 必须为非空只读 SELECT/WITH 语句')
    # Strip line and block comments before inspecting statement boundaries & keywords
    cleaned = re.sub(r'--[^\n]*', ' ', sql_text)
    cleaned = re.sub(r'/\*.*?\*/', ' ', cleaned, flags=re.S).strip()
    if cleaned.endswith(';'):
        cleaned = cleaned[:-1].strip()
    if ';' in cleaned:
        raise ValueError('只读 SQL 仅允许单条查询语句')
    if not re.match(r'^(SELECT|WITH)\b', cleaned, flags=re.I):
        raise ValueError('只读 SQL 必须以 SELECT 或 WITH 开头')
    forbidden = re.search(
        r'\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|ATTACH|DETACH|PRAGMA|VACUUM|REINDEX|BEGIN|COMMIT|ROLLBACK)\b',
        cleaned,
        flags=re.I,
    )
    if forbidden:
        raise ValueError(f'只读 SQL 禁止包含写入或模式变更关键字: {forbidden.group(1)}')
    return cleaned


def _build_agg_expr(col_quoted, agg_spec, alias_quoted):
    spec = str(agg_spec).strip()
    low = spec.lower()
    if low == 'mean':
        return f'AVG(CAST({col_quoted} AS REAL)) AS {alias_quoted}'
    if low == 'min':
        return f'MIN({col_quoted}) AS {alias_quoted}'
    if low == 'max':
        return f'MAX({col_quoted}) AS {alias_quoted}'
    if low == 'sum':
        return f'SUM(CAST({col_quoted} AS REAL)) AS {alias_quoted}'
    if low == 'count':
        return f'COUNT({col_quoted}) AS {alias_quoted}'
    if low == 'count_distinct':
        return f'COUNT(DISTINCT {col_quoted}) AS {alias_quoted}'
    if low == 'first':
        return f'MIN({col_quoted}) AS {alias_quoted}'
    if low.startswith('all_equal:'):
        target = spec.split(':', 1)[1]
        escaped = target.replace("'", "''")
        return (
            f"CASE WHEN COUNT(*) > 0 AND SUM(CASE WHEN CAST({col_quoted} AS TEXT) = '{escaped}' THEN 1 ELSE 0 END) = COUNT(*) "
            f"THEN '{escaped}' ELSE '__MIXED_OR_FAIL__' END AS {alias_quoted}"
        )
    if low.startswith('any_equal:'):
        target = spec.split(':', 1)[1]
        escaped = target.replace("'", "''")
        return (
            f"CASE WHEN SUM(CASE WHEN CAST({col_quoted} AS TEXT) = '{escaped}' THEN 1 ELSE 0 END) > 0 "
            f"THEN '{escaped}' ELSE '__NONE__' END AS {alias_quoted}"
        )
    raise ValueError(f'不支持的右表聚合规则: {agg_spec}')


def _read_sqlite_with_grain_protection(src, cfg, report):
    with sqlite3.connect(src.resolve().as_uri() + '?mode=ro&immutable=1', uri=True) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA query_only=ON')

        def table_exists(tname):
            return bool(
                db.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table','view') AND name=?",
                    (tname,),
                ).fetchone()
            )

        def table_info(tname):
            return db.execute('PRAGMA table_info(' + _quote_ident(tname) + ')').fetchall()

        # Mode A: Custom validated read-only SQL query
        if cfg.get('sql_query'):
            cleaned_sql = _validate_readonly_sql(cfg['sql_query'])
            schemas = {}
            base_table = cfg.get('base_table')
            base_rows = None
            if base_table:
                if not table_exists(base_table):
                    raise ValueError(f'找不到基础表: {base_table}')
                schemas[base_table] = table_info(base_table)
                base_rows = int(db.execute('SELECT COUNT(*) FROM ' + _quote_ident(base_table)).fetchone()[0])
            for tname in cfg.get('audit_tables', []):
                if table_exists(tname):
                    schemas[tname] = table_info(tname)
            report['schema'] = schemas if schemas else []
            report['sql'] = cleaned_sql
            cur = db.execute(cleaned_sql)
            names = [d[0] for d in cur.description]
            rows = cur.fetchall()
            evidence = dict(
                mode='readonly_sql_query',
                read_only=True,
                base_table=base_table,
                base_rows=base_rows,
                returned_rows=len(rows),
                fanout_detected=False,
                fanout_prevented=True,
                executed_sql=cleaned_sql,
            )
            if base_rows is not None and len(rows) > base_rows:
                evidence['fanout_detected'] = True
                evidence['fanout_prevented'] = False
                evidence['fanout_ratio'] = float(len(rows) / base_rows) if base_rows > 0 else None
                report['sql_evidence'] = evidence
                report['columns'] = names
                raise GrainProtectionBlock(
                    f'只读 SQL 查询返回 {len(rows)} 行，超过基础表 {base_table} 的 {base_rows} 行（存在关联增行/粒度膨胀），拒绝直接推断。'
                )
            report['sql_evidence'] = evidence
            if cfg.get('design') != 'paired':
                unit_col = cfg['id']
                base_unit_col = cfg.get('base_unit_key', unit_col)
                evidence.update(base_unit_key=base_unit_col, output_unit_key=unit_col)

                def block_grain(message):
                    evidence['grain_verified'] = False
                    evidence['fanout_prevented'] = False
                    report['columns'] = names
                    raise GrainProtectionBlock(message)

                if not base_table or base_unit_col not in {c[1] for c in schemas[base_table]}:
                    block_grain('独立样本 SQL 查询须声明基础表和有效基础样本键（base_unit_key 或 id）')
                if names.count(unit_col) != 1:
                    block_grain('SQL 查询必须唯一输出独立样本键 id')
                missing = {str(v).strip() for v in cfg.get('missing', [])} | {''}
                norm = lambda v: '' if v is None else str(v).strip()
                base_keys = {
                    norm(raw) for (raw,) in db.execute(
                        'SELECT ' + _quote_ident(base_unit_col) + ' FROM ' + _quote_ident(base_table))
                } - missing
                seen, repeated, unknown = set(), set(), set()
                idx = names.index(unit_col)
                for row in rows:
                    key = norm(row[idx])
                    if key in missing:
                        continue  # the cleaner rejects rows with missing IDs
                    if key in seen:
                        repeated.add(key)
                    if key not in base_keys:
                        unknown.add(key)
                    seen.add(key)
                evidence.update(base_distinct_units=len(base_keys), output_distinct_units=len(seen),
                                repeated_output_units=len(repeated), unknown_output_units=len(unknown))
                if repeated or unknown:
                    evidence['fanout_detected'] = bool(repeated)
                    block_grain(f'SQL 查询未保留独立样本粒度：重复样本键 {len(repeated)} 个，未知样本键 {len(unknown)} 个')
                evidence['grain_verified'] = True
            return names, rows

        # Mode B: Base table (single table or declarative multi-table joins)
        base_table = cfg['table']
        if not table_exists(base_table):
            raise ValueError(f'找不到指定表: {base_table}')
        base_schema = table_info(base_table)
        base_cols = [c[1] for c in base_schema]
        base_rows = int(db.execute('SELECT COUNT(*) FROM ' + _quote_ident(base_table)).fetchone()[0])
        joins = cfg.get('joins') or []
        where_clauses = cfg.get('where') or []

        if not joins and not where_clauses:
            report['schema'] = base_schema
            report['sql'] = 'SELECT * FROM ' + _quote_ident(base_table)
            cur = db.execute(report['sql'])
            names = [d[0] for d in cur.description]
            rows = cur.fetchall()
            report['sql_evidence'] = dict(
                mode='single_table',
                read_only=True,
                base_table=base_table,
                base_rows=base_rows,
                returned_rows=len(rows),
                joins=[],
                fanout_detected=False,
                fanout_prevented=True,
                executed_sql=report['sql'],
            )
            return names, rows

        # Declarative multi-table join with grain protection
        schemas = {base_table: base_schema}
        ctes = []
        select_parts = [f'b.{_quote_ident(c)} AS {_quote_ident(c)}' for c in base_cols]
        selected_names = set(base_cols)
        join_sql_parts = []
        join_evidences = []

        for idx, jspec in enumerate(joins):
            rtable = jspec.get('table')
            if not rtable or not table_exists(rtable):
                raise ValueError(f'找不到联接表: {rtable}')
            rschema = table_info(rtable)
            rcols = [c[1] for c in rschema]
            schemas[rtable] = rschema

            on_spec = jspec.get('on')
            if isinstance(on_spec, str):
                key_pairs = [(on_spec, on_spec)]
            elif isinstance(on_spec, list) and on_spec:
                key_pairs = [(k, k) if isinstance(k, str) else (k['left'], k['right']) for k in on_spec]
            elif isinstance(on_spec, dict) and 'left' in on_spec and 'right' in on_spec:
                key_pairs = [(on_spec['left'], on_spec['right'])]
            else:
                raise ValueError(f'联接表 {rtable} 缺少合法联接键 on')

            for lk, rk in key_pairs:
                if lk not in base_cols:
                    raise ValueError(f'基础表 {base_table} 缺少联接键 {lk}')
                if rk not in rcols:
                    raise ValueError(f'联接表 {rtable} 缺少联接键 {rk}')

            how = str(jspec.get('how', 'left')).strip().lower()
            if how not in ('left', 'inner'):
                raise ValueError(f'联接方式仅支持 left 或 inner，收到: {how}')
            join_kw = 'LEFT JOIN' if how == 'left' else 'INNER JOIN'

            r_rows = int(db.execute('SELECT COUNT(*) FROM ' + _quote_ident(rtable)).fetchone()[0])
            rk_quoted = ', '.join(_quote_ident(rk) for _, rk in key_pairs)
            mult_row = db.execute(
                f'SELECT COUNT(*), COALESCE(MAX(cnt), 0) FROM '
                f'(SELECT COUNT(*) AS cnt FROM {_quote_ident(rtable)} GROUP BY {rk_quoted})'
            ).fetchone()
            r_distinct_keys = int(mult_row[0])
            r_max_mult = int(mult_row[1])

            on_naive = ' AND '.join(
                f'b.{_quote_ident(lk)} = r.{_quote_ident(rk)}' for lk, rk in key_pairs
            )
            naive_join_rows = int(
                db.execute(
                    f'SELECT COUNT(*) FROM {_quote_ident(base_table)} AS b '
                    f'{join_kw} {_quote_ident(rtable)} AS r ON {on_naive}'
                ).fetchone()[0]
            )

            req_cols = jspec.get('columns') or [c for c in rcols if c not in {rk for _, rk in key_pairs}]
            for rc in req_cols:
                if rc not in rcols:
                    raise ValueError(f'联接表 {rtable} 缺少请求字段 {rc}')
            agg_map = jspec.get('aggregate') or {}
            prefix = str(jspec.get('prefix', ''))

            fanout_detected = (r_max_mult > 1) or (naive_join_rows > base_rows)
            jev = dict(
                right_table=rtable,
                how=how,
                on=[{'left': lk, 'right': rk} for lk, rk in key_pairs],
                base_rows=base_rows,
                right_rows=r_rows,
                right_distinct_keys=r_distinct_keys,
                right_max_multiplicity=r_max_mult,
                naive_join_rows=naive_join_rows,
                fanout_detected=fanout_detected,
                fanout_prevented=False,
                aggregation_applied=bool(agg_map),
                aggregate_rules=agg_map,
            )

            if fanout_detected and not agg_map:
                join_evidences.append(jev)
                report['schema'] = schemas
                report['sql_evidence'] = dict(
                    mode='multi_table_join',
                    read_only=True,
                    base_table=base_table,
                    base_rows=base_rows,
                    joins=join_evidences,
                    fanout_detected=True,
                    fanout_prevented=False,
                    executed_sql=None,
                )
                raise GrainProtectionBlock(
                    f'多表联接 {base_table} {join_kw} {rtable} 检测到一对多/多对多增行'
                    f'（右表最大键重复度={r_max_mult}，原始联接会从 {base_rows} 行膨胀至 {naive_join_rows} 行），'
                    '且未声明右表聚合规则 aggregate，已拒绝直接联接以防止伪重复。'
                )

            alias = f'j{idx}'
            if agg_map:
                missing_agg = [c for c in req_cols if c not in agg_map]
                if missing_agg:
                    raise ValueError(f'联接表 {rtable} 存在未指定聚合规则的列: {missing_agg}')
                cte_name = f'_agg_{idx}'
                agg_selects = [_quote_ident(rk) for _, rk in key_pairs]
                for rc in req_cols:
                    agg_selects.append(_build_agg_expr(_quote_ident(rc), agg_map[rc], _quote_ident(rc)))
                ctes.append(
                    f'{cte_name} AS (SELECT {", ".join(agg_selects)} '
                    f'FROM {_quote_ident(rtable)} GROUP BY {rk_quoted})'
                )
                right_source = cte_name
                jev['fanout_prevented'] = True
            else:
                right_source = _quote_ident(rtable)
                jev['fanout_prevented'] = True

            on_clause = ' AND '.join(
                f'b.{_quote_ident(lk)} = {alias}.{_quote_ident(rk)}' for lk, rk in key_pairs
            )
            join_sql_parts.append(f'{join_kw} {right_source} AS {alias} ON {on_clause}')

            for rc in req_cols:
                out_name = f'{prefix}{rc}'
                if out_name in selected_names:
                    raise ValueError(f'多表联接输出列名冲突: {out_name}，请在 join 中设置 prefix')
                selected_names.add(out_name)
                select_parts.append(f'{alias}.{_quote_ident(rc)} AS {_quote_ident(out_name)}')

            join_evidences.append(jev)

        with_prefix = ('WITH ' + ', '.join(ctes) + ' ') if ctes else ''
        base_joined_sql = (
            f'{with_prefix}SELECT {", ".join(select_parts)} '
            f'FROM {_quote_ident(base_table)} AS b ' + ' '.join(join_sql_parts)
        )

        # Verify pre-filter post-join row count does NOT exceed base_rows!
        pre_filter_rows = int(db.execute(f'SELECT COUNT(*) FROM ({base_joined_sql})').fetchone()[0])
        if pre_filter_rows > base_rows:
            report['schema'] = schemas
            report['sql_evidence'] = dict(
                mode='multi_table_join',
                read_only=True,
                base_table=base_table,
                base_rows=base_rows,
                post_join_rows=pre_filter_rows,
                joins=join_evidences,
                fanout_detected=True,
                fanout_prevented=False,
                executed_sql=base_joined_sql,
            )
            raise GrainProtectionBlock(
                f'联接后行数 ({pre_filter_rows}) 仍大于基础表行数 ({base_rows})，拒绝继续推断。'
            )

        params = []
        final_sql = base_joined_sql
        if where_clauses:
            allowed_ops = {'==': '=', '=': '=', '!=': '!=', '>': '>', '>=': '>=', '<': '<', '<=': '<='}
            conds = []
            for wc in where_clauses:
                wcol = wc.get('column')
                wop = allowed_ops.get(str(wc.get('op', '=')).strip())
                if not wcol or wcol not in selected_names or not wop:
                    raise ValueError(f'不合法的 where 过滤条件: {wc}')
                conds.append(f'{_quote_ident(wcol)} {wop} ?')
                params.append(wc.get('value'))
            final_sql = f'SELECT * FROM ({base_joined_sql}) AS _joined WHERE ' + ' AND '.join(conds)

        cur = db.execute(final_sql, params)
        names = [d[0] for d in cur.description]
        rows = cur.fetchall()
        report['schema'] = schemas
        report['sql'] = final_sql
        report['sql_evidence'] = dict(
            mode='multi_table_join',
            read_only=True,
            base_table=base_table,
            base_rows=base_rows,
            post_join_rows=pre_filter_rows,
            post_filter_rows=len(rows),
            where=where_clauses,
            joins=join_evidences,
            fanout_detected=any(j['fanout_detected'] for j in join_evidences),
            fanout_prevented=True,
            executed_sql=final_sql,
            sql_params=params,
        )
        return names, rows


from decimal import Decimal, InvalidOperation
import operator

def numeric_missing(s, missing):
    if s in missing:
        return True
    try:
        x = Decimal(s)
    except InvalidOperation:
        return False
    for marker in missing:
        try:
            if x.is_finite() and x == Decimal(marker):
                return True
        except InvalidOperation:
            pass
    return False


def read_data(src, cfg, report):
    if cfg.get('sql_query') and cfg.get('where'):
        raise ValueError('请将过滤条件显式写入 sql_query，不能再叠加 where')
    if _is_sqlite_cfg(cfg):
        names, rows = _read_sqlite_with_grain_protection(src, cfg, report)
    else:
        with src.open(encoding='utf-8-sig', newline='') as f:
            reader = csv.reader(f, strict=True)
            names = next(reader, [])
            rows = list(reader)
    report['columns'] = names
    if not names or len(set(names)) != len(names) or any(len(row) != len(names) for row in rows):
        raise ValueError('空表、重复列名或行宽不一致')
    records = [dict(zip(names, row)) for row in rows]
    if not _is_sqlite_cfg(cfg) and cfg.get('where'):
        ops = {'=':operator.eq,'==':operator.eq,'!=':operator.ne,'>':operator.gt,
               '<':operator.lt,'>=':operator.ge,'<=':operator.le}
        count = len(records)
        for clause in cfg['where']:
            col, val = clause['column'], clause['value']
            op = ops[clause.get('op','=')]
            if col not in names or val is None:
                raise ValueError('过滤字段或比较值无效')
            def match(row):
                raw = row[col]
                if isinstance(val,(int,float)):
                    if not raw.strip():
                        return False
                    return op(Decimal(raw), Decimal(str(int(val) if isinstance(val,bool) else val)))
                return op(raw,val)
            records = list(filter(match, records))
        report['csv_filter'] = dict(before=count, after=len(records), where=cfg['where'])
    return records


def _summarize_series(arr, items=None, ref_scale=None):
    n = len(arr)
    info = dict(n=n)
    if not n:
        return info
    q1, med, q3 = [float(v) for v in np.percentile(arr, [25, 50, 75])]
    sd = _safe_sd(arr, ref_scale=ref_scale)
    zero_var = (n > 1) and (sd == 0.0)
    info.update(
        mean=float(arr.mean()),
        sd=sd,
        zero_variance=zero_var,
        q1=q1,
        median=med,
        q3=q3,
        iqr=float(q3 - q1),
        min=float(arr.min()),
        max=float(arr.max()),
        true_zeros=int(np.sum(arr == 0.0)),
    )
    if items is not None and n >= 4:
        lo_f, hi_f = q1 - 1.5 * (q3 - q1), q3 + 1.5 * (q3 - q1)
        for e in items:
            if not (lo_f <= e['value'] <= hi_f):
                e['flags'].append('iqr_review_retained')
        info['outliers'] = sum('iqr_review_retained' in e['flags'] for e in items)
    elif n >= 4:
        lo_f, hi_f = q1 - 1.5 * (q3 - q1), q3 + 1.5 * (q3 - q1)
        info['outliers'] = int(np.sum((arr < lo_f) | (arr > hi_f)))
    else:
        info['outliers'] = 0
    info['shapiro_p'] = float(stats.shapiro(arr).pvalue) if (3 <= n <= 5000 and sd and sd > 0.0) else None
    return info


def clean(rows, cfg, report, out):
    key, group, value = (cfg[k] for k in ('id', 'group', 'value'))
    if len({key, group, value}) != 3 or not {key, group, value} <= set(report['columns']):
        raise ValueError('字段缺失或角色冲突')
    missing = {str(x).strip() for x in cfg.get('missing', [])} | {''}
    norm = lambda v: '' if v is None else str(v).strip()
    seen, groups, audit = {}, {}, []
    for i, row in enumerate(rows, 1):
        ident, g, s = [norm(row[k]) for k in (key, group, value)]
        entry = dict(record=i, id=ident, group=g, raw=s, flags=[], included=False)
        audit.append(entry)
        if ident in missing:
            entry['flags'].append('missing_id')
            continue
        if g not in missing:
            groups.setdefault(g, [])
        bucket = seen.setdefault(ident, [])
        bucket.append((entry, row))
        if g in missing:
            entry['flags'].append('missing_group')
        if numeric_missing(s, missing):
            entry['flags'].append('missing_value')
        else:
            try:
                x = float(s)
                if not math.isfinite(x):
                    raise ValueError
                entry['value'] = x
            except ValueError:
                entry['flags'].append('invalid_number')
    for bucket in seen.values():
        conflict = any(row != bucket[0][1] for _, row in bucket)
        for j, (e, _) in enumerate(bucket):
            if conflict or j:
                e['flags'].append('conflicting_id' if conflict else 'exact_duplicate')
            if not e['flags']:
                e['included'] = True
                groups[e['group']].append(e)
    summary = report['summary'] = {}
    for g, items in groups.items():
        a = np.array([e['value'] for e in items], dtype=float)
        summary[g] = _summarize_series(a, items)
    report.update(
        total=len(rows),
        included=sum(e['included'] for e in audit),
    )
    report['excluded'] = len(rows) - report['included']
    report['true_zeros'] = sum(d.get('true_zeros', 0) for d in summary.values())
    report['issues'] = sorted({f for e in audit for f in e['flags']})
    save(out / 'audit.json', audit)
    with (out / 'clean.csv').open('w', encoding='utf8', newline='') as f:
        w = csv.writer(f)
        w.writerow(['record', 'id', 'group', 'value', 'flags'])
        for e in audit:
            if e['included']:
                w.writerow([e[k] for k in ('record', 'id', 'group', 'value')] + ['|'.join(e['flags'])])
    return {g: np.array([e['value'] for e in items], dtype=float) for g, items in groups.items()}


def clean_paired(rows, cfg, report, out):
    """
    Clean & align paired-sample data with explicit prior pair grain & difference direction.
    Supports:
      - Long format: pair_id + group + value + pair_order=[ref, target]
      - Wide format: pair_id (or id) + pair_columns=[col_first, col_second]
    Explicitly audits exact duplicates, technical replicates, and unmatched/missing pairs.
    """
    missing = {str(x).strip() for x in cfg.get('missing', [])} | {''}
    norm = lambda v: '' if v is None else str(v).strip()
    tech_policy = cfg.get('technical_replicates')  # None | 'mean' | 'median' | 'isolate' | 'error'
    if tech_policy is not None and tech_policy not in ('mean', 'median', 'isolate', 'error'):
        raise ValueError(f'不支持的 technical_replicates 策略: {tech_policy}')

    diff_dir = cfg.get('difference_direction', 'second_minus_first')
    if diff_dir not in ('second_minus_first', 'first_minus_second'):
        raise ValueError(f'difference_direction 仅支持 second_minus_first 或 first_minus_second，收到: {diff_dir}')

    is_wide = bool(cfg.get('pair_columns'))
    is_long = bool(cfg.get('pair_order'))
    if is_wide == is_long:
        raise ValueError('配对设计必须且仅能提供一种先验结构：长表 pair_order=[基线,目标] 或宽表 pair_columns=[列1,列2]')

    pair_id_col = cfg.get('pair_id') or cfg.get('id')
    if not pair_id_col or pair_id_col not in report['columns']:
        raise ValueError('配对设计缺少有效的先验配对粒度字段 pair_id')

    audit = []
    # Map pair_id -> {label: list of (entry, value)}
    pair_buckets = {}
    exact_dup_count = 0

    if is_wide:
        pair_cols = cfg['pair_columns']
        if not isinstance(pair_cols, list) or len(pair_cols) != 2 or pair_cols[0] == pair_cols[1]:
            raise ValueError('pair_columns 必须为两个不同列名')
        if not set(pair_cols) <= set(report['columns']) or pair_id_col in set(pair_cols):
            raise ValueError('pair_columns 字段缺失或与 pair_id 冲突')
        first_label, second_label = str(pair_cols[0]), str(pair_cols[1])

        seen_exact = set()
        for i, row in enumerate(rows, 1):
            pid = norm(row[pair_id_col])
            s1, s2 = norm(row[first_label]), norm(row[second_label])
            row_sig = tuple((k, norm(row[k])) for k in report['columns'])
            entry = dict(
                record=i,
                pair_id=pid,
                id=norm(row[cfg['id']]) if cfg.get('id') and cfg['id'] in report['columns'] else pid,
                raw_first=s1,
                raw_second=s2,
                flags=[],
                included=False,
            )
            audit.append(entry)
            if pid in missing:
                entry['flags'].append('missing_pair_id')
                continue
            if row_sig in seen_exact:
                entry['flags'].append('exact_duplicate')
                exact_dup_count += 1
                continue
            seen_exact.add(row_sig)

            pair_buckets.setdefault(pid, {first_label: [], second_label: []})
            valid_cells = {}
            for lbl, raw_val, miss_flag, inv_flag in (
                (first_label, s1, 'missing_first_value', 'invalid_first_number'),
                (second_label, s2, 'missing_second_value', 'invalid_second_number'),
            ):
                if numeric_missing(raw_val, missing):
                    entry['flags'].append(miss_flag)
                else:
                    try:
                        x = float(raw_val)
                        if not math.isfinite(x):
                            raise ValueError
                        valid_cells[lbl] = x
                    except ValueError:
                        entry['flags'].append(inv_flag)
            if len(valid_cells) == 2:
                for lbl, x in valid_cells.items():
                    pair_buckets[pid][lbl].append((entry, x))
            else:
                entry['flags'].append('incomplete_wide_row_not_paired')
    else:
        pair_order = cfg['pair_order']
        if not isinstance(pair_order, list) or len(pair_order) != 2:
            raise ValueError('pair_order 必须为两个不同条件水平 [基线, 目标]')
        first_label, second_label = str(pair_order[0]).strip(), str(pair_order[1]).strip()
        if not first_label or not second_label or first_label == second_label:
            raise ValueError('pair_order 必须为两个不同的非空条件水平 [基线, 目标]')
        group_col = cfg.get('group')
        value_col = cfg.get('value')
        if not group_col or not value_col or len({pair_id_col, group_col, value_col}) != 3:
            raise ValueError('长表配对设计需要互异的 pair_id、group 与 value 字段')
        if not {pair_id_col, group_col, value_col} <= set(report['columns']):
            raise ValueError('长表配对设计存在缺失字段')
        row_id_col = cfg.get('id') if (cfg.get('id') and cfg['id'] in report['columns']) else None

        seen_exact = set()
        seen_row_id = {}
        for i, row in enumerate(rows, 1):
            pid = norm(row[pair_id_col])
            cond = norm(row[group_col])
            sval = norm(row[value_col])
            rid = norm(row[row_id_col]) if row_id_col else f'{pid}::{cond}::{i}'
            row_sig = tuple((k, norm(row[k])) for k in report['columns'])
            entry = dict(record=i, id=rid, pair_id=pid, group=cond, raw=sval, flags=[], included=False)
            audit.append(entry)
            if pid in missing:
                entry['flags'].append('missing_pair_id')
                continue
            if row_sig in seen_exact:
                entry['flags'].append('exact_duplicate')
                exact_dup_count += 1
                continue
            seen_exact.add(row_sig)
            if row_id_col and row_id_col != pair_id_col:
                if rid in missing:
                    entry['flags'].append('missing_id')
                    continue
                seen_row_id.setdefault(rid, []).append((entry, row))
            if cond in missing:
                entry['flags'].append('missing_group')
            elif cond not in (first_label, second_label):
                entry['flags'].append('unexpected_condition')
            if numeric_missing(sval, missing):
                entry['flags'].append('missing_value')
            else:
                try:
                    x = float(sval)
                    if not math.isfinite(x):
                        raise ValueError
                    entry['value'] = x
                except ValueError:
                    entry['flags'].append('invalid_number')

        # Check conflicting distinct row IDs (only if id is distinct from pair_id)
        if row_id_col and row_id_col != pair_id_col:
            for bucket in seen_row_id.values():
                if len(bucket) > 1 and any(r != bucket[0][1] for _, r in bucket):
                    for e, _ in bucket:
                        e['flags'].append('conflicting_id')

        for e in audit:
            pid = e['pair_id']
            if pid and pid not in missing and 'exact_duplicate' not in e['flags']:
                pair_buckets.setdefault(pid, {first_label: [], second_label: []})
            if not e['flags']:
                pair_buckets[pid][e['group']].append((e, e['value']))

    # Resolve technical replicates within (pair_id, condition) and audit unmatched pairs
    tech_rep_cells = []
    unconfigured_tech_reps = False
    resolved_pairs = []
    unmatched_pairs = []
    extra_rep_rows = 0

    for pid in sorted(pair_buckets):
        cell_map = pair_buckets[pid]
        cell_vals = {}
        cell_blocked = False
        for lbl in (first_label, second_label):
            obs = cell_map[lbl]
            if len(obs) == 0:
                cell_vals[lbl] = None
            elif len(obs) == 1:
                cell_vals[lbl] = obs[0][1]
            else:
                vals = [v for _, v in obs]
                extra_rep_rows += len(vals) - 1
                cell_sd = _safe_sd(np.array(vals, dtype=float))
                rec_info = dict(
                    pair_id=pid,
                    condition=lbl,
                    n_replicates=len(vals),
                    values=vals,
                    within_cell_sd=cell_sd,
                    policy=tech_policy or 'unconfigured',
                )
                if tech_policy == 'mean':
                    agg_v = float(np.mean(vals))
                    rec_info['aggregated_value'] = agg_v
                    cell_vals[lbl] = agg_v
                    for e, _ in obs:
                        e['flags'].append('technical_replicate_aggregated')
                elif tech_policy == 'median':
                    agg_v = float(np.median(vals))
                    rec_info['aggregated_value'] = agg_v
                    cell_vals[lbl] = agg_v
                    for e, _ in obs:
                        e['flags'].append('technical_replicate_aggregated')
                elif tech_policy == 'isolate':
                    rec_info['aggregated_value'] = None
                    cell_vals[lbl] = None
                    cell_blocked = True
                    for e, _ in obs:
                        e['flags'].append('technical_replicate_isolated')
                else:
                    rec_info['aggregated_value'] = None
                    cell_vals[lbl] = None
                    cell_blocked = True
                    unconfigured_tech_reps = True
                    for e, _ in obs:
                        e['flags'].append('unconfigured_technical_replicate')
                tech_rep_cells.append(rec_info)

        v1, v2 = cell_vals[first_label], cell_vals[second_label]
        if v1 is not None and v2 is not None and not cell_blocked:
            diff_val = (v2 - v1) if diff_dir == 'second_minus_first' else (v1 - v2)
            resolved_pairs.append(dict(pair_id=pid, first=v1, second=v2, diff=diff_val))
            for lbl in (first_label, second_label):
                for e, _ in cell_map[lbl]:
                    e['included'] = True
        else:
            present = [lbl for lbl in (first_label, second_label) if len(cell_map[lbl]) > 0]
            missing_lbls = [lbl for lbl in (first_label, second_label) if len(cell_map[lbl]) == 0]
            reason = 'technical_replicate_blocked' if cell_blocked else 'unmatched_pair'
            unmatched_pairs.append(dict(
                pair_id=pid,
                present_conditions=present,
                missing_conditions=missing_lbls,
                reason=reason,
            ))
            if not cell_blocked:
                for lbl in present:
                    for e, _ in cell_map[lbl]:
                        e['flags'].append('unmatched_pair')

    diff_formula = f'{second_label} - {first_label}' if diff_dir == 'second_minus_first' else f'{first_label} - {second_label}'
    first_arr = np.array([p['first'] for p in resolved_pairs], dtype=float)
    second_arr = np.array([p['second'] for p in resolved_pairs], dtype=float)
    diff_arr = np.array([p['diff'] for p in resolved_pairs], dtype=float)

    pair_ref_scale = (
        max(float(np.max(np.abs(first_arr))), float(np.max(np.abs(second_arr))))
        if len(diff_arr) > 0
        else None
    )
    report['summary'] = {
        first_label: _summarize_series(first_arr),
        second_label: _summarize_series(second_arr),
        f'diff ({diff_formula})': _summarize_series(diff_arr, ref_scale=pair_ref_scale),
    }
    report['paired_audit'] = dict(
        format='wide' if is_wide else 'long',
        pair_id_column=pair_id_col,
        first_condition=first_label,
        second_condition=second_label,
        difference_direction=diff_dir,
        difference_formula=diff_formula,
        technical_replicate_policy=tech_policy or 'unconfigured',
        unconfigured_technical_replicates=unconfigured_tech_reps,
        exact_duplicates_removed=exact_dup_count,
        distinct_pair_ids=len(pair_buckets),
        complete_pairs=len(resolved_pairs),
        unmatched_pair_count=len(unmatched_pairs),
        unmatched_pairs=unmatched_pairs,
        technical_replicate_cells_count=len(tech_rep_cells),
        technical_replicate_extra_rows=extra_rep_rows,
        technical_replicate_cells=tech_rep_cells,
    )
    report.update(
        total=len(rows),
        included=sum(e['included'] for e in audit),
    )
    report['excluded'] = len(rows) - report['included']
    report['true_zeros'] = int(np.sum(first_arr == 0.0) + np.sum(second_arr == 0.0))
    report['issues'] = sorted({f for e in audit for f in e['flags']})

    save(out / 'audit.json', audit)
    with (out / 'clean.csv').open('w', encoding='utf8', newline='') as f:
        w = csv.writer(f)
        w.writerow(['pair_id', first_label, second_label, f'diff({diff_formula})'])
        for p in resolved_pairs:
            w.writerow([p['pair_id'], p['first'], p['second'], p['diff']])

    return {
        first_label: first_arr,
        second_label: second_arr,
        '_diff': diff_arr,
        '_first_label': first_label,
        '_second_label': second_label,
        '_diff_formula': diff_formula,
        '_unconfigured_tech_reps': unconfigured_tech_reps,
    }


def plot(groups, out, unit):
    visible = {k: v for k, v in groups.items() if not str(k).startswith('_')}
    values = [x for a in visible.values() for x in a]
    if not values:
        return
    lo, hi = min(values), max(values)
    pos = lambda x: 205 + 535 * (x - lo) / (hi - lo) if hi != lo else 470
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="800" height="{100 + 60 * len(visible)}">',
        '<rect width="100%" height="100%" fill="white"/>',
        f'<text x="20" y="25">原始纳入值 · {escape(unit)}　橙线为均值</text>',
        f'<text x="205" y="54">{lo:.15g}</text><text x="740" y="54" text-anchor="end">{hi:.15g}</text>',
    ]
    for i, (g, a) in enumerate(visible.items()):
        y = 90 + i * 60
        lines.append(f'<text x="15" y="{y}">{escape(str(g)[:14])} (n={len(a)})</text>')
        for j, x in enumerate(sorted(a)):
            lines.append(f'<circle cx="{pos(x)}" cy="{y + j % 7 * 4 - 12}" r="3" fill="#076979" opacity=".55"/>')
        if len(a):
            lines.append(f'<rect x="{pos(float(a.mean())) - 1.5}" y="{y - 18}" width="3" height="36" fill="#e76017"/>')
    (out / 'distribution.svg').write_text('\n'.join(lines + ['</svg>']), encoding='utf8')


def _parse_small_sample_policy(cfg, design, correction=None):
    """
    Validate optional explicit small-sample policy.

    Default (omitted or mode='pause_on_flags') preserves conservative pause
    when n < 30 and (outliers > 0 or shapiro_p < 0.05).
    Hard guards (n < 3 or zero variance) can NEVER be overridden.
    """
    raw = cfg.get('small_sample_policy')
    if raw is None:
        return dict(mode='pause_on_flags', allow_iqr_extremes=False, allow_shapiro_deviation=False)
    if not isinstance(raw, dict):
        raise ValueError('small_sample_policy 必须为 JSON 对象')
    mode = str(raw.get('mode', 'pause_on_flags')).strip()
    if mode not in ('pause_on_flags', 'retain_prespecified'):
        raise ValueError(f'small_sample_policy.mode 仅支持 pause_on_flags 或 retain_prespecified，收到: {mode}')
    if mode == 'pause_on_flags':
        return dict(mode='pause_on_flags', allow_iqr_extremes=False, allow_shapiro_deviation=False)

    if raw.get('confirmed_valid_observations') is not True:
        raise ValueError('retain_prespecified 必须显式声明 confirmed_valid_observations=true（由数据字典证实观测有效）')
    if raw.get('retain_all_values', True) is not True:
        raise ValueError('retain_prespecified 必须设置 retain_all_values=true（全量保留有效观测，禁止静默删点）')
    justification = raw.get('justification')
    if not isinstance(justification, str) or len(justification.strip()) < 8:
        raise ValueError('retain_prespecified 必须提供不少于 8 字的 justification 依据说明（写明工单预定方法与字典依据）')

    prespec = str(raw.get('prespecified_method', '')).strip().lower()
    if design == 'independent':
        expected_methods = {'welch', f'welch_{correction}'} if correction else {'welch', 'welch_holm', 'welch_bonferroni'}
        if prespec not in expected_methods:
            raise ValueError(
                f'retain_prespecified.prespecified_method={prespec!r} 与当前独立组配置不匹配（允许: {sorted(expected_methods)}）'
            )
    elif design == 'paired':
        if prespec != 'paired_t':
            raise ValueError(f'配对设计下 prespecified_method 必须为 paired_t，收到: {prespec!r}')
    else:
        raise ValueError(f'设计 {design!r} 不支持 retain_prespecified')

    allow_iqr = raw.get('allow_iqr_extremes', True)
    allow_shapiro = raw.get('allow_shapiro_deviation', False)
    if not isinstance(allow_iqr, bool) or not isinstance(allow_shapiro, bool):
        raise ValueError('allow_iqr_extremes 与 allow_shapiro_deviation 必须为布尔值')
    if not allow_iqr and not allow_shapiro:
        raise ValueError('retain_prespecified 至少需显式启用 allow_iqr_extremes 或 allow_shapiro_deviation 之一')

    return dict(
        mode='retain_prespecified',
        prespecified_method=prespec,
        confirmed_valid_observations=True,
        retain_all_values=True,
        allow_iqr_extremes=allow_iqr,
        allow_shapiro_deviation=allow_shapiro,
        justification=justification.strip(),
        dictionary_ref=str(raw.get('dictionary_ref', '')).strip() or None,
    )


def _evaluate_small_sample_gate(diag_items, policy, notes, r):
    """
    Evaluate n < 30 IQR/Shapiro flags against thresholds (n<30, 1.5*IQR, alpha=0.05)
    without modifying any threshold. Returns True if inference may proceed, False to pause.
    """
    iqr_flagged = [
        dict(group=name, n=d['n'], outliers=d['outliers'], q1=d['q1'], median=d['median'], q3=d['q3'], iqr=d['iqr'], min=d['min'], max=d['max'])
        for name, d in diag_items
        if d['n'] < 30 and d.get('outliers', 0) > 0
    ]
    shapiro_flagged = [
        dict(group=name, n=d['n'], shapiro_p=d['shapiro_p'])
        for name, d in diag_items
        if d['n'] < 30 and d.get('shapiro_p') is not None and d['shapiro_p'] < 0.05
    ]
    r['small_sample_diagnostics'] = dict(
        thresholds=dict(small_n=30, iqr_fence_k=1.5, shapiro_alpha=0.05),
        iqr_flagged_groups=iqr_flagged,
        shapiro_flagged_groups=shapiro_flagged,
        policy_mode=policy['mode'],
    )
    if not iqr_flagged and not shapiro_flagged:
        return True

    if policy['mode'] != 'retain_prespecified':
        notes.append('小样本存在非正态信号或离群点，按默认保护策略暂停均值推断，复核分布与测量过程')
        return False

    if iqr_flagged and not policy['allow_iqr_extremes']:
        notes.append('小样本检出 1.5 IQR 极端值，且 small_sample_policy.allow_iqr_extremes=false，保持暂停')
        return False
    if shapiro_flagged and not policy['allow_shapiro_deviation']:
        notes.append(
            '小样本存在 Shapiro-Wilk p<0.05 非正态信号，且未显式开启 allow_shapiro_deviation=true，'
            '遵循不硬套原则暂停均值推断；若字典证实由合法保留极端值引起且工单预定参数比较，请显式配置并说明依据。'
        )
        return False

    # Authorized explicit retention: keep ALL valid values, record full diagnostics & limitations
    r['small_sample_policy_applied'] = dict(
        mode=policy['mode'],
        prespecified_method=policy['prespecified_method'],
        confirmed_valid_observations=True,
        retain_all_values=True,
        allow_iqr_extremes=policy['allow_iqr_extremes'],
        allow_shapiro_deviation=policy['allow_shapiro_deviation'],
        justification=policy['justification'],
        dictionary_ref=policy['dictionary_ref'],
        triggered_iqr_groups=[g['group'] for g in iqr_flagged],
        triggered_shapiro_groups=[g['group'] for g in shapiro_flagged],
    )
    if shapiro_flagged and 'shapiro_deviation_retained' not in r['issues']:
        r['issues'] = sorted(set(r['issues']) | {'shapiro_deviation_retained'})
    diag_parts = []
    if iqr_flagged:
        diag_parts.append(
            'IQR 标记组: ' + '; '.join(f"{g['group']}(n={g['n']}, outliers={g['outliers']}, range=[{g['min']:.15g}, {g['max']:.15g}])" for g in iqr_flagged)
        )
    if shapiro_flagged:
        diag_parts.append(
            'Shapiro p<0.05 组: ' + '; '.join(f"{g['group']}(n={g['n']}, p={g['shapiro_p']:.4g})" for g in shapiro_flagged)
        )
    ref_part = f"（字典出处: {policy['dictionary_ref']}）" if policy['dictionary_ref'] else ''
    notes.append(
        f"已按显式预定保留策略（{policy['prespecified_method']}）全量保留所有有效观测并继续参数计算；"
        f"依据：{policy['justification']}{ref_part}。诊断：{' | '.join(diag_parts)}。"
        '局限：小样本中保留合法极端值或偏态会增加均值差与参数置信区间对尾部观测的敏感性，请结合中位数/IQR 分布汇总一并解读。'
    )
    return True


def compare_independent(groups, cfg, r):
    info = r['summary']
    notes = r['uncertainty']
    if len(groups) < 2:
        notes.append('不足两组')
        return
    correction = str(cfg.get('multiple_correction', 'holm')).strip().lower()
    if correction not in ('holm', 'bonferroni'):
        raise ValueError(f'multiple_correction 仅支持 holm 或 bonferroni，收到: {correction}')
    policy = _parse_small_sample_policy(cfg, 'independent', correction=correction)

    # Hard guards (n < 3 or zero variance) can NEVER be overridden by small_sample_policy
    if any(d['n'] < 3 or d.get('zero_variance') or not d.get('sd') for d in info.values()):
        notes.append('存在不足三条有效记录或零方差的组（疑似量程饱和或恒定读数），仅作描述，不输出伪推断')
        return
    median_deviations = [np.abs(a - np.median(a)) for a in groups.values()]
    if all(_is_constant_array(dev) for dev in median_deviations):
        r['levene_median_p'] = None
        notes.append('Brown–Forsythe 诊断无法定义（各组绝对中位差的组内方差为零）；该诊断不用于切换总体检验。')
    else:
        with np.errstate(divide='ignore', invalid='ignore'):
            lev = stats.levene(*groups.values(), center='median')
        r['levene_median_p'] = float(lev.pvalue) if np.isfinite(lev.pvalue) else None
    if not _evaluate_small_sample_gate(list(info.items()), policy, notes, r):
        return

    # Choose the inferential model a priori, not by thresholding Levene's diagnostic.
    # Classic between/within effects are retained as descriptive summaries under Welch.
    omnibus_method = cfg.get('omnibus_method', 'welch_anova')
    if omnibus_method not in ('welch_anova', 'classical_anova'):
        raise ValueError('omnibus_method 仅支持 welch_anova 或 classical_anova')
    if len(groups) >= 3:
        all_vals = np.concatenate(list(groups.values()))
        grand_mean = float(all_vals.mean())
        ss_between = float(sum(len(a) * (float(a.mean()) - grand_mean) ** 2 for a in groups.values()))
        ss_within = float(sum(0.0 if _is_constant_array(a) else float(np.sum((a - a.mean()) ** 2)) for a in groups.values()))
        ss_total = ss_between + ss_within
        df1 = len(groups) - 1
        df2 = len(all_vals) - len(groups)
        ms_within = ss_within / df2 if df2 > 0 else 0.0
        if ms_within > 0.0 and ss_total > 0.0:
            f_stat = (ss_between / df1) / ms_within
            p_anova = float(stats.f.sf(f_stat, df1, df2))
            eta_sq = ss_between / ss_total
            omega_sq = max(0.0, (ss_between - df1 * ms_within) / (ss_total + ms_within))
            r['omnibus'] = dict(
                method='One-way ANOVA',
                f=float(f_stat),
                df1=int(df1),
                df2=int(df2),
                p=p_anova,
                eta_squared=float(eta_sq),
                omega_squared=float(omega_sq),
                effect_size_scope='classical sums of squares; descriptive only under Welch',
            )
            if omnibus_method == 'welch_anova':
                counts = np.asarray([len(a) for a in groups.values()], dtype=float)
                variances = np.asarray([_safe_var(a) for a in groups.values()], dtype=float)
                means = np.asarray([float(a.mean()) for a in groups.values()], dtype=float)
                # Standardize before constructing inverse-variance weights so small
                # but finite measurements do not create enormous unscaled weights.
                unit_sd = math.sqrt(float(max(variances)))
                w = counts / (variances / float(max(variances)))
                w_rel = w / float(w.sum())
                centered_means = (means - means[0]) / unit_sd
                y_bar = float(np.dot(w_rel, centered_means))
                adjustment = float(np.sum((1.0 - w_rel) ** 2 / (counts - 1.0)))
                k = len(counts)
                d2 = (k * k - 1) / (3.0 * adjustment)
                f_w = float(np.dot(w, (centered_means - y_bar) ** 2) / (k - 1))
                f_w /= 1.0 + 2.0 * (k - 2) * adjustment / (k * k - 1)
                r['omnibus'].update(method='Welch one-way ANOVA', f=f_w, df2=d2,
                                      p=float(stats.f.sf(f_w, k - 1, d2)))
            elif r['levene_median_p'] is not None and r['levene_median_p'] < .05:
                notes.append('工单指定经典等方差 ANOVA；Brown–Forsythe 诊断提示方差不齐，总体 p 值须谨慎解读。')

    m = math.comb(len(groups), 2)
    alpha = 0.05
    method_label = 'Welch two-sided, Holm-Bonferroni' if correction == 'holm' else 'Welch two-sided, Bonferroni'
    r.update(
        method=method_label,
        multiple_correction=correction,
        family_alpha=alpha,
        comparisons=m,
    )

    raw_rows = []
    for left, right in itertools.combinations(sorted(groups), 2):
        a, b = groups[left], groups[right]
        na, nb = len(a), len(b)
        va, vb = _safe_var(a), _safe_var(b)
        if va == 0.0 and vb == 0.0:
            notes.append(f'{left} 与 {right} 组内方差均为零，跳过参数推断')
            return
        u, v = va / na, vb / nb
        se = math.sqrt(u + v)
        share_u, share_v = u / (u + v), v / (u + v)
        df = 1.0 / (share_u ** 2 / (na - 1) + share_v ** 2 / (nb - 1))
        delta = float(a.mean() - b.mean())
        t_val = delta / se
        p_raw = float(2.0 * stats.t.sf(abs(t_val), df))

        # Standardized effect size: Cohen's d & small-sample unbiased Hedges' g
        df_pooled = na + nb - 2
        s_pooled = math.sqrt(((na - 1) * va + (nb - 1) * vb) / df_pooled)
        cohens_d = float(delta / s_pooled) if s_pooled > 0.0 else None
        j_factor = (1.0 - 3.0 / (4.0 * df_pooled - 1.0)) if df_pooled > 1 else None
        hedges_g = float(j_factor * cohens_d) if (cohens_d is not None and j_factor is not None) else None

        margin_95 = float(stats.t.isf(alpha / 2.0, df) * se)
        margin_sim = float(stats.t.isf((alpha / 2.0) / m, df) * se)
        raw_rows.append(dict(
            left=left,
            right=right,
            contrast=f'{left} - {right}',
            n_left=na,
            n_right=nb,
            mean_difference=delta,
            se=se,
            t=float(t_val),
            df=float(df),
            p=p_raw,
            p_bonferroni=min(1.0, m * p_raw),
            cohens_d=cohens_d,
            hedges_g=hedges_g,
            ci_95=[delta - margin_95, delta + margin_95],
            ci_95_level=1.0 - alpha,
            ci_simultaneous=[delta - margin_sim, delta + margin_sim],
            ci=[delta - margin_sim, delta + margin_sim],
            ci_level=1.0 - alpha / m,
        ))

    p_holms = _holm_bonferroni([row['p'] for row in raw_rows])
    for row, p_h in zip(raw_rows, p_holms):
        row['p_holm'] = float(p_h)
        adj = row['p_holm'] if correction == 'holm' else row['p_bonferroni']
        row['p_adjusted'] = float(adj)
        delta = row['mean_difference']
        direction = ('较高' if delta > 0 else '较低') if adj < alpha else '差异证据不足，不能认定等效'
        g_str = f"，Hedges' g={row['hedges_g']:.4g}" if row['hedges_g'] is not None else ''
        row['interpretation'] = (
            f"{row['left']} 相对 {row['right']} {direction}，"
            f"均值差 {delta:.15g} {cfg['unit']}{g_str}"
        )
        r['results'].append(row)

    r['status'] = 'ok'


def compare_paired(paired_data, cfg, r):
    notes = r['uncertainty']
    diff_arr = paired_data['_diff']
    diff_formula = paired_data['_diff_formula']
    first_label = paired_data['_first_label']
    second_label = paired_data['_second_label']
    diff_key = f'diff ({diff_formula})'
    diff_info = r['summary'][diff_key]

    if paired_data['_unconfigured_tech_reps']:
        notes.append(
            '检测到同一配对单位在同一条件下存在多条技术重复，但未在 rules.json 中显式声明 '
            'technical_replicates（mean/median/isolate），遵循“未知不猜”原则暂停配对推断。'
        )
        return

    policy = _parse_small_sample_policy(cfg, 'paired')

    n_pairs = len(diff_arr)
    if n_pairs < 3:
        notes.append(f'完整有效配对仅 {n_pairs} 对（不足 3 对），仅作描述，不执行配对推断')
        return

    if diff_info.get('zero_variance') or not diff_info.get('sd'):
        notes.append('配对差值方差为零（所有配对差值均为常数），仅作描述，不可输出伪推断')
        return

    if not _evaluate_small_sample_gate([(diff_key, diff_info)], policy, notes, r):
        return

    alpha = 0.05
    mean_diff = float(diff_arr.mean())
    sd_diff = float(diff_info['sd'])
    se = sd_diff / math.sqrt(n_pairs)
    df = n_pairs - 1
    t_val = mean_diff / se
    p_val = float(2.0 * stats.t.sf(abs(t_val), df))
    margin_95 = float(stats.t.isf(alpha / 2.0, df) * se)
    cohens_dz = float(mean_diff / sd_diff)
    hedges_gz = float((1.0 - 3.0 / (4.0 * df - 1.0)) * cohens_dz) if df > 1 else None

    r.update(
        method='Paired two-sided t-test',
        family_alpha=alpha,
        comparisons=1,
        difference_formula=diff_formula,
    )
    direction = ('升高' if mean_diff > 0 else '降低') if p_val < alpha else '差值证据不足，不能认定等效'
    gz_str = f"，Hedges' g_z={hedges_gz:.4g}" if hedges_gz is not None else ''
    r['results'].append(dict(
        left=second_label if r['paired_audit']['difference_direction'] == 'second_minus_first' else first_label,
        right=first_label if r['paired_audit']['difference_direction'] == 'second_minus_first' else second_label,
        contrast=diff_formula,
        n_pairs=n_pairs,
        mean_difference=mean_diff,
        sd_difference=sd_diff,
        se=se,
        t=float(t_val),
        df=int(df),
        p=p_val,
        p_adjusted=p_val,
        cohens_dz=cohens_dz,
        hedges_gz=hedges_gz,
        ci_95=[mean_diff - margin_95, mean_diff + margin_95],
        ci_95_level=1.0 - alpha,
        ci=[mean_diff - margin_95, mean_diff + margin_95],
        ci_level=1.0 - alpha,
        interpretation=f'按配对差值 ({diff_formula}) 评估：{direction}，配对均值差 {mean_diff:.15g} {cfg["unit"]}，Cohen\'s d_z={cohens_dz:.4g}{gz_str}',
    ))
    r['status'] = 'ok'


def compare(groups, cfg, r):
    design = cfg.get('design')
    if design == 'independent':
        compare_independent(groups, cfg, r)
    elif design == 'paired':
        compare_paired(groups, cfg, r)
    else:
        r['uncertainty'].append(f'未确认受支持的实验设计 ({design})，不执行参数推断')


def _render_report_md(r):
    lines = [
        f"# {r['case_id']} ｜ {r['status']}",
        f"纳入 {r['included']} / {r['total']}，单位 {r['unit']}，设计 `{r['rules'].get('design')}`。",
    ]
    if r.get('sql_evidence'):
        se = r['sql_evidence']
        ret_rows = se.get('post_filter_rows', se.get('returned_rows'))
        if se['fanout_detected'] and not se['fanout_prevented']:
            fanout_desc = '增行检出=True，处理=已阻断执行（未声明聚合规则）'
            ret_str = '0（已阻断）'
        elif se['fanout_detected'] and se['fanout_prevented']:
            fanout_desc = '增行检出=True，处理=已预聚合保护至基础表粒度'
            ret_str = str(ret_rows)
        else:
            fanout_desc = '增行检出=False，粒度一致'
            ret_str = str(ret_rows)
        lines.append(
            f"只读 SQLite 证据：模式 `{se['mode']}`，基础表 `{se.get('base_table')}` "
            f"（基础行={se.get('base_rows')}，返回行={ret_str}，{fanout_desc}）。"
        )
    if r.get('paired_audit'):
        pa = r['paired_audit']
        lines.append(
            f"配对审计：粒度 `{pa['pair_id_column']}`，先验差值方向 `{pa['difference_formula']}`，"
            f"完整配对 {pa['complete_pairs']} / {pa['distinct_pair_ids']}，缺对/隔离 {pa['unmatched_pair_count']}，"
            f"技术重复单元格 {pa['technical_replicate_cells_count']}（策略 `{pa['technical_replicate_policy']}`）。"
        )
    if r.get('small_sample_policy_applied'):
        sp = r['small_sample_policy_applied']
        lines.append(
            f"小样本预定保留策略：方法 `{sp['prespecified_method']}`，全量保留所有有效观测，"
            f"IQR 触发组={sp['triggered_iqr_groups']}，Shapiro 触发组={sp['triggered_shapiro_groups']}；"
            f"依据：{sp['justification']}"
            + (f"（字典出处：`{sp['dictionary_ref']}`）" if sp.get('dictionary_ref') else '')
            + '。'
        )
    if r.get('omnibus'):
        ob = r['omnibus']
        lines.append(
            f"总体单因素方差分析（{ob['method']}）：F({ob['df1']}, {ob['df2']:.8g})={ob['f']:.15g}，"
            f"真实 p={ob['p']:.15g}，经典平方和效应量 η²={ob['eta_squared']:.4g}（ω²={ob['omega_squared']:.4g}；"
            "在 Welch 总体检验下只作描述）。"
        )
    if r['results']:
        if r['rules'].get('design') == 'paired':
            lines.append(f"配对双侧 t 检验（差值方向 {r.get('difference_formula')}），附 95% 均值差置信区间与配对标准化效应量。")
            for z in r['results']:
                l95, h95 = z['ci_95']
                lines.append(
                    f"- {z['interpretation']}；真实 p={z['p']:.15g}；"
                    f"95% CI [{l95:.15g}, {h95:.15g}] {r['unit']}（n_pairs={z['n_pairs']}，df={z['df']}，t={z['t']:.15g}）。"
                )
        else:
            corr = r.get('multiple_correction', 'holm')
            corr_name = 'Holm-Bonferroni' if corr == 'holm' else 'Bonferroni'
            m = r.get('comparisons', len(r['results']))
            lines.append(
                f"双侧 Welch 检验（左组减右组，{m} 组两两比较，{corr_name} 校正，族错误率 α=0.05）。"
                + (
                    f" 单对 95% CI 反映单次对比精度；同时给出保守族同时置信区间（{100 * (1 - 0.05 / m):.2f}%，Bonferroni 水平）。"
                    if m > 1
                    else " 附 95% 总体均值差置信区间与标准化效应量 Hedges' g。"
                )
            )
            for z in r['results']:
                l95, h95 = z['ci_95']
                lsim, hsim = z['ci']
                ci_note = (
                    f"单对 95% CI [{l95:.15g}, {h95:.15g}]，保守同时区间 [{lsim:.15g}, {hsim:.15g}]"
                    if m > 1
                    else f"95% CI [{l95:.15g}, {h95:.15g}]"
                )
                lines.append(
                    f"- {z['interpretation']}；{ci_note} {r['unit']}；"
                    f"原始真实 p={z['p']:.15g}，{corr_name} 校正 p={z['p_adjusted']:.15g}（df={z['df']:.4g}，t={z['t']:.15g}）。"
                )
    lines.extend(r['uncertainty'])
    return '\n\n'.join(lines) + '\n'


def _resolve_input_provenance(args, cfg):
    """
    Resolve genuine original_inputs vs adapted_inputs paths on disk.
    Never allows an adapted input to masquerade as original_inputs.
    """
    rules_dir = args.rules.resolve().parent
    raw_decl = []
    for p in (args.original_input or []):
        raw_decl.append(Path(p).resolve())

    cfg_orig = cfg.get('original_inputs')
    if isinstance(cfg_orig, str) and cfg_orig.strip():
        p = Path(cfg_orig.strip())
        raw_decl.append((p if p.is_absolute() else (rules_dir / p)).resolve())
    elif isinstance(cfg_orig, list):
        for item in cfg_orig:
            if not isinstance(item, str) or not item.strip():
                raise ValueError('original_inputs 列表项必须为非空文件路径字符串')
            p = Path(item.strip())
            raw_decl.append((p if p.is_absolute() else (rules_dir / p)).resolve())
    elif cfg_orig is not None:
        raise ValueError('original_inputs 必须为文件路径字符串或路径列表')

    # Deduplicate preserving order
    declared_originals = []
    seen = set()
    for p in raw_decl:
        if p not in seen:
            seen.add(p)
            declared_originals.append(p)

    input_role = str(cfg.get('input_role', 'original')).strip().lower()
    if input_role not in ('original', 'adapted'):
        raise ValueError(f'input_role 仅支持 original 或 adapted，收到: {input_role}')
    if input_role == 'adapted' and not declared_originals:
        raise ValueError(
            '已声明 input_role=adapted，但未提供原始输入路径 original_inputs（或 --original-input），'
            '严禁以适配文件冒充原始输入摘要'
        )

    data_resolved = args.data.resolve()
    if not data_resolved.is_file():
        raise FileNotFoundError(f'输入数据文件不存在: {args.data}')

    if input_role == 'adapted' and data_resolved in seen:
        raise ValueError('已声明 input_role=adapted，但待分析文件也出现在 original_inputs；请提供独立的原始文件路径')

    if declared_originals:
        for p in declared_originals:
            if not p.is_file():
                raise FileNotFoundError(f'原始输入文件不存在（禁止以适配文件替代）: {p}')
        original_paths = declared_originals
        adapted_paths = [] if data_resolved in set(original_paths) else [data_resolved]
    else:
        original_paths = [data_resolved]
        adapted_paths = []

    return original_paths, adapted_paths


def _write_run_manifest(out, case_id, status, original_paths, adapted_paths):
    if not original_paths:
        return None
    arts = [p for p in sorted(out.iterdir()) if p.is_file() and p.name != 'run.json']
    manifest = digest_manifest.build_run_manifest(
        case_id=case_id,
        status=status,
        original_inputs=original_paths,
        adapted_inputs=adapted_paths,
        artifacts=arts,
        out_dir=out,
    )
    save(out / 'run.json', manifest)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('data', type=Path)
    parser.add_argument('rules', type=Path)
    parser.add_argument('out', type=Path, help='new output directory')
    parser.add_argument(
        '--original-input',
        action='append',
        default=[],
        type=Path,
        help='Optional original raw input file path(s) when `data` is an adapted intermediate file.',
    )
    args = parser.parse_args()
    out = args.out
    out.mkdir(parents=True, exist_ok=False)
    r = dict(
        status='undetermined',
        case_id=None,
        results=[],
        uncertainty=[],
        versions=dict(
            python=platform.python_version(),
            numpy=np.__version__,
            scipy=scipy.__version__,
            sqlite=sqlite3.sqlite_version,
        ),
    )
    original_paths = []
    adapted_paths = []
    try:
        shutil.copyfile(__file__, out / 'analyze.py')
        dm_src = Path(__file__).resolve().parent / 'digest_manifest.py'
        if dm_src.is_file():
            shutil.copyfile(dm_src, out / 'digest_manifest.py')
        shutil.copyfile(args.rules, out / 'rules.json')
        cfg = json.loads((out / 'rules.json').read_text(encoding='utf8'))
        r['case_id'] = cfg['case_id']
        r['unit'] = cfg['unit']
        design = cfg.get('design')
        if not all(isinstance(cfg.get(k), str) and cfg[k].strip() for k in ('case_id', 'unit')):
            raise ValueError('请提供非空 case_id 和 unit')
        if design != 'paired':
            if not all(isinstance(cfg.get(k), str) and cfg[k].strip() for k in ('id', 'group', 'value')):
                raise ValueError('请提供非空标识、单位和字段名')
        if _is_sqlite_cfg(cfg) and any(Path(str(args.data) + s).exists() for s in ('-wal', '-journal')):
            raise ValueError('请使用已关闭且完成检查点的 SQLite 快照')

        original_paths, adapted_paths = _resolve_input_provenance(args, cfg)

        src = out / ('source.sqlite' if _is_sqlite_cfg(cfg) else 'source.csv')
        shutil.copyfile(args.data, src)
        r.update(
            source=src.name,
            original=args.data.name,
            sha256=digest(src),
            provenance=dict(
                is_adapted_input=bool(adapted_paths),
                original_inputs=[str(p) for p in original_paths],
                adapted_inputs=[str(p) for p in adapted_paths],
                run_manifest='run.json',
            ),
            rules=cfg,
        )

        try:
            rows = read_data(src, cfg, r)
        except GrainProtectionBlock as gerr:
            r.update(total=0, included=0, excluded=0, summary={}, issues=['join_fanout_blocked'])
            r['uncertainty'].append(str(gerr))
            r['uncertainty'].append('请对多对一/多对多右表声明聚合规则 aggregate，或在只读 SQL 中先聚合至分析单位粒度后再联接。')
            (out / 'report.md').write_text(_render_report_md(r), encoding='utf8')
            json.dumps(r, allow_nan=False)
            r['files'] = {p.name: digest(p) for p in sorted(out.iterdir()) if p.is_file()}
            save(out / 'result.json', r)
            _write_run_manifest(out, r['case_id'], r['status'], original_paths, adapted_paths)
            print(r['status'], out / 'result.json', '')
            return 0

        with np.errstate(over='raise', invalid='raise'):
            if design == 'paired':
                groups = clean_paired(rows, cfg, r, out)
            else:
                groups = clean(rows, cfg, r, out)
            plot(groups, out, cfg['unit'])
            compare(groups, cfg, r)

        if r['issues']:
            r['uncertainty'].append('请按 audit.json 核查排除项、缺对、技术重复或异常，缺失与删失机制可能影响估计。')
            non_trivial = set(r['issues']) - {'exact_duplicate', 'missing_value'}
            if non_trivial and r['status'] == 'ok':
                r['status'] = 'partial'
        if r.get('total', 0) > 0 and (r.get('excluded', 0) / r['total']) > 0.50:
            r['uncertainty'].append(
                f"排除/缺失比例较高（{r['excluded']}/{r['total']} = {100.0 * r['excluded'] / r['total']:.1f}%），"
                '可能存在严重选择偏差，请谨慎解读。'
            )
        r['uncertainty'].append(
            '独立性或配对结构依赖实验设计。置信区间针对总体均值差（非个体取值范围），'
            '统计显著性（p 值）不能证明因果关系或实际工程价值，未显著亦不能认定等效。'
        )
        (out / 'report.md').write_text(_render_report_md(r), encoding='utf8')
        json.dumps(r, allow_nan=False)
    except Exception as exc:
        keep_keys = ('case_id', 'versions', 'uncertainty', 'sql', 'schema', 'sha256', 'sql_evidence', 'provenance')
        r = {k: r[k] for k in keep_keys if k in r}
        r.update(
            status='missing_material' if isinstance(exc, FileNotFoundError) else 'failed',
            error=f'{type(exc).__name__}: {exc}',
            results=[],
        )
    r['files'] = {p.name: digest(p) for p in sorted(out.iterdir()) if p.is_file()}
    save(out / 'result.json', r)
    if original_paths:
        _write_run_manifest(out, r.get('case_id'), r['status'], original_paths, adapted_paths)
    print(r['status'], out / 'result.json', r.get('error', ''))
    return 2 if r['status'] in ('missing_material', 'failed') else 0


if __name__ == '__main__':
    sys.exit(main())
