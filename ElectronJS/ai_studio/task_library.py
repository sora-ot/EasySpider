"""Read local EasySpider tasks and publish immutable, numbered task copies."""
from __future__ import annotations

import copy
import json
import os
import tempfile
from urllib.parse import urlsplit

from generic_workflow import compile_generic_workflow, validate_generic_task, NATIVE_OPTIONS, FIELD_CONTENT
from project_paths import ELECTRON_ROOT

TASKS = ELECTRON_ROOT / 'tasks'


def read_task(number):
    if type(number) is not int or number < 0:
        raise ValueError('请选择有效的任务编号')
    path = TASKS / f'{number}.json'
    if not path.is_file() or path.is_symlink():
        raise ValueError('未找到任务，请刷新列表')
    task = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(task, dict) or task.get('id') != number or not task.get('graph'):
        raise ValueError('任务已删除或内容不完整')
    return task


def library():
    items = []
    for path in TASKS.glob('*.json'):
        if not path.stem.isdecimal():
            continue
        try:
            task = read_task(int(path.stem))
            url = str(task.get('links') or task.get('url') or '').split('\n')[0]
            issue = ''
            try:
                convert(task)
            except ValueError as exc:
                issue = str(exc)
            except (KeyError, AttributeError, IndexError, TypeError, RecursionError, OverflowError):
                issue = '流程结构不完整，请在原设计器中检查任务'
            items.append(dict(id=task['id'], name=str(task.get('name') or '未命名流程'),
                              host=urlsplit(url).hostname or '', ai=bool(task.get('v2Workflow')),
                              issue=issue, modified=path.stat().st_mtime))
        except (OSError, ValueError, TypeError):
            continue
    return sorted(items, key=lambda it: it['modified'], reverse=True)


