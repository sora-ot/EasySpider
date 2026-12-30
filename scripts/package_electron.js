// Package the Electron application without invoking Forge's in-place npm prune.
// The release scripts add the platform AI Studio service after this step.
const fs = require('node:fs');
const path = require('node:path');
const {createRequire} = require('node:module');

const root = path.resolve(__dirname, '..');
const appDir = path.join(root, 'ElectronJS');
const appRequire = createRequire(path.join(appDir, 'package.json'));
const packager = appRequire('electron-packager');

function argument(name, fallback) {
    const prefix = `--${name}=`;
    const item = process.argv.find(value => value.startsWith(prefix));
    return item ? item.slice(prefix.length) : fallback;
}

const platform = argument('platform', process.platform);
const arch = argument('arch', process.arch);
const out = path.resolve(argument('out', path.join(appDir, 'out')));
const electronVersion = JSON.parse(
    fs.readFileSync(path.join(appDir, 'node_modules', 'electron', 'package.json'), 'utf8'),
).version;

function findElectronArchive(directory, name) {
    if (!directory || !fs.existsSync(directory)) return null;
    for (const item of fs.readdirSync(directory, {withFileTypes: true})) {
        const candidate = path.join(directory, item.name);
        if (item.isFile() && item.name === name) return candidate;
        if (item.isDirectory()) {
            const found = findElectronArchive(candidate, name);
            if (found) return found;
        }
    }
    return null;
}

const electronArchive = findElectronArchive(
    process.env.LOCALAPPDATA ? path.join(process.env.LOCALAPPDATA, 'electron', 'Cache') : '',
    `electron-v${electronVersion}-win32-x64.zip`,
);

const extraResource = [
    'easyspider_executestage.py', 'constants.py', 'utils.py', 'myChrome.py',
    'playwright_driver.py', 'frame_context.py', 'playwright_antidetect.py',
    '_playwright_runtime.py',
].map(name => path.join(root, 'ExecuteStage', name));

function ignored(file) {
    const relative = file.split(path.sep).join('/').replace(/^\/+/, '');
    if (!relative) return false;
    return /(^|\/)(Data|tasks|execution_instances|user_data|TempUserDataFolder|ai_studio_server|build_ai_studio_server|debug\.log)(\/|$)/.test(relative)
        || /(^|\/)(chromedriver[^/]*|__pycache__)(\/|$)/.test(relative);
}

(async () => {
    fs.mkdirSync(out, {recursive: true});
    const packages = await packager({
        dir: appDir,
        out,
        name: 'EasySpider',
        executableName: 'EasySpider',
        electronVersion,
        ...(electronArchive ? {electronZipDir: path.dirname(electronArchive)} : {}),
        platform,
        arch,
        asar: false,
        overwrite: true,
        icon: path.join(appDir, platform === 'darwin' ? 'favicon.icns' : 'favicon.ico'),
        extraResource,
        ignore: ignored,
    });
    process.stdout.write(JSON.stringify({platform, arch, packages}) + '\n');
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
