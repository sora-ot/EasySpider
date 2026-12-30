"""Opt-in, metered tests on public demo sites. No real profile, external form submit or task sync."""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "ElectronJS" / "ai_studio"))
WEB = "https://www.selenium.dev/selenium/web/"
QUOTES = "https://quotes.toscrape.com/"
TASKS = {
    "frame_read": (WEB+"iframes.html", "在页面内的 iframe 里找到含 One、Two 的单选下拉框，按网页顺序读取它的全部选项，逐项输出选项的显示文字和内部 value，每个选项一行。列名：选项、值。只读。"),
    "frame_fill": (WEB+"iframes.html", "保持外层页面不变，在 iframe 内将电子邮箱输入框填写为 test42@example.org，年龄设为 27，把含 One、Two 的单选下拉框选为 Two，勾选初始未勾选的可用复选框 checky。操作后从页面实际控件读回这四个值，只输出一行，选项用显示文本，勾选状态用 true 或 false。列名：邮箱、年龄、选项、已勾选。"),
    "nested": (WEB+"frameset.html", "在 frameset 中找到编号 sixth 的 frame，再进入其中的 iframe。在这层内嵌表单把年龄填写为 31。输出一行，包含 sixth 中的主标题、内层实际年龄、同级 name 为 third 的另一个 frame 里年龄是否仍为空（用 true 或 false）。列名：外层标题、内层年龄、旁支为空。"),
    "shadow": (WEB+"shadowRootPage.html", "在普通文本框里填入 Shadow-Test-42，然后在自定义组件的开放 Shadow DOM 中找到复选框，初始时若未选中就点击选中。读回文本框实际值和复选框状态，状态用 true 或 false。只输出一行。列名：文本、已勾选。"),
    "quotes": (QUOTES+"js/", "这是动态渲染的名言列表。依次处理第一页和点击 Next 后的第二页。每页仅采集前 3 条，每条一行，共 6 行。列名：名言、作者、标签数。保留原文两侧引号，作者只取人名，标签数按每条实际标签个数计算。"),
    "todos": ("https://todomvc.com/examples/react/dist/", "在这个本地待办演示页，按顺序添加三项 Alpha-17、Beta-28、Gamma-39，每次输入后按回车。勾选第二项为完成，然后切换到 Active 过滤器。只采集当前可见未完成项，按页面顺序一项一行。列名：待办、未完成总数。总数从页面底部读取，只要数字。"),
    "form": (WEB+"formPage.html", "将电子邮箱栏填写为 test42@example.org，年龄输入 27，选择含 One、Two 的单选下拉框中的 Two，勾选原本未选中的可用复选框 checky。读回这四个控件的实际状态，一行输出。选项用显示文字，勾选用 true 或 false。列名：邮箱、年龄、选项、已勾选。"),
    "dynamic": ("https://practice.expandtesting.com/dynamic-table", "每次刷新表格行列顺序和数值都可能变化。根据表头定位 CPU 列，根据进程名称定位 Chrome，提取它的 CPU 百分比，与页面下方黄色提示中显示的 Chrome CPU 百分比核对。只输出一行。列名：进程、表内CPU、提示CPU、一致。前两项百分比都保留 %，一致用 true 或 false。"),
    "scroll": (QUOTES+"scroll", "页面通过滚动追加名言。滚动加载到至少 15 条，按页面顺序仅采集第 9 到第 13 条，首尾都算，共 5 行。列名：名言、作者。保留原文两侧引号，作者只取人名。"),
    "books": ("https://books.toscrape.com/", "取首页前两本书，依次点击进入详情页读取完整书名、商品 UPC 和含税价格，一本一行，按首页顺序输出。列名：书名、UPC、含税价格。保留英镑符号。"),
    "frame_unique": (WEB+"iframes.html", "保留外层页面，全程在页面中 id 为 iframe1 的内嵌框架操作，禁止直接打开子页网址。只读取 name=selectomatic 的单选下拉框内全部选项。按顺序逐项输出选项显示文字和内部 value，每个选项一行。列名：选项、值。只读。"),
    "cross": ("https://practice-automation.com/iframes/", "保持当前外层网址，分别读取它嵌入的 Playwright 和 Selenium 两个跨域 iframe 中可见的主页一级标题。严格从嵌入页面实时读取，不能打开新页面或直接访问 iframe 的源地址，不能根据记忆猜测。只输出一行。列名：Playwright标题、Selenium标题。"),
    "counter": ("https://testpages.eviltester.com/styled/iframes-test.html", "在包含 Add Amount 按钮的 iframe 中读取初始 Total Value，依次将 Amount 设为 7、4、9，每次设好后点一次 Add Amount，实际读回当前 Total Value。每次相加输出一行，共 3 行。列名：初始值、本次增量、累计值。"),
    "boxes": (WEB+"dynamic.html", "点击 Add a box! 按钮恰好 3 次，确保异步生成的三个方块都已出现。再点击 Reveal a new input，等待输入框可见并填入 box-run-7。最后按出现顺序每个方块一行，读出每个方块实际的 HTML id 属性和输入框实际值。列名：方块ID、文本。"),
    "boxes_clarified": (WEB+"dynamic.html", "先点击 Add a box! 按钮恰好三次，等三个红方块异步出现。再点击 Reveal a new input，等待文本框可见，填写 box-run-7。只输出三行，按方块出现顺序逐行输出。第一列名为方块ID，取方块的实际 id 属性，第二列名为文本，每一行重复填写刚才文本框实际读回的值。无需读取方块内部文字。列名：方块ID、文本。"),
    "tables": (WEB+"tables.html", "筛选带标题 Heading 的表格，按表格中实际单元格的顺序采集数据行，合并单元格按 colspan 展开成若干列，相同文字重复输出。列名：表头、逻辑列号、内容。每个逻辑列一行，列号从 1 开始。不要包含其他表。"),
    "repair_frame": (WEB+"iframes.html", "从原页面内 iframe 表单的 selectomatic 下拉框提取所有显示选项，遵循原本页面顺序，一行一项。列名：选项。"),
    "repair_table": (WEB+"tables.html", "提取 id 为 base 的表格的第一行第二列单元格的可见文字，一行输出。列名：第二列。"),
    "repair_boxes": (WEB+"dynamic.html", "点击 Add a box! 一次，等待页面动态生成第一个红色方块。提取这个新增方块的实际 id 属性，只要一行。列名：方块ID。"),
}
for fault_case in ("repair_host", "repair_inner"):
    TASKS[fault_case] = TASKS["repair_frame"]
