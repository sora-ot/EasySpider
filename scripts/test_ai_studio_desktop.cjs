const fs = require('node:fs');
const path = require('node:path');
const net = require('node:net');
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
  const write = (file,data) => {
    const dst = path.join(tmp,file);
    fs.mkdirSync(path.dirname(dst),{recursive:true});
    fs.writeFileSync(dst,data);
  };
  let app;
  try {
    for (const name of ['server.js','mime.json','favicon.ico','playwright_browser.js','package.json','src/index.html','src/index.js',
      'src/js/preload.js','src/js/jquery-3.4.1.min.js','src/js/vue.global.js','src/locale/en/strings.js','src/locale/zh/strings.js','src/bootstrap/css/bootstrap.css']) {
      write(name,fs.readFileSync(path.join(root,name)));
    }
    write('ai_studio/desktop.js',"module.exports = require('../../ai_studio/desktop.js');");
    const main = fs.readFileSync(path.join(root,'main.js'),'utf8');
    write('main.js',main.replace('const websocket_port = 8084;', 'const websocket_port = '+await freePort()+';'));
    const links = 'https://example.com/';
    write('tasks/0.json',JSON.stringify({id:0,name:'Studio demo',links,desc:'',graph:[{option:0,sequence:[1]},{option:1,parameters:{links}}]}));
    write('config.json',JSON.stringify({copyright:1,lang:'zh',webserver_address:'http://127.0.0.1',webserver_port:await freePort(),user_data_folder:'./user_data'}));
    write('Data/ai_studio/.env','');
    const env = {...process.env, NODE_ENV:'development'};
    delete env.ELECTRON_RUN_AS_NODE;
    delete env.EASYSPIDER_STUDIO_DATA;
    app = await _electron.launch({executablePath:require(path.join(root,'node_modules/electron')),args:['--user-data-dir='+path.join(tmp,'user'),tmp],cwd:tmp,
      env,timeout:18000});
    const page = await app.firstWindow({timeout:10000});
    page.setDefaultTimeout(7000);
    const btn = page.getByText('AI 流程工作台',{exact:true});
    await page.waitForSelector('[data-v-app]');
    await btn.waitFor();
    const box = await btn.boundingBox();
    assert(box.y+box.height <= await page.evaluate(()=>innerHeight));
    const next = app.waitForEvent('window',{timeout:25000});
    await btn.click();
    const studio = await next;
    studio.setDefaultTimeout(8000);
    await studio.click('#import-task');
    await studio.click('.library-row');
    await studio.click('#import-confirm');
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
    console.log('PASS Electron launcher -> import -> sync -> queryTasks -> return to launcher');
  } finally {
    if (app) await app.close();
    if (path.dirname(tmp)===root && path.basename(tmp).startsWith('.studio-smoke-'))
      fs.rmSync(tmp,{recursive:true,force:true,maxRetries:15,retryDelay:150});
  }
}
smoke().catch(error=>{console.error(error);process.exitCode=1;});
