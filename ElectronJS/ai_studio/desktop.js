const {BrowserWindow, app} = require('electron');
const fs = require('node:fs');
const path = require('node:path');
const {spawn} = require('node:child_process');
const readline = require('node:readline');

let service, starting, studio, quitting = false;

function resourceRoot() {
    if (app.isPackaged) return process.resourcesPath;
    return path.resolve(__dirname, '..', '..');
}

function studioSourceRoot() {
    if (app.isPackaged) return path.join(process.resourcesPath, 'app', 'ai_studio');
    return __dirname;
}

function executorPath(chrome) {
    if (process.env.EASYSPIDER_EXECUTOR && fs.existsSync(process.env.EASYSPIDER_EXECUTOR)) {
        return path.resolve(process.env.EASYSPIDER_EXECUTOR);
    }
    const candidates = process.platform === 'win32'
        ? [path.join(path.dirname(chrome), 'easyspider_executestage.exe'),
            path.join(resourceRoot(), 'chrome_win64', 'easyspider_executestage.exe')]
        : process.platform === 'darwin'
            ? [path.join(__dirname, 'easyspider_executestage'),
                path.join(resourceRoot(), 'app', 'easyspider_executestage'),
                path.join(resourceRoot(), 'easyspider_executestage')]
            : [path.join(path.dirname(chrome), 'easyspider_executestage'),
                path.join(resourceRoot(), 'chrome_linux64', 'easyspider_executestage')];
    return candidates.find(candidate => fs.existsSync(candidate)) || '';
}

function serverExecutable() {
    const configured = process.env.EASYSPIDER_AI_STUDIO_SERVER;
    if (configured && fs.existsSync(configured)) return path.resolve(configured);
    const name = process.platform === 'win32' ? 'ai_studio_server.exe' : 'ai_studio_server';
    const candidates = [
        path.join(resourceRoot(), 'ai_studio_server', name),
        path.join(resourceRoot(), 'ai_studio_server', 'ai_studio_server', name),
    ];
    return candidates.find(candidate => fs.existsSync(candidate)) || '';
}

function interpreters() {
    if (process.env.EASYSPIDER_AI_PYTHON) return [process.env.EASYSPIDER_AI_PYTHON];
    const exe = process.platform === 'win32' ? 'python.exe' : 'bin/python';
    const candidates = [path.join(__dirname, 'python', exe)];
    for (const dir of (process.env.PATH || '').split(path.delimiter)) {
        if (dir) candidates.push(path.resolve(dir, 'envs', 'easyspider', exe));
    }
    if (process.env.CONDA_PREFIX) candidates.push(path.join(process.env.CONDA_PREFIX, exe));
    return [...new Set(candidates.filter(p => fs.existsSync(p))), process.platform === 'win32' ? 'python' : 'python3'];
}

function launch(command, dataRoot, chrome) {
    return new Promise((resolve, reject) => {
        const child = spawn(command[0], command.slice(1), {
            cwd: __dirname, windowsHide:true, stdio:['pipe','pipe','pipe'],
            env:{...process.env, EASYSPIDER_DATA_DIR:dataRoot,
                EASYSPIDER_STUDIO_DATA:path.join(dataRoot,'Data','ai_studio'),
                EASYSPIDER_APP_RESOURCES:resourceRoot(),
                EASYSPIDER_STUDIO_SOURCE:studioSourceRoot(),
                EASYSPIDER_EXECUTE_DIR:resourceRoot(),
                EASYSPIDER_EXECUTOR:executorPath(chrome),
                AI_RPA_CHROME_BINARY:chrome}
        });
        service = child;
        let ready = false, tail = '';
        const timer = setTimeout(() => { child.kill(); reject(new Error('启动超时')); }, 25000);
        child.stderr.on('data', chunk => { tail = (tail + chunk.toString()).slice(-480); });
        readline.createInterface({input:child.stdout}).on('line', line => {
            const match = /^STUDIO_READY (\d+)$/.exec(line);
            if (match && !ready) {
                ready = true;
                clearTimeout(timer);
                resolve('http://127.0.0.1:' + match[1]);
            }
        });
        child.once('error', err => { clearTimeout(timer); reject(err); });
        child.once('close', () => {
            clearTimeout(timer);
            if (service === child) {
                service = null;
                if (ready) starting = null;
                if (ready && studio && !quitting) studio.close();
            }
            if (!ready) reject(new Error(tail.trim() || '工作台服务未能启动'));
        });
    });
}

async function start(dataRoot, chrome) {
    let failure;
    const bundled = serverExecutable();
    if (bundled) {
        try { return await launch([bundled, '--port', '0', '--desktop'], dataRoot, chrome); }
        catch (err) { failure = err; }
    }
    for (const python of interpreters()) {
        if (quitting) throw new Error('EasySpider is quitting');
        try { return await launch([python, '-X', 'utf8', '-B', '-u', path.join(__dirname, 'server.py'),
            '--port', '0', '--desktop'], dataRoot, chrome); }
        catch (err) { failure = err; }
    }
    throw new Error('AI Studio requires a bundled server or EASYSPIDER_AI_PYTHON.\\n' + failure.message);
}

exports.open = async function(main, dataRoot, chrome, icon) {
    starting ||= start(dataRoot, chrome).catch(err => { starting = null; throw err; });
    const origin = await starting;
    if (studio) { studio.show(); studio.focus(); return; }
    const win = new BrowserWindow({width:1260, height:860, minWidth:760, minHeight:600,
        icon, show:false, backgroundColor:'#ffffff',
        webPreferences:{sandbox:true, contextIsolation:true, nodeIntegration:false}});
    studio = win;
    win.webContents.setWindowOpenHandler(() => ({action:'deny'}));
    win.webContents.on('will-navigate', (event, url) => {
        if (new URL(url).origin !== origin) event.preventDefault();
    });
    win.on('closed', () => {
        studio = null;
        if (!quitting && !main.isDestroyed()) main.show();
    });
    try {
        await win.loadURL(origin);
        if (!win.isDestroyed()) { win.show(); main.hide(); }
    } catch (err) {
        if (!win.isDestroyed()) win.destroy();
        throw err;
    }
};

exports.stop = function() {
    quitting = true;
    if (service) service.stdin.end();
};
