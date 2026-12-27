#!/usr/bin/env python3
"""
Reusable SHA-256 provenance manifest builder and verifier for run.json.

Strictly separates three file roles with real on-disk SHA-256 computation:
  1. original_inputs : untouched raw input files (never fabricated or substituted)
  2. adapted_inputs  : preprocessed/adapted intermediate inputs derived from original_inputs
  3. artifacts       : analysis outputs generated in the run output directory

Usage:
  Build:
    python3 digest_manifest.py build --case-id my-case --status ok \
      --original /path/to/raw.csv [--adapted /path/to/adapted.csv] \
      --artifacts-dir /path/to/out --output /path/to/out/run.json

  Verify:
    python3 digest_manifest.py verify /path/to/out/run.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

HEX64_RE = re.compile(r'^[0-9a-f]{64}$')
VALID_PROFILES = ('generic', 'analyzer_run')
_ANALYZER_MARKER_FILES = (
    'analyze.py',
    'audit.json',
    'report.md',
    'rules.json',
    'clean.csv',
    'source.csv',
    'source.sqlite',
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def _unique_key(existing: Dict[str, Any], path: Path) -> str:
    base = path.name
    if base not in existing:
        return base
    idx = 2
    while f'{base}#{idx}' in existing:
        idx += 1
    return f'{base}#{idx}'


def _entry_for_file(path: Path, role: str, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    resolved = path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f'[{role}] 文件不存在或不是普通文件: {path}')
    item: Dict[str, Any] = {
        'role': role,
        'path': str(resolved),
        'sha256': sha256_file(resolved),
        'size_bytes': int(resolved.stat().st_size),
    }
    if extra:
        item.update(extra)
    return item


def _is_strict_nonneg_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def build_run_manifest(
    case_id: Optional[str],
    status: str,
    original_inputs: Sequence[Path],
    adapted_inputs: Sequence[Path] = (),
    artifacts: Sequence[Path] = (),
    out_dir: Optional[Path] = None,
    extra_meta: Optional[Dict[str, Any]] = None,
    profile: str = 'generic',
    required_artifacts: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Build a verified run.json manifest with strict role separation and contract profile."""
    if not original_inputs:
        raise ValueError('original_inputs 不能为空；禁止省略或用适配文件/产物冒充原始输入摘要')
    if profile not in VALID_PROFILES:
        raise ValueError(f'不支持的 manifest profile: {profile!r}（可选: {VALID_PROFILES}）')

    resolved_out = out_dir.resolve() if out_dir is not None else None
    orig_map: Dict[str, Any] = {}
    orig_resolved_set = set()
    for p in original_inputs:
        rp = Path(p).resolve()
        if resolved_out is not None and (resolved_out == rp.parent or resolved_out in rp.parents):
            raise ValueError(
                f'原始输入文件不能位于运行产物目录内（禁止用产物或快照冒充原始输入）: {rp}'
            )
        key = _unique_key(orig_map, rp)
        orig_map[key] = _entry_for_file(rp, 'original_input')
        orig_resolved_set.add(rp)

    adapted_map: Dict[str, Any] = {}
    adapted_resolved_set = set()
    for p in adapted_inputs:
        rp = Path(p).resolve()
        if resolved_out is not None and (resolved_out == rp.parent or resolved_out in rp.parents):
            raise ValueError(f'适配输入文件不应指向运行产物目录内部快照: {rp}')
        if rp in orig_resolved_set:
            continue
        key = _unique_key(adapted_map, rp)
        adapted_map[key] = _entry_for_file(
            rp,
            'adapted_input',
            extra={'derived_from': sorted(orig_map.keys())},
        )
        adapted_resolved_set.add(rp)

    art_map: Dict[str, Any] = {}
    for p in sorted(artifacts, key=lambda x: Path(x).name):
        rp = Path(p).resolve()
        if not rp.is_file() or rp.name == 'run.json':
            continue
        if rp in orig_resolved_set or rp in adapted_resolved_set:
            raise ValueError(f'产物路径与原始/适配输入路径冲突: {rp}')
        key = _unique_key(art_map, rp)
        art_map[key] = _entry_for_file(rp, 'artifact')

    req_set = set()
    if required_artifacts is not None:
        for name in required_artifacts:
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f'required_artifacts 含非法文件名: {name!r}')
            req_set.add(name.strip())
    if profile == 'analyzer_run':
        req_set.add('result.json')
        if status in ('ok', 'partial', 'undetermined'):
            req_set.update(('report.md', 'rules.json', 'analyze.py'))
            if 'source.csv' not in art_map and 'source.sqlite' not in art_map:
                raise ValueError('analyzer_run 契约缺少原始快照 source.csv 或 source.sqlite')
        if status in ('ok', 'partial'):
            req_set.add('audit.json')
        missing_at_build = sorted(req_set - set(art_map.keys()))
        if missing_at_build:
            raise ValueError(f'analyzer_run 缺少必填契约产物: {missing_at_build}')
    elif req_set:
        missing_at_build = sorted(req_set - set(art_map.keys()))
        if missing_at_build:
            raise ValueError(f'缺少 declared required_artifacts 产物: {missing_at_build}')

    manifest: Dict[str, Any] = {
        'schema_version': '1.1',
        'profile': profile,
        'case_id': case_id,
        'status': status,
        'is_adapted_input': bool(adapted_map),
        'required_artifacts': sorted(req_set),
        'sha256': {
            'original_inputs': orig_map,
            'adapted_inputs': adapted_map,
            'artifacts': art_map,
        },
    }
    if extra_meta:
        manifest.update(extra_meta)
    return manifest