def native_spec(task):
    """Traverse sequence edges, including loops and branches, ignoring detached nodes."""
    from browser_backend import normalize_path
    graph = task['graph']
    if not isinstance(graph, list) or graph[0].get('option') != 0:
        raise ValueError('缺少 EasySpider 根节点')
    links = str(task.get('links') or task.get('url') or '').strip().splitlines()
    if len(links) > 1:
        raise ValueError('多起始网址任务需要在原设计器中编辑')
    start = links[0] if links else ''
    visited = {0}

    def read(index):
        if type(index) is not int or index in visited or not 0 < index < len(graph):
            raise ValueError('任务图存在重复节点或无效连线')
        visited.add(index)
        node = graph[index]
        p = node.get('parameters') or {}
        if p.get('beforeJS') or p.get('afterJS'):
            raise ValueError(f'节点 {index} 包含附加脚本，不能自动转换')
        return int(node['option']), p, node.get('sequence') or []

    def sequence(children, scoped=False):
        nonlocal start
        result = []
        for idx in children:
            op, p, nested = read(idx)
            def unsupported(what):
                raise ValueError(f'节点 {idx} 的{what}暂不支持导入，请用原设计器保留其行为')
            if nested and op not in (8, 9):
                unsupported('子节点')
            step = {'step_id': f'n{idx}', 'wait':float(p.get('wait') or 0)}
            step['native_options'] = {key:p[key] for key in NATIVE_OPTIONS if key in p}
            if 'framePath' in p:
                step['frame_path'] = normalize_path(p['framePath'])
            path = str(p.get('xpath') or '')
            if p.get("fallbackXPaths"):
                relative_target = op in (2, 7) and p.get("useLoop")
                step["fallback_xpaths"] = [("." + xp if relative_target and not xp.startswith(".") else xp)
                                           for xp in p["fallbackXPaths"]]
            if op == 1:
                if p.get('useLoop') or p.get('cookies'):
                    unsupported('动态导航或附加设置')
                url = str(p.get('links') or p.get('url') or start).strip()
                if not start:
                    start = url
                if '\n' in url:
                    unsupported('多网址')
                step.update(op='open', url=url, max_wait=int(p.get('maxWaitTime') or 15))
            elif op in (2, 4, 6, 7):
                if p.get('useLoop') and not scoped:
                    unsupported('循环参数')
                if p.get('useLoop') and op in (2, 7):
                    path = path if path.startswith('.') else '.' + path
                step.update(op={2:'click',4:'input',6:'select',7:'hover'}[op], xpath=path)
                if op in (4, 6):
                    step.update(index=int(p.get('index') or 0))
                if op == 2:
                    step.update(new_tab=bool(p.get('newTab')), click_way=int(p.get('clickWay') or 0),
                                max_wait=int(p.get('maxWaitTime') or 15))
                if op == 4:
                    step.update(value=str(p.get('value', '')))
                if op == 6:
                    step.update(option_mode=int(p.get('optionMode',3)),value=str(p.get('optionValue','')))
            elif op == 3:
                fields = []
                for col in p.get('params',[]):
                    attr = {0:'text',1:'text',2:'href',3:'value',4:'src'}.get(int(col.get('nodeType',0)))
                    content = int(col.get('contentType',0))
                    if (not attr or content not in FIELD_CONTENT or col.get('beforeJS') not in (None, '', 'return true;')
                            or col.get('afterJS')
                            or (col.get('JS') and content not in (9, 14, 15))):
                        unsupported('特殊提取规则')
                    xp = col.get('relativeXPath') or ('//body' if content in (5,6,15) else '')
                    relative = bool(col.get('relative'))
                    if relative and not scoped:
                        unsupported('相对提取作用域')
                    if relative and not xp.startswith('.'):
                        xp = '.' + xp
                    fields.append(dict(name=col['name'], xpath=xp, attribute=attr, relative=relative,
                                       default=str(col.get('default','')), record=bool(col.get('recordASField',1)),
                                       iframe=bool(col.get('iframe')), split_line=bool(col.get('splitLine')),
                                       native_content=content, native_attribute=attr, native_js=col.get('JS',''),
                                       download_pic=bool(col.get('downloadPic'))))
                    if 'framePath' in col:
                        fields[-1]['frame_path'] = normalize_path(col['framePath'])
                    if col.get("fallbackXPaths"):
                        fields[-1]["fallback_xpaths"] = [("." + path if relative and not path.startswith(".") else path)
                                                         for path in col["fallbackXPaths"]]
                step.update(op='extract', fields=fields, clear=bool(p.get('clear')),
                            new_line=bool(p.get('newLine',1)))
            elif op == 5:
                mode = int(p.get('codeMode',0))
                if mode in (0,2):
                    step.update(op='script',code_mode='element_js' if mode else 'js',code=p['code'],
                                title=graph[idx]['title'],record=bool(p.get('recordASField')),
                                new_line=bool(p.get('newLine')),iframe=bool(p.get('iframe')))
                elif mode in (3,4,8,10,11):
                    step.update(op={3:'break',4:'continue',8:'refresh',10:'clear',11:'emit'}[mode])
                else:
                    unsupported('自定义操作')
            elif op == 8:
                mode = int(p.get('loopType',0))
                if int(p.get('breakMode') or 0) or p.get('breakCode'):
                    unsupported('循环中止条件')
                step.update(op='loop',exit_count=int(p.get('exitCount') or 0),skip_count=int(p.get('skipCount') or 0))
                if mode == 1:
                    step.update(kind='xpath',xpath=path)
                elif mode == 2:
                    step.update(kind='fixed_elements',paths=p['pathList'].splitlines())
                    if p.get("pathListFallbackXPaths"):
                        step["path_fallback_xpaths"] = p["pathListFallbackXPaths"]
                elif mode in (3,4):
                    step.update(kind='text' if mode==3 else 'url',values=p['textList'].splitlines())
                elif mode == 0 and path in ('','//body') and step['exit_count']:
                    step.update(kind='count',count=step['exit_count'])
                elif mode == 0 and path:
                    step.update(kind='single', xpath=path, exit_element=p.get('exitElement') or '//body')
                    if p.get("exitElementFallbackXPaths"):
                        step["exit_fallback_xpaths"] = p["exitElementFallbackXPaths"]
                else:
                    unsupported('循环类型')
                step['steps'] = sequence(nested, True)
            elif op == 9:
                branches = []
                for child in nested:
                    option, bp, sub = read(child)
                    kind = int(bp.get('class',0))
                    if (bp.get('iframe') and 'framePath' not in bp) or bp.get('waitElement') or option != 10 or kind not in (0,1,2,4,5):
                        unsupported('分支条件')
                    branch = dict(type={0:'default',1:'text',2:'element',4:'element',5:'js'}[kind],
                                  steps=sequence(sub,scoped))
                    if 'framePath' in bp:
                        branch['frame_path'] = normalize_path(bp['framePath'])
                    if kind == 5:
                        branch['code'] = bp['code']
                    elif kind:
                        branch['xpath' if kind in (2,4) else 'value'] = bp['value']
                    if kind == 4:
                        branch['relative'] = True
                    if kind in (2,4) and bp.get("fallbackXPaths"):
                        branch["fallback_xpaths"] = bp["fallbackXPaths"]
                    branches.append(branch)
                step.update(op='condition',branches=branches)
            else:
                unsupported('操作类型')
            result.append(step)
        return result

    steps = sequence(graph[0]['sequence'])
    if not steps:
        raise ValueError('此任务没有可用的执行步骤')
    return dict(task_name=task['name'],start_url=start,steps=steps,
                output_format=task.get('outputFormat') or 'csv',deduplicate=bool(task.get('removeDuplicate')))


