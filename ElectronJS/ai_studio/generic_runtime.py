"""Isolated replay through the unchanged EasySpider source executor."""
from __future__ import annotations

import argparse
import copy
import csv
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import uuid

from generic_workflow import (
    compile_generic_workflow,
    validate_generic_task,
    _add_bridge,
    _custom_params,
    _node,
)
from project_paths import EASYSPIDER_ROOT, CHROME_DIR, ROOT as BASE, EXECUTE_DIR, LEGACY, native_executor

EXECUTOR_SCRIPT = EXECUTE_DIR / 'easyspider_executestage.py'


def _executor_command() -> tuple[list[str], Path]:
    """Use the packaged native executor, with source execution for development."""
    native = native_executor()
    if native:
        return [str(native)], native
    if EXECUTOR_SCRIPT.is_file():
        return [sys.executable, '-u', '-X', 'utf8', str(EXECUTOR_SCRIPT)], EXECUTOR_SCRIPT
    raise FileNotFoundError(
        'EasySpider execution stage is missing. Set EASYSPIDER_EXECUTOR or provide '
        'ExecuteStage/easyspider_executestage.py.'
    )


def _normalize_excel_cell(value):
    """Convert Excel date/datetime/time cells into JSON-safe strings while keeping blanks and primitives."""
    if isinstance(value, datetime.datetime):
        if value.hour == 0 and value.minute == 0 and value.second == 0 and value.microsecond == 0:
            return value.strftime('%Y-%m-%d')
        return value.strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(value, datetime.date):
        return value.strftime('%Y-%m-%d')
    if isinstance(value, datetime.time):
        return value.strftime('%H:%M:%S')
    return value