def _resolve_verify_profile(
    data: Dict[str, Any],
    art_bucket: Dict[str, Any],
    out_dir: Path,
    requested_profile: str,
    errors: List[str],
) -> str:
    declared = data.get('profile')
    if declared is not None and declared not in VALID_PROFILES:
        errors.append(f'run.json.profile 非法: {declared!r}（可选: {VALID_PROFILES}）')
        declared = None

    has_analyzer_markers = (
        all(fn in art_bucket or (out_dir / fn).is_file() for fn in ('analyze.py', 'rules.json'))
        or any(fn in art_bucket or (out_dir / fn).is_file() for fn in ('source.csv', 'source.sqlite'))
    )

    if requested_profile == 'analyzer_run':
        return 'analyzer_run'
    if requested_profile == 'generic':
        if declared == 'analyzer_run' or has_analyzer_markers:
            errors.append('禁止将 analyzer_run 产物降级为 generic 模式校验')
            return 'analyzer_run'
        return 'generic'

    # auto mode: fail-closed whenever analyzer provenance or missing profile is detected
    if declared == 'analyzer_run' or has_analyzer_markers:
        return 'analyzer_run'
    if declared == 'generic':
        return 'generic'
    # Legacy custom manifests are generic unless analyzer provenance is present.
    return 'generic' if data.get('schema_version') == '1.0' else 'analyzer_run'


