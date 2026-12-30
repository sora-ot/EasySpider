"""Additional Selenium compatibility contracts, using only disposable local pages.

Failures are deliberately not marked expectedFailure: they are actionable evidence,
not passing migration checks. Run with unittest discovery or execute this file.
"""
import asyncio
import ast
import http.server
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ExecuteStage'))
from myChrome import MyChrome
from playwright_driver import (By, ChromeOptions, PlaywrightChrome, Select,
    WebDriverWait, NoSuchElementException, NoSuchWindowException,
    StaleElementReferenceException, JavascriptException, InvalidSessionIdException,
    TimeoutException)

CHROME = Path(__file__).resolve().parents[1] / 'ElectronJS/chrome_win64/chrome.exe'
EXECUTOR = Path(__file__).resolve().parents[1] / 'ExecuteStage/easyspider_executestage.py'


def load_wait_helper():
    from lxml import etree
    tree = ast.parse(EXECUTOR.read_text(encoding='utf-8'), filename=str(EXECUTOR))
    names = {'_choose_xpath', '_one_xpath', '_wait_for_element_in_document'}
    definitions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    namespace = {'By': By, 'WebDriverWait': WebDriverWait, 'etree': etree,
                 'NoSuchElementException': NoSuchElementException}
    exec(compile(ast.Module(body=definitions, type_ignores=[]),
                 str(EXECUTOR), 'exec'), namespace)
    return namespace['_wait_for_element_in_document']


WAIT_FOR_ELEMENT = load_wait_helper()


