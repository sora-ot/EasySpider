"""One browser profile policy for the AI-RPA Playwright entry points."""
from __future__ import annotations

import os


def configure_browser_options(options, locale: str | None = None):
    """Apply the shared EasySpider Playwright consistency settings."""
    locale = str(locale or os.environ.get("EASYSPIDER_LOCALE", "zh-CN")).strip() or "zh-CN"
    timezone = str(os.environ.get("EASYSPIDER_TIMEZONE", "Asia/Shanghai")).strip() or "Asia/Shanghai"
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument(f"--lang={locale}")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("locale", locale)
    options.add_experimental_option("timezoneId", timezone)
    configured_cpu = os.environ.get("EASYSPIDER_HARDWARE_CONCURRENCY", "").strip()
    if configured_cpu:
        options.add_experimental_option("hardwareConcurrency", configured_cpu)
    return options
