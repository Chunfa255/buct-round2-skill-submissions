"""Auditable independent-group, paired-sample, correlation, regression, and contingency statistical analysis, Python >=3.9."""
import argparse
import csv
import hashlib
import itertools
import json
import math
import operator
import platform
import re
import shutil
import sqlite3
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.sax.saxutils import escape

import numpy as np
import scipy
from scipy import optimize, stats

sys.path.insert(0, str(Path(__file__).resolve().parent))
import digest_manifest  # noqa: E402

DEFAULT_SEED = 42
_HL_EXACT_LIMIT = 250000

_UNIT_TOKEN_RE = re.compile(
    r'^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*'
    r'([µμ]?[a-zA-ZΩΩ℃°%]+(?:\s*/\s*[µμ]?[a-zA-Z0-9^²³]+)?(?:\^[+-]?\d+)?)\s*$'
)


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


def _is_finite_json(v):
    return v is None or (isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)))


def _finite_or_none(v):
    if v is None:
        return None
    f = float(v)
    return f if math.isfinite(f) else None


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


def _centered_mean(arr):
    if len(arr) == 0:
        return None
    pivot = float(np.median(arr))
    return pivot + float(np.mean(arr - pivot))


def _safe_sd(arr, ref_scale=None):
    """Overflow/underflow/cancellation-safe sample SD (ddof=1) across float64 range."""
    n = len(arr)
    if n <= 1:
        return None
    if _is_constant_array(arr, ref_scale=ref_scale):
        return 0.0
    pivot = float(np.median(arr))
    shifted = arr - pivot
    scale = float(np.max(np.abs(shifted)))
    if scale == 0.0:
        return 0.0
    u = shifted / scale
    sd_u = float(u.std(ddof=1))
    return 0.0 if sd_u == 0.0 else float(sd_u * scale)


def _safe_var(arr, ref_scale=None):
    """Sample variance (ddof=1); returns None if variance overflows float64."""
    sd = _safe_sd(arr, ref_scale=ref_scale)
    if sd is None:
        return None
    if sd == 0.0:
        return 0.0
    try:
        v = sd * sd
        return float(v) if math.isfinite(v) else None
    except OverflowError:
        return None


def _exact_hedges_j(df):
    """Overflow-free exact unbiased correction factor J(df) via lgamma."""
    if df is None or df <= 1:
        return None
    return float(math.exp(math.lgamma(df / 2.0) - 0.5 * math.log(df / 2.0) - math.lgamma((df - 1.0) / 2.0)))


def _noncentral_t_ci(t_obs, df, scale_factor, alpha=0.05):
    """
    Invert the noncentral-t CDF to obtain an exact (1 - alpha) CI for standardized
    effect size delta = ncp / scale_factor. Falls back to None on numerical extremes.
    """
    if not (math.isfinite(t_obs) and math.isfinite(df) and df > 1 and scale_factor > 0):
        return None
    target_lo = 1.0 - alpha / 2.0  # P(T <= t_obs | nc_lo) = 1 - alpha/2
    target_hi = alpha / 2.0        # P(T <= t_obs | nc_hi) = alpha/2

    def solve_nc(target_cdf):
        # f(nc) = cdf(t_obs, df, nc) - target_cdf is strictly decreasing in nc
        half_w = max(5.0, abs(t_obs) * 0.5 + 4.0)
        lo = t_obs - half_w
        hi = t_obs + half_w
        with np.errstate(all='ignore'):
            for _ in range(40):
                c_lo = float(stats.nct.cdf(t_obs, df, lo))
                c_hi = float(stats.nct.cdf(t_obs, df, hi))
                if not (math.isfinite(c_lo) and math.isfinite(c_hi)):
                    return None
                if c_lo >= target_cdf and c_hi <= target_cdf:
                    break
                if c_lo < target_cdf:
                    lo -= half_w
                if c_hi > target_cdf:
                    hi += half_w
                half_w *= 2.0
            else:
                return None
            return float(optimize.brentq(lambda nc: float(stats.nct.cdf(t_obs, df, nc)) - target_cdf, lo, hi, xtol=1e-10, maxiter=200))

    try:
        nc_lo = solve_nc(target_lo)
        nc_hi = solve_nc(target_hi)
        if nc_lo is None or nc_hi is None:
            return None
        lo_d, hi_d = nc_lo / scale_factor, nc_hi / scale_factor
        if math.isfinite(lo_d) and math.isfinite(hi_d) and lo_d <= hi_d:
            return [float(lo_d), float(hi_d)]
    except Exception:
        return None
    return None


def _independent_d_ci(cohens_d, na, nb, j_factor, alpha=0.05):
    if cohens_d is None or not math.isfinite(cohens_d):
        return None, None, None
    df_p = na + nb - 2
    scale = math.sqrt((na * nb) / (na + nb))
    t_eq = cohens_d * scale
    ci_d = _noncentral_t_ci(t_eq, df_p, scale, alpha=alpha)
    method = 'noncentral_t_equal_var'
    if ci_d is None:
        se_d = math.sqrt((na + nb) / (na * nb) + (cohens_d * cohens_d) / (2.0 * max(1, df_p)))
        z = float(stats.norm.isf(alpha / 2.0))
        ci_d = [cohens_d - z * se_d, cohens_d + z * se_d]
        method = 'asymptotic_hedges_olkin'
    ci_g = [ci_d[0] * j_factor, ci_d[1] * j_factor] if j_factor is not None else None
    return ci_d, ci_g, method


def _paired_dz_ci(cohens_dz, n_pairs, j_factor, alpha=0.05):
    if cohens_dz is None or not math.isfinite(cohens_dz) or n_pairs < 2:
        return None, None, None
    df = n_pairs - 1
    scale = math.sqrt(n_pairs)
    t_obs = cohens_dz * scale
    ci_dz = _noncentral_t_ci(t_obs, df, scale, alpha=alpha)
    method = 'noncentral_t'
    if ci_dz is None:
        se_dz = math.sqrt(1.0 / n_pairs + (cohens_dz * cohens_dz) / (2.0 * n_pairs))
        z = float(stats.t.isf(alpha / 2.0, df))
        ci_dz = [cohens_dz - z * se_dz, cohens_dz + z * se_dz]
        method = 'asymptotic_hedges_olkin'
    ci_gz = [ci_dz[0] * j_factor, ci_dz[1] * j_factor] if j_factor is not None else None
    return ci_dz, ci_gz, method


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


def _benjamini_hochberg(p_values):
    m = len(p_values)
    if m == 0:
        return []
    indexed = sorted(enumerate(p_values), key=lambda pair: pair[1])
    adjusted = [0.0] * m
    running_min = 1.0
    for rev_idx, (orig_idx, p) in enumerate(reversed(indexed)):
        rank = m - rev_idx  # 1-indexed
        val = min(1.0, float(p) * m / rank)
        running_min = min(running_min, val)
        adjusted[orig_idx] = running_min
    return adjusted


def _two_sample_kth_diff(a_s, b_s, k):
    """
    Find the k-th (0-indexed) smallest value of a[i] - b[j] using O((na+nb) log R)
    bisection on sorted arrays — exact for ALL sample sizes with O(na+nb) memory.
    """
    na, nb = len(a_s), len(b_s)
    # Shift by median(b) and scale to avoid cancellation/overflow at extreme scales
    pivot = float(np.median(b_s))
    as_c = a_s - pivot
    bs_c = b_s - pivot
    scale = max(float(np.max(np.abs(as_c))), float(np.max(np.abs(bs_c))))
    if scale == 0.0:
        return 0.0
    a_u = as_c / scale
    b_u = bs_c / scale
    lo = float(a_u[0] - b_u[-1])
    hi = float(a_u[-1] - b_u[0])
    target = k + 1  # need smallest delta with count(diff <= delta) >= k + 1
    for _ in range(100):
        mid = 0.5 * (lo + hi)
        if mid == lo or mid == hi:
            break
        cnt_le = int(np.sum(nb - np.searchsorted(b_u, a_u - mid, side='left')))
        if cnt_le >= target:
            hi = mid
        else:
            lo = mid
    return float(hi * scale)


def _hodges_lehmann_two_sample(a, b, alpha=0.05, seed=DEFAULT_SEED):
    """
    Exact Hodges-Lehmann location shift (a - b) and Wilcoxon rank-sum inversion
    (1 - alpha) CI for ALL sample sizes.
    - When na*nb <= _HL_EXACT_LIMIT: direct sorted pairwise differences.
    - When na*nb > _HL_EXACT_LIMIT: exact O((na+nb) log R) bisection order statistics
      (never substitutes quantiles of raw pairwise differences for the estimator CI!).
    """
    na, nb = len(a), len(b)
    total_pairs = na * nb
    if total_pairs == 0:
        return None, None, 'empty'

    # Tie-adjusted Wilcoxon rank-sum variance
    mu_u = total_pairs / 2.0
    pooled = np.concatenate([a, b])
    _, tie_counts = np.unique(pooled, return_counts=True)
    n_tot = na + nb
    tie_corr = float(np.sum(tie_counts.astype(float) ** 3 - tie_counts.astype(float)))
    var_u = (total_pairs / 12.0) * ((n_tot + 1.0) - tie_corr / (n_tot * (n_tot - 1.0))) if n_tot > 1 else 0.0

    has_ci = var_u > 0.0
    if has_ci:
        z = float(stats.norm.isf(alpha / 2.0))
        sd_u = math.sqrt(var_u)
        k_lo = max(0, int(math.floor(mu_u - z * sd_u - 0.5)))
        k_hi = min(total_pairs - 1, int(math.ceil(mu_u + z * sd_u - 0.5)))
    else:
        k_lo = k_hi = None

    if total_pairs <= _HL_EXACT_LIMIT:
        pivot = float(np.median(b))
        diffs = np.sort(((a - pivot)[:, None] - (b - pivot)[None, :]).ravel())
        shift = float(np.median(diffs))
        ci = [float(diffs[k_lo]), float(diffs[k_hi])] if has_ci else None
        return shift, ci, 'exact'

    # Exact O((na+nb) log R) rank-sum inversion via binary search (zero subsampling!)
    a_s = np.sort(a)
    b_s = np.sort(b)
    k_m1 = (total_pairs - 1) // 2
    k_m2 = total_pairs // 2
    if k_m1 == k_m2:
        shift = _two_sample_kth_diff(a_s, b_s, k_m1)
    else:
        shift = 0.5 * (_two_sample_kth_diff(a_s, b_s, k_m1) + _two_sample_kth_diff(a_s, b_s, k_m2))
    if has_ci:
        ci = [_two_sample_kth_diff(a_s, b_s, k_lo), _two_sample_kth_diff(a_s, b_s, k_hi)]
        method = 'exact_bisection_rank_inversion'
    else:
        ci = None
        method = 'exact_bisection_ci_undefined_zero_var'
    return shift, ci, method


def _paired_kth_walsh(d_s, k):
    """
    Find the k-th (0-indexed) smallest Walsh average (d[i] + d[j])/2 for i <= j
    using O(n log R) bisection on sorted array — exact for ALL sample sizes.
    """
    n = len(d_s)
    scale = float(np.max(np.abs(d_s)))
    if scale == 0.0:
        return 0.0
    d_u = d_s / scale
    idx_arr = np.arange(n)
    lo = float(d_u[0])
    hi = float(d_u[-1])
    target = k + 1
    for _ in range(100):
        mid = 0.5 * (lo + hi)
        if mid == lo or mid == hi:
            break
        hi_idx = np.searchsorted(d_u, 2.0 * mid - d_u, side='right')
        cnt_le = int(np.sum(np.maximum(0, hi_idx - idx_arr)))
        if cnt_le >= target:
            hi = mid
        else:
            lo = mid
    return float(hi * scale)


def _hodges_lehmann_paired(diffs, alpha=0.05, seed=DEFAULT_SEED):
    """
    Exact Hodges-Lehmann Walsh-average pseudo-median shift and Wilcoxon signed-rank
    inversion (1 - alpha) CI for ALL sample sizes.
    - When n(n+1)/2 <= _HL_EXACT_LIMIT: direct sorted Walsh averages.
    - When n(n+1)/2 > _HL_EXACT_LIMIT: exact O(n log R) bisection order statistics
      (never substitutes quantiles of raw Walsh averages for the estimator CI!).
    """
    n = len(diffs)
    if n == 0:
        return None, None, 'empty'
    m = n * (n + 1) // 2
    mu_w = m / 2.0
    var_w = n * (n + 1.0) * (2.0 * n + 1.0) / 24.0
    has_ci = (n >= 2 and var_w > 0.0 and not _is_constant_array(diffs))
    if has_ci:
        z = float(stats.norm.isf(alpha / 2.0))
        sd_w = math.sqrt(var_w)
        k_lo = max(0, int(math.floor(mu_w - z * sd_w - 0.5)))
        k_hi = min(m - 1, int(math.ceil(mu_w + z * sd_w - 0.5)))
    else:
        k_lo = k_hi = None

    if m <= _HL_EXACT_LIMIT:
        iu, ju = np.triu_indices(n)
        walsh = np.sort(0.5 * (diffs[iu] + diffs[ju]))
        shift = float(np.median(walsh))
        ci = [float(walsh[k_lo]), float(walsh[k_hi])] if has_ci else None
        return shift, ci, 'exact'

    d_s = np.sort(diffs)
    k_m1 = (m - 1) // 2
    k_m2 = m // 2
    if k_m1 == k_m2:
        shift = _paired_kth_walsh(d_s, k_m1)
    else:
        shift = 0.5 * (_paired_kth_walsh(d_s, k_m1) + _paired_kth_walsh(d_s, k_m2))
    if has_ci:
        ci = [_paired_kth_walsh(d_s, k_lo), _paired_kth_walsh(d_s, k_hi)]
        method = 'exact_bisection_rank_inversion'
    else:
        ci = None
        method = 'exact_bisection_ci_undefined_zero_var'
    return shift, ci, method