class Fixture(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith('/browser-image'):
            from test_download_image import PNG
            allowed = self.headers.get('Sec-Fetch-Dest') == 'empty'
            self.send_response(200 if allowed else 403)
            self.send_header('Content-Type', 'image/png')
            self.end_headers()
            self.wfile.write(PNG if allowed else b'')
            return
        if self.path.startswith('/download/'):
            payload = ('download-' + self.path.rsplit('/', 1)[-1]).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Disposition', 'attachment; filename=same.txt')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload[:1])
            self.wfile.flush()
            with self.server.lock:
                self.server.started += 1
            self.server.release.wait(8)
            self.wfile.write(payload[1:])
            return
        if self.path == '/frame':
            html = '<h1>Outer</h1><iframe name=inner src=/inner></iframe>'
        elif self.path == '/wait-frame':
            html = '''<script>
                setTimeout(() => document.body.insertAdjacentHTML(
                    'beforeend', '<p id="wait-target">frame-ready</p>'), 250);
            </script>'''
        elif self.path == '/inner':
            html = '<h2>Nested</h2>'
        else:
            title = 'Second' if self.path.startswith('/second') else '本地新闻'
            html = f'''<!doctype html><title>{title}</title>
                <h1>{title}</h1><input id=q><input id=check type=checkbox>
                <input id=disabled disabled><p id=hidden hidden>Hidden</p>
                <ul><li><a href=/second>合肥新闻一</a></li><li><a href=/second>合肥新闻二</a></li></ul>
                <select id=multi multiple><option value=a>甲</option><option value=b>乙</option></select>
                <input id=upload type=file multiple><div id=host></div>
                <button id=prompt onclick="document.body.dataset.answer=prompt('姓名','默认')">Prompt</button>
                <button id=popup onclick="window.open('/second')">Popup</button>
                <a id=d1 href=/download/one>Download 1</a><a id=d2 href=/download/two>Download 2</a>
                <iframe name=outer src=/frame></iframe>
                <script>host.attachShadow({{mode:'open'}}).innerHTML='<button id=shadow>Shadow</button>';</script>'''
        body = html.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class PlaywrightRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Fixture)
        cls.server.release = threading.Event()
        cls.server.lock = threading.Lock()
        cls.server.started = 0
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.release.set()
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='easyspider-regression-'))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.browser = self.launch('profile')
        self.browser.get(self.url)

    def launch(self, name):
        options = ChromeOptions()
        options.binary_location = str(CHROME)
        options.add_argument('--headless=new')
        options.add_argument('--window-size=1100,850')
        options.add_argument(f'--user-data-dir={self.root / name}')
        options.add_experimental_option('prefs', {'download.default_directory': str(self.root / 'downloads')})
        browser = PlaywrightChrome(options=options)
        self.addCleanup(browser.quit)
        return browser

    def test_navigation_history_refresh_and_unicode(self):
        b = self.browser
        self.assertEqual(b.title, '本地新闻')
        b.find_element(By.XPATH, '//li[1]/a').click()
        self.assertEqual(b.title, 'Second')
        b.back()
        self.assertEqual(b.title, '本地新闻')
        b.forward()
        self.assertEqual(b.title, 'Second')
        b.refresh()
        self.assertTrue(b.current_url.endswith('/second'))

    def test_executor_waits_in_main_and_selected_iframe_then_restores_context(self):
        options = ChromeOptions()
        options.binary_location = str(CHROME)
        options.add_argument('--headless=new')
        options.add_argument('--window-size=1100,850')
        options.add_argument(f'--user-data-dir={self.root / "wait-profile"}')
        browser = MyChrome(options=options)
        self.addCleanup(browser.quit)
        browser.get(self.url)
        browser.execute_script("""
            document.querySelectorAll('iframe').forEach(frame => frame.remove());
            document.body.insertAdjacentHTML('beforeend', '<p id="wait-target">main-ready</p>');
            setTimeout(() => document.body.insertAdjacentHTML('beforeend',
                '<iframe id="wait-frame" src="/wait-frame"></iframe>'), 150);
        """)

        start = time.monotonic()
        WAIT_FOR_ELEMENT(browser, '//*[@id="wait-target"]', 3, 1)
        self.assertGreaterEqual(time.monotonic() - start, 0.2)
        self.assertFalse(browser.iframe_env)
        self.assertEqual(browser.find_element(By.ID, 'wait-target').text, 'main-ready')
        selections = []
        WAIT_FOR_ELEMENT(browser, '//*[@id="absent"]', 3, 1, ['//missing', '//*[@id="wait-target"]'],
                         selections.append)
        self.assertEqual(len(selections), 1)
        self.assertIn('XPath fallback 2', selections[0])
        self.assertFalse(browser.iframe_env)
        self.assertEqual(browser.find_element(By.ID, 'wait-target').text, 'main-ready')

        browser.execute_script("""
            setTimeout(() => document.body.insertAdjacentHTML('beforeend',
                '<p id="late-main">main-late</p>'), 150);
        """)
        WAIT_FOR_ELEMENT(browser, '//*[@id="late-main"]', 3, 0)
        self.assertFalse(browser.iframe_env)
        self.assertEqual(browser.find_element(By.ID, 'late-main').text, 'main-late')

        with self.assertRaises(TimeoutException):
            WAIT_FOR_ELEMENT(browser, '//*[@id="missing-in-frame"]', 0.2, 1)
        self.assertFalse(browser.iframe_env)
        self.assertEqual(browser.find_element(By.ID, 'wait-target').text, 'main-ready')

        with self.assertRaises(TimeoutException):
            WAIT_FOR_ELEMENT(browser, '//*[@id="anything"]', 1, 99)
        self.assertFalse(browser.iframe_env)
        self.assertEqual(browser.find_element(By.ID, 'wait-target').text, 'main-ready')

    def test_chinese_link_text_locator(self):
        self.assertEqual(self.browser.find_element(By.LINK_TEXT, '合肥新闻一').text, '合肥新闻一')
        self.assertEqual(len(self.browser.find_elements(By.PARTIAL_LINK_TEXT, '合肥新闻')), 2)
        self.browser.execute_script("q.id='合肥'; document.querySelector('input').name='表格'")
        self.assertEqual(self.browser.find_element(By.ID, '合肥').get_attribute('name'), '表格')
        self.assertEqual(self.browser.find_element(By.NAME, '表格').get_attribute('id'), '合肥')

    def test_relative_xpath_and_shadow_boundary(self):
        b = self.browser
        second = b.find_elements(By.CSS_SELECTOR, 'li')[1]
        self.assertEqual(second.find_element(By.XPATH, './a').text, '合肥新闻二')
        self.assertEqual(b.find_elements(By.ID, 'shadow'), [])
        self.assertEqual(b.find_element(By.ID, 'host').shadow_root.find_element(By.ID, 'shadow').text, 'Shadow')

    def test_explicit_nested_frames_parent_and_default(self):
        b = self.browser
        b.switch_to.frame('outer')
        self.assertEqual(b.find_element(By.TAG_NAME, 'h1').text, 'Outer')
        b.switch_to.frame(0)
        self.assertEqual(b.find_element(By.TAG_NAME, 'h2').text, 'Nested')
        b.switch_to.parent_frame()
        self.assertEqual(b.find_element(By.TAG_NAME, 'h1').text, 'Outer')
        b.switch_to.default_content()
        self.assertEqual(b.find_element(By.TAG_NAME, 'h1').text, '本地新闻')

    def test_dynamic_iframe_srcdoc_renders(self):
        b = self.browser
        b.execute_script("const f=document.createElement('iframe'); f.id='dynamic'; f.srcdoc='<h2 id=ready>Dynamic</h2>'; document.body.append(f)")
        b.switch_to.frame(b.find_element(By.ID, 'dynamic'))
        b.implicitly_wait(1)
        self.assertEqual(b.find_element(By.ID, 'ready').text, 'Dynamic')

    def test_implicit_wait_and_missing_element(self):
        b = self.browser
        b.implicitly_wait(1)
        b.execute_script("setTimeout(()=>document.body.insertAdjacentHTML('beforeend','<p id=late>Ready</p>'),150)")
        self.assertEqual(b.find_element(By.ID, 'late').text, 'Ready')
        b.implicitly_wait(0)
        self.assertEqual(b.find_elements(By.ID, 'missing'), [])
        with self.assertRaises(NoSuchElementException):
            b.find_element(By.ID, 'missing')

    def test_prompt_text_accept_and_dismiss(self):
        b = self.browser
        b.find_element(By.ID, 'prompt').click()
        self.assertEqual(b.switch_to.alert.text, '姓名')
        b.switch_to.alert.send_keys('合肥')
        b.switch_to.alert.accept()
        self.assertEqual(b.execute_script('return document.body.dataset.answer'), '合肥')
        b.find_element(By.ID, 'prompt').click()
        b.switch_to.alert.dismiss()
        self.assertEqual(b.execute_script('return document.body.dataset.answer'), 'null')

    def test_script_nested_arguments_null_and_error_recovery(self):
        b = self.browser
        field = b.find_element(By.ID, 'q')
        result = b.execute_script('return {node:arguments[0].items[0], values:[null,false,0,"中文"]}', {'items': [field]})
        self.assertEqual(result['node'].get_attribute('id'), 'q')
        self.assertEqual(result['values'], [None, False, 0, '中文'])
        self.assertIsNone(b.execute_script('return undefined'))
        with self.assertRaises(JavascriptException):
            b.execute_script("throw new Error('fixture-error')")
        self.assertEqual(b.execute_async_script('const done=arguments[arguments.length-1]; setTimeout(()=>done(42),20)'), 42)

    def test_multiple_select_preserves_previous_selection(self):
        select = Select(self.browser.find_element(By.ID, 'multi'))
        select.select_by_value('a')
        select.select_by_value('b')
        select.select_by_index(0)
        select.select_by_visible_text('乙')
        with self.assertRaises(NoSuchElementException):
            select.select_by_value('missing')
        self.assertEqual([option.get_attribute('value') for option in select.all_selected_options], ['a', 'b'])

    def test_multiple_unicode_file_upload(self):
        paths = [self.root / '合肥.txt', self.root / 'second.txt']
        for index, path in enumerate(paths):
            path.write_text(f'内容{index}', encoding='utf-8')
        element = self.browser.find_element(By.ID, 'upload')
        element.send_keys('\n'.join(map(str, paths)))
        result = self.browser.execute_async_script('const done=arguments[arguments.length-1]; Promise.all(Array.from(arguments[0].files).map(async f=>[f.name,await f.text()])).then(done)', element)
        self.assertEqual(result, [['合肥.txt', '内容0'], ['second.txt', '内容1']])

    def test_persistent_cookie_and_profile_isolation(self):
        b = self.browser
        b.add_cookie({'name': 'persist', 'value': 'yes', 'expiry': int(time.time()) + 3600, 'sameSite': 'Lax'})
        b.quit()
        reopened = self.launch('profile')
        reopened.get(self.url)
        self.assertEqual([c['value'] for c in reopened.get_cookies() if c['name'] == 'persist'], ['yes'])
        other = self.launch('other')
        other.get(self.url)
        self.assertEqual(other.get_cookies(), [])
        reopened.delete_all_cookies()
        self.assertEqual(reopened.get_cookies(), [])

    def test_stale_after_navigation_and_closed_window(self):
        b = self.browser
        stale = b.find_element(By.ID, 'q')
        original = b.current_window_handle
        b.get(self.url + '/second')
        with self.assertRaises(StaleElementReferenceException):
            stale.get_attribute('value')
        b.find_element(By.ID, 'popup').click()
        WebDriverWait(b, 3).until(lambda d: len(d.window_handles) == 2)
        popup = next(h for h in b.window_handles if h != original)
        b.switch_to.window(popup)
        b.close()
        with self.assertRaises(NoSuchWindowException):
            b.switch_to.window(popup)
        b.switch_to.window(original)
        self.assertEqual(b.title, 'Second')
        b.quit()
        b.quit()
        with self.assertRaises(InvalidSessionIdException):
            b.get(self.url)

    def test_visibility_checkbox_attributes_and_screenshot(self):
        b = self.browser
        self.assertFalse(b.find_element(By.ID, 'hidden').is_displayed())
        self.assertFalse(b.find_element(By.ID, 'disabled').is_enabled())
        checkbox = b.find_element(By.ID, 'check')
        self.assertFalse(checkbox.is_selected())
        checkbox.click()
        self.assertTrue(checkbox.is_selected())
        self.assertEqual(checkbox.get_attribute('checked'), 'true')
        self.assertGreater(checkbox.rect['width'], 0)
        target = self.root / '元素截图.png'
        checkbox.screenshot(target)
        self.assertTrue(target.read_bytes().startswith(b'\x89PNG\r\n\x1a\n'))

    def test_window_resize_changes_page_layout(self):
        b = self.browser
        before = b.execute_script('return innerWidth')
        b.set_window_size(900, 700)
        size = WebDriverWait(b, 3).until(lambda d: d.get_window_size() if d.get_window_size()['width'] == 900 else False)
        self.assertEqual((size['width'], size['height']), (900, 700))
        self.assertLess(b.execute_script('return innerWidth'), before)

    def test_browser_image_retry_and_real_png_screenshot(self):
        from test_download_image import PNG, utils
        from types import SimpleNamespace
        owner = SimpleNamespace(browser=self.browser, print_and_log=lambda *args: None)
        utils.download_image(owner, self.url + "/browser-image?x='", self.root)
        saved, = self.root.glob('*.png')
        self.assertEqual(saved.read_bytes(), PNG)
        saved.unlink()
        self.browser.execute_script("window.fetch = () => Promise.reject(new Error('fixture'))")
        utils.download_image(owner, self.url + "/browser-image.jpg", self.root,
                             self.browser.find_element(By.ID, 'q'))
        screenshot, = self.root.glob('*.png')
        self.assertTrue(screenshot.read_bytes().startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertNotEqual(screenshot.read_bytes(), PNG)

    def test_sequential_same_name_downloads_keep_both_files(self):
        self.server.release.set()
        for index in (1, 2):
            self.browser.find_element(By.ID, f'd{index}').click()
            WebDriverWait(self.browser, 5).until(lambda _: len(list((self.root / 'downloads').glob('*.txt'))) == index)
        self.assertEqual(sorted(p.read_text() for p in (self.root / 'downloads').glob('*.txt')), ['download-one', 'download-two'])


class DownloadConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_overlapping_same_name_downloads_preserve_contents(self):
        # A barrier makes both Playwright download streams overlap without relying
        # on Chrome's automatic-download policy or local HTTP timing.
        from _playwright_runtime import Runtime
        with tempfile.TemporaryDirectory(prefix='easyspider-download-race-') as folder:
            runtime = Runtime(None)
            runtime.downloads = Path(folder)
            barrier = asyncio.Barrier(2)

            class Download:
                suggested_filename = 'same.txt'

                def __init__(self, content):
                    self.content = content

                async def save_as(self, path):
                    await barrier.wait()
                    Path(path).write_text(self.content, encoding='utf-8')

            await asyncio.wait_for(asyncio.gather(
                runtime.save_download(Download('first')),
                runtime.save_download(Download('second'))), timeout=3)
            self.assertEqual(runtime.download_errors, [])
            self.assertEqual(sorted(p.read_text(encoding='utf-8') for p in Path(folder).glob('*.txt')),
                             ['first', 'second'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