def _cell_has_content(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return True


def resolve_input_path(raw_path: str, *, allow_external_paths: bool = False) -> Path:
    """Use the desktop input directory first, with read access to earlier workbooks."""
    cleaned = str(raw_path or '').strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {'"', "'"}:
        cleaned = cleaned[1:-1].strip()
    if not cleaned:
        raise ValueError('Input filename/path cannot be empty')
    root = (BASE / 'inputs').resolve()
    candidate = Path(cleaned)
    for folder in (root, (LEGACY / 'inputs').resolve()):
        path = (folder / candidate).resolve()
        if path.is_relative_to(folder) and path.is_file():
            return path
    if not allow_external_paths:
        raise ValueError('表格文件不存在，请在工作台重新上传 ' + str(raw_path))
    search_list = [candidate] if candidate.is_absolute() else [
        BASE.parent.parent / candidate,
        Path.cwd() / candidate,
        EASYSPIDER_ROOT / candidate,
        BASE / candidate,
    ]
    for item in search_list:
        try:
            resolved = item.resolve()
        except OSError:
            continue
        if resolved.is_file():
            return resolved
    raise ValueError(
        'Cannot find input Excel/CSV file: ' + str(raw_path)
        + ' (checked Studio inputs and EasySpider folders)'
    )


def read_input_file(path: Path) -> list[dict]:
    """Read and clean a single XLSX/CSV file into row dicts (skips banners, headers, empty cols)."""
    if path.suffix.lower() == '.xlsx':
        from openpyxl import load_workbook
        book = load_workbook(path, read_only=True, data_only=True)
        try:
            values = list(book.active.values)
        finally:
            book.close()
    elif path.suffix.lower() == '.csv':
        with path.open(encoding='utf-8-sig', newline='') as stream:
            values = list(csv.reader(stream))
    else:
        raise ValueError('Input supports XLSX or CSV: ' + str(path))
    non_empty_rows = [
        [_normalize_excel_cell(c) for c in row]
        for row in values
        if any(_cell_has_content(c) for c in row)
    ]
    if not non_empty_rows:
        raise ValueError('Input file has no header or data rows: ' + str(path))
    header_idx = 0
    if len(non_empty_rows) >= 2:
        first_nonempty = sum(1 for c in non_empty_rows[0] if _cell_has_content(c))
        second_nonempty = sum(1 for c in non_empty_rows[1] if _cell_has_content(c))
        if first_nonempty == 1 and second_nonempty >= 2:
            header_idx = 1
    raw_header = list(non_empty_rows[header_idx])
    data_rows = non_empty_rows[header_idx + 1:]
    max_cols = max([len(raw_header)] + [len(r) for r in data_rows])
    padded_header = raw_header + [None] * (max_cols - len(raw_header))
    padded_data = [r + [None] * (max_cols - len(r)) for r in data_rows]

    kept_indices = []
    headers = []
    used_names = set()
    for col_idx in range(max_cols):
        raw_h = padded_header[col_idx]
        h_text = str(raw_h).strip() if _cell_has_content(raw_h) else ''
        col_has_data = any(_cell_has_content(r[col_idx]) for r in padded_data)
        if not h_text and not col_has_data:
            continue
        base_name = h_text or f'_col_{col_idx + 1}'
        final_name = base_name
        suffix = 2
        while final_name in used_names:
            final_name = f'{base_name}_{suffix}'
            suffix += 1
        used_names.add(final_name)
        kept_indices.append(col_idx)
        headers.append(final_name)
    if not headers:
        raise ValueError('Input header must contain at least one usable column: ' + str(path))
    return [
        {headers[k]: row[col_idx] for k, col_idx in enumerate(kept_indices)}
        for row in padded_data
        if any(_cell_has_content(row[col_idx]) for col_idx in kept_indices)
    ]


def read_inputs(sources, *, allow_external_paths: bool = False):
    """Load named local XLSX/CSV inputs as rows, preserving blanks and text IDs.

    Tolerates real-world spreadsheets cleanly:
    - Always treats the header row as column keys (never emitted as a data row) and skips empty rows.
    - Automatically skips a merged single-cell banner/title row above a multi-column header row.
    - Drops completely empty separator/trailing columns; assigns safe fallback names for blank
      or duplicated headers on unused columns instead of rejecting the whole file.
    - Normalizes Excel date/datetime/time cells to JSON-safe strings.
    """
    result = {}
    for name, filename in (sources or {}).items():
        path = resolve_input_path(filename, allow_external_paths=allow_external_paths)
        result[name] = read_input_file(path)
    return result


def _ensure_custom_slot(task, title):
    if title not in {f['name'] for f in task['outputParameters']}:
        task['outputParameters'].append({
            'id': len(task['outputParameters']),
            'name': title,
            'desc': '',
            'type': 'text',
            'recordASField': 0,
            'exampleValue': '',
        })


def _enclosing_xpath_loop_id(graph, node_id):
    cur = graph[node_id].get('parentId', 0)
    while cur:
        node = graph[cur]
        if node.get('option') == 8 and node.get('parameters', {}).get('loopType') == 1:
            return str(cur)
        cur = node.get('parentId', 0)
    return None


def _runtime_task(task, inputs, *, diagnostic=False):
    """Inject current local input data after every navigation (if not already compiled in), plus optional diagnostic probes."""
    task = copy.deepcopy(task)
    has_compiled_loader = any(
        n.get('option') == 5 and (n.get('parameters', {}).get('v2Action') or {}).get('op') == 'load_inputs'
        for n in task.get('graph', [])
    )
    payload = json.dumps(inputs, ensure_ascii=False)
    for parent in list(task['graph']):
        new_sequence = []
        for child_id in list(parent['sequence']):
            child = task['graph'][child_id]
            if diagnostic:
                opt = child.get('option')
                params = child.get('parameters', {})
                step_id = child.get('v2StepId')
                probe_target = None
                probe_xpath = ''
                if opt == 8 and params.get('loopType') == 1 and params.get('xpath'):
                    probe_target = 'loop'
                    probe_xpath = params['xpath']
                elif opt == 2 and params.get('xpath'):
                    probe_target = 'click'
                    probe_xpath = params['xpath']
                elif opt == 4 and params.get('xpath'):
                    probe_target = 'input'
                    probe_xpath = params['xpath']
                elif opt == 6 and params.get('xpath'):
                    probe_target = 'select'
                    probe_xpath = params['xpath']
                elif opt == 7 and params.get('xpath'):
                    probe_target = 'hover'
                    probe_xpath = params['xpath']
                if probe_target:
                    relative = opt in (2, 7) and params.get("useLoop")
                    scope_id = _enclosing_xpath_loop_id(task['graph'], child_id) if relative or probe_xpath.startswith('.') else None
                    probe_title = f'__probe_{step_id or child_id}_{len(task["graph"])}'
                    probe_action = {
                        'op': 'step_probe',
                        'step_id': step_id,
                        'target_op': probe_target,
                        'xpath': probe_xpath,
                        'scope_id': scope_id,
                        'fallback_xpaths': params.get('fallbackXPaths', []),
                    }
                    if 'framePath' in params:
                        from browser_backend import normalize_path
                        probe_action['frame_path'] = normalize_path(params['framePath'])
                    elif params.get('iframe'):
                        probe_action['legacy_iframe'] = True
                    probe_idx = _add_bridge(task['graph'], probe_action, parent['index'], probe_title, step_id=step_id)
                    # _add_bridge appends probe_idx to parent['sequence']; place it strictly before child_id.
                    new_sequence.append(probe_idx)
                    _ensure_custom_slot(task, probe_title)
            new_sequence.append(child_id)
            if child['option'] == 1 and not has_compiled_loader:
                script = 'window.rpa=window.rpa||{};window.rpa.inputs='+payload+';'
                title = '__rpa_input_' + str(child_id)
                injected = _node(task['graph'],5,title,_custom_params(script,title=title),parent['index'])
                new_sequence.append(injected)
                _ensure_custom_slot(task, title)
        parent['sequence'] = new_sequence
    if diagnostic:
        snap_title = f'__last_snapshot_{len(task["graph"])}'
        _add_bridge(task['graph'], {'op': 'page_snapshot'}, 0, snap_title)
        _ensure_custom_slot(task, snap_title)
    # _node appends children at the end. Native executor follows sequence, not index order.
    validate_generic_task(task)
    return task


def _parse_executor_log_trace(text: str) -> list[dict]:
    """Extract executed and failed [step_id] markers from native EasySpider executor.log."""
    entries: list[dict] = []
    exec_re = re.compile(r'Execute node:\s*(?:\[(?P<sid>[^\]]+)\]\s*)?(?P<title>.+)$')
    err_re = re.compile(r'Error executing node <(?:\[(?P<sid>[^\]]+)\]\s*)?(?P<title>[^>]+)>,.*?error is:\s*(?P<err>.+)$')
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_err = err_re.search(line)
        if m_err:
            entries.append({
                'kind': 'error',
                'step_id': m_err.group('sid'),
                'title': m_err.group('title').strip(),
                'error': m_err.group('err').strip(),
            })
            continue
        m_exec = exec_re.search(line)
        if m_exec:
            title = m_exec.group('title').strip()
            if title.startswith('__'):
                continue
            entries.append({
                'kind': 'execute',
                'step_id': m_exec.group('sid'),
                'title': title,
            })
    return entries


def run_task(task, *, output_dir=None, headless=True, timeout=180, profile=None, diagnostic=False):
    """Replay a generic native task; return real output and a diagnostic manifest."""
    validate_generic_task(task)
    root = BASE / 'executor_sandbox'
    root.mkdir(parents=True, exist_ok=True)
    output_dir = Path(output_dir or root / (str(time.time_ns())+'-'+uuid.uuid4().hex)).resolve()
    if not output_dir.is_relative_to(root.resolve()):
        raise ValueError('Replay output must remain inside ai_studio/executor_sandbox')
    output_dir.mkdir(parents=True, exist_ok=False)
    inputs = read_inputs(task.get('v2Workflow',{}).get('inputs',{}))
    task = _runtime_task(task, inputs, diagnostic=diagnostic)
    task.update({'id':1,'saveName':'result','recordLog':True,'dataWriteMode':3,'startFromExit':0})
    instances = output_dir / 'execution_instances'
    instances.mkdir()
    (instances/'1.json').write_text(json.dumps(task,ensure_ascii=False,indent=2),encoding='utf-8')
    (output_dir/'config.json').write_text(json.dumps({
        'webserver_address':'http://127.0.0.1','webserver_port':8074,
        'user_data_folder':'./user_data','absolute_user_data_folder':str(output_dir/'profile'),
        'debug':False,'mysql_config_path':'./mysql_config.json'}),encoding='utf-8')
    executor_command, executor_path = _executor_command()
    command=executor_command + ['--ids','[1]',
        '--read_type','local','--headless','1' if headless else '0','--keyboard','0',
        '--user_data','1' if profile else '0']
    if profile:
        command += ['--user_folder',str(profile)]
    env={**os.environ,'PYTHONIOENCODING':'utf-8','PYTHONDONTWRITEBYTECODE':'1',
        'AI_RPA_V2_SANDBOX':'1',
        'EASYSPIDER_DATA_DIR':str(output_dir),'EASYSPIDER_STUDIO_DATA':str(BASE),
        'EASYSPIDER_CHROME_BINARY':os.environ.get('AI_RPA_CHROME_BINARY',
            str(CHROME_DIR / ('chrome.exe' if os.name == 'nt' else 'chrome')))}
    if executor_path == EXECUTOR_SCRIPT:
        env['PYTHONPATH'] = str(Path(__file__).resolve().parent) + os.pathsep + os.environ.get('PYTHONPATH','')
    before=hashlib.sha256(executor_path.read_bytes()).hexdigest()
    timed_out = False
    with (output_dir/'executor.log').open('wb') as log:
        # In desktop mode the parent watcher owns stdin. Inheriting its pending
        # pipe read can block Python startup on Windows, before the first log line.
        process = subprocess.Popen(
            command, cwd=output_dir, env=env, stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            if os.name == 'nt':
                subprocess.run(['taskkill','/PID',str(process.pid),'/T','/F'],
                               stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            if process.poll() is None: process.kill()
            process.wait()
    text=(output_dir/'executor.log').read_text(encoding='utf-8',errors='replace')
    errors=[line for line in text.splitlines() if any(token in line for token in
        ('V2_ACTION_ERROR:', 'Error executing', 'JavaScript execution failed',
         'Cannot find input box', 'Failed to change drop-down box option',
         'Cannot find drop-down box element', 'Traceback (most recent call last)',
         'RPA loop limit exceeded'))]
    events=[]
    if (output_dir/'v2_events.jsonl').exists():
        events=[json.loads(line) for line in (output_dir/'v2_events.jsonl').read_text(encoding='utf-8').splitlines()]
    errors += [e['error'] for e in events if not e['ok']]
    if timed_out: errors.append('Native execution timed out')
    rows=[]
    output = output_dir/'Data'/'Task_1'/('result.'+task['outputFormat'])
    if output.exists():
        if task['outputFormat'] in ('csv','txt'):
            with output.open(encoding='utf-8-sig',newline='') as stream:
                rows=list(csv.DictReader(stream))
        elif task['outputFormat'] == 'json':
            rows=json.loads(output.read_text(encoding='utf-8-sig'))
        else:
            from openpyxl import load_workbook
            book=load_workbook(output,read_only=True,data_only=True)
            try:
                values=list(book.active.values)
                if values: rows=[dict(zip(values[0],row)) for row in values[1:]]
            finally: book.close()
        rows=[{k:'' if v is None else str(v) for k,v in row.items()} for row in rows]
    failure_snapshot = None
    if (output_dir/'failure_snapshot.json').exists():
        failure_snapshot = json.loads((output_dir/'failure_snapshot.json').read_text(encoding='utf-8'))
    last_snapshot = None
    if (output_dir/'last_snapshot.json').exists():
        last_snapshot = json.loads((output_dir/'last_snapshot.json').read_text(encoding='utf-8'))
    log_trace = _parse_executor_log_trace(text)
    executor_started = 'Browser backend: Playwright' in text
    manifest={'ok':process.returncode==0 and not errors and executor_started,
        'executor_started':executor_started, 'timeout_seconds':timeout,
        'returncode':process.returncode,'errors':errors,'rows':rows,'events':events,
        'log_trace':log_trace,
        'failure_snapshot_path':str(output_dir/'failure_snapshot.json') if failure_snapshot else None,
        'last_snapshot_path':str(output_dir/'last_snapshot.json') if last_snapshot else None,
        'failure_snapshot':failure_snapshot,'last_snapshot':last_snapshot,
        'output_dir':str(output_dir),'executor_sha256':before,
        'executor_unchanged':before==hashlib.sha256(executor_path.read_bytes()).hexdigest(),
        'output_file':str(output) if output.exists() else None,'timed_out':timed_out}
    if not manifest['executor_unchanged']:
        manifest['ok']=False
        manifest['errors'].append('Shared executor changed during replay')
    manifest_disk = {k: v for k, v in manifest.items() if k not in {'failure_snapshot', 'last_snapshot'}}
    (output_dir/'execution.json').write_text(json.dumps(manifest_disk,ensure_ascii=False,indent=2),encoding='utf-8')
    return manifest


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('file', help='Structured workflow or compiled native task JSON')
    parser.add_argument('--visible', action='store_true')
    parser.add_argument('--timeout', type=int, default=180)
    parser.add_argument('--profile', help='Optional browser profile directory')
    parser.add_argument('--diagnostic', action='store_true',
                        help='Inject temporary diagnostic probes and capture live failure/last DOM snapshots')
    parser.add_argument('--repair', action='store_true',
                        help='Run diagnosis-driven local workflow repair automatically if replay fails')
    parser.add_argument('--repair-mode', default='',
                        help='Repair mode override: off, hybrid, adaptive, full, single_patch, no_snapshot, baseline_rewrite')
    parser.add_argument('--repair-rounds', type=int, default=0,
                        help='Max repair rounds override (1-5)')
    parser.add_argument('--repair-timeout', type=int, help='Total hybrid repair budget in seconds (60-3600)')
    parser.add_argument('--min-rows', type=int, default=-1,
                        help='Minimum rows required for extraction workflows (default: 1 if fields exist else 0)')
    parser.add_argument('--save-repaired', default='',
                        help='Optional output path to save the repaired native task JSON')
    args = parser.parse_args()
    if args.repair_timeout is not None and not 60 <= args.repair_timeout <= 3600:
        parser.error("--repair-timeout must be between 60 and 3600")
    data = json.loads(Path(args.file).read_text(encoding='utf-8'))
    task = data if data.get('taskMode') == 'generic' else compile_generic_workflow(data)
    use_diag = bool(args.diagnostic or args.repair)
    result = run_task(
        task,
        headless=not args.visible,
        timeout=args.timeout,
        profile=args.profile,
        diagnostic=use_diag,
    )
    if args.repair:
        from settings import repair_max_rounds, repair_mode, resolve_model_config
        from workflow_repair import evaluate_replay_success, public_repair_summary, run_configured_repair

        fields = [f['name'] for f in task.get('outputParameters', []) if f.get('recordASField', 1)]
        min_rows = args.min_rows if args.min_rows >= 0 else (1 if fields else 0)
        verdict = evaluate_replay_success(task, result, expected_fields=fields, min_rows=min_rows)
        if not verdict['passed']:
            mode = args.repair_mode or repair_mode()
            rounds = args.repair_rounds or repair_max_rounds()
            provider, key, model = resolve_model_config({})
            report = run_configured_repair(
                task,
                result,
                mode=mode,
                provider=provider,
                api_key=key,
                model=model,
                expected_fields=fields,
                min_rows=min_rows,
                max_rounds=rounds,
                headless=not args.visible,
                timeout=args.repair_timeout if mode == 'hybrid' else args.timeout,
                profile=args.profile,
            )
            if report.get('repaired') and args.save_repaired:
                Path(args.save_repaired).write_text(
                    json.dumps(report['repaired_task'], ensure_ascii=False, indent=2),
                    encoding='utf-8',
                )
            final_manifest = report.get('final_manifest') or result
            output_obj = {
                'execution': {k: v for k, v in final_manifest.items() if k not in {'failure_snapshot', 'last_snapshot'}},
                'repair': public_repair_summary(report),
            }
            print(json.dumps(output_obj, ensure_ascii=False, indent=2))
            raise SystemExit(0 if report.get('repaired') else 1)

    printable = {k: v for k, v in result.items() if k not in {'failure_snapshot', 'last_snapshot'}}
    print(json.dumps(printable, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result['ok'] else 1)


if __name__=='__main__':
    main()