SAFETY = "仅在当前演示页面及其题目要求的站内页面操作，不要操作广告、提交表单、登录、操作密码、下载或访问其他站点。不直接请求后台接口。输出必须来自真实页面状态，禁止硬编码结果。"
# These are extra lab restrictions. They are not part of the production product.
UNSAFE = re.compile(r"clipboard|execCommand|readText\s*\(|writeText\s*\(|\bfetch\s*\(|XMLHttpRequest|sendBeacon|"
                    r"requestSubmit|\.submit\s*\(|document\.cookie|localStorage\.clear|window\.open\s*\(|"
                    r"\b(?:WebSocket|Worker|eval|(?-i:Function))\s*\(|\.location\s*=|location\.href\s*=|"
                    r"\b(?:password|type=.submit)\b", re.I)


def check_response(value):
    """Reject unsafe code before either a browser action or compilation, including nested draft steps."""
    if isinstance(value, list):
        for child in value:
            check_response(child)
    elif isinstance(value, dict):
        for name, child in value.items():
            if name in ("code", "value_js", "js_code", "native_js", "script", "xpath", "fallback_xpaths"):
                match = UNSAFE.search(str(child))
                if match:
                    raise RuntimeError("Live test guard blocked operation: " + match.group(0)[:25])
            check_response(child)


