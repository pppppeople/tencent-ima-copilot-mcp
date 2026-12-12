const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');
const { webcrypto } = require('node:crypto');

const root = path.resolve(__dirname, '..');
const turn = () => new Promise(resolve => setImmediate(resolve));

function browser(post, digest) {
  const window = {
    fetch: async (url, init) => {
      if (url === 'http://127.0.0.1:8787/ima-auth') {
        return post(JSON.parse(init.body));
      }
      return { ok: true };
    },
  };
  const context = vm.createContext({
    window,
    fetch: (...args) => window.fetch(...args),
    XMLHttpRequest: function () {},
    TextEncoder,
    crypto: { subtle: { digest } },
    console: { info() {}, warn() {} },
    alert() {},
    location: { href: 'https://ima.qq.com/' },
  });
  function capture(bkn, body) {
    return window.fetch('https://ima.qq.com/cgi-bin/assistant/qa', {
      headers: { 'x-ima-bkn': bkn, 'x-ima-cookie': 'dummy-cookie' },
      body: JSON.stringify(body),
    });
  }
  return { context, capture };
}

test('extension writes rotating credentials in capture order', async () => {
  const digests = [];
  const posts = [];
  const acknowledgments = [];
  const { context, capture } = browser(
    ({ bkn }) => new Promise(resolve => {
      posts.push(bkn);
      acknowledgments.push(resolve);
    }),
    (...args) => new Promise(resolve => {
      digests.push(async () => resolve(await webcrypto.subtle.digest(...args)));
    })
  );
  vm.runInContext(
    fs.readFileSync(path.join(root, 'chrome-extension/ima-auth-listener.js'), 'utf8'),
    context
  );

  await capture('older');
  await capture('newer');
  assert.equal(digests.length, 1);
  await digests[0]();
  await turn();
  assert.deepEqual(posts, ['older']);
  assert.equal(digests.length, 1);

  acknowledgments[0]({ ok: true });
  await turn();
  await digests[1]();
  await turn();
  assert.deepEqual(posts, ['older', 'newer']);
  acknowledgments[1]({ ok: true });
});

test('extension retries failed credentials and skips acknowledged duplicates', async () => {
  let posts = 0;
  const { context, capture } = browser(
    () => ({ ok: ++posts > 1, status: 500 }),
    () => new Uint8Array([0]).buffer
  );
  vm.runInContext(
    fs.readFileSync(path.join(root, 'chrome-extension/ima-auth-listener.js'), 'utf8'),
    context
  );
  await capture('synthetic');
  await turn();
  await capture('synthetic');
  await turn();
  await capture('synthetic');
  await turn();
  assert.equal(posts, 2);
});

test('bookmarklet reads KB metadata from JSON while ignoring the question', async () => {
  const submitted = [];
  const { context, capture } = browser(payload => {
    submitted.push(payload.knowledgeBaseId);
    return { ok: true, text: async () => '' };
  });
  const source = fs.readFileSync(path.join(root, 'ima_auth_receiver.py'), 'utf8');
  const [, bookmarklet] = /^BOOKMARKLET = r"""(.*?)"""/ms.exec(source);
  vm.runInContext(bookmarklet.replace(/\n/g, ''), context);

  const question = '请查询 knowledge base 工单 123456789 的处理步骤';
  await capture('synthetic', { question });
  await capture('synthetic', { question, options: [{ relatedUrl: '87654321' }] });
  context.location.href = 'https://ima.qq.com/wikis?data=knowledgeBaseId%22%3A%2299999999';
  await capture('synthetic', { question });

  assert.deepEqual(submitted, [null, '87654321', '99999999']);
});