def verify_run_manifest(run_json_path: Path, profile: str = 'auto') -> Dict[str, Any]:
    """
    Independently verify a run.json manifest against actual files on disk.

    Detects:
      - Missing/invalid schema or empty original_inputs
      - Non-64-hex or fabricated SHA-256 digests
      - Missing/invalid/bool size_bytes or SHA-256 mismatch against on-disk bytes
      - Role spoofing: artifact/snapshot path placed inside original_inputs or adapted_inputs,
        or adapted_inputs missing when is_adapted_input=True,
        or identical path appearing across distinct roles
      - Missing required contract artifacts (unconditionally requires result.json plus
        report.md/rules.json/analyze.py/audit.json/source.* for analyzer_run even when
        both the manifest entry AND the on-disk file have been deleted/moved)
      - Cross-check mismatches against result.json (case_id, status, and files map)
    """
    if profile not in ('auto',) + VALID_PROFILES:
        return {'passed': False, 'errors': [f'不支持的校验 profile: {profile!r}'], 'warnings': [], 'checked_files': 0}
    errors: List[str] = []
    warnings: List[str] = []
    run_path = Path(run_json_path).resolve()
    if not run_path.is_file():
        return {'passed': False, 'errors': [f'run.json 不存在: {run_path}'], 'warnings': [], 'checked_files': 0}

    try:
        data = json.loads(run_path.read_text(encoding='utf8'))
    except Exception as exc:
        return {'passed': False, 'errors': [f'run.json 解析失败: {exc}'], 'warnings': [], 'checked_files': 0}

    if not isinstance(data, dict):
        return {'passed': False, 'errors': ['run.json 顶层必须为 JSON 对象'], 'warnings': [], 'checked_files': 0}

    sha_block = data.get('sha256')
    if not isinstance(sha_block, dict):
        return {'passed': False, 'errors': ['缺少合法的 run.json.sha256 对象'], 'warnings': [], 'checked_files': 0}

    required_buckets = ('original_inputs', 'adapted_inputs', 'artifacts')
    for b in required_buckets:
        if not isinstance(sha_block.get(b), dict):
            errors.append(f'run.json.sha256.{b} 必须为对象')

    if errors:
        return {'passed': False, 'errors': errors, 'warnings': warnings, 'checked_files': 0}

    orig_bucket = sha_block['original_inputs']
    adap_bucket = sha_block['adapted_inputs']
    art_bucket = sha_block['artifacts']
    out_dir = run_path.parent

    if not orig_bucket:
        errors.append('run.json.sha256.original_inputs 不能为空')
    if not art_bucket:
        warnings.append('run.json.sha256.artifacts 为空')

    if data.get('is_adapted_input') is True and not adap_bucket:
        errors.append('is_adapted_input=true 但 adapted_inputs 为空')
    if data.get('is_adapted_input') is False and adap_bucket:
        errors.append('is_adapted_input=false 但 adapted_inputs 非空')

    effective_profile = _resolve_verify_profile(data, art_bucket, out_dir, profile, errors)
    req_artifacts_raw = data.get('required_artifacts')
    declared_req: List[str] = []
    if req_artifacts_raw is not None:
        if not isinstance(req_artifacts_raw, list) or not all(isinstance(x, str) and x.strip() for x in req_artifacts_raw):
            errors.append('run.json.required_artifacts 必须为非空字符串数组')
        else:
            declared_req = [x.strip() for x in req_artifacts_raw]

    status_val = data.get('status')
    min_required = set(declared_req)
    if effective_profile == 'analyzer_run':
        min_required.add('result.json')
        if status_val in ('ok', 'partial', 'undetermined') or status_val is None:
            min_required.update(('report.md', 'rules.json', 'analyze.py'))
            if 'source.csv' not in art_bucket and 'source.sqlite' not in art_bucket:
                errors.append('analyzer_run 契约缺少原始快照摘要 source.csv 或 source.sqlite（不可移除）')
        if status_val in ('ok', 'partial'):
            min_required.add('audit.json')
    for req_name in sorted(min_required):
        if req_name not in art_bucket:
            errors.append(
                f'契约产物缺失: {req_name!r} 未在 run.json.sha256.artifacts 中声明（即使文件已被移走/删除亦不允许通过）'
            )

    seen_paths_by_role: Dict[str, set] = {'original_input': set(), 'adapted_input': set(), 'artifact': set()}
    checked_files = 0

    for bucket_name, expected_role in (
        ('original_inputs', 'original_input'),
        ('adapted_inputs', 'adapted_input'),
        ('artifacts', 'artifact'),
    ):
        for label, entry in sha_block[bucket_name].items():
            if not isinstance(entry, dict):
                errors.append(f'{bucket_name}.{label} 条目必须为对象')
                continue
            if entry.get('role') != expected_role:
                errors.append(f'{bucket_name}.{label} role 应为 {expected_role!r}，实际 {entry.get("role")!r}')
            rec_hash = entry.get('sha256')
            if not isinstance(rec_hash, str) or not HEX64_RE.match(rec_hash):
                errors.append(f'{bucket_name}.{label} sha256 格式无效: {rec_hash!r}')
                continue
            raw_p = entry.get('path')
            if not isinstance(raw_p, str) or not raw_p.strip():
                errors.append(f'{bucket_name}.{label} 缺少 path')
                continue
            fpath = Path(raw_p).resolve()
            if not fpath.is_file():
                errors.append(f'{bucket_name}.{label} 指向文件不存在: {fpath}')
                continue
            seen_paths_by_role[expected_role].add(fpath)

            # Anti-spoofing: original/adapted inputs must not point to generated artifacts in run.json's output dir
            if expected_role in ('original_input', 'adapted_input') and (out_dir == fpath.parent or out_dir in fpath.parents):
                errors.append(
                    f'防冒充拦截: {bucket_name}.{label} 指向产物目录内部文件 ({fpath})，禁止用产物/快照冒充输入摘要'
                )

            actual_hash = sha256_file(fpath)
            actual_size = int(fpath.stat().st_size)
            checked_files += 1
            if actual_hash != rec_hash:
                errors.append(
                    f'{bucket_name}.{label} SHA-256 不匹配: 记录={rec_hash}, 实算={actual_hash}'
                )
            rec_size = entry.get('size_bytes')
            if rec_size is None:
                if effective_profile == 'generic' and data.get('schema_version') == '1.0':
                    warnings.append(f'{bucket_name}.{label} 旧版清单未记录 size_bytes；SHA-256 已实核')
                else:
                    errors.append(f'{bucket_name}.{label} 缺少必填字段 size_bytes')
            elif not _is_strict_nonneg_int(rec_size):
                errors.append(
                    f'{bucket_name}.{label} size_bytes 必须为非负整数（禁止布尔值或字符串）: {rec_size!r}'
                )
            elif rec_size != actual_size:
                errors.append(
                    f'{bucket_name}.{label} size_bytes 不匹配: 记录={rec_size}, 实际={actual_size}'
                )

    # Cross-role path collision checks
    if seen_paths_by_role['original_input'] & seen_paths_by_role['adapted_input']:
        errors.append('防冒充拦截: 同一文件路径同时出现在 original_inputs 与 adapted_inputs')
    if seen_paths_by_role['original_input'] & seen_paths_by_role['artifact']:
        errors.append('防冒充拦截: 同一文件路径同时出现在 original_inputs 与 artifacts')
    if seen_paths_by_role['adapted_input'] & seen_paths_by_role['artifact']:
        errors.append('防冒充拦截: 同一文件路径同时出现在 adapted_inputs 与 artifacts')

    # Check if adapted_inputs hash equals original_inputs hash (suspicious spoofing or redundant copy)
    orig_hashes = {e.get('sha256') for e in orig_bucket.values() if isinstance(e, dict)}
    for label, e in adap_bucket.items():
        if isinstance(e, dict) and e.get('sha256') in orig_hashes:
            warnings.append(
                f'adapted_inputs.{label} 与某条 original_inputs 字节哈希完全相同，请确认是否真的经过适配。'
            )

    # Check result.json consistency (case_id, status, and internal files map) and prevent silent omission
    if 'result.json' in art_bucket:
        res_entry = art_bucket['result.json']
        res_p = Path(res_entry['path'])
        if res_p.is_file():
            try:
                res_obj = json.loads(res_p.read_text(encoding='utf8'))
                if res_obj.get('case_id') != data.get('case_id'):
                    errors.append(
                        f'run.json case_id ({data.get("case_id")}) 与 result.json ({res_obj.get("case_id")}) 不一致'
                    )
                if data.get('status') is not None and res_obj.get('status') != data.get('status'):
                    errors.append(
                        f'run.json status ({data.get("status")}) 与 result.json status ({res_obj.get("status")}) 不一致'
                    )
                res_files = res_obj.get('files')
                if isinstance(res_files, dict) and effective_profile == 'analyzer_run':
                    for fname, fsha in sorted(res_files.items()):
                        if fname not in art_bucket:
                            errors.append(
                                f'result.json.files 声明的产物 {fname!r} 未纳入 run.json.sha256.artifacts'
                            )
                        elif art_bucket[fname].get('sha256') != fsha:
                            errors.append(
                                f'产物 {fname!r} 在 result.json.files 与 run.json 中的 SHA-256 不一致'
                            )
            except Exception as exc:
                errors.append(f'校验关联 result.json 失败: {exc}')
    elif effective_profile != 'analyzer_run' and (out_dir / 'result.json').is_file():
        errors.append('result.json 存在于产物目录但未纳入 run.json.sha256.artifacts')

    return {
        'passed': len(errors) == 0,
        'profile': effective_profile,
        'run_json': str(run_path),
        'case_id': data.get('case_id'),
        'status': data.get('status'),
        'is_adapted_input': data.get('is_adapted_input'),
        'required_artifacts': sorted(min_required),
        'counts': {
            'original_inputs': len(orig_bucket),
            'adapted_inputs': len(adap_bucket),
            'artifacts': len(art_bucket),
        },
        'checked_files': checked_files,
        'errors': errors,
        'warnings': warnings,
    }


