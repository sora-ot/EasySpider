"""Replay the initial navigation in a disposable, offline browser.

The only online navigation is the ordinary start of the v2 session. No HTTP
client, cookie jar, user profile or browser storage is shared with the copy.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from urllib.parse import urldefrag, urlsplit

from browser_backend import webdriver


def _in_browser(driver, coroutine):
    # Playwright objects in EasySpider belong to its private worker loop.
    job = asyncio.run_coroutine_threadsafe(coroutine, driver._loop)
    try:
        return job.result(timeout=12)
    except Exception:
        job.cancel()
        raise


def _key(url):
    return urldefrag(url).url


class InitialResources:
    """Short-lived cache. Keep only GET documents, styles and scripts in RAM."""

    def __init__(self, driver):
        self.driver = driver
        self.files = {}
        self.remaining = 16 * 1024 * 1024
        self.pending = set()

    async def _capture(self, response):
        request = response.request
        if (request.method != 'GET' or request.resource_type not in
                ('document', 'script', 'stylesheet') or response.status != 200
                or not response.url.startswith(('http://', 'https://'))):
            return
        if request.resource_type == 'document' and request.frame != self.page.main_frame:
            return
        if int(response.headers.get('content-length') or 0) > self.remaining:
            return
        data = await response.body()
        if len(data) > self.remaining or not data:
            return
        self.remaining -= len(data)
        self.files[_key(response.url)] = (response.headers.get('content-type', ''), data)

    def _on_response(self, response):
        if len(self.pending) + len(self.files) < 150:
            task = asyncio.create_task(self._capture(response))
            self.pending.add(task)
            task.add_done_callback(self._finished)

    def _finished(self, task):
        self.pending.discard(task)
        if not task.cancelled():
            task.exception()  # A discarded navigation may have no response body.

    async def _listen(self):
        self.page = self.driver._runtime.page
        self.page.on('response', self._on_response)

    async def _stop(self):
        self.page.remove_listener('response', self._on_response)
        if self.pending:
            _, pending = await asyncio.wait(list(self.pending), timeout=2)
            for task in pending:
                task.cancel()

    def __enter__(self):
        _in_browser(self.driver, self._listen())
        return self

    def __exit__(self, *exc):
        _in_browser(self.driver, self._stop())

    @contextmanager
    def copy(self):
        original = self.driver
        url = _key(original.current_url)
        if urlsplit(url).scheme not in ('http', 'https'):
            raise ValueError('预探索仅支持已加载的网页')
        snapshot = original.execute_script('return document.documentElement.outerHTML')
        options = webdriver.ChromeOptions()
        options.binary_location = original.options.binary_location
        options.add_argument('--headless=new')
        options.add_argument('--disable-background-networking')
        options.add_argument('--disable-quic')
        options.add_argument('--disable-extensions')
        # This process has no external connectivity, even for a misleading
        # read-looking link, a JS handler using GET or a delayed autosave.
        options.add_argument('--proxy-server=http://127.0.0.1:0')
        options.add_argument('--proxy-bypass-list=<-loopback>')
        browser = webdriver.Chrome(options=options)
        try:
            _in_browser(browser, self._isolate(browser, url, snapshot))
            yield browser
        finally:
            browser.quit()

    async def _isolate(self, browser, url, snapshot):
        runtime = browser._runtime
        context = runtime.context
        page = runtime.page
        await context.set_offline(True)
        page.set_default_timeout(1800)
        # The clone is never brought online. Disallow independent network
        # channels and form submissions even before a click is examined.
        policy = ("connect-src 'none'; form-action 'none'; frame-src 'none'; "
                  "object-src 'none'; worker-src 'none'; img-src data: blob:; "
                  "media-src 'none'; font-src data:; base-uri 'self'")
        use_snapshot = url not in self.files

        async def serve(route):
            req = route.request
            key = _key(req.url)
            if req.method != 'GET':
                await route.abort()
                return
            if key == url and req.resource_type == 'document' and use_snapshot:
                await route.fulfill(body=snapshot, content_type='text/html; charset=utf-8',
                                    headers={'Content-Security-Policy': policy + "; script-src 'none'"})
            elif (key in self.files and (req.resource_type in ('script', 'stylesheet')
                                         or (req.resource_type == 'document' and key == url))):
                mime, data = self.files[key]
                await route.fulfill(body=data, content_type=mime,
                                    headers={'Content-Security-Policy': policy})
            else:
                await route.abort()

        await context.route('**/*', serve)
        await page.goto(url, wait_until='domcontentloaded', timeout=5000)
        await page.wait_for_timeout(160)
        # A client-side app can need online hydration. Preserve at least the
        # observed markup as a non-scriptable view when bootstrap failed.
        if not use_snapshot and not await page.evaluate(
                "() => !!(document.body.innerText.trim() || document.querySelector('input,button,a'))"):
            use_snapshot = True
            await page.reload(wait_until='domcontentloaded', timeout=4000)
