// Extended recorder contracts using the same initialization script as the designer.
const {test} = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const {launchBrowser, By, Select, trialTarget, findTrialTarget} = require('../ElectronJS/playwright_browser');

async function fixture(t) {
    const server = http.createServer((req, res) => {
        res.writeHead(200, {'Content-Type': 'text/html; charset=utf-8'});
        res.end(`<!doctype html><title>本地设计器</title><input id="合肥">
            <select id="multi" multiple><option value="a">甲</option><option value="b">乙</option></select>
            <div id="host"></div><script>
            host.attachShadow({mode:'open'}).innerHTML='<button id="inside">Shadow</button>';
            </script>`);
    });
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    let driver;
    t.after(async () => {
        if (driver) await driver.quit();
        server.closeAllConnections();
        await new Promise(resolve => server.close(resolve));
    });
    driver = await launchBrowser({
        executablePath: path.resolve(__dirname, '../ElectronJS/chrome_win64/chrome.exe'),
        headless: true,
        initScript: fs.readFileSync(path.resolve(__dirname, '../ElectronJS/stealth.min.js'), 'utf8'),
    });
    await driver.get('http://127.0.0.1:' + server.address().port);
    return driver;
}

test('Designer trial uses one target, including loop rows, and ignores recorder suggestions', {timeout: 20000}, async t => {
    const driver = await fixture(t);
    await driver.executeScript(`
        document.body.insertAdjacentHTML('beforeend', '<ul><li><b>A</b></li><li><b>B</b></li></ul>');
        document.body.insertAdjacentHTML('beforeend', '<button hidden id="hidden">X</button>');
    `);
    const lookup = (p, parent) => findTrialTarget(driver, trialTarget(p, parent));
    await assert.rejects(lookup({xpath: '//missing', allXPaths: ['//input']}), {name:'NoSuchElementError'});
    const el = await lookup({xpath: '//missing', fallbackXPaths: ['//absent', '//input', '//select']});
    assert.equal(await el.getAttribute('id'), '合肥');
    const hidden = await lookup({xpath: '//button', fallbackXPaths: ['//input']});
    assert.equal(await hidden.getAttribute('id'), 'hidden');
    const parent = {loopType: 2, pathList: '//absent\n//li[2]', pathListFallbackXPaths:[['//li'], ['//input']]};
    const child = await lookup({relativeXPath:'/missing', fallbackXPaths:['/b']}, parent);
    assert.equal(await child.getText(), 'A');
    await assert.rejects(lookup({xpath:'//[', fallbackXPaths:['//input']}));
});

test('Unicode selector, input and nested script argument', {timeout: 15000}, async t => {
    const driver = await fixture(t);
    const field = await driver.findElement(By.id('合肥'));
    await field.sendKeys('新闻标题');
    assert.equal(await field.getAttribute('value'), '新闻标题');
    assert.equal(await driver.executeScript('return arguments[0].field.value', {field}), '新闻标题');
});

test('Desktop resize changes the layout viewport', {timeout: 15000}, async t => {
    const driver = await fixture(t);
    const before = await driver.executeScript('return innerWidth');
    await driver.manage().window().setRect({width: 900, height: 700});
    await driver.wait(async () => (await driver.manage().window().getRect()).width === 900, 3000);
    const after = await driver.executeScript('return innerWidth');
    assert.ok(after !== before && after <= 900, `innerWidth did not follow the window: ${before} -> ${after}`);
});

test('Repeated select retains both choices in a multiple select', {timeout: 15000}, async t => {
    const driver = await fixture(t);
    const select = new Select(await driver.findElement(By.id('multi')));
    await select.selectByValue('a');
    await select.selectByValue('b');
    await select.selectByVisibleText('甲');
    await select.selectByIndex(1);
    await assert.rejects(select.selectByValue('missing'), {name: 'NoSuchElementError'});
    assert.deepEqual(await driver.executeScript('return Array.from(document.querySelectorAll("#multi option:checked"),o=>o.value)'), ['a','b']);
});

test('Ordinary CSS lookup retains Selenium shadow DOM boundary', {timeout: 15000}, async t => {
    const driver = await fixture(t);
    assert.equal((await driver.findElements(By.id('inside'))).length, 0);
    assert.equal(await driver.executeScript('return document.querySelector("#host").shadowRoot.querySelector("#inside").textContent'), 'Shadow');
});

test('New srcdoc frames render after the designer init script', {timeout: 15000}, async t => {
    const driver = await fixture(t);
    await driver.executeScript(`const frame = document.createElement('iframe');
        frame.srcdoc = '<h1>Dynamic</h1>';
        document.body.append(frame);`);
    await driver.switchTo().frame(await driver.findElement(By.tagName('iframe')));
    await driver.manage().setTimeouts({implicit: 2000});
    assert.equal(await (await driver.findElement(By.tagName('h1'))).getText(), 'Dynamic');
});

test('Concurrent designer downloads preserve existing files and discard failed partial files',
    {timeout: 15000}, async t => {
    const driver = await fixture(t);
    const directory = fs.mkdtempSync(path.join(driver.profile, 'download-test-'));
    fs.writeFileSync(path.join(directory, 'same.txt'), 'old');
    const save = content => driver.saveDownload({
        suggestedFilename: () => 'same.txt',
        saveAs: async file => {
            await fs.promises.writeFile(file, content);
            if (!content) throw new Error('download failed');
        }
    }, directory);
    await Promise.all([save('first'), save('second')]);
    await assert.rejects(save(''), /download failed/);
    const files = fs.readdirSync(directory).sort();
    assert.deepEqual(files, ['same.txt', 'same_2.txt', 'same_3.txt']);
    assert.equal(fs.readFileSync(path.join(directory, 'same.txt'), 'utf8'), 'old');
    assert.deepEqual(files.slice(1).map(f => fs.readFileSync(path.join(directory, f), 'utf8')).sort(),
        ['first', 'second']);
});
