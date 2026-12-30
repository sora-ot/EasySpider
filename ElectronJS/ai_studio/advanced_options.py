"""Validated task options. Credentials live exclusively in model settings."""
from settings import MAX_REPAIR_ROUNDS, public_config
from xpath_policy import guidance


def defaults(config=None):
    c = config if config is not None else public_config()
    maintenance = c["maintenance"]
    return {
        "pre_explore": False,
        "auto_sync": False,
        "use_profile": True,
        "profile_id": "",
        "pre_max_steps": 8,
        "exploration_policy": "low_risk",
        "max_actions": c["max_actions"],
        "write_policy": "interactive",
        "semantic_xpath": True,
        "fallback_count": 2,
        "popup_policy": "known",
        "script_mode": "prefer_native",
        "strict_verified": c["strict_verified"],
        "auto_replay": False,
        "diagnostic": c["replay_diagnostic"],
        "auto_repair": c["auto_repair_on_replay"],
        "max_rounds": c["repair_max_rounds"],
        "allow_reexploration": maintenance["allow_exploration"],
        "reexplore_steps": maintenance["max_actions"],
        "max_reexplorations": maintenance["max_explorations"],
        "repair_timeout": maintenance["timeout"],
    }


def validated(raw, config=None):
    base = defaults(config)
    if not isinstance(raw, dict) or raw.keys() - base.keys():
        raise ValueError("高级选项包含未知设置")
    limits = {"pre_max_steps": (1, 30), "max_actions": (1, max(500, base["max_actions"])),
              "reexplore_steps": (1, max(30, base["reexplore_steps"])), "max_reexplorations": (0, 5),
              "repair_timeout": (60, 3600),
              "max_rounds": (1, MAX_REPAIR_ROUNDS), "fallback_count": (0, 3)}
    choices = {"write_policy": ("offline", "interactive", "sample", "test"),
               "exploration_policy": ("observe", "low_risk"),
               "popup_policy": ("known", "ask_ai", "stop"),
               "script_mode": ("prefer_native", "native_only", "advanced")}
    for k, value in raw.items():
        if type(value) is not type(base[k]):
            raise ValueError(f"高级选项 {k} 类型错误")
        if k in limits and not limits[k][0] <= value <= limits[k][1]:
            raise ValueError(f"高级选项 {k} 取值超出范围")
        if k in choices and value not in choices[k]:
            raise ValueError(f"高级选项 {k} 无效")
    options = {**base, **raw}
    if not options["use_profile"]:
        options["profile_id"] = ""
    if options["auto_replay"] and options["write_policy"] != "test":
        raise ValueError("仅测试环境允许自动完整回放")
    return options


def generation_rules(options):
    popup = {
        "known": "只关闭明确无关的提示，未知弹窗停下并保留现场。",
        "ask_ai": "判断弹窗用途，只关闭明确无副作用的干扰弹窗，遇到业务提交停止。",
        "stop": "遇到意外弹窗停止操作，保留未确认步骤。"
    }
    script = {
        "native_only": "禁用模型脚本，包括探索 evaluate、scroll、code 和 value_js，使用原生步骤。",
        "prefer_native": "优先原生步骤，必要时使用简短 JS。",
        "advanced": "允许用浏览器 JS 分解复杂任务，须核对结果和作用域。"
    }
    rules = [popup[options["popup_policy"]], script[options["script_mode"]]]
    rules.append(guidance(options["fallback_count"], options["semantic_xpath"], inspect=True))
    if options["write_policy"] == "offline":
        rules.append("本次正式探索在离线副本，无法联网。禁止提交，动态页面及保存结果需后续验证。")
    if options["write_policy"] == "sample":
        rules.append("仅以输入表第一条为样本。最终流程仍应按实际行数循环。")
    return "\n".join(rules)


def enforce_native(value):
    if isinstance(value, list):
        for item in value:
            enforce_native(item)
    elif isinstance(value, dict):
        if (value.get("op") in ("script", "scroll", "extract_rows")
                or value.get("action") in ("evaluate", "scroll")
                or value.get("kind") == "js" or value.get("type") == "js"
                or any(value.get(k) for k in ("native_js", "code", "value_js", "js_code", "click_way"))):
            raise ValueError("当前任务只允许原生节点，请移除模型脚本")
        for child in value.values():
            enforce_native(child)


def resolve_action(driver, action, options):
    from browser_backend import By
    from lxml import etree
    if options["script_mode"] == "native_only":
        enforce_native(action)
    backups = action.get("fallback_xpaths", [])
    if not backups:
        return
    if (action["action"] not in ("inspect_xpath", "click", "input", "select", "hover", "keypress", "wait")
            or not action.get("xpath") or not isinstance(backups, list)
            or len(backups) > options["fallback_count"]):
        raise ValueError("备用 XPath 数量或操作类型不符合设置")
    if any(not isinstance(p, str) or not p.strip() or len(p) > 12000 for p in backups):
        raise ValueError("备用 XPath 无效")
    if action["action"] in ("inspect_xpath", "wait"):
        return
    action.pop("fallback_xpaths")
    if driver.find_elements(By.XPATH, action["xpath"]):
        return
    # Only resolve before dispatch. Never retry a click or input after it fires.
    for path in backups:
        etree.XPath(path)
        hits = driver.find_elements(By.XPATH, path)
        if not hits:
            continue
        if len(hits) == 1 and hits[0].is_displayed() and hits[0].is_enabled():
            action["xpath"] = path
            return
        break
    raise ValueError("主定位未命中，备用 XPath 无唯一可用目标")
