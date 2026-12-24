// 前端模組的 export 至少要有一個其他檔案使用，否則是沒用到的程式碼（或應該拿掉 export）
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';

const root = new URL('../../', import.meta.url);
const files = (dir, ext) => readdirSync(new URL(dir, root)).filter((f) => f.endsWith(ext)).map((f) => dir + f);
const read = (f) => readFileSync(new URL(f, root), 'utf8');

test('沒有沒人使用的 export', () => {
  const modules = files('assets/js/', '.js');
  const users = [...modules, ...files('scripts/', '.mjs'), ...files('tests/js/', '.mjs')].map((f) => [f, read(f)]);
  const unused = [];
  for (const f of modules) {
    for (const [, name] of read(f).matchAll(/^export (?:async )?(?:function|const|let|class) ([\w$]+)/gm)) {
      const word = new RegExp(`(?<![\\w$])${name.replace(/\$/g, '\\$')}(?![\\w$])`);
      if (!users.some(([g, text]) => g !== f && word.test(text))) unused.push(`${f}: ${name}`);
    }
  }
  assert.deepEqual(unused, []);
});
