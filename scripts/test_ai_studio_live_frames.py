"""Live frame controls without an LLM. Only uses disposable session data on public practice pages."""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ElectronJS" / "ai_studio"))
URL = "https://www.selenium.dev/selenium/web/iframes.html"
CROSS = "https://practice-automation.com/iframes/"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cross", action="store_true")
    parser.add_argument("--cross-native", action="store_true",
                        help="compare native iframe search with and without distinct inner selectors")
    parser.add_argument("--short-wait", action="store_true",
                        help="use the original shorter timeouts in the cross-native control")
    args = parser.parse_args()
    if args.short_wait and not args.cross_native:
        parser.error("--short-wait requires --cross-native")
    if args.cross_native:
        args.cross = True
    base = args.out.resolve()
    base.mkdir(parents=True, exist_ok=False)
    os.environ.update(AI_RPA_HEADLESS="1", EASYSPIDER_STUDIO_DATA=str(base), EASYSPIDER_DATA_DIR=str(base / "local"))
    from browser_backend import webdriver, By
    from generic_runtime import run_task
    from generic_workflow import compile_generic_workflow
    from project_paths import CHROME_DIR
    from workflow_repair import evaluate_replay_success
    from preflight.semantic import view

    report = {}
    def record(label, value):
        report[label] = value
        (base / "results.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
        print(label, str(value)[:380], flush=True)

    def probe_driver():
        opts = webdriver.ChromeOptions()
        opts.binary_location = os.environ.get("AI_RPA_CHROME_BINARY", str(CHROME_DIR / "chrome.exe"))
        opts.add_argument("--headless=new")
        opts.page_load_strategy = "eager"
        with webdriver.Chrome(options=opts) as driver:
            url = CROSS if args.cross else URL
            driver.get(url)
            if args.cross:
                driver.execute_script("document.querySelector('iframe#iframe-2')?.scrollIntoView()")
            driver.implicitly_wait(25 if args.cross_native and not args.short_wait else 10)
            for i in ([1, 2] if args.cross else [1]):
                try:
                    driver.switch_to.default_content()
                    selector = "#iframe-" + str(i) if args.cross else "#iframe1"
                    frame = driver.find_element(By.CSS_SELECTOR, selector)
                    driver.switch_to.frame(frame)
                    xpath = "//h1" if args.cross else "//input[@id='age']"
                    element = driver.find_element_in_current_frame(By.XPATH, xpath)
                    actual = element.text if args.cross else element.get_attribute("type")
                    source = driver.execute_script("return location.origin")
                    driver.switch_to.default_content()
                    js_readable = driver.execute_script(
                        "return !!document.querySelector(arguments[0]).contentDocument", selector)
                    record(selector, dict(inner=actual, origin=source, js_readable=js_readable))
                except Exception as exc:
                    record("frame-error-"+str(i), str(exc)[:300])
            driver.switch_to.default_content()
            if not args.cross:
                driver.implicitly_wait(0)
                xp = "//input[@id='age']"
                record("a11y", view(driver, interactive=False, policy="observe")["a11y_tree"][:300])
                record("normal_xpath",len(driver.find_elements(By.XPATH, xp)))
                record("iframe_xpath",len(driver.find_elements(By.XPATH, xp, iframe=True)))
    try:
        probe_driver()
    except Exception as exc:
        record("driver-error", str(exc)[:250])
    if args.cross:
        if args.cross_native:
            # The two target frames both have h1. Only the latter pair of
            # selectors use distinguishing structural context, no title text.
            queries = {"通用1": "//h1", "通用2": "//h1",
                       "页眉": "//header//h1", "正文": "//main//section//h1"}
            task = compile_generic_workflow(dict(task_name="跨域框架内标题对照", start_url=CROSS, steps=[
                dict(op="open", url=CROSS, max_wait=25 if args.short_wait else 45),
                dict(op="scroll", code="document.querySelector('iframe#iframe-2')?.scrollIntoView();",
                     wait=3 if args.short_wait else 15),
                dict(op="extract", fields=[dict(name=k, xpath=v, iframe=True, attribute="text")
                                           for k, v in queries.items()] + [
                     dict(name=f"指定{i}", xpath="//h1", attribute="text",
                          frame_path=[{"xpath": f"//iframe[@id='iframe-{i}']"}]) for i in (1, 2)]),
            ]))
            run = run_task(task, headless=True, diagnostic=False, timeout=120)
            expected = [report.get(f"#iframe-{i}", {}).get("inner") for i in (1, 2)]

            def matches(first, second):
                if not all(expected):
                    return None
                if len(run["rows"]) != 1:
                    return False
                return all(str(run["rows"][0].get(k, "")).split() == text.split()
                           for k, text in zip((first, second), expected))

            record("native", dict(queries=queries, rows=run["rows"], errors=run["errors"][:8],
                                  passed=evaluate_replay_success(task, run)["passed"],
                                  generic_correct=matches("通用1", "通用2"),
                                  scoped_correct=matches("页眉", "正文"),
                                  explicit_correct=matches("指定1", "指定2"),
                                  folder=Path(run["output_dir"]).name))
        return

    # Use the same compiled graph for both diagnostic modes. Values are read from actual controls.
    fields = (("邮箱", "email", "test42@example.org"), ("年龄", "age", "27"))
    workflow = dict(task_name="iframe 原生对照", start_url=URL, steps=[
        dict(op="open", url=URL, max_wait=25),
        *[dict(op="input", xpath=f"//input[@id='{key}']", value=value, native_options={"iframe":True})
          for _, key, value in fields],
        dict(op="select", xpath="//select[@name='selectomatic']", by="text", value="Two",
             native_options={"iframe":True}),
        dict(op="click", xpath="//input[@id='checky']", native_options={"iframe":True}),
        dict(op="extract_rows", columns=["邮箱","年龄","选项","已勾选"], code="""
            const d=document.querySelector('#iframe1').contentDocument;
            return [{'邮箱':d.querySelector('#email').value,'年龄':d.querySelector('#age').value,
                '选项':d.querySelector('[name=selectomatic]').selectedOptions[0].text.trim(),
                '已勾选':String(d.querySelector('#checky').checked)}];
        """)
    ])
    task = compile_generic_workflow(workflow)
    for diagnostic in (False, True):
        run = run_task(task, headless=True, diagnostic=diagnostic, timeout=100)
        events = [{k:e.get(k) for k in ("target_op","matched","ok","error")}
                  for e in run["events"] if e["op"]=="step_probe"]
        record("diagnostic-"+str(diagnostic), dict(passed=evaluate_replay_success(task,run)["passed"],
            rows=run["rows"], errors=run["errors"][:8], probes=events, folder=Path(run["output_dir"]).name))


if __name__ == "__main__":
    main()
