const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const files = [
  'Extension/manifest_v3/src/content-scripts/global.js',
  'ElectronJS/EasySpider_en/content-scripts/global.js',
  'ElectronJS/EasySpider_zh/content-scripts/global.js',
];

for (const file of files) {
  const source = fs.readFileSync(file, 'utf8');
  const helper = source.match(/function getOwnText\(node\) \{[\s\S]*?\n\}/);
  assert.ok(helper, `${file} contains getOwnText`);
  assert.equal((source.match(/ndText = getOwnText\(nd\);/g) || []).length, 3,
    `${file} applies own-text formatting in each designer path`);
  const getOwnText = vm.runInNewContext(`(${helper[0]})`);

  const node = { childNodes: [
    { nodeType: 3, textContent: '  3.0  ' },
    { nodeType: 1, textContent: 'ignored descendant text' },
    { nodeType: 3, textContent: '\n out of 5 stars\t' },
  ] };
  assert.equal(getOwnText(node), '3.0 out of 5 stars', `${file} keeps word boundaries`);
  assert.equal(getOwnText({ childNodes: [
    { nodeType: 3, textContent: '  ' },
    { nodeType: 1, textContent: 'descendant only' },
  ] }), '', `${file} leaves whitespace-only own text empty`);
  console.log(`PASS ${file}`);
}
