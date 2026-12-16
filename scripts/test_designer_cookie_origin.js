// Exercise the production connection handler with in-memory clients only.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const {EventEmitter} = require('node:events');
const {test} = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../ElectronJS/main.js'), 'utf8');
const handler = source.slice(source.indexOf('const designerOrigin ='), source.indexOf('wss.on("error"'));
const server_address = 'http://127.0.0.1:8074';
function connect(origin) {
    const wss = new EventEmitter();
    const ws = new EventEmitter();
    const context = {wss, URL, server_address, socket_flowchart: null,
        console: {log() {}}, beginInvoke: async msg => { context.invoked = msg.type; }};
    vm.runInNewContext(handler, context);
    ws.close = code => { context.code = code; };
    wss.emit('connection', ws, {headers: {origin}});
    return {context, ws, send: ws.listeners('message')[0]};
}

test('Only the configured origin can register the flowchart or request cookies', async () => {
    for (const origin of [undefined, 'null', 'https://example.org', 'http://127.0.0.1:8075']) {
        for (const message of [{type: '0', message: {id: '2'}}, {type: '7'}]) {
            const {context, send} = connect(origin);
            await send(JSON.stringify(message));
            assert.equal(context.code, 1008);
            assert.equal(context.socket_flowchart, null);
            assert.equal(context.invoked, undefined);
        }
    }
    const {ws, context, send} = connect(server_address);
    await send(JSON.stringify({type: 0, message: {id: 2}}));
    assert.equal(context.socket_flowchart, ws);
    await send(JSON.stringify({type: 7}));
    assert.equal(context.invoked, 7);
});

test('Malformed messages close the client without throwing', async () => {
    for (const payload of ['{', 'null', '{"type":0}']) {
        const {context, send} = connect(server_address);
        await send(payload);
        assert.ok([1007, 1008].includes(context.code));
    }
});