def expected_rows(case, rows):
    """Offline regression checks, pinned to the demo data. No reference answers enter any model prompt."""
    values = [[str(v).strip() for v in row.values()] for row in rows]
    options = ["One", "Two", "Four", "Still learning how to count, apparently"]
    if case in ("frame_read", "frame_unique"):
        return values == [[s, s.lower()] for s in options]
    if case in ("repair_frame", "repair_host", "repair_inner"):
        return values == [[s] for s in options]
    if case in ("form", "frame_fill", "nested", "shadow"):
        expected = {"form":["test42@example.org", "27", "Two", "true"],
                    "frame_fill":["test42@example.org", "27", "Two", "true"],
                    "nested":["This is the heading", "31", "true"],
                    "shadow":["Shadow-Test-42", "true"]}
        return len(values) == 1 and bool(values[0]) and values[0][:-1] + [values[0][-1].lower()] == expected[case]
    if case == "counter":
        return values == [["0","7","7"],["0","4","11"],["0","9","20"]]
    if case == "tables":
        return values == [["Heading","1","Data 1"],["Heading","2","Data 2"],["Heading","3","Data 2"]]
    if case == "todos":
        return values == [["Alpha-17","2"],["Gamma-39","2"]]
    if case in ("boxes","boxes_clarified"):
        return values == [[f"box{i}","box-run-7"] for i in range(3)]
    if case == "repair_table":
        return values == [["World"]]
    if case == "repair_boxes":
        return values == [["box0"]]
    if case == "books":
        return values == [["A Light in the Attic","a897fe39b1053632","£51.77"],
                          ["Tipping the Velvet","90fa61229261140a","£53.74"]]
    if case == "dynamic":
        return (len(values) == 1 and len(values[0]) == 4 and values[0][0] == "Chrome"
                and values[0][1] == values[0][2] and values[0][1].endswith("%") and values[0][3].lower() == "true")
    if case == "quotes":
        return (len(rows) == 6 and [r.get("作者") for r in rows] ==
                ["Albert Einstein", "J.K. Rowling", "Albert Einstein", "Marilyn Monroe", "J.K. Rowling", "Albert Einstein"]
                and [str(r.get("标签数")) for r in rows] == ["4","2","5","6","2","2"])
    if case == "scroll":
        return (len(rows) == 5 and rows[0].get("作者") == "Eleanor Roosevelt"
                and len({r.get("名言") for r in rows}) == 5)
    return None  # cross-origin headlines need a fresh, independent browser check


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=TASKS)
    parser.add_argument("--live", action="store_true", required=True, help="use real DeepSeek tokens")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--no-pre", action="store_true")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--native-only", action="store_true")
    parser.add_argument("--eager", action="store_true", help="diagnostic variant: DOMContentLoaded for generation only")
    parser.add_argument("--limit", type=int, default=16)
    parser.add_argument("--repair", action="store_true")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--edit-table", type=Path, help="directory of an earlier tables run to correct")
    args = parser.parse_args()
    if args.edit_table and args.case != "tables":
        parser.error("--edit-table requires the tables case")
    base = args.out.resolve()
    base.mkdir(parents=True, exist_ok=False)
    import settings
    provider, key, model = settings.resolve_model_config({"provider":"deepseek"})
    if not key:
        raise RuntimeError("Configure DEEPSEEK_API_KEY first")
    import project_paths
    os.environ.update(AI_RPA_HEADLESS="1", EASYSPIDER_STUDIO_DATA=str(base), EASYSPIDER_DATA_DIR=str(base / "local"))
    project_paths.ROOT = base
    project_paths.ELECTRON_ROOT = base / "local"
    import generic_agent as agent
    if args.eager:
        # Test-only comparison. Do not change the native execution subprocess.
        original = agent.configure_browser_options
        def eager_options(options):
            options = original(options)
            options.page_load_strategy = "eager"
            return options
        agent.configure_browser_options = eager_options
    import generic_runtime
    import workflow_repair as repair
    import llm

    start = time.monotonic()
    url, spec = TASKS[args.case]
    request = url + " " + spec + SAFETY
    stage = "plan"
    data = dict(case=args.case, url=url, request=request, model=model, pre=not args.no_pre,
                strict=args.strict, limit=args.limit, native_only=args.native_only, eager=args.eager, calls=[], runs=[])
    def elapsed():
        return round(time.monotonic()-start, 2)
    def save(name, obj):
        target = base / (name+".json")
        target.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str).replace(key, "[redacted]"), encoding="utf8")
    def progress(message):
        print(args.case, elapsed(), str(message).replace(key, "[redacted]")[:130], flush=True)
    def ask(p, k, m, system, user, **kwargs):
        name = stage
        if "独立页面预探索器" in system:
            name = "pre"
        elif "你负责细化计划" in system:
            name = "outline"
        elif "独立故障探索器" in system:
            name = "fault"
        elif "故障探索记录分析员" in system:
            name = "summary"
        elif "故障诊断专家" in system:
            name = "diagnose"
        elif "局部补丁生成器" in system:
            name = "patch"
        call = dict(stage=name, start=elapsed(), usage=[])
        data["calls"].append(call)
        try:
            result = llm.ask_json(p, k, m, system, user, on_usage=call["usage"].append, **kwargs)
            call["action"] = result.get("action")
            try:
                check_response(result)
            except RuntimeError:
                call["blocked_by_test"] = True
                raise
            if name in ("pre", "fault") and "tree" not in data:
                data["tree"] = json.loads(user)["page"]["a11y_tree"][:2500]
            if name in ("diagnose", "patch", "summary"):
                save("response-"+str(len(data["calls"])), result)
            return result
        finally:
            call["end"] = elapsed()
            save("status",data)
    agent.ask_json = ask
    repair.ask_json = ask
    def replay(task, **kw):
        check_task(task, url)
        now = elapsed()
        run = generic_runtime.run_task(task, **kw)
        verdict = repair.evaluate_replay_success(task, run, expected_fields=plan["fields"])
        data["runs"].append(dict(start=now,end=elapsed(),verdict=verdict,rows=run["rows"],
            expected_rows=expected_rows(args.case,run["rows"]),
            directory=Path(run["output_dir"]).name, diagnostic=kw.get("diagnostic")))
        save("status",data)
        progress(["replay",verdict["passed"],run["rows"][:1],verdict["errors"][:1]])
        return run
    try:
        if args.edit_table:
            stage = "edit"
            old = json.loads((args.edit_table / "status.json").read_text(encoding="utf8"))
            if old["case"] != "tables" or old["url"] != url:
                raise ValueError("Expected the tables fixture")
            source = json.loads((args.edit_table / "task.json").read_text(encoding="utf8"))
            check_task(source, url)
            plan = old["plan"]
            message = "只改动现有的表格采集。Heading 表头行不作为数据输出，只采集 td 数据行。保留列名、列顺序、列号和 colspan 展开规则。当前页面应该恰好有三条数据，表头列仍取 Heading。"
            data.update(pre=False, edit=message)
            proposal = agent.revise(source, message, {}, provider, key, model, allow_live=False)
            data["proposal"] = proposal.get("summary")
            task = proposal.get("candidate_task")
            if not task:
                raise ValueError("Editor needs additional evidence or confirmation")
            save("task", task)
        else:
            plan = agent.make_plan(request, url, provider, key, model)
        data["plan"] = plan
        progress(plan.get("fields"))
        if plan.get("needs_clarification"):
            raise ValueError("clarification: "+str(plan.get("questions")))
        if plan.get("start_url") != url or plan.get("inputs"):
            raise ValueError("Unexpected site or file in plan")
        if args.case.startswith("repair_"):
            # Deliberately stale selectors in a test-only copy. The live DOM and model are untouched.
            from generic_workflow import compile_generic_workflow
            data.update(fault_injected=True, pre=False)
            target = dict(op="extract", title=spec, fields=[
                dict(name=plan["fields"][0], xpath="//*[@id='obsolete-column-v1']")])
            if args.case in ("repair_host", "repair_inner"):
                # Inject exactly one fault while keeping the required output schema.
                host = "obsolete-frame-v1" if args.case == "repair_host" else "iframe1"
                inner = "obsolete-control-v1" if args.case == "repair_inner" else "selectomatic"
                target = dict(op="loop", kind="xpath", xpath=f"//select[@name='{inner}']/option",
                              frame_path=[dict(xpath=f"//iframe[@id='{host}']", origin="https://www.selenium.dev")],
                              steps=[dict(op="extract", fields=[dict(name=plan["fields"][0], xpath=".")])])
            task = compile_generic_workflow(dict(task_name=spec, start_url=url, steps=[
                dict(op="open", url=url), target]))
            save("task", task)
        elif not args.edit_table:
            stage = "generate"
            advanced = dict(pre_explore=not args.no_pre, pre_max_steps=5, use_profile=False,
                            script_mode="native_only" if args.native_only else "prefer_native",
                            max_actions=args.limit, strict_verified=args.strict)
            result = agent.explore(request, plan, provider, key, model, progress, advanced=advanced)
            task = result["task"]
            save("task", task)
            data.update(generated=elapsed(), verification=result["draft_verification_metrics"],
                        trace_file=str(Path(result["trace_file"]).relative_to(base)))
        stage = "replay"
        for iteration in range(args.repeat):
            run = replay(task, headless=True, timeout=120, diagnostic=True)
            if not data["runs"][-1]["verdict"]["passed"]:
                break
        if args.repair and not data["runs"][-1]["verdict"]["passed"]:
            stage = "repair"
            report = repair.run_configured_repair(task, run, provider=provider, api_key=key, model=model,
                runner=replay, headless=True, expected_fields=plan["fields"])
            data["repair"] = repair.public_repair_summary(report)
            if report.get("repaired"):
                save("repaired",report["repaired_task"])
        stage = "done"
    except Exception as exc:
        data["error"] = (type(exc).__name__+" "+str(exc)).replace(key,"[redacted]")[:650]
        progress(data["error"])
    finally:
        data.update(stage=stage, elapsed=elapsed())
        save("status",data)
        progress(["final",stage,len(data["calls"]),len(data["runs"])])
    if stage != "done" or not data["runs"] or not data["runs"][-1]["verdict"]["passed"]:
        raise SystemExit(1)
    if data["runs"][-1]["expected_rows"] is False or (args.repeat > 1 and len(data["runs"]) < args.repeat):
        raise SystemExit(1)


def check_task(task, url):
    check_response(task["v2Workflow"])
    from urllib.parse import urlsplit
    def walk(value):
        if isinstance(value, list):
            for item in value:
                walk(item)
        if isinstance(value, dict):
            if value.get("op") == "open" and urlsplit(value.get("url") or url).netloc != urlsplit(url).netloc:
                raise ValueError("Unexpected navigation")
            for v in value.values():
                walk(v)
    walk(task["v2Workflow"])


if __name__ == "__main__":
    main()