def import_task(number):
    return convert(read_task(number))


def convert(original):
    # Recompile trusted operations. Never carry over legacy host code or paths
    # to the archived prototype's native_actions.py.
    spec = copy.deepcopy(original.get('v2Workflow')) or native_spec(original)
    spec['task_name'] = original.get('name') or spec.get('task_name','未命名流程')
    # Earlier compilers used the default text mode even for "by=value".
    # Keep the actual selector used by the existing executable task.
    if original.get('v2Workflow'):
        modes = {node.get("v2StepId"): int(node["parameters"]["optionMode"])
                 for node in original["graph"] if node.get("option") == 6 and node.get('v2StepId')}
        def restore_selects(steps):
            for step in steps:
                if step.get("op") == 'select' and step.get('step_id') in modes:
                    step.pop('by', None)
                    step['option_mode'] = modes[step['step_id']]
                restore_selects(step.get("steps", []))
                for branch in step.get("branches", []):
                    restore_selects(branch.get("steps", []))
        restore_selects(spec.get('steps', []))
    task = compile_generic_workflow(spec)
    if original.get('v2Workflow'):
        # A native edit can leave stale workflow metadata. Never silently
        # replace a newer graph with an older model definition.
        def comparable(nodes):
            graph = copy.deepcopy(nodes)
            for n in graph:
                # The explanation is display metadata. Older tasks and tasks
                # compiled before this field was introduced must remain
                # comparable to their embedded workflow definition.
                n.pop('description', None)
                p = n.get('parameters', {})
                if p.get('v2Action') and p.get('codeMode') == 5:
                    p.pop('code', None)  # The install path changes on migration.
                if 'optionMode' in p:
                    p['optionMode'] = int(p['optionMode'])
            return graph
        if comparable(original['graph']) != comparable(task['graph']):
            raise ValueError('任务节点与内嵌的 AI 流程版本不一致，请用原设计器检查')
    if not task['v2Workflow']['steps']:
        raise ValueError('此任务没有可用步骤')
    return task, bool(original.get('v2Workflow'))


def publish(task, profile=''):
    validate_generic_task(task)
    data = copy.deepcopy(task)
    if profile:
        data['studioProfile'] = profile
    TASKS.mkdir(exist_ok=True,parents=True)
    number = 1 + max((int(f.stem) for f in TASKS.glob('*.json') if f.stem.isdecimal()), default=-1)
    # Publish only complete JSON files. Link creation fails if another writer
    # has already taken this ID. Keep temporary files outside the task list.
    with tempfile.NamedTemporaryFile(dir=TASKS.parent, delete=False) as temp:
        name = temp.name
    try:
        while True:
            data['id'] = number
            with open(name,'w',encoding='utf-8') as out:
                json.dump(data,out,ensure_ascii=False)
            try:
                os.link(name,TASKS / f'{number}.json')
                return number
            except FileExistsError:
                number += 1
    finally:
        os.unlink(name)
