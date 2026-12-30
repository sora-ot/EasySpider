"""Short descriptions for the workbench. Keep raw tool data in the exploration trace."""
from __future__ import annotations


def control_name(name, fallback):
    # Use a short control label, never the input value, selector or script result.
    label = " ".join(name.split()) if isinstance(name, str) else ""
    if not label or len(label) > 40 or any(token in label for token in ("<", ">", "://", "@")):
        return fallback
    return f"「{label}」"


def _matches(result):
    if result.get("error"):
        return "这次没能识别目标，需要调整查找方式。"
    count = result.get("count", 0)
    if not count:
        return "这次没有找到匹配的内容。"
    elements = result.get("elements") or []
    tags = {item.get("tag") for item in elements}
    tag = next(iter(tags)) if len(tags) == 1 else None
    noun = {"a": "链接", "button": "按钮", "input": "输入控件", "textarea": "文本框",
            "select": "下拉框", "tr": "表格行", "li": "列表项", "img": "图片",
            "h1": "标题", "h2": "标题", "h3": "标题"}.get(tag, "页面元素")
    label = ""
    if count == 1 and elements:
        attrs = elements[0].get("attrs") or {}
        if tag == "input":
            noun = {"radio": "单选按钮", "checkbox": "复选框", "submit": "提交按钮",
                    "button": "按钮", "file": "文件选择框", "hidden": "隐藏字段"}.get(attrs.get("type"), "输入框")
        name = attrs.get("aria-label") or attrs.get("placeholder")
        if tag in ("button", "a", "summary"):
            name = name or elements[0].get("text")
        label = control_name(name, "")
    text = f"找到了{label}{noun}。" if label else f"找到了 {count} 个{noun}。"
    if result.get("partial"):
        text += "只检查了部分区域。"
    elif result.get("all_at_least_one_in_scope") is False:
        text += "部分区域没有找到目标。"
    alternatives = result.get("fallback_results") or []
    if alternatives:
        same = sum(1 for item in alternatives if item.get("equivalent"))
        if same == len(alternatives):
            text += f"另外 {same} 种查找方式也找到了相同的内容。"
        elif same:
            text += f"另试了 {len(alternatives)} 种查找方式，其中 {same} 种结果一致。"
        else:
            text += "暂未找到结果一致的备用查找方式。"
    return text


def describe_action(action, result, label=None):
    kind = action["action"]
    if kind == "inspect_xpath":
        where = "在之前的页面中，" if action.get("snapshot_turn") else ""
        if action.get("frame_id") not in (None, "MAIN"):
            where = "在之前的内嵌页面中，" if where else "在内嵌页面中，"
        return where + _matches(result)
    if kind == "evaluate":
        if isinstance(result, list):
            return f"已运行页面脚本，得到 {len(result)} 项结果。"
        return "已运行页面脚本。" if result is not None else "页面脚本已运行，但没有返回结果。"
    if kind in ("click", "input", "select", "hover", "keypress"):
        if kind == "click":
            return "已点击" + control_name(label, "目标控件") + "。"
        if kind == "input":
            return "已填写" + control_name(label, "输入框") + "。"
        if kind == "select":
            return "已在" + control_name(label, "下拉框") + "中选择选项。"
        if kind == "hover":
            return "已将鼠标移到" + control_name(label, "目标控件") + "上。"
        key = {"ENTER": "回车", "TAB": "Tab", "PAGE_DOWN": "向下翻页", "PAGE_UP": "向上翻页",
               "RIGHT": "向右", "LEFT": "向左", "END": "End", "HOME": "Home"}.get(action["key"], "指定")
        return f"已按下{key}键。"
    return {"inspect_frame": "已查看内嵌页面的内容。", "observe": "已重新查看当前页面。",
            "scroll": "已滚动页面，查看其他区域。", "wait": "等待的内容已就绪。"}.get(kind, "已完成操作。")


def describe_failure(action, *, retry):
    kind = (action or {}).get("action")
    reason = {"wait": "未能确认页面是否就绪", "finish": "生成的流程未通过检查",
              "inspect_frame": "暂时无法读取内嵌页面", "inspect_xpath": "没能确认目标的位置",
              "click": "未能确认点击结果", "input": "未能确认填写结果",
              "select": "未能确认选择结果", "evaluate": "页面脚本运行出错"}.get(
                  kind, "这一步未能完成" if kind else "未能识别模型给出的操作")
    return reason + ("，正在重新分析。" if retry else "。")
