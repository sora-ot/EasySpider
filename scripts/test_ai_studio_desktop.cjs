const fs = require('node:fs');
const path = require('node:path');
const net = require('node:net');
const http = require('node:http');
const assert = require('node:assert/strict');
const root = path.resolve(__dirname,'../ElectronJS');
const {_electron} = require(path.join(root, 'node_modules/playwright-core'));
async function freePort(){
  const s = net.createServer();
  await new Promise(resolve=>s.listen(0,'127.0.0.1',resolve));
  const port = s.address().port;
  await new Promise(resolve=>s.close(resolve));
  return port;
}
async function smoke() {
  const tmp = fs.mkdtempSync(path.join(root,'.studio-smoke-'));
  const fixture = http.createServer((req, res) => {
    res.writeHead(200, {'Content-Type':'text/html; charset=utf-8'});
    res.end('<h1>Desktop replay sample</h1>');
  });
  const write = (file,data) => {
    const dst = path.join(tmp,file);
    fs.mkdirSync(path.dirname(dst),{recursive:true});
    fs.writeFileSync(dst,data);
  };
  let app;
  try {
    await new Promise(resolve => fixture.listen(0, '127.0.0.1', resolve));
    for (const name of ['server.js','mime.json','favicon.ico','playwright_browser.js','package.json','src/index.html','src/index.js',
      'src/js/preload.js','src/js/jquery-3.4.1.min.js','src/js/vue.global.js','src/locale/en/strings.js','src/locale/zh/strings.js','src/bootstrap/css/bootstrap.css',
      'src/img/zju.png','src/img/nuslogo.png','src/img/xidian.png']) {
      write(name,fs.readFileSync(path.join(root,name)));
    }
    // Keep the real bundled browser outside the disposable app's profile and tasks.
    write('ai_studio/desktop.js', `
      const path = require('node:path');
      const desktop = require('../../ai_studio/desktop.js');
      exports.stop = desktop.stop;
      exports.open = (main, data, chrome, icon) => {
        const binary = path.relative(path.dirname(__dirname), chrome);
        return desktop.open(main, data, path.resolve(__dirname, '../..', binary), icon);
      };
    `);
    const main = fs.readFileSync(path.join(root,'main.js'),'utf8');
    write('main.js',main.replace('const websocket_port = 8084;', 'const websocket_port = '+await freePort()+';'));
    const links = 'http://127.0.0.1:'+fixture.address().port+'/';
    write('tasks/0.json',JSON.stringify({id:0,name:'Studio demo',links,desc:'',outputFormat:'csv',graph:[
      {option:0,sequence:[1,2]}, {option:1,parameters:{links}},
      {option:3,parameters:{params:[{name:'title',relativeXPath:'//h1'}]}}
    ]}));
    write('config.json',JSON.stringify({copyright:1,lang:'zh',webserver_address:'http://127.0.0.1',webserver_port:await freePort(),user_data_folder:'./user_data'}));
    write('Data/ai_studio/.env','');
    const env = {...process.env, NODE_ENV:'development'};
    delete env.ELECTRON_RUN_AS_NODE;
    delete env.EASYSPIDER_STUDIO_DATA;
    app = await _electron.launch({executablePath:require(path.join(root,'node_modules/electron')),args:['--user-data-dir='+path.join(tmp,'user'),tmp],cwd:tmp,
      env,timeout:18000});
    const page = await app.firstWindow({timeout:10000});
    page.setDefaultTimeout(7000);
    await page.waitForSelector('[data-v-app]');
    const home = new URL(page.url());
    const normalSize = await app.evaluate(({BrowserWindow}) => BrowserWindow.getAllWindows()[0].getContentSize());
    for (const [lang, height] of [['zh',normalSize[1]],['en',600],['zh',500],['en',normalSize[1]],['zh',normalSize[1]]]) {
      await app.evaluate(({BrowserWindow}, size) => BrowserWindow.getAllWindows()[0].setContentSize(...size),
        [normalSize[0], height]);
      home.searchParams.set('lang', lang);
      await page.goto(home.toString());
      await page.waitForSelector('.launcher');
      await page.waitForFunction(() => document.images.length === 3 && [...document.images].every(img=>img.naturalWidth));
      const bounds = await page.evaluate(() => ({
        overflow: document.scrollingElement.scrollHeight - innerHeight,
        buttons: document.querySelectorAll('.launcher .btn').length,
        visible: [...document.querySelectorAll('.launcher img, .launcher .btn')].every(el => {
          const r = el.getBoundingClientRect();
          return r.top >= 0 && r.bottom <= innerHeight && r.left >= 0 && r.right <= innerWidth && r.height > 0;
        })
      }));
      assert.deepEqual(bounds, {overflow:0,buttons:3,visible:true}, lang + ' ' + height);
    }
    console.log('PASS English and Chinese launcher: all three buttons and logos fit without scrolling');
    const btn = page.getByText('AI 流程工作台',{exact:true});
    const next = app.waitForEvent('window',{timeout:25000});
    await btn.click();
    const studio = await next;
    studio.setDefaultTimeout(8000);
    await studio.click('#import-task');
    await studio.click('.library-row');
    await studio.click('#import-confirm');
    // Exercise the real Electron -> server --desktop -> executor pipe chain.
    studio.once('dialog', dialog => dialog.accept());
    const idleLabel = await studio.textContent('#replay');
    const [response, controls] = await Promise.all([
      studio.waitForResponse(res => res.url().endsWith('/api/replay'), {timeout:45000}),
      studio.click('#replay').then(() => studio.evaluate(() => ({
        label: document.querySelector('#replay').textContent,
        locked: ['replay', 'sync', 'save', 'propose-edit'].every(id => document.getElementById(id).disabled),
        canInspect: !document.querySelector('#workflow-expand').disabled
      })))
    ]);
    const result = await response.json();
    assert.equal(result.verdict?.passed, true, JSON.stringify(result.verdict || result.error));
    assert.deepEqual(result.execution.rows, [{title:'Desktop replay sample'}]);
    assert.match(controls.label, /回放中.*\d+ 秒/);
    assert.ok(controls.locked && controls.canInspect);
    await studio.waitForSelector('#replay:enabled');
    assert.equal(await studio.textContent('#replay'), idleLabel);
    assert.equal(await studio.isEnabled('#propose-edit'), true);
    assert.equal(await studio.isEnabled('#save'), true);
    await studio.click('#sync');
    await studio.waitForFunction(()=>document.querySelector('#sync').textContent.includes('#1'));
    const ids = await page.evaluate(()=>fetch('/queryTasks').then(r=>r.json()).then(data=>data.map(t=>t.id)));
    assert.deepEqual(ids.sort(),[0,1]);
    await app.evaluate(({BrowserWindow}) => {
      const child = BrowserWindow.getAllWindows().find(win => win.isVisible());
      child.close();
    });
    await page.waitForFunction(() => document.visibilityState === 'visible');
    assert(await app.evaluate(({BrowserWindow})=>BrowserWindow.getAllWindows().length === 1));
    console.log('PASS Electron launcher -> import -> isolated replay -> sync -> queryTasks -> return to launcher');
  } finally {
    fixture.close();
    if (app) await app.close();
    if (path.dirname(tmp)===root && path.basename(tmp).startsWith('.studio-smoke-'))
      fs.rmSync(tmp,{recursive:true,force:true,maxRetries:15,retryDelay:150});
  }
}
smoke().catch(error=>{console.error(error);process.exitCode=1;});