def _collect_artifacts_dir(artifacts_dir: Path) -> List[Path]:
    return [p for p in sorted(artifacts_dir.iterdir()) if p.is_file() and p.name != 'run.json']


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description='Build or verify run.json SHA-256 provenance manifest.')
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_build = sub.add_parser('build', help='Compute real SHA-256 digests and write run.json')
    p_build.add_argument('--case-id', required=True)
    p_build.add_argument('--status', default='ok')
    p_build.add_argument('--original', action='append', required=True, type=Path, help='Original raw input file (repeatable)')
    p_build.add_argument('--adapted', action='append', default=[], type=Path, help='Adapted input file (repeatable)')
    p_build.add_argument('--artifacts-dir', type=Path, help='Directory of output artifacts')
    p_build.add_argument('--artifact', action='append', default=[], type=Path, help='Individual artifact file (repeatable)')
    p_build.add_argument('--output', required=True, type=Path, help='Destination run.json path')
    p_build.add_argument('--profile', choices=VALID_PROFILES, default='generic', help='Manifest contract profile')
    p_build.add_argument('--require-artifact', action='append', default=[], help='Required artifact basename (repeatable)')

    p_verify = sub.add_parser('verify', help='Verify run.json digests and role separation against disk')
    p_verify.add_argument('run_json', type=Path)
    p_verify.add_argument('--profile', choices=('auto',) + VALID_PROFILES, default='auto', help='Verification profile')

    args = parser.parse_args(argv)
    if args.cmd == 'build':
        arts: List[Path] = list(args.artifact)
        out_dir = args.artifacts_dir or args.output.parent
        if args.artifacts_dir:
            arts.extend(_collect_artifacts_dir(args.artifacts_dir))
        manifest = build_run_manifest(
            case_id=args.case_id,
            status=args.status,
            original_inputs=args.original,
            adapted_inputs=args.adapted,
            artifacts=arts,
            out_dir=out_dir,
            profile=args.profile,
            required_artifacts=args.require_artifact or None,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(manifest, ensure_ascii=False, allow_nan=False, indent=2) + '\n', encoding='utf8')
        print(f'WROTE {args.output}')
        return 0

    report = verify_run_manifest(args.run_json, profile=args.profile)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['passed'] else 2


if __name__ == '__main__':
    sys.exit(main())
