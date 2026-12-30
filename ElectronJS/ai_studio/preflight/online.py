"""Short-lived online tab. The model receives control IDs, never a script tool."""
from __future__ import annotations

import asyncio
import json
import re
from collections import Counter, deque
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from browser_backend import normalize_path
from frame_context import resolve_context, SCOPED_DOCUMENT
from .offline import _in_browser


class ObservationUnavailable(Exception):
    """The separate tab could not be opened or its document was replaced."""


class Document:
    def __init__(self, tab, fid, frame, version, path=None):
        self.tab, self.fid, self.frame, self.version = tab, fid, frame, version
        self.path = path

    def _check_version(self):
        if self.frame.is_detached() or self.version != self.tab.versions[self.frame]:
            raise ValueError("子文档已变化，请重新观察")

    def click_control(self, local_idx):
        async def click():
            self._check_version()
            handle = await self.frame.evaluate_handle(
                "i => window.__studioPreflightTarget?.(i)", local_idx-1)
            try:
                element = handle.as_element()
                if not element:
                    raise ValueError("控件已变化，请重新观察")
                # A real pointer click checks visibility through ancestor frames as well.
                await element.click(timeout=2500)
            except PlaywrightError as exc:
                raise ValueError("控件已变化、被遮挡或点击未确认，未重试") from exc
            finally:
                await handle.dispose()
        self.tab.run(click())

    def execute_script(self, script, *args):
        async def evaluate():
            self._check_version()
            host = None
            if self.path:
                async with self.tab.resolve(self.path) as (frame, host):
                    if frame != self.frame:
                        raise ValueError("框架已变化，请重新观察")
                    if host is not None:
                        return await frame.evaluate("p => {" + SCOPED_DOCUMENT +
                            "return (function(document){return (function(){" + script +
                            "}).apply(null,p.args)})(scopedDocument(p.host))}", dict(args=list(args), host=host))
            return await self.frame.evaluate('args => (function(){' + script + '}).apply(null, args)', list(args))
        return self.tab.run(evaluate())


class LiveTab:
    def __init__(self, driver, *, entry_url=None):
        self.driver = driver
        self.entry_url = entry_url
        self.page = None
        self.controls = []
        self.versions = Counter()
        self.ids = {}
        self.documents = {}
        self.counter = 0

    def run(self, operation):
        try:
            return _in_browser(self.driver, operation)
        except (PlaywrightError, TimeoutError) as exc:
            raise ObservationUnavailable("页面已变化或无法访问") from exc

    def __enter__(self):
        try:
            self.run(self._open())
        except Exception:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc):
        async def close():
            for page in reversed(self.opened):
                if not page.is_closed():
                    await page.close()
        if self.page is not None:
            self.run(close())

    def _track(self, page):
        self.opened.append(page)
        page.on("popup", self._track)

    async def _open(self):
        runtime = self.driver._runtime
        url = self.entry_url or runtime.page.url
        parsed = urlsplit(url)
        if parsed.scheme not in ('http', 'https') or parsed.username is not None:
            raise ObservationUnavailable("无法打开探索页面")
        self.page = await runtime.context.new_page()
        self.opened = []
        self._track(self.page)
        self.page.on('framenavigated', lambda frame: self.versions.update([frame]))
        if not self.entry_url:
            # Only the original top-level origin receives its own tab-scoped state.
            origin = parsed.scheme + '://' + parsed.netloc
            session = await runtime.page.evaluate("() => Object.entries(sessionStorage)")
            await self.page.add_init_script(script="""
                if (window === window.top && location.origin === %s)
                    for (const [key, value] of %s) sessionStorage.setItem(key, value);
            """ % (json.dumps(origin), json.dumps(session)))
        await self.page.goto(url, wait_until='domcontentloaded', timeout=8500)
        await asyncio.sleep(.25)

    def wait_for_changes(self, wait_ready):
        self.run(asyncio.sleep(.65 if wait_ready else .35))

    def _id(self, frame):
        if frame == self.page.main_frame:
            return "MAIN"
        if frame not in self.ids:
            self.counter += 1
            self.ids[frame] = f"F{self.counter}"
        return self.ids[frame]

    def inventory(self):
        # Read host labels, even when a child tree will not fit in this observation.
        def clean(text):
            return re.sub(r"https?://\S+|\S+@\S+", "…", " ".join(text.split()))[:64]

        async def label(frame):
            try:
                host = await frame.frame_element()
                try:
                    text = await host.evaluate("el => el.title || el.name || el.id || ''")
                finally:
                    await host.dispose()
            except PlaywrightError:
                text = frame.name
            return clean(text)

        async def collect():
            queue = deque([(self.page.main_frame, None, 0)])
            docs, directory = {}, []
            while queue:
                frame, parent, depth = queue.popleft()
                if frame.is_detached():
                    continue
                fid = self._id(frame)
                docs[fid] = Document(self, fid, frame, self.versions[frame])
                directory.append(dict(frame_id=fid, parent_id=parent, depth=depth,
                                      name=clean(frame.name), version=self.versions[frame]))
                queue.extend((child, fid, depth+1) for child in frame.child_frames)
            for item, title in zip(directory[1:], await asyncio.gather(*(
                    label(docs[item["frame_id"]].frame) for item in directory[1:]))):
                if title and title != item["name"]:
                    item["title"] = title
            self.controls = []
            self.documents = docs
            return directory
        return self.run(collect())

    def document(self, fid):
        if fid not in self.documents:
            raise ValueError("框架编号已失效，请重新观察")
        return self.documents[fid]

    def execute_script(self, script, *args):
        frame = self.page.main_frame
        return Document(self, "MAIN", frame, self.versions[frame]).execute_script(script, *args)

    def scoped(self, path):
        if not path:
            return self
        async def locate():
            async with self.resolve(path) as (frame, _):
                return Document(self, self._id(frame), frame, self.versions[frame], path)
        return self.run(locate())

    @asynccontextmanager
    async def resolve(self, path):
        host = None

        def reached(frame, current):
            nonlocal host
            host = current

        try:
            yield await resolve_context(self.page, normalize_path(path), [], reached=reached)
        finally:
            if host is not None:
                await host.dispose()