def _strip_sql_comments_and_literals(sql_text):
    """
    Single-pass SQL lexer that strips -- line comments, /* */ block comments,
    '...' string literals (handling ''), and "..." quoted identifiers (handling "")
    so keyword/semicolon validation never false-rejects legitimate string literals.
    """
    out = []
    i = 0
    n = len(sql_text)
    while i < n:
        ch = sql_text[i]
        nxt = sql_text[i + 1] if i + 1 < n else ''
        # Line comment --
        if ch == '-' and nxt == '-':
            out.append(' ')
            i += 2
            while i < n and sql_text[i] != '\n':
                i += 1
            continue
        # Block comment /* ... */
        if ch == '/' and nxt == '*':
            out.append(' ')
            i += 2
            while i + 1 < n and not (sql_text[i] == '*' and sql_text[i + 1] == '/'):
                i += 1
            i = i + 2 if i + 1 < n else n
            continue
        # Single-quoted string literal
        if ch == "'":
            out.append(" '' ")
            i += 1
            while i < n:
                if sql_text[i] == "'":
                    if i + 1 < n and sql_text[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        # Double-quoted identifier
        if ch == '"':
            out.append(' "id" ')
            i += 1
            while i < n:
                if sql_text[i] == '"':
                    if i + 1 < n and sql_text[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        out.append(ch)
        i += 1
    return ''.join(out)


def _validate_readonly_sql(sql_text):
    if not isinstance(sql_text, str) or not sql_text.strip():
        raise ValueError('sql_query 必须为非空只读 SELECT/WITH 语句')
    skeleton = _strip_sql_comments_and_literals(sql_text).strip()
    if skeleton.endswith(';'):
        skeleton = skeleton[:-1].strip()
    if ';' in skeleton:
        raise ValueError('只读 SQL 仅允许单条查询语句')
    if not re.match(r'^(SELECT|WITH)\b', skeleton, flags=re.I):
        raise ValueError('只读 SQL 必须以 SELECT 或 WITH 开头')
    forbidden = re.search(
        r'\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|ATTACH|DETACH|PRAGMA|VACUUM|REINDEX|BEGIN|COMMIT|ROLLBACK)\b',
        skeleton,
        flags=re.I,
    )
    if forbidden:
        raise ValueError(f'只读 SQL 禁止包含写入或模式变更关键字: {forbidden.group(1)}')
    # Return original query with only trailing semicolon removed
    trimmed = sql_text.strip()
    if trimmed.endswith(';'):
        trimmed = trimmed[:-1].strip()
    return trimmed


def _install_readonly_authorizer(db):
    allowed_actions = {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
    }
    if hasattr(sqlite3, 'SQLITE_RECURSIVE'):
        allowed_actions.add(sqlite3.SQLITE_RECURSIVE)

    def authorizer(action, arg1, arg2, dbname, source):
        if action in allowed_actions:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    db.set_authorizer(authorizer)


def _profile_sqlite_column_types(db, tables):
    """Profile actual SQLite typeof(col) storage types across referenced tables."""
    col_types = {}
    mixed_cols = []
    for tname in tables:
        info = db.execute('PRAGMA table_info(' + _quote_ident(tname) + ')').fetchall()
        t_profile = {}
        for col in info:
            cname = col[1]
            declared = col[2] or ''
            rows = db.execute(
                f'SELECT typeof({_quote_ident(cname)}), COUNT(*) '
                f'FROM {_quote_ident(tname)} GROUP BY typeof({_quote_ident(cname)})'
            ).fetchall()
            counts = {str(t): int(c) for t, c in rows}
            non_null_types = sorted(t for t in counts if t != 'null')
            is_mixed = len(non_null_types) > 1 and not (set(non_null_types) <= {'integer', 'real'})
            t_profile[cname] = dict(
                declared_type=declared,
                storage_types=counts,
                mixed_non_null_types=is_mixed,
            )
            if is_mixed:
                mixed_cols.append(dict(table=tname, column=cname, declared_type=declared, storage_types=counts))
        col_types[tname] = t_profile
    return col_types, mixed_cols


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


def _parse_decimal_strict(raw):
    """Safely parse a finite Decimal; returns None for blank/non-numeric/NaN/Inf."""
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        x = Decimal(s)
    except InvalidOperation:
        return None
    return x if x.is_finite() else None


def _apply_unified_where(records, names, where_clauses):
    """
    Apply identical, type-safe `where` semantics across both CSV and SQLite:
      - Numeric conditions (int/float excluding bool): blank/non-numeric/non-finite rows return False (never crash, never TEXT > REAL trap).
      - Null conditions (value=None): only `=`, `==` (IS NULL) and `!=` (IS NOT NULL) are allowed.
      - String conditions: blank/None is treated as NULL (returns False for `=`/`!=`/ordering comparisons).
    """
    ops = {
        '=': operator.eq, '==': operator.eq, '!=': operator.ne,
        '>': operator.gt, '<': operator.lt, '>=': operator.ge, '<=': operator.le,
    }
    before = len(records)
    non_numeric_excluded = 0
    null_excluded = 0
    out = list(records)
    for clause in where_clauses:
        if not isinstance(clause, dict):
            raise ValueError(f'where 条件必须为对象: {clause}')
        col = clause.get('column')
        op_sym = str(clause.get('op', '=')).strip()
        val = clause.get('value')
        if not col or col not in names or op_sym not in ops:
            raise ValueError(f'不合法的 where 过滤条件: {clause}')
        op = ops[op_sym]
        next_rows = []
        for row in out:
            raw = row[col]
            is_null = (raw is None) or (str(raw).strip() == '')
            if val is None:
                if op_sym in ('=', '=='):
                    if is_null:
                        next_rows.append(row)
                elif op_sym == '!=':
                    if not is_null:
                        next_rows.append(row)
                else:
                    raise ValueError(f'value=null 仅支持 = 或 != 比较符，收到: {op_sym}')
            elif isinstance(val, (int, float)) and not isinstance(val, bool):
                if is_null:
                    null_excluded += 1
                    continue
                dec_raw = _parse_decimal_strict(raw)
                if dec_raw is None:
                    non_numeric_excluded += 1
                    continue
                dec_val = _parse_decimal_strict(val)
                if dec_val is None:
                    raise ValueError(f'where 数值比较值无效或非有限: {val}')
                if op(dec_raw, dec_val):
                    next_rows.append(row)
            elif isinstance(val, bool):
                target = Decimal(int(val))
                if is_null:
                    null_excluded += 1
                    continue
                dec_raw = _parse_decimal_strict(raw)
                if dec_raw is None:
                    non_numeric_excluded += 1
                    continue
                if op(dec_raw, target):
                    next_rows.append(row)
            else:
                if is_null:
                    null_excluded += 1
                    continue
                if op(str(raw), str(val)):
                    next_rows.append(row)
        out = next_rows
    meta = dict(
        before=before,
        after=len(out),
        where=where_clauses,
        semantics='unified_typed_null_safe',
        non_numeric_excluded=non_numeric_excluded,
        null_or_blank_excluded=null_excluded,
    )
    return out, meta


def _detect_embedded_unit(raw_str):
    """Detect numeric value with attached unit suffix (e.g. '12.5 mg', '500 μg'). Never mutates data."""
    if not raw_str:
        return None
    m = _UNIT_TOKEN_RE.match(raw_str)
    if not m:
        return None
    return m.group(2).strip()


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
            ref_tables = []
            if base_table:
                if not table_exists(base_table):
                    raise ValueError(f'找不到基础表: {base_table}')
                schemas[base_table] = table_info(base_table)
                ref_tables.append(base_table)
                base_rows = int(db.execute('SELECT COUNT(*) FROM ' + _quote_ident(base_table)).fetchone()[0])
            for tname in cfg.get('audit_tables', []):
                if table_exists(tname):
                    schemas[tname] = table_info(tname)
                    if tname not in ref_tables:
                        ref_tables.append(tname)
            col_types, mixed_cols = _profile_sqlite_column_types(db, ref_tables)
            report['schema'] = schemas if schemas else []
            report['sql'] = cleaned_sql

            _install_readonly_authorizer(db)
            cur = db.execute(cleaned_sql)
            names = [d[0] for d in cur.description]
            rows = cur.fetchall()
            # Keep the read-only authorizer active for all subsequent SELECT checks
            # (calling set_authorizer(None) in Python 3.9 triggers SQLITE_DENY).

            evidence = dict(
                mode='readonly_sql_query',
                read_only=True,
                authorizer_enforced=True,
                base_table=base_table,
                base_rows=base_rows,
                returned_rows=len(rows),
                fanout_detected=False,
                fanout_prevented=True,
                executed_sql=cleaned_sql,
                column_types=col_types,
                mixed_storage_type_columns=mixed_cols,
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

            design = cfg.get('design')
            missing = {str(v).strip() for v in cfg.get('missing', [])} | {''}
            norm = lambda v: '' if v is None else str(v).strip()

            def block_grain(message):
                evidence['grain_verified'] = False
                evidence['fanout_prevented'] = False
                report['columns'] = names
                raise GrainProtectionBlock(message)

            if design == 'paired':
                # Enforce grain protection for paired sql_query as well!
                pair_col = cfg.get('pair_id') or cfg.get('id')
                base_unit_col = cfg.get('base_unit_key', pair_col)
                evidence.update(base_unit_key=base_unit_col, output_unit_key=pair_col)
                is_wide = bool(cfg.get('pair_columns'))
                tech_policy = cfg.get('technical_replicates')
                if not base_table or not pair_col or base_unit_col not in {c[1] for c in schemas[base_table]}:
                    block_grain('配对 SQL 查询须声明基础表和有效基础样本键（base_unit_key 或 pair_id）')
                if names.count(pair_col) != 1:
                    block_grain('配对 SQL 查询必须唯一输出配对键 pair_id')
                base_keys = {
                    norm(raw) for (raw,) in db.execute(
                        'SELECT ' + _quote_ident(base_unit_col) + ' FROM ' + _quote_ident(base_table))
                } - missing
                pid_idx = names.index(pair_col)
                if is_wide:
                    seen, repeated, unknown = set(), set(), set()
                    for row in rows:
                        key = norm(row[pid_idx])
                        if key in missing:
                            continue
                        if key in seen:
                            repeated.add(key)
                        if key not in base_keys:
                            unknown.add(key)
                        seen.add(key)
                    evidence.update(
                        base_distinct_units=len(base_keys),
                        output_distinct_units=len(seen),
                        repeated_output_units=len(repeated),
                        unknown_output_units=len(unknown),
                    )
                    if unknown or (repeated and not tech_policy):
                        evidence['fanout_detected'] = bool(repeated)
                        block_grain(
                            f'宽表配对 SQL 查询未保留配对单位粒度：重复配对键 {len(repeated)} 个'
                            f'（且未声明 technical_replicates），未知配对键 {len(unknown)} 个'
                        )
                    evidence['grain_verified'] = True
                else:
                    grp_col = cfg.get('group')
                    if not grp_col or names.count(grp_col) != 1:
                        block_grain('长表配对 SQL 查询必须唯一输出 group 条件列')
                    g_idx = names.index(grp_col)
                    seen_units, seen_cells, repeated_cells, unknown = set(), set(), set(), set()
                    for row in rows:
                        key = norm(row[pid_idx])
                        cond = norm(row[g_idx])
                        if key in missing:
                            continue
                        if key not in base_keys:
                            unknown.add(key)
                        seen_units.add(key)
                        cell = (key, cond)
                        if cell in seen_cells:
                            repeated_cells.add(cell)
                        seen_cells.add(cell)
                    evidence.update(
                        base_distinct_units=len(base_keys),
                        output_distinct_units=len(seen_units),
                        repeated_output_units=len(repeated_cells),
                        unknown_output_units=len(unknown),
                    )
                    if unknown or (repeated_cells and not tech_policy):
                        evidence['fanout_detected'] = bool(repeated_cells)
                        block_grain(
                            f'长表配对 SQL 查询未保留 (pair_id, group) 粒度：重复单元格 {len(repeated_cells)} 个'
                            f'（且未声明 technical_replicates），未知配对键 {len(unknown)} 个'
                        )
                    evidence['grain_verified'] = True
            elif design == 'independent':
                unit_col = cfg['id']
                base_unit_col = cfg.get('base_unit_key', unit_col)
                evidence.update(base_unit_key=base_unit_col, output_unit_key=unit_col)
                if not base_table or base_unit_col not in {c[1] for c in schemas[base_table]}:
                    block_grain('独立样本 SQL 查询须声明基础表和有效基础样本键（base_unit_key 或 id）')
                if names.count(unit_col) != 1:
                    block_grain('SQL 查询必须唯一输出独立样本键 id')
                base_keys = {
                    norm(raw) for (raw,) in db.execute(
                        'SELECT ' + _quote_ident(base_unit_col) + ' FROM ' + _quote_ident(base_table))
                } - missing
                seen, repeated, unknown = set(), set(), set()
                idx = names.index(unit_col)
                for row in rows:
                    key = norm(row[idx])
                    if key in missing:
                        continue
                    if key in seen:
                        repeated.add(key)
                    if key not in base_keys:
                        unknown.add(key)
                    seen.add(key)
                evidence.update(
                    base_distinct_units=len(base_keys),
                    output_distinct_units=len(seen),
                    repeated_output_units=len(repeated),
                    unknown_output_units=len(unknown),
                )
                if repeated or unknown:
                    evidence['fanout_detected'] = bool(repeated)
                    block_grain(f'SQL 查询未保留独立样本粒度：重复样本键 {len(repeated)} 个，未知样本键 {len(unknown)} 个')
                evidence['grain_verified'] = True
            else:
                evidence['grain_verified'] = None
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

        if not joins:
            col_types, mixed_cols = _profile_sqlite_column_types(db, [base_table])
            report['schema'] = base_schema
            report['sql'] = 'SELECT * FROM ' + _quote_ident(base_table)
            cur = db.execute(report['sql'])
            names = [d[0] for d in cur.description]
            rows = cur.fetchall()
            evidence = dict(
                mode='single_table',
                read_only=True,
                base_table=base_table,
                base_rows=base_rows,
                returned_rows=len(rows),
                joins=[],
                fanout_detected=False,
                fanout_prevented=True,
                executed_sql=report['sql'],
                column_types=col_types,
                mixed_storage_type_columns=mixed_cols,
            )
            if where_clauses:
                recs = [dict(zip(names, row)) for row in rows]
                filtered, wmeta = _apply_unified_where(recs, names, where_clauses)
                rows = [tuple(r[k] for k in names) for r in filtered]
                evidence.update(
                    post_filter_rows=len(rows),
                    where=where_clauses,
                    where_semantics=wmeta['semantics'],
                    where_non_numeric_excluded=wmeta['non_numeric_excluded'],
                    where_null_or_blank_excluded=wmeta['null_or_blank_excluded'],
                )
            report['sql_evidence'] = evidence
            return names, rows

        # Declarative multi-table join with grain protection
        schemas = {base_table: base_schema}
        ref_tables = [base_table]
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
            if rtable not in ref_tables:
                ref_tables.append(rtable)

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
            rk_nonnull = ' AND '.join(f'{_quote_ident(rk)} IS NOT NULL' for _, rk in key_pairs)
            mult_row = db.execute(
                f'SELECT COUNT(*), COALESCE(MAX(cnt), 0) FROM '
                f'(SELECT COUNT(*) AS cnt FROM {_quote_ident(rtable)} WHERE {rk_nonnull} GROUP BY {rk_quoted})'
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
            col_types_partial, mixed_partial = _profile_sqlite_column_types(db, ref_tables)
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
                    column_types=col_types_partial,
                    mixed_storage_type_columns=mixed_partial,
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
                    f'FROM {_quote_ident(rtable)} WHERE {rk_nonnull} GROUP BY {rk_quoted})'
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

        col_types, mixed_cols = _profile_sqlite_column_types(db, ref_tables)
        with_prefix = ('WITH ' + ', '.join(ctes) + ' ') if ctes else ''
        base_joined_sql = (
            f'{with_prefix}SELECT {", ".join(select_parts)} '
            f'FROM {_quote_ident(base_table)} AS b ' + ' '.join(join_sql_parts)
        )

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
                column_types=col_types,
                mixed_storage_type_columns=mixed_cols,
            )
            raise GrainProtectionBlock(
                f'联接后行数 ({pre_filter_rows}) 仍大于基础表行数 ({base_rows})，拒绝继续推断。'
            )

        cur = db.execute(base_joined_sql)
        names = [d[0] for d in cur.description]
        rows = cur.fetchall()
        evidence = dict(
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
            executed_sql=base_joined_sql,
            column_types=col_types,
            mixed_storage_type_columns=mixed_cols,
        )
        if where_clauses:
            recs = [dict(zip(names, row)) for row in rows]
            filtered, wmeta = _apply_unified_where(recs, names, where_clauses)
            rows = [tuple(r[k] for k in names) for r in filtered]
            evidence.update(
                post_filter_rows=len(rows),
                where_semantics=wmeta['semantics'],
                where_non_numeric_excluded=wmeta['non_numeric_excluded'],
                where_null_or_blank_excluded=wmeta['null_or_blank_excluded'],
            )
        report['schema'] = schemas
        report['sql'] = base_joined_sql
        report['sql_evidence'] = evidence
        return names, rows


def numeric_missing(s, missing):
    if s in missing:
        return True
    dec = _parse_decimal_strict(s)
    if dec is None:
        return False
    for marker in missing:
        dm = _parse_decimal_strict(marker)
        if dm is not None and dec == dm:
            return True
    return False


def read_data(src, cfg, report):
    if cfg.get('sql_query') and cfg.get('where'):
        raise ValueError('请将过滤条件显式写入 sql_query，不能再叠加 where')
    if _is_sqlite_cfg(cfg):
        names, rows = _read_sqlite_with_grain_protection(src, cfg, report)
    else:
        enc = cfg.get('encoding', 'utf-8-sig')
        delim = cfg.get('delimiter', ',')
        with src.open(encoding=enc, newline='') as f:
            reader = csv.reader(f, delimiter=delim, strict=True)
            names = next(reader, [])
            rows = list(reader)
    report['columns'] = names
    if not names or len(set(names)) != len(names) or any(len(row) != len(names) for row in rows):
        raise ValueError('空表、重复列名或行宽不一致')
    records = [dict(zip(names, row)) for row in rows]
    if not _is_sqlite_cfg(cfg) and cfg.get('where'):
        records, wmeta = _apply_unified_where(records, names, cfg['where'])
        report['csv_filter'] = wmeta
    return records


def _summarize_series(arr, items=None, ref_scale=None):
    n = len(arr)
    info = dict(n=n)
    if not n:
        return info
    q1, med, q3 = [float(v) for v in np.percentile(arr, [25, 50, 75])]
    sd = _safe_sd(arr, ref_scale=ref_scale)
    zero_var = (n > 1) and (sd == 0.0)
    mean_v = _centered_mean(arr)
    info.update(
        mean=mean_v,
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

    # Normality & distribution shape diagnostics (using centered-scaled values for stability)
    if n >= 3 and sd and sd > 0.0:
        pivot = float(np.median(arr))
        scaled = (arr - pivot) / sd
        if n >= 3:
            with np.errstate(all='ignore'):
                sk = stats.skew(scaled, bias=False)
                info['skewness'] = _finite_or_none(sk)
        if n >= 4:
            with np.errstate(all='ignore'):
                ku = stats.kurtosis(scaled, bias=False)
                info['excess_kurtosis'] = _finite_or_none(ku)
        if 3 <= n <= 5000:
            info['shapiro_p'] = _finite_or_none(stats.shapiro(scaled).pvalue)
            info['normality_method'] = 'shapiro_wilk'
            info['normality_p'] = info['shapiro_p']
        else:
            info['shapiro_p'] = None
            if n >= 8:
                info['dagostino_pearson_p'] = _finite_or_none(stats.normaltest(scaled).pvalue)
                info['normality_method'] = 'dagostino_pearson'
                info['normality_p'] = info['dagostino_pearson_p']
            else:
                info['normality_method'] = None
                info['normality_p'] = None
    else:
        info['shapiro_p'] = None
        info['normality_method'] = None
        info['normality_p'] = None
    return info


def _record_unit_audit(detected_units, declared_unit, report, issues_set):
    uniq = sorted(detected_units)
    mixed = len(uniq) > 1
    mismatch = bool(uniq) and any(u != str(declared_unit).strip() for u in uniq)
    report['unit_audit'] = dict(
        declared_unit=declared_unit,
        detected_embedded_units=uniq,
        mixed_units_detected=mixed,
        unit_mismatch_detected=mismatch,
    )
    if mixed:
        issues_set.add('mixed_units_detected')
        report['uncertainty'].append(
            f'在测量值中检出多种嵌入单位 {uniq}（申报单位为 {declared_unit}），'
            '未静默剥离或换算，已按 invalid_number 排除；请先按数据字典统一量纲并留痕后再分析。'
        )
    elif mismatch:
        issues_set.add('unit_mismatch_detected')
        report['uncertainty'].append(
            f'在测量值中检出嵌入单位 {uniq}，与 rules.json 申报单位 {declared_unit} 不一致，'
            '未静默剥离或换算；请核对数据字典量纲。'
        )


def _audit_sqlite_mixed_types(report, target_cols, issues_set):
    se = report.get('sql_evidence') or {}
    mixed = se.get('mixed_storage_type_columns') or []
    relevant = [m for m in mixed if m.get('column') in target_cols]
    if relevant:
        issues_set.add('sqlite_mixed_storage_types')
        desc = '; '.join(
            f"{m['table']}.{m['column']}(declared={m['declared_type'] or 'NONE'}, typeof={m['storage_types']})"
            for m in relevant
        )
        report['uncertainty'].append(
            f'SQLite 实测存在混合存储类型（非仅 integer/real）：{desc}；请核对脏字符串/缺失哨兵/单位文本。'
        )


def clean(rows, cfg, report, out):
    key, group, value = (cfg[k] for k in ('id', 'group', 'value'))
    if len({key, group, value}) != 3 or not {key, group, value} <= set(report['columns']):
        raise ValueError('字段缺失或角色冲突')
    missing = {str(x).strip() for x in cfg.get('missing', [])} | {''}
    norm = lambda v: '' if v is None else str(v).strip()
    seen, groups, audit = {}, {}, []
    detected_units = set()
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
                emb = _detect_embedded_unit(s)
                if emb:
                    entry['embedded_unit'] = emb
                    entry['flags'].append('embedded_unit_detected')
                    detected_units.add(emb)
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
    issues_set = {f for e in audit for f in e['flags']}
    _record_unit_audit(detected_units, cfg['unit'], report, issues_set)
    _audit_sqlite_mixed_types(report, {value}, issues_set)
    report['issues'] = sorted(issues_set)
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
    pair_buckets = {}
    partial_seen_conds = {}  # Tracks conditions actually observed in incomplete wide rows
    exact_dup_count = 0
    detected_units = set()
    target_cols = set()

    if is_wide:
        pair_cols = cfg['pair_columns']
        if not isinstance(pair_cols, list) or len(pair_cols) != 2 or pair_cols[0] == pair_cols[1]:
            raise ValueError('pair_columns 必须为两个不同列名')
        if not set(pair_cols) <= set(report['columns']) or pair_id_col in set(pair_cols):
            raise ValueError('pair_columns 字段缺失或与 pair_id 冲突')
        first_label, second_label = str(pair_cols[0]), str(pair_cols[1])
        target_cols.update([first_label, second_label])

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
            partial_seen_conds.setdefault(pid, set())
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
                        emb = _detect_embedded_unit(raw_val)
                        if emb:
                            entry['flags'].append('embedded_unit_detected')
                            detected_units.add(emb)
                        entry['flags'].append(inv_flag)
            for lbl in valid_cells:
                partial_seen_conds[pid].add(lbl)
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
        target_cols.add(value_col)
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
                    emb = _detect_embedded_unit(sval)
                    if emb:
                        entry['embedded_unit'] = emb
                        entry['flags'].append('embedded_unit_detected')
                        detected_units.add(emb)
                    entry['flags'].append('invalid_number')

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
            row_entries = [e for lbl in (first_label, second_label) for e, _ in cell_map[lbl]]
            # Deduplicate entry objects for wide format (both labels share same entry)
            seen_ids = set()
            uniq_entries = []
            for e in row_entries:
                if id(e) not in seen_ids:
                    seen_ids.add(id(e))
                    uniq_entries.append(e)
            resolved_pairs.append(dict(pair_id=pid, first=v1, second=v2, diff=diff_val, entries=uniq_entries))
            for e in uniq_entries:
                e['included'] = True
        else:
            if is_wide and not cell_blocked:
                seen_conds = partial_seen_conds.get(pid, set())
                present = [lbl for lbl in (first_label, second_label) if lbl in seen_conds]
                missing_lbls = [lbl for lbl in (first_label, second_label) if lbl not in seen_conds]
                reason = (
                    'complementary_incomplete_wide_rows_not_stitched'
                    if len(present) == 2
                    else 'unmatched_pair'
                )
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
                for lbl in (first_label, second_label):
                    for e, _ in cell_map[lbl]:
                        e['flags'].append('unmatched_pair')

    diff_formula = f'{second_label} - {first_label}' if diff_dir == 'second_minus_first' else f'{first_label} - {second_label}'
    first_arr = np.array([p['first'] for p in resolved_pairs], dtype=float)
    second_arr = np.array([p['second'] for p in resolved_pairs], dtype=float)
    diff_arr = np.array([p['diff'] for p in resolved_pairs], dtype=float)

    # Flag IQR outliers on pair differences directly inside audit.json
    n_res = len(diff_arr)
    if n_res >= 4:
        q1_d, q3_d = [float(v) for v in np.percentile(diff_arr, [25, 75])]
        iqr_d = q3_d - q1_d
        lo_f, hi_f = q1_d - 1.5 * iqr_d, q3_d + 1.5 * iqr_d
        for p in resolved_pairs:
            if not (lo_f <= p['diff'] <= hi_f):
                for e in p['entries']:
                    if 'iqr_review_retained' not in e['flags']:
                        e['flags'].append('iqr_review_retained')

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
    issues_set = {f for e in audit for f in e['flags']}
    _record_unit_audit(detected_units, cfg['unit'], report, issues_set)
    _audit_sqlite_mixed_types(report, target_cols, issues_set)
    report['issues'] = sorted(issues_set)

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


def _display_label(label, max_len=42):
    s = str(label)
    if len(s) <= max_len:
        return s
    return s[:max_len - 1] + '…'


def plot(groups, out, unit):
    """Generate clean, non-truncated SVG strip + median/IQR box + mean chart."""
    visible = {k: v for k, v in groups.items() if not str(k).startswith('_') and len(v) > 0}
    if not visible:
        return
    # Add paired diff row when available
    has_diff = '_diff' in groups and len(groups['_diff']) > 0
    series_rows = [(str(k), np.asarray(v, dtype=float), False) for k, v in visible.items()]
    if has_diff:
        diff_label = f"diff ({groups.get('_diff_formula', 'd')})"
        series_rows.append((diff_label, np.asarray(groups['_diff'], dtype=float), True))

    # Layout scales dynamically with label lengths (no 14-char silent truncation!)
    disp_labels = [f"{_display_label(k)} (n={len(a)})" for k, a, _ in series_rows]
    max_chars = max(len(lbl) for lbl in disp_labels)
    left_margin = min(340, max(180, int(max_chars * 7.2) + 28))
    plot_width = 560
    right_margin = 36
    svg_w = left_margin + plot_width + right_margin
    row_h = 62
    header_h = 64
    footer_h = 26
    svg_h = header_h + row_h * len(series_rows) + footer_h

    def draw_row(lines, y, raw_lbl, disp_lbl, a, lo, hi, is_diff):
        pos = lambda x: left_margin + plot_width * (x - lo) / (hi - lo) if hi != lo else left_margin + plot_width / 2.0
        lines.append(f'<text x="16" y="{y + 4}" font-family="sans-serif" font-size="12" fill="#222"><title>{escape(raw_lbl)}</title>{escape(disp_lbl)}</text>')
        if is_diff and lo <= 0.0 <= hi:
            zx = pos(0.0)
            lines.append(f'<line x1="{zx:.2f}" y1="{y - 22}" x2="{zx:.2f}" y2="{y + 22}" stroke="#888" stroke-dasharray="3,3" stroke-width="1"/>')
        # IQR box + median line
        q1, med, q3 = [float(v) for v in np.percentile(a, [25, 50, 75])]
        x1, xm, x3 = pos(q1), pos(med), pos(q3)
        lines.append(f'<rect x="{x1:.2f}" y="{y - 10}" width="{max(1.0, x3 - x1):.2f}" height="20" fill="#076979" fill-opacity="0.14" stroke="#076979" stroke-width="1.2"/>')
        lines.append(f'<line x1="{xm:.2f}" y1="{y - 12}" x2="{xm:.2f}" y2="{y + 12}" stroke="#076979" stroke-width="2"/>')
        # Subsample points deterministically if huge n (>250) to keep SVG crisp
        if len(a) > 250:
            idx = np.linspace(0, len(a) - 1, 250, dtype=int)
            pts = np.sort(a)[idx]
            opacity = '0.35'
        else:
            pts = np.sort(a)
            opacity = '0.55'
        for j, x in enumerate(pts):
            lines.append(f'<circle cx="{pos(float(x)):.2f}" cy="{y + (j % 7) * 4 - 12}" r="2.6" fill="#076979" opacity="{opacity}"/>')
        mean_x = pos(_centered_mean(a))
        lines.append(f'<rect x="{mean_x - 1.5:.2f}" y="{y - 18}" width="3" height="36" fill="#e76017"/>')

    # Shared axis for main groups; separate axis note if diff row present
    main_vals = [float(x) for _, a, is_d in series_rows if not is_d for x in a]
    lo_m, hi_m = min(main_vals), max(main_vals)
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{svg_w}" height="{svg_h}">',
        '<rect width="100%" height="100%" fill="white"/>',
        f'<text x="16" y="24" font-family="sans-serif" font-size="13" fill="#111">原始纳入值 · {escape(unit)}　橙竖线=均值，深青框/粗线=IQR/中位数</text>',
        f'<line x1="{left_margin}" y1="48" x2="{left_margin + plot_width}" y2="48" stroke="#ccc" stroke-width="1"/>',
        f'<text x="{left_margin}" y="44" font-family="sans-serif" font-size="11" fill="#555">{lo_m:.6g}</text>',
        f'<text x="{left_margin + plot_width / 2:.1f}" y="44" text-anchor="middle" font-family="sans-serif" font-size="11" fill="#555">{0.5 * (lo_m + hi_m):.6g}</text>',
        f'<text x="{left_margin + plot_width}" y="44" text-anchor="end" font-family="sans-serif" font-size="11" fill="#555">{hi_m:.6g}</text>',
    ]
    for i, ((raw_lbl, a, is_diff), disp_lbl) in enumerate(zip(series_rows, disp_labels)):
        y = header_h + 30 + i * row_h
        if is_diff:
            lo_d, hi_d = float(a.min()), float(a.max())
            # Include 0 in axis range for clear reference
            lo_ax, hi_ax = min(lo_d, 0.0), max(hi_d, 0.0)
            lines.append(f'<line x1="{left_margin}" y1="{y - 28}" x2="{left_margin + plot_width}" y2="{y - 28}" stroke="#e0e0e0" stroke-width="1"/>')
            lines.append(f'<text x="{left_margin}" y="{y - 31}" font-family="sans-serif" font-size="10" fill="#666">差值轴: {lo_ax:.6g}</text>')
            lines.append(f'<text x="{left_margin + plot_width}" y="{y - 31}" text-anchor="end" font-family="sans-serif" font-size="10" fill="#666">{hi_ax:.6g}</text>')
            draw_row(lines, y, raw_lbl, disp_lbl, a, lo_ax, hi_ax, True)
        else:
            draw_row(lines, y, raw_lbl, disp_lbl, a, lo_m, hi_m, False)
    (out / 'distribution.svg').write_text('\n'.join(lines + ['</svg>']), encoding='utf8')


def _parse_small_sample_policy(cfg, design, correction=None):
    """
    Validate optional explicit small-sample policy.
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
        expected_methods = {'welch', f'welch_{correction}'} if correction else {'welch', 'welch_holm', 'welch_bonferroni', 'welch_fdr_bh'}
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
        notes.append('小样本存在非正态信号或离群点，按默认保护策略暂停均值推断，复核分布与测量过程；可检查结果中的非参数稳健参考或按数据字典显式配置保留策略。')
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
        '局限：小样本中保留合法极端值或偏态会增加均值差与参数置信区间对尾部观测的敏感性，请结合中位数/IQR 与非参数交叉核验一并解读。'
    )
    return True


def _compute_welch_pair_scaled(a, b, alpha=0.05, m=1):
    """Overflow/underflow/cancellation-free Welch t-test + exact Hedges' g & 95% CI."""
    na, nb = len(a), len(b)
    sd_a, sd_b = _safe_sd(a), _safe_sd(b)
    if (sd_a is None or sd_a == 0.0) and (sd_b is None or sd_b == 0.0):
        return None
    scale = max(sd_a or 0.0, sd_b or 0.0)
    ra = (sd_a / scale) if sd_a else 0.0
    rb = (sd_b / scale) if sd_b else 0.0
    ua = (ra * ra) / na
    ub = (rb * rb) / nb
    se_rel = math.sqrt(ua + ub)
    se = se_rel * scale
    share_u = ua / (ua + ub)
    share_v = ub / (ua + ub)
    df = 1.0 / (share_u * share_u / (na - 1) + share_v * share_v / (nb - 1))
    ma, mb = _centered_mean(a), _centered_mean(b)
    delta = ma - mb
    t_val = (delta / scale) / se_rel
    p_raw = float(2.0 * stats.t.sf(abs(t_val), df))

    df_pooled = na + nb - 2
    s_pooled_rel = math.sqrt(((na - 1) * ra * ra + (nb - 1) * rb * rb) / df_pooled)
    cohens_d = float((delta / scale) / s_pooled_rel) if s_pooled_rel > 0.0 else None
    j_factor = _exact_hedges_j(df_pooled)
    hedges_g = float(j_factor * cohens_d) if (cohens_d is not None and j_factor is not None) else None
    ci_d, ci_g, es_ci_method = _independent_d_ci(cohens_d, na, nb, j_factor, alpha=alpha)

    margin_95 = float(stats.t.isf(alpha / 2.0, df) * se)
    margin_sim = float(stats.t.isf((alpha / 2.0) / m, df) * se)
    return dict(
        n_left=na,
        n_right=nb,
        mean_difference=float(delta),
        se=_finite_or_none(se),
        t=float(t_val),
        df=float(df),
        p=p_raw,
        cohens_d=_finite_or_none(cohens_d),
        hedges_g=_finite_or_none(hedges_g),
        cohens_d_ci_95=ci_d,
        hedges_g_ci_95=ci_g,
        effect_size_ci_method=es_ci_method,
        ci_95=[float(delta - margin_95), float(delta + margin_95)],
        ci_95_level=1.0 - alpha,
        ci_simultaneous=[float(delta - margin_sim), float(delta + margin_sim)],
        ci=[float(delta - margin_sim), float(delta + margin_sim)],
        ci_level=1.0 - alpha / m,
        _se_rel=se_rel,
        _scale=scale,
    )


def _compute_independent_nonparametric(groups, seed=DEFAULT_SEED):
    """Mann-Whitney U + Cliff's delta + HL shift CI; plus Kruskal-Wallis + tie-corrected Dunn for k >= 3."""
    keys = sorted(groups)
    k = len(keys)
    np_out = dict(pairwise=[])
    raw_mw_ps = []
    for left, right in itertools.combinations(keys, 2):
        a, b = groups[left], groups[right]
        na, nb = len(a), len(b)
        mw = stats.mannwhitneyu(a, b, alternative='two-sided')
        u_stat = float(mw.statistic)
        p_mw = float(mw.pvalue)
        cliffs_delta = float((2.0 * u_stat) / (na * nb) - 1.0)
        hl_shift, hl_ci, hl_method = _hodges_lehmann_two_sample(a, b, seed=seed)
        raw_mw_ps.append(p_mw)
        np_out['pairwise'].append(dict(
            left=left,
            right=right,
            contrast=f'{left} - {right}',
            mann_whitney_u=u_stat,
            p_mann_whitney=p_mw,
            cliffs_delta=cliffs_delta,
            rank_biserial_r=cliffs_delta,
            hodges_lehmann_shift=hl_shift,
            hodges_lehmann_ci_95=hl_ci,
            hodges_lehmann_method=hl_method,
        ))
    mw_holm = _holm_bonferroni(raw_mw_ps)
    mw_bh = _benjamini_hochberg(raw_mw_ps)
    for row, ph, pb in zip(np_out['pairwise'], mw_holm, mw_bh):
        row['p_mw_holm'] = float(ph)
        row['p_mw_bh_fdr'] = float(pb)

    if k >= 3:
        arrays = [groups[g] for g in keys]
        all_vals = np.concatenate(arrays)
        if _is_constant_array(all_vals):
            np_out['kruskal_wallis'] = dict(h=0.0, df=k - 1, p=1.0, epsilon_squared=0.0, eta_squared_h=0.0, note='所有组数值完全相同')
            np_out['dunn_posthoc'] = []
        else:
            kw = stats.kruskal(*arrays)
            h_stat = float(kw.statistic)
            p_kw = float(kw.pvalue)
            n_tot = len(all_vals)
            eps_sq = max(0.0, min(1.0, h_stat / ((n_tot * n_tot - 1.0) / (n_tot + 1.0))))
            eta_h = max(0.0, min(1.0, (h_stat - k + 1.0) / (n_tot - k))) if n_tot > k else 0.0
            np_out['kruskal_wallis'] = dict(
                h=h_stat,
                df=k - 1,
                p=p_kw,
                epsilon_squared=float(eps_sq),
                eta_squared_h=float(eta_h),
            )
            # Tie-corrected Dunn post-hoc
            ranks = stats.rankdata(all_vals, method='average')
            _, tie_counts = np.unique(all_vals, return_counts=True)
            tie_sum = float(np.sum(tie_counts.astype(float) ** 3 - tie_counts.astype(float)))
            base_var = (n_tot * (n_tot + 1.0) / 12.0) - (tie_sum / (12.0 * (n_tot - 1.0))) if n_tot > 1 else 0.0
            mean_ranks = {}
            offset = 0
            for g in keys:
                ng = len(groups[g])
                mean_ranks[g] = float(np.mean(ranks[offset:offset + ng]))
                offset += ng
            dunn_rows = []
            dunn_ps = []
            for left, right in itertools.combinations(keys, 2):
                nl, nr = len(groups[left]), len(groups[right])
                se_d = math.sqrt(base_var * (1.0 / nl + 1.0 / nr)) if base_var > 0 else 0.0
                if se_d > 0:
                    z_d = (mean_ranks[left] - mean_ranks[right]) / se_d
                    p_d = float(2.0 * stats.norm.sf(abs(z_d)))
                else:
                    z_d, p_d = 0.0, 1.0
                dunn_ps.append(p_d)
                dunn_rows.append(dict(left=left, right=right, z=float(z_d), p=p_d))
            dh = _holm_bonferroni(dunn_ps)
            dbh = _benjamini_hochberg(dunn_ps)
            for row, ph, pb in zip(dunn_rows, dh, dbh):
                row['p_holm'] = float(ph)
                row['p_bh_fdr'] = float(pb)
            np_out['dunn_posthoc'] = dunn_rows
    return np_out


def _filter_iqr_inliers(arr):
    if len(arr) < 4:
        return arr
    q1, q3 = [float(v) for v in np.percentile(arr, [25, 75])]
    iqr = q3 - q1
    lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    return arr[(arr >= lo) & (arr <= hi)]


def compare_independent(groups, cfg, r):
    info = r['summary']
    notes = r['uncertainty']
    if len(groups) < 2:
        notes.append('不足两组')
        return
    correction = str(cfg.get('multiple_correction', 'holm')).strip().lower()
    if correction not in ('holm', 'bonferroni', 'fdr_bh'):
        raise ValueError(f'multiple_correction 仅支持 holm、bonferroni 或 fdr_bh，收到: {correction}')
    policy = _parse_small_sample_policy(cfg, 'independent', correction=correction)

    # Hard guards (n < 3 or zero variance) can NEVER be overridden by small_sample_policy
    if any(d['n'] < 3 or d.get('zero_variance') or not d.get('sd') for d in info.values()):
        notes.append('存在不足三条有效记录或零方差的组（疑似量程饱和或恒定读数），仅作描述，不输出伪推断')
        return

    # Always compute Brown-Forsythe diagnostic on scale-safe median deviations
    median_deviations = [np.abs(a - np.median(a)) for a in groups.values()]
    if all(_is_constant_array(dev) for dev in median_deviations):
        r['levene_median_p'] = None
        notes.append('Brown–Forsythe 诊断无法定义（各组绝对中位差的组内方差为零）；该诊断不用于切换总体检验。')
    else:
        max_dev = max(float(np.max(dev)) for dev in median_deviations)
        scaled_devs = [dev / max_dev for dev in median_deviations] if max_dev > 0 else median_deviations
        with np.errstate(divide='ignore', invalid='ignore'):
            lev = stats.levene(*scaled_devs, center='median')
        r['levene_median_p'] = float(lev.pvalue) if np.isfinite(lev.pvalue) else None

    # Normality notes for n >= 30 (informational; never blocks inference)
    for gname, gd in info.items():
        if gd['n'] >= 30 and gd.get('normality_p') is not None and gd['normality_p'] < 0.05:
            extra = '（大样本 n>300 下 Shapiro 对微小偏离敏感，请结合偏度/峰度与非参数交叉核验）' if gd['n'] > 300 else ''
            notes.append(
                f"组 {gname}（n={gd['n']}）正态性检验 {gd.get('normality_method')} p={gd['normality_p']:.4g}<0.05{extra}；"
                '已附非参数稳健交叉核验结果（nonparametric_reference）。'
            )

    # Always attach nonparametric reference when small-sample gate pauses OR normally
    np_ref = _compute_independent_nonparametric(groups, seed=DEFAULT_SEED)
    r['nonparametric_reference'] = np_ref

    if not _evaluate_small_sample_gate(list(info.items()), policy, notes, r):
        return

    omnibus_method = cfg.get('omnibus_method', 'welch_anova')
    if omnibus_method not in ('welch_anova', 'classical_anova'):
        raise ValueError('omnibus_method 仅支持 welch_anova 或 classical_anova')

    keys = sorted(groups)
    k = len(keys)
    if k >= 3:
        vals_list = [groups[g] for g in keys]
        all_vals = np.concatenate(vals_list)
        pivot = float(np.median(all_vals))
        global_scale = max(float(np.max(np.abs(a - pivot))) for a in vals_list)
        if global_scale > 0.0:
            scaled_groups = [(a - pivot) / global_scale for a in vals_list]
            grand_mean_s = float(np.concatenate(scaled_groups).mean())
            ss_between = float(sum(len(a_s) * (float(a_s.mean()) - grand_mean_s) ** 2 for a_s in scaled_groups))
            ss_within = float(sum(0.0 if _is_constant_array(a) else float(np.sum((a_s - a_s.mean()) ** 2)) for a, a_s in zip(vals_list, scaled_groups)))
            ss_total = ss_between + ss_within
            df1 = k - 1
            df2 = len(all_vals) - k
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
                    counts = np.asarray([len(a) for a in vals_list], dtype=float)
                    sds = np.asarray([_safe_sd(a) for a in vals_list], dtype=float)
                    unit_sd = float(max(sds))
                    rel_sd = sds / unit_sd
                    # Compute inverse-variance weights in log space to prevent overflow for extreme ratios
                    log_w = np.log(counts) - 2.0 * np.log(rel_sd)
                    m_lw = float(np.max(log_w))
                    w_norm = np.exp(log_w - m_lw)
                    w_rel = w_norm / float(w_norm.sum())
                    centered_means = np.asarray([(_centered_mean(a) - pivot) / unit_sd for a in vals_list], dtype=float)
                    y_bar = float(np.dot(w_rel, centered_means))
                    adjustment = float(np.sum((1.0 - w_rel) ** 2 / (counts - 1.0)))
                    d2 = (k * k - 1.0) / (3.0 * adjustment)
                    denom = 1.0 + 2.0 * (k - 2) * adjustment / (k * k - 1.0)
                    f_num = float(np.dot(w_norm, (centered_means - y_bar) ** 2))
                    if m_lw > 700.0 and f_num > 0.0:
                        f_w = None
                        p_w = 0.0
                    else:
                        f_w = float((f_num * math.exp(m_lw) / (k - 1)) / denom)
                        p_w = float(stats.f.sf(f_w, k - 1, d2))
                    r['omnibus'].update(
                        method='Welch one-way ANOVA',
                        f=f_w,
                        df2=float(d2),
                        p=p_w,
                    )
                elif r['levene_median_p'] is not None and r['levene_median_p'] < 0.05:
                    notes.append('工单指定经典等方差 ANOVA；Brown–Forsythe 诊断提示方差不齐，总体 p 值须谨慎解读。')

    m = math.comb(k, 2)
    alpha = 0.05
    corr_names = {
        'holm': 'Holm-Bonferroni',
        'bonferroni': 'Bonferroni',
        'fdr_bh': 'Benjamini-Hochberg FDR',
    }
    r.update(
        method=f'Welch two-sided, {corr_names[correction]}',
        multiple_correction=correction,
        family_alpha=alpha,
        comparisons=m,
    )

    raw_rows = []
    np_map = {(row['left'], row['right']): row for row in np_ref['pairwise']}
    for left, right in itertools.combinations(keys, 2):
        a, b = groups[left], groups[right]
        pair_res = _compute_welch_pair_scaled(a, b, alpha=alpha, m=m)
        if pair_res is None:
            notes.append(f'{left} 与 {right} 组内方差均为零，跳过参数推断')
            return
        se_rel = pair_res.pop('_se_rel')
        scale = pair_res.pop('_scale')
        row = dict(
            left=left,
            right=right,
            contrast=f'{left} - {right}',
            **pair_res,
            p_bonferroni=min(1.0, m * pair_res['p']),
        )
        # Games-Howell post-hoc for k >= 3 heteroscedastic groups
        if k >= 3:
            se_gh = se_rel * scale / math.sqrt(2.0)
            q_gh = abs(row['mean_difference']) / se_gh if se_gh > 0 else 0.0
            try:
                p_gh = float(stats.studentized_range.sf(q_gh, k, row['df']))
                q_crit = float(stats.studentized_range.isf(alpha, k, row['df']))
                margin_gh = q_crit * se_gh
                row['games_howell'] = dict(
                    q=float(q_gh),
                    df=float(row['df']),
                    p=p_gh,
                    ci_95=[row['mean_difference'] - margin_gh, row['mean_difference'] + margin_gh],
                )
            except Exception:
                row['games_howell'] = None
        # Attach matching nonparametric metrics for convenience
        nm = np_map.get((left, right))
        if nm:
            row['nonparametric'] = dict(
                mann_whitney_u=nm['mann_whitney_u'],
                p_mann_whitney=nm['p_mann_whitney'],
                cliffs_delta=nm['cliffs_delta'],
                hodges_lehmann_shift=nm['hodges_lehmann_shift'],
                hodges_lehmann_ci_95=nm['hodges_lehmann_ci_95'],
            )
        raw_rows.append(row)

    p_raws = [row['p'] for row in raw_rows]
    p_holms = _holm_bonferroni(p_raws)
    p_bhs = _benjamini_hochberg(p_raws)
    holm_vs_bonf_note_needed = False
    for row, p_h, p_bh in zip(raw_rows, p_holms, p_bhs):
        row['p_holm'] = float(p_h)
        row['p_bh_fdr'] = float(p_bh)
        adj = row['p_holm'] if correction == 'holm' else (row['p_bonferroni'] if correction == 'bonferroni' else row['p_bh_fdr'])
        row['p_adjusted'] = float(adj)
        delta = row['mean_difference']
        direction = ('较高' if delta > 0 else '较低') if adj < alpha else '差异证据不足，不能认定等效'
        g_str = f"，Hedges' g={row['hedges_g']:.4g}" if row['hedges_g'] is not None else ''
        if row['hedges_g_ci_95'] is not None:
            g_str += f" (95% CI [{row['hedges_g_ci_95'][0]:.4g}, {row['hedges_g_ci_95'][1]:.4g}])"
        row['interpretation'] = (
            f"{row['left']} 相对 {row['right']} {direction}，"
            f"均值差 {delta:.15g} {cfg['unit']}{g_str}"
        )
        if m > 1 and correction in ('holm', 'fdr_bh') and adj < alpha:
            lo_s, hi_s = row['ci_simultaneous']
            if lo_s <= 0.0 <= hi_s:
                holm_vs_bonf_note_needed = True
        r['results'].append(row)

    if holm_vs_bonf_note_needed:
        notes.append(
            f'注意：部分两两比较在 {corr_names[correction]} 校正后 p<{alpha}，'
            f'但保守 Bonferroni 同时置信区间（{100*(1-alpha/m):.2f}%）仍跨 0；'
            '这是步降/FDR 程序与单步 Bonferroni 区间保守程度不同所致，并非计算矛盾。'
        )

    # Automatic outlier-excluded sensitivity analysis (never alters primary all-valid results!)
    if any(info[g].get('outliers', 0) > 0 for g in keys):
        inlier_groups = {g: _filter_iqr_inliers(groups[g]) for g in keys}
        sens_pairs = []
        for row in raw_rows:
            l, ri = row['left'], row['right']
            al, ar = inlier_groups[l], inlier_groups[ri]
            if len(al) >= 3 and len(ar) >= 3 and not _is_constant_array(al) and not _is_constant_array(ar):
                sr = _compute_welch_pair_scaled(al, ar, alpha=alpha, m=m)
                if sr is not None:
                    same_dir = (row['mean_difference'] == 0 and sr['mean_difference'] == 0) or (
                        row['mean_difference'] * sr['mean_difference'] > 0
                    )
                    sens_pairs.append(dict(
                        left=l,
                        right=ri,
                        n_left_no_outliers=len(al),
                        n_right_no_outliers=len(ar),
                        mean_difference_all=row['mean_difference'],
                        mean_difference_no_outliers=sr['mean_difference'],
                        hedges_g_all=row['hedges_g'],
                        hedges_g_no_outliers=sr['hedges_g'],
                        p_all=row['p'],
                        p_no_outliers=sr['p'],
                        direction_consistent=bool(same_dir),
                        raw_significance_consistent=bool((row['p'] < alpha) == (sr['p'] < alpha)),
                    ))
        if sens_pairs:
            r['sensitivity_analysis'] = dict(
                variant='excluding_1.5x_iqr_outliers',
                scope='sensitivity_only_primary_retains_all_valid',
                pairwise=sens_pairs,
                all_directions_consistent=all(x['direction_consistent'] for x in sens_pairs),
                all_raw_significances_consistent=all(x['raw_significance_consistent'] for x in sens_pairs),
            )

    r['status'] = 'ok'


def _compute_paired_nonparametric(diff_arr, seed=DEFAULT_SEED):
    nonzero = diff_arr[diff_arr != 0.0]
    n_nz = len(nonzero)
    if n_nz < 3:
        return dict(
            wilcoxon_statistic=None,
            p_wilcoxon=None,
            n_nonzero=int(n_nz),
            matched_rank_biserial_r=None,
            hodges_lehmann_shift=None,
            hodges_lehmann_ci_95=None,
            note='非零配对差值不足 3 对，跳过 Wilcoxon 符号秩检验',
        )
    res = stats.wilcoxon(diff_arr, zero_method='wilcox', alternative='two-sided')
    ranks = stats.rankdata(np.abs(nonzero), method='average')
    w_pos = float(np.sum(ranks[nonzero > 0]))
    w_neg = float(np.sum(ranks[nonzero < 0]))
    rb_r = float((w_pos - w_neg) / (w_pos + w_neg)) if (w_pos + w_neg) > 0 else 0.0
    hl_shift, hl_ci, hl_method = _hodges_lehmann_paired(diff_arr, seed=seed)
    return dict(
        wilcoxon_statistic=float(res.statistic),
        p_wilcoxon=float(res.pvalue),
        n_nonzero=int(n_nz),
        matched_rank_biserial_r=rb_r,
        hodges_lehmann_shift=hl_shift,
        hodges_lehmann_ci_95=hl_ci,
        hodges_lehmann_method=hl_method,
    )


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

    np_ref = _compute_paired_nonparametric(diff_arr, seed=DEFAULT_SEED)
    r['nonparametric_reference'] = np_ref

    if n_pairs >= 30 and diff_info.get('normality_p') is not None and diff_info['normality_p'] < 0.05:
        notes.append(
            f"配对差值（n={n_pairs}）正态性检验 {diff_info.get('normality_method')} p={diff_info['normality_p']:.4g}<0.05；"
            '已附 Wilcoxon 符号秩交叉核验结果（nonparametric_reference）。'
        )

    if not _evaluate_small_sample_gate([(diff_key, diff_info)], policy, notes, r):
        return

    alpha = 0.05
    mean_diff = _centered_mean(diff_arr)
    sd_diff = float(diff_info['sd'])
    se = sd_diff / math.sqrt(n_pairs)
    df = n_pairs - 1
    t_val = mean_diff / se
    p_val = float(2.0 * stats.t.sf(abs(t_val), df))
    margin_95 = float(stats.t.isf(alpha / 2.0, df) * se)
    cohens_dz = float(mean_diff / sd_diff)
    j_factor = _exact_hedges_j(df)
    hedges_gz = float(j_factor * cohens_dz) if j_factor is not None else None
    ci_dz, ci_gz, es_ci_method = _paired_dz_ci(cohens_dz, n_pairs, j_factor, alpha=alpha)

    r.update(
        method='Paired two-sided t-test',
        family_alpha=alpha,
        comparisons=1,
        difference_formula=diff_formula,
    )
    direction = ('升高' if mean_diff > 0 else '降低') if p_val < alpha else '差值证据不足，不能认定等效'
    gz_str = f"，Hedges' g_z={hedges_gz:.4g}" if hedges_gz is not None else ''
    if ci_gz is not None:
        gz_str += f" (95% CI [{ci_gz[0]:.4g}, {ci_gz[1]:.4g}])"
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
        cohens_dz_ci_95=ci_dz,
        hedges_gz_ci_95=ci_gz,
        effect_size_ci_method=es_ci_method,
        ci_95=[mean_diff - margin_95, mean_diff + margin_95],
        ci_95_level=1.0 - alpha,
        ci=[mean_diff - margin_95, mean_diff + margin_95],
        ci_level=1.0 - alpha,
        nonparametric=np_ref,
        interpretation=f'按配对差值 ({diff_formula}) 评估：{direction}，配对均值差 {mean_diff:.15g} {cfg["unit"]}，Cohen\'s d_z={cohens_dz:.4g}{gz_str}',
    ))

    # Automatic outlier-excluded sensitivity for paired differences
    if diff_info.get('outliers', 0) > 0:
        d_in = _filter_iqr_inliers(diff_arr)
        if len(d_in) >= 3 and not _is_constant_array(d_in):
            m_in = _centered_mean(d_in)
            sd_in = _safe_sd(d_in)
            t_in = m_in / (sd_in / math.sqrt(len(d_in)))
            p_in = float(2.0 * stats.t.sf(abs(t_in), len(d_in) - 1))
            same_dir = (mean_diff == 0 and m_in == 0) or (mean_diff * m_in > 0)
            r['sensitivity_analysis'] = dict(
                variant='excluding_1.5x_iqr_outliers',
                scope='sensitivity_only_primary_retains_all_valid',
                n_pairs_no_outliers=len(d_in),
                mean_difference_all=mean_diff,
                mean_difference_no_outliers=m_in,
                cohens_dz_all=cohens_dz,
                cohens_dz_no_outliers=float(m_in / sd_in),
                p_all=p_val,
                p_no_outliers=p_in,
                direction_consistent=bool(same_dir),
                raw_significance_consistent=bool((p_val < alpha) == (p_in < alpha)),
            )

    r['status'] = 'ok'


def _fisher_z_ci(r_val, n, alpha=0.05):
    """Fisher z 95% CI for Pearson r; honestly returns None for n < 4 or |r| == 1."""
    if n < 4 or r_val is None or not math.isfinite(r_val):
        return None
    if abs(r_val) >= 1.0:
        return None
    z = math.atanh(r_val)
    se = 1.0 / math.sqrt(n - 3)
    zc = float(stats.norm.isf(alpha / 2.0))
    return [float(math.tanh(z - zc * se)), float(math.tanh(z + zc * se))]


def run_correlation(rows, cfg, r, out):
    """Opt-in correlation analysis with honest row-level and per-pair participation/exclusion auditing."""
    pairs = cfg.get('pairs')
    if not pairs and cfg.get('x') and cfg.get('y'):
        pairs = [[cfg['x'], cfg['y']]]
    if not pairs or not isinstance(pairs, list):
        raise ValueError('correlation 设计需要 pairs=[[x, y], ...] 或 x/y 字段')
    missing = {str(v).strip() for v in cfg.get('missing', [])} | {''}
    norm = lambda v: '' if v is None else str(v).strip()
    correction = str(cfg.get('multiple_correction', 'holm')).strip().lower()
    if correction not in ('holm', 'bonferroni', 'fdr_bh'):
        raise ValueError(f'multiple_correction 仅支持 holm、bonferroni 或 fdr_bh，收到: {correction}')

    norm_pairs = []
    target_cols = set()
    for p_idx, pair in enumerate(pairs):
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError(f'pairs[{p_idx}] 必须为长度为 2 的列名数组')
        xc, yc = str(pair[0]), str(pair[1])
        if xc not in r['columns'] or yc not in r['columns']:
            raise ValueError(f'相关性字段缺失: {xc}, {yc}')
        norm_pairs.append((xc, yc))
        target_cols.update([xc, yc])

    # Pre-parse target columns once per row for exact row-level audit
    def parse_cell(raw_str):
        if numeric_missing(raw_str, missing):
            return None, 'missing_value', None
        try:
            v = float(raw_str)
            if not math.isfinite(v):
                raise ValueError
            return v, None, None
        except ValueError:
            emb = _detect_embedded_unit(raw_str)
            return None, 'invalid_number', emb

    detected_units = set()
    row_audits = []
    pair_valid_data = {f'{xc}~{yc}': ([], []) for xc, yc in norm_pairs}
    pair_excl_reasons = {f'{xc}~{yc}': {} for xc, yc in norm_pairs}
    all_flags = set()

    for i, row in enumerate(rows, 1):
        parsed = {}
        for col in sorted(target_cols):
            raw_s = norm(row[col])
            v, err_flag, emb = parse_cell(raw_s)
            if emb:
                detected_units.add(emb)
            parsed[col] = (v, err_flag, emb, raw_s)
        pair_status = {}
        row_flags = set()
        inc_count = 0
        for xc, yc in norm_pairs:
            pkey = f'{xc}~{yc}'
            vx, fx, ex, _ = parsed[xc]
            vy, fy, ey, _ = parsed[yc]
            pflags = []
            if fx:
                pflags.append(fx)
                if ex:
                    pflags.append('embedded_unit_detected')
            if fy:
                if fy not in pflags:
                    pflags.append(fy)
                if ey and 'embedded_unit_detected' not in pflags:
                    pflags.append('embedded_unit_detected')
            if vx is not None and vy is not None:
                pair_valid_data[pkey][0].append(vx)
                pair_valid_data[pkey][1].append(vy)
                pair_status[pkey] = dict(included=True, flags=[])
                inc_count += 1
            else:
                pair_status[pkey] = dict(included=False, flags=pflags)
                row_flags.update(pflags)
                for fl in pflags:
                    pair_excl_reasons[pkey][fl] = pair_excl_reasons[pkey].get(fl, 0) + 1
        all_flags.update(row_flags)
        row_audits.append(dict(
            record=i,
            included=(inc_count == len(norm_pairs)),
            included_any_pair=(inc_count > 0),
            included_all_pairs=(inc_count == len(norm_pairs)),
            flags=sorted(row_flags),
            pair_status=pair_status,
        ))

    total_rows = len(rows)
    included_any = sum(1 for e in row_audits if e['included_any_pair'])
    included_all = sum(1 for e in row_audits if e['included_all_pairs'])
    excluded_any = total_rows - included_all
    excluded_all = total_rows - included_any

    pair_audit = []
    results = []
    raw_ps = []
    for xc, yc in norm_pairs:
        pkey = f'{xc}~{yc}'
        xs, ys = pair_valid_data[pkey]
        xa, ya = np.asarray(xs, dtype=float), np.asarray(ys, dtype=float)
        n_valid = len(xa)
        n_excl = total_rows - n_valid
        pair_audit.append(dict(
            pair=[xc, yc],
            n_total=total_rows,
            n_valid=n_valid,
            n_excluded=n_excl,
            excluded_reasons=pair_excl_reasons[pkey],
        ))
        if n_valid < 3 or _is_constant_array(xa) or _is_constant_array(ya):
            r['uncertainty'].append(f'{xc} vs {yc} 有效配对不足 3（n={n_valid}/{total_rows}）或存在常量变量，跳过相关推断')
            continue
        pr = stats.pearsonr(xa, ya)
        sr = stats.spearmanr(xa, ya)
        kr = stats.kendalltau(xa, ya)
        r_val, p_val = float(pr.statistic), float(pr.pvalue)
        ci_95 = _fisher_z_ci(r_val, n_valid)
        raw_ps.append(p_val)
        entry = dict(
            x=xc,
            y=yc,
            n=n_valid,
            n_total=total_rows,
            n_excluded=n_excl,
            excluded_reasons=pair_excl_reasons[pkey],
            pearson_r=r_val,
            pearson_p=p_val,
            pearson_ci_95=ci_95,
            spearman_rho=_finite_or_none(sr.statistic),
            spearman_p=_finite_or_none(sr.pvalue),
            kendall_tau=_finite_or_none(kr.statistic),
            kendall_p=_finite_or_none(kr.pvalue),
        )
        # Outlier sensitivity (joint IQR filter)
        if n_valid >= 4:
            q1x, q3x = np.percentile(xa, [25, 75])
            q1y, q3y = np.percentile(ya, [25, 75])
            mask = (
                (xa >= q1x - 1.5 * (q3x - q1x)) & (xa <= q3x + 1.5 * (q3x - q1x))
                & (ya >= q1y - 1.5 * (q3y - q1y)) & (ya <= q3y + 1.5 * (q3y - q1y))
            )
            if int(mask.sum()) < n_valid and int(mask.sum()) >= 3 and not _is_constant_array(xa[mask]) and not _is_constant_array(ya[mask]):
                pr_no = stats.pearsonr(xa[mask], ya[mask])
                entry['sensitivity_no_outliers'] = dict(
                    n=int(mask.sum()),
                    pearson_r=float(pr_no.statistic),
                    pearson_p=float(pr_no.pvalue),
                    direction_consistent=bool(r_val * float(pr_no.statistic) >= 0),
                )
        results.append(entry)

    p_holms = _holm_bonferroni(raw_ps)
    p_bhs = _benjamini_hochberg(raw_ps)
    m = len(results)
    for row, ph, pbh in zip(results, p_holms, p_bhs):
        row['p_holm'] = float(ph)
        row['p_bh_fdr'] = float(pbh)
        row['p_bonferroni'] = min(1.0, m * row['pearson_p'])
        adj = row['p_holm'] if correction == 'holm' else (row['p_bonferroni'] if correction == 'bonferroni' else row['p_bh_fdr'])
        row['p_adjusted'] = float(adj)
        ci_txt = f"95% CI [{row['pearson_ci_95'][0]:.4g}, {row['pearson_ci_95'][1]:.4g}]" if row['pearson_ci_95'] else 'CI=null(n<4或|r|=1)'
        row['interpretation'] = (
            f"{row['x']} 与 {row['y']} 相关分析（纳入 {row['n']}/{row['n_total']}，排除 {row['n_excluded']}）："
            f"Pearson r={row['pearson_r']:.4g}（{ci_txt}，p_adj={adj:.4g}），"
            f"Spearman ρ={row['spearman_rho']:.4g}；相关不代表因果。"
        )
    r.update(
        method=f'Correlation (Pearson/Spearman/Kendall), {correction}',
        multiple_correction=correction,
        total=total_rows,
        included=included_any,
        excluded=excluded_all,
        included_any_pair=included_any,
        included_all_pairs=included_all,
        excluded_any_pair=excluded_any,
        excluded_all_pairs=excluded_all,
        pair_audit=pair_audit,
        summary={},
        results=results,
    )
    issues_set = set(all_flags)
    _record_unit_audit(detected_units, cfg['unit'], r, issues_set)
    _audit_sqlite_mixed_types(r, target_cols, issues_set)
    r['issues'] = sorted(issues_set)
    save(out / 'audit.json', row_audits)
    if results:
        r['status'] = 'ok'


def run_regression(rows, cfg, r, out):
    """Opt-in OLS regression with classic & HC3 (HC1 fallback) robust SE, VIF, Durbin-Watson, Breusch-Pagan, Cook's D."""
    target = cfg.get('target') or cfg.get('value')
    predictors = cfg.get('predictors')
    if not target or target not in r['columns']:
        raise ValueError('regression 设计缺少有效 target 字段')
    if not predictors or not isinstance(predictors, list):
        raise ValueError('regression 设计需要 predictors=[...] 列表')
    # Deduplicate predictors & exclude target
    clean_preds = []
    seen_p = set()
    for p in predictors:
        ps = str(p)
        if ps == target or ps not in r['columns']:
            raise ValueError(f'regression 预测变量非法或与因变量冲突: {ps}')
        if ps not in seen_p:
            seen_p.add(ps)
            clean_preds.append(ps)
    missing = {str(v).strip() for v in cfg.get('missing', [])} | {''}
    norm = lambda v: '' if v is None else str(v).strip()

    y_vals, x_rows = [], []
    audit = []
    detected_units = set()
    for i, row in enumerate(rows, 1):
        bad = False
        sy = norm(row[target])
        vy = None
        if numeric_missing(sy, missing):
            bad = True
        else:
            try:
                vy = float(sy)
                if not math.isfinite(vy):
                    bad = True
            except ValueError:
                emb = _detect_embedded_unit(sy)
                if emb:
                    detected_units.add(emb)
                bad = True
        vxs = []
        if not bad:
            for pc in clean_preds:
                sx = norm(row[pc])
                if numeric_missing(sx, missing):
                    bad = True
                    break
                try:
                    vx = float(sx)
                    if not math.isfinite(vx):
                        bad = True
                        break
                    vxs.append(vx)
                except ValueError:
                    emb = _detect_embedded_unit(sx)
                    if emb:
                        detected_units.add(emb)
                    bad = True
                    break
        if bad:
            audit.append(dict(record=i, included=False, flags=['missing_or_invalid']))
        else:
            y_vals.append(vy)
            x_rows.append(vxs)
            audit.append(dict(record=i, included=True, flags=[]))

    n = len(y_vals)
    dropped_const = []
    active_preds = []
    if n >= 3:
        x_mat_raw = np.asarray(x_rows, dtype=float)
        cols_keep = []
        for j, pc in enumerate(clean_preds):
            if _is_constant_array(x_mat_raw[:, j]):
                dropped_const.append(pc)
            else:
                cols_keep.append(j)
                active_preds.append(pc)
        x_mat = x_mat_raw[:, cols_keep] if cols_keep else np.empty((n, 0))
    else:
        x_mat = np.empty((n, 0))
    y = np.asarray(y_vals, dtype=float)

    p = x_mat.shape[1]
    r.update(total=len(rows), included=n, excluded=len(rows) - n, summary={'y': _summarize_series(y)})
    if n <= p + 2 or p == 0:
        r['uncertainty'].append(f'有效样本 n={n} 与非恒定预测变量数 p={p} 不足以稳定拟合 OLS 回归')
        save(out / 'audit.json', audit)
        return

    # Standardize design columns internally for numerical conditioning & exact SVD rank analysis
    x_mu = np.mean(x_mat, axis=0)
    x_sd = np.array([_safe_sd(x_mat[:, j]) for j in range(p)], dtype=float)
    X_std = np.column_stack([np.ones(n), (x_mat - x_mu) / x_sd])
    expected_rank = p + 1

    # Determine true numerical rank via SVD (catches exact & near-machine-precision collinearity)
    _, s_vals, vt = np.linalg.svd(X_std, full_matrices=True)
    rank_tol = max(1e-10, max(X_std.shape) * np.finfo(float).eps) * float(s_vals[0]) if len(s_vals) else 0.0
    rank = int(np.sum(s_vals > rank_tol))
    rank_deficient = (rank < expected_rank)

    # Solve minimum-norm LS in standardized space using the exact rank cutoff
    rcond_eff = rank_tol / float(s_vals[0]) if (len(s_vals) and s_vals[0] > 0) else None
    beta_std, _, _, _ = np.linalg.lstsq(X_std, y, rcond=rcond_eff)
    y_hat = X_std @ beta_std
    resid = y - y_hat

    # Use TRUE numerical rank for df_model, df_resid, MSE, adj R², F, BP, HC1, and Cook's D
    df_model = max(0, rank - 1)
    df_resid = n - rank
    if df_resid <= 0 or df_model <= 0:
        r['uncertainty'].append(f'设计矩阵真实秩 rank={rank}，残差自由度 df_resid={df_resid}，不足以进行回归推断。')
        save(out / 'audit.json', audit)
        return

    sse = float(np.sum(resid * resid))
    y_mu = _centered_mean(y)
    sst = float(np.sum((y - y_mu) ** 2))
    r2 = 1.0 - sse / sst if sst > 0 else 1.0
    adj_r2 = 1.0 - (1.0 - r2) * (n - 1) / df_resid
    mse = sse / df_resid
    msr = (sst - sse) / df_model
    f_stat = msr / mse if mse > 0 else None
    f_p = float(stats.f.sf(f_stat, df_model, df_resid)) if f_stat is not None else None

    # Transform matrix mapping standardized coefficients to raw physical units: beta_raw = T @ beta_std
    T = np.zeros((expected_rank, expected_rank))
    T[0, 0] = 1.0
    for j in range(p):
        T[0, j + 1] = -x_mu[j] / x_sd[j]
        T[j + 1, j + 1] = 1.0 / x_sd[j]

    # Identify which raw-unit terms are genuinely identifiable (orthogonal to ker(X_std) after mapping by T)
    identifiable = [True] * expected_rank
    if rank_deficient:
        v_null_std = vt[rank:]  # shape: (expected_rank - rank, expected_rank)
        v_null_raw = v_null_std @ T.T  # each row is a nullspace direction in raw coefficient space
        row_norms = np.linalg.norm(v_null_raw, axis=1, keepdims=True)
        row_norms = np.where(row_norms > 0.0, row_norms, 1.0)
        v_null_normed = v_null_raw / row_norms
        null_loadings = np.linalg.norm(v_null_normed, axis=0)
        identifiable = [bool(null_loadings[j] <= 1e-6) for j in range(expected_rank)]

    # Unstandardize coefficients back to original physical units
    beta = T @ beta_std

    # Covariance matrices using the exact truncated SVD pseudoinverse (consistent with true rank)
    pinv_xtx_std = np.linalg.pinv(X_std.T @ X_std, rcond=(rcond_eff ** 2) if rcond_eff is not None else 1e-15)
    cov_classic_std = mse * pinv_xtx_std
    h_diag = np.einsum('ij,jk,ik->i', X_std, pinv_xtx_std, X_std)
    use_hc3 = bool(np.all(h_diag < 1.0 - 1e-10))
    if use_hc3:
        weights = (resid / (1.0 - h_diag)) ** 2
        hc_type = 'HC3'
    else:
        weights = (resid * resid) * (n / df_resid)
        hc_type = 'HC1_fallback_high_leverage'
    meat_std = X_std.T @ (weights[:, None] * X_std)
    cov_hc_std = pinv_xtx_std @ meat_std @ pinv_xtx_std

    se_classic = np.sqrt(np.maximum(0.0, np.diag(T @ cov_classic_std @ T.T)))
    se_hc = np.sqrt(np.maximum(0.0, np.diag(T @ cov_hc_std @ T.T)))

    # Breusch-Pagan heteroscedasticity test using TRUE df_model
    bp_stat = bp_p = None
    if not _is_constant_array(resid * resid):
        r2_bp_y = resid * resid
        bp_beta, _, _, _ = np.linalg.lstsq(X_std, r2_bp_y, rcond=rcond_eff)
        bp_fit = X_std @ bp_beta
        bp_sst = float(np.sum((r2_bp_y - np.mean(r2_bp_y)) ** 2))
        bp_ssr = float(np.sum((bp_fit - np.mean(r2_bp_y)) ** 2))
        if bp_sst > 0:
            bp_stat = float(n * (bp_ssr / bp_sst))
            bp_p = float(stats.chi2.sf(bp_stat, df_model))

    # Durbin-Watson
    dw = float(np.sum(np.diff(resid) ** 2) / sse) if sse > 0 else None
    # Cook's D using TRUE rank
    cooks_d = ((resid * resid) / (rank * mse)) * (h_diag / np.maximum(1e-12, (1.0 - h_diag) ** 2)) if mse > 0 else np.zeros(n)
    cooks_high = int(np.sum(cooks_d > 4.0 / n))
    # VIF
    vifs = {}
    if p >= 2:
        Xs = (x_mat - x_mu) / x_sd
        for j, pc in enumerate(active_preds):
            others = np.delete(Xs, j, axis=1)
            yj = Xs[:, j]
            b_v, _, _, _ = np.linalg.lstsq(np.column_stack([np.ones(n), others]), yj, rcond=None)
            sse_v = float(np.sum((yj - np.column_stack([np.ones(n), others]) @ b_v) ** 2))
            sst_v = float(np.sum((yj - yj.mean()) ** 2))
            r2_v = 1.0 - sse_v / sst_v if sst_v > 0 else 1.0
            vifs[pc] = float(1.0 / (1.0 - r2_v)) if r2_v < 1.0 - 1e-12 else None
    elif p == 1:
        vifs[active_preds[0]] = 1.0

    resid_shapiro_p = _finite_or_none(stats.shapiro(resid).pvalue) if (3 <= n <= 5000 and not _is_constant_array(resid)) else None
    t_crit = float(stats.t.isf(0.025, df_resid))
    coef_names = ['(Intercept)'] + active_preds
    coefs = []
    unidentifiable_terms = []
    for idx, cname in enumerate(coef_names):
        if not identifiable[idx]:
            unidentifiable_terms.append(cname)
            coefs.append(dict(
                term=cname,
                identifiable=False,
                status='unidentifiable_exact_collinearity',
                estimate=None,
                se_classic=None,
                t_classic=None,
                p_classic=None,
                ci_95_classic=None,
                se_robust=None,
                t_robust=None,
                p_robust=None,
                ci_95_robust=None,
                vif=None,
            ))
            continue
        b = float(beta[idx])
        sec = float(se_classic[idx])
        seh = float(se_hc[idx])
        tc = b / sec if sec > 0 else None
        pc = float(2.0 * stats.t.sf(abs(tc), df_resid)) if tc is not None else None
        th = b / seh if seh > 0 else None
        ph = float(2.0 * stats.t.sf(abs(th), df_resid)) if th is not None else None
        coefs.append(dict(
            term=cname,
            identifiable=True,
            estimate=b,
            se_classic=sec,
            t_classic=tc,
            p_classic=pc,
            ci_95_classic=[b - t_crit * sec, b + t_crit * sec],
            se_robust=seh,
            t_robust=th,
            p_robust=ph,
            ci_95_robust=[b - t_crit * seh, b + t_crit * seh],
            vif=vifs.get(cname),
        ))

    issues_set = set()
    if dropped_const:
        r['uncertainty'].append(f'已剔除零方差常量预测变量: {dropped_const}')
    if rank_deficient:
        issues_set.add('rank_deficient_collinearity')
        r['uncertainty'].append(
            f'设计矩阵存在完全/近似完全多重共线性（真实秩 rank={rank} < 期望秩 {expected_rank}），'
            f'已按真实秩修正自由度（df_model={df_model}, df_resid={df_resid}）；'
            f'不可识别项 {unidentifiable_terms} 的斜率/SE/p/CI 已置为 null（禁止伪推断），拟合值与 R² 仍唯一可识别。'
        )
    if bp_p is not None and bp_p < 0.05:
        r['uncertainty'].append(f'Breusch-Pagan 检验提示异方差（p={bp_p:.4g}），建议以 {hc_type} 稳健标准误与区间为准。')
    if cooks_high > 0:
        r['uncertainty'].append(f'检出 {cooks_high} 个高影响点（Cook\'s D > 4/n），建议核查异常观测敏感性。')

    interp_tail = (
        f'；设计矩阵秩亏（rank={rank}/{expected_rank}），不可识别项 {unidentifiable_terms} 已阻断系数推断。'
        if rank_deficient else '；关联性不代表因果。'
    )
    r.update(
        method=f'OLS Linear Regression (with {hc_type} robust SE)',
        results=[dict(
            target=target,
            predictors=active_preds,
            n=n,
            design_rank=rank,
            expected_rank=expected_rank,
            rank_deficient=rank_deficient,
            unidentifiable_terms=unidentifiable_terms,
            df_model=df_model,
            df_resid=df_resid,
            r_squared=float(r2),
            adj_r_squared=float(adj_r2),
            f=f_stat,
            f_p=f_p,
            durbin_watson=dw,
            breusch_pagan_stat=bp_stat,
            breusch_pagan_p=bp_p,
            robust_se_type=hc_type,
            cooks_d_gt_4_over_n=cooks_high,
            residual_shapiro_p=resid_shapiro_p,
            coefficients=coefs,
            dropped_constant_predictors=dropped_const,
            interpretation=f'OLS 模型（n={n}，df_model={df_model}，df_resid={df_resid}）R²={r2:.4g}，调整 R²={adj_r2:.4g}{interp_tail}',
        )],
    )
    _record_unit_audit(detected_units, cfg['unit'], r, issues_set)
    _audit_sqlite_mixed_types(r, {target} | set(clean_preds), issues_set)
    r['issues'] = sorted(issues_set)
    save(out / 'audit.json', audit)
    r['status'] = 'ok'


def run_contingency(rows, cfg, r, out):
    """Opt-in contingency table analysis (chi-square, Fisher exact / seeded MC permutation, Cramer's V, 2x2 OR)."""
    row_col = cfg.get('row') or cfg.get('group')
    col_col = cfg.get('col') or cfg.get('outcome')
    if not row_col or not col_col or row_col not in r['columns'] or col_col not in r['columns']:
        raise ValueError('contingency 设计需要有效的 row 与 col 分类字段')
    missing = {str(v).strip() for v in cfg.get('missing', [])} | {''}
    norm = lambda v: '' if v is None else str(v).strip()

    counts = {}
    row_labels, col_labels = set(), set()
    excluded = 0
    for row in rows:
        rv, cv = norm(row[row_col]), norm(row[col_col])
        if rv in missing or cv in missing:
            excluded += 1
            continue
        row_labels.add(rv)
        col_labels.add(cv)
        counts[(rv, cv)] = counts.get((rv, cv), 0) + 1
    rl = sorted(row_labels)
    cl = sorted(col_labels)
    table = np.array([[counts.get((rv, cv), 0) for cv in cl] for rv in rl], dtype=int)
    n_tot = int(table.sum())
    r.update(total=len(rows), included=n_tot, excluded=excluded, summary={})
    if len(rl) < 2 or len(cl) < 2 or n_tot == 0:
        r['uncertainty'].append('列联表有效行列水平不足 2×2 或为空，跳过独立性检验')
        save(out / 'audit.json', dict(rows=rl, cols=cl, excluded=excluded))
        return

    chi2, p_chi2, dof, expected = stats.chi2_contingency(table, correction=False)
    min_exp = float(np.min(expected))
    pct_lt5 = float(np.mean(expected < 5.0) * 100.0)
    k_min = min(len(rl), len(cl)) - 1
    cramers_v = math.sqrt(chi2 / (n_tot * k_min)) if (n_tot * k_min) > 0 else 0.0
    # Bias-corrected Cramer's V (Bergsma 2013)
    phi2 = chi2 / n_tot
    rr, cc = len(rl), len(cl)
    phi2_corr = max(0.0, phi2 - ((cc - 1) * (rr - 1)) / max(1, n_tot - 1))
    r_corr = rr - ((rr - 1) ** 2) / max(1, n_tot - 1)
    c_corr = cc - ((cc - 1) ** 2) / max(1, n_tot - 1)
    cramers_v_corr = math.sqrt(phi2_corr / min(r_corr - 1, c_corr - 1)) if min(r_corr - 1, c_corr - 1) > 0 else 0.0

    fisher_p = None
    fisher_method = None
    or_val = None
    or_ci_95 = None
    if table.shape == (2, 2):
        fe = stats.fisher_exact(table, alternative='two-sided')
        fisher_p = float(fe.pvalue)
        fisher_method = 'exact_2x2'
        a, b, c, d = [float(x) for x in table.ravel()]
        if 0.0 in (a, b, c, d):
            a += 0.5; b += 0.5; c += 0.5; d += 0.5
            r['uncertainty'].append('2×2 列联表存在零单元格，OR 及其 95% CI 采用 Haldane-Anscombe 0.5 校正。')
        or_val = float((a * d) / (b * c))
        se_log_or = math.sqrt(1.0 / a + 1.0 / b + 1.0 / c + 1.0 / d)
        z = float(stats.norm.isf(0.025))
        or_ci_95 = [float(math.exp(math.log(or_val) - z * se_log_or)), float(math.exp(math.log(or_val) + z * se_log_or))]
    elif min_exp < 5.0:
        # Deterministic Monte Carlo permutation exact test (seed=42) for sparse r x c tables
        rng = np.random.default_rng(DEFAULT_SEED)
        row_totals = table.sum(axis=1)
        col_totals = table.sum(axis=0)
        expanded_col = np.repeat(np.arange(len(cl)), col_totals)
        n_perm = 2000
        exceed = 0
        for _ in range(n_perm):
            perm = rng.permutation(expanded_col)
            sim = np.zeros_like(table)
            pos = 0
            for ri, rt in enumerate(row_totals):
                sim[ri] = np.bincount(perm[pos:pos + rt], minlength=len(cl))
                pos += rt
            c2_sim = float(np.sum((sim - expected) ** 2 / np.maximum(1e-12, expected)))
            if c2_sim >= chi2 - 1e-12:
                exceed += 1
        fisher_p = float((exceed + 1) / (n_perm + 1))
        fisher_method = f'mc_permutation_{n_perm}_seed{DEFAULT_SEED}'

    if min_exp < 5.0:
        r['uncertainty'].append(
            f'列联表最小期望频数={min_exp:.3g}（<5 单元格占比 {pct_lt5:.1f}%），'
            f'χ² 渐近近似不可靠，请参考精确/置换检验 ({fisher_method})。'
        )
    r.update(
        method='Contingency Table (Pearson chi-square / Fisher exact / Cramer\'s V)',
        results=[dict(
            row=row_col,
            col=col_col,
            row_levels=rl,
            col_levels=cl,
            observed=table.tolist(),
            expected=expected.tolist(),
            chi2=float(chi2),
            df=int(dof),
            p_chi2=float(p_chi2),
            p_exact=fisher_p,
            exact_method=fisher_method,
            cramers_v=float(cramers_v),
            cramers_v_bias_corrected=float(cramers_v_corr),
            odds_ratio=or_val,
            odds_ratio_ci_95=or_ci_95,
            min_expected_count=min_exp,
            pct_expected_lt_5=pct_lt5,
            interpretation=f'{row_col} × {col_col} 列联表（n={n_tot}）：χ²({dof})={chi2:.4g}, p={p_chi2:.4g}, Cramér\'s V={cramers_v:.4g}。',
        )],
        issues=[],
    )
    save(out / 'audit.json', dict(rows=rl, cols=cl, observed=table.tolist(), excluded=excluded))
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
    design = r.get('rules', {}).get('design')
    lines = [
        f"# {r['case_id']} ｜ {r['status']}",
        f"纳入 {r['included']} / {r['total']}，单位 {r['unit']}，设计 `{design}`。",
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
        mixed = se.get('mixed_storage_type_columns') or []
        mixed_str = f"，混合存储类型列={[m['table'] + '.' + m['column'] for m in mixed]}" if mixed else ''
        lines.append(
            f"只读 SQLite 证据：模式 `{se['mode']}`，基础表 `{se.get('base_table')}` "
            f"（基础行={se.get('base_rows')}，返回行={ret_str}，{fanout_desc}{mixed_str}）。"
        )
    if r.get('paired_audit'):
        pa = r['paired_audit']
        lines.append(
            f"配对审计：粒度 `{pa['pair_id_column']}`，先验差值方向 `{pa['difference_formula']}`，"
            f"完整配对 {pa['complete_pairs']} / {pa['distinct_pair_ids']}，缺对/隔离 {pa['unmatched_pair_count']}，"
            f"技术重复单元格 {pa['technical_replicate_cells_count']}（策略 `{pa['technical_replicate_policy']}`）。"
        )
    if r.get('unit_audit') and (r['unit_audit']['mixed_units_detected'] or r['unit_audit']['unit_mismatch_detected']):
        ua = r['unit_audit']
        lines.append(
            f"单位审计警告：申报单位 `{ua['declared_unit']}`，检出嵌入单位 `{ua['detected_embedded_units']}`"
            f"（混合单位={ua['mixed_units_detected']}，单位不一致={ua['unit_mismatch_detected']}）。"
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
        f_str = f"{ob['f']:.15g}" if ob.get('f') is not None else 'overflow(>1e308)'
        lines.append(
            f"总体单因素方差分析（{ob['method']}）：F({ob['df1']}, {ob['df2']:.8g})={f_str}，"
            f"真实 p={ob['p']:.15g}，经典平方和效应量 η²={ob['eta_squared']:.4g}（ω²={ob['omega_squared']:.4g}；"
            "在 Welch 总体检验下只作描述）。"
        )
    if r['results']:
        if design == 'paired':
            lines.append(f"配对双侧 t 检验（差值方向 {r.get('difference_formula')}），附 95% 均值差置信区间与配对标准化效应量（含非参数 Wilcoxon 交叉核验）。")
            for z in r['results']:
                l95, h95 = z['ci_95']
                lines.append(
                    f"- {z['interpretation']}；真实 p={z['p']:.15g}；"
                    f"95% CI [{l95:.15g}, {h95:.15g}] {r['unit']}（n_pairs={z['n_pairs']}，df={z['df']}，t={z['t']:.15g}）。"
                )
        elif design == 'independent':
            corr = r.get('multiple_correction', 'holm')
            corr_name = {'holm': 'Holm-Bonferroni', 'bonferroni': 'Bonferroni', 'fdr_bh': 'Benjamini-Hochberg FDR'}.get(corr, corr)
            m = r.get('comparisons', len(r['results']))
            lines.append(
                f"双侧 Welch 检验（左组减右组，{m} 组两两比较，{corr_name} 校正，族错误率 α=0.05）。"
                + (
                    f" 单对 95% CI 反映单次对比精度；同时给出保守族同时置信区间（{100 * (1 - 0.05 / m):.2f}%，Bonferroni 水平）。"
                    if m > 1
                    else " 附 95% 总体均值差置信区间与标准化效应量 Hedges' g（含 95% CI）。"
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
        else:
            for z in r['results']:
                if z.get('interpretation'):
                    lines.append(f"- {z['interpretation']}")
    if r.get('sensitivity_analysis'):
        sa = r['sensitivity_analysis']
        lines.append(
            f"敏感性核验（剔除 1.5×IQR 极端值，仅作对照，主结果仍全量保留）："
            + (
                f"方向一致={sa['all_directions_consistent']}，原始显著性一致={sa['all_raw_significances_consistent']}。"
                if 'all_directions_consistent' in sa
                else f"方向一致={sa['direction_consistent']}，原始显著性一致={sa['raw_significance_consistent']}。"
            )
        )
    lines.extend(r['uncertainty'])
    return '\n\n'.join(lines) + '\n'


def _resolve_input_provenance(args, cfg):
    rules_dir = args.rules.resolve().parent
    raw_decl = [Path(p).resolve() for p in (args.original_input or [])]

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
    versions = dict(
        python=platform.python_version(),
        numpy=np.__version__,
        scipy=scipy.__version__,
        sqlite=sqlite3.sqlite_version,
    )
    r = dict(
        status='undetermined',
        case_id=None,
        results=[],
        uncertainty=[],
        versions=versions,
        reproducibility=dict(
            command=[Path(sys.executable).name, Path(__file__).name, args.data.name, args.rules.name, args.out.name],
            deterministic=True,
            seed=DEFAULT_SEED,
            versions=versions,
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
        if design in ('independent', None):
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
                plot(groups, out, cfg['unit'])
                compare(groups, cfg, r)
            elif design == 'independent':
                groups = clean(rows, cfg, r, out)
                plot(groups, out, cfg['unit'])
                compare(groups, cfg, r)
            elif design == 'correlation':
                run_correlation(rows, cfg, r, out)
            elif design == 'regression':
                run_regression(rows, cfg, r, out)
            elif design == 'contingency':
                run_contingency(rows, cfg, r, out)
            else:
                r['uncertainty'].append(f'未确认受支持的实验设计 ({design})，不执行参数推断')
                r.update(total=len(rows), included=0, excluded=len(rows), summary={}, issues=[])

        if r.get('issues'):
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
            '独立性或配对结构依赖实验设计。置信区间针对总体均值差/总体参数（非个体取值范围），'
            '统计显著性（p 值）不能证明因果关系或实际工程价值，未显著亦不能认定等效。'
        )
        (out / 'report.md').write_text(_render_report_md(r), encoding='utf8')
        json.dumps(r, allow_nan=False)
    except Exception as exc:
        keep_keys = ('case_id', 'versions', 'reproducibility', 'uncertainty', 'sql', 'schema', 'sha256', 'sql_evidence', 'provenance')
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
