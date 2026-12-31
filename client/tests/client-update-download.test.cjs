'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');

const downloads = require('../main/client-update-download.cjs');

/* Wrap global fetch so the plain-mirror path is observed without network access. */
async function withFetch(stub, fn) {
  const original = globalThis.fetch;
  globalThis.fetch = stub;
  try {
    return await fn();
  } finally {
    globalThis.fetch = original;
  }
}

test('requestDirect speaks plain fetch without device credentials', async () => {
  const calls = [];
  await withFetch(async (url, init) => {
    calls.push({ url: String(url), init });
    return { ok: true, status: 206, body: 'mirror' };
  }, async () => {
    const { res } = await downloads.requestDirect('http://mirror.example.com:9000/pkg/a.exe', 1024);
    assert.equal(res.status, 206);
    assert.deepEqual(calls[0].init.headers, { Range: 'bytes=1024-' });
    assert.equal('Authorization' in calls[0].init.headers, false);
    assert.equal(calls[0].init.redirect, 'follow');
    assert.ok(calls[0].init.signal instanceof AbortSignal);
    const zero = await downloads.requestDirect('http://mirror.example.com:9000/pkg/a.exe', 0);
    assert.deepEqual(calls[1].init.headers, {});
  });
});

test('requestDirect maps plain-server errors to the shared message', async () => {
  await withFetch(async () => ({ ok: false, status: 404, text: async () => JSON.stringify({ detail: '没有这个文件' }) }),
    async () => {
      const { error } = await downloads.requestDirect('http://mirror.example.com/a.exe');
      assert.match(error.message, /安装包下载失败 HTTP 404：没有这个文件/);
    });
  await withFetch(async () => ({ ok: false, status: 500, text: async () => '<html>502</html>' }),
    async () => {
      const { error } = await downloads.requestDirect('http://mirror.example.com/a.exe');
      assert.match(error.message, /安装包下载失败 HTTP 500$/);
    });
});

test('requestDirect turns an aborted mirror response into a timeout error', async () => {
  await withFetch(async () => {
    const error = new Error('This operation was aborted');
    error.name = 'AbortError';
    throw error;
  }, async () => {
    await assert.rejects(() => downloads.requestDirect('http://mirror.example.com/a.exe'), /安装包下载超时/);
  });
});

test('requestArtifact routes absolute addresses to plain fetch, not the Hub path', async () => {
  const calls = [];
  await withFetch(async (url, init) => {
    calls.push({ url: String(url), headers: init.headers });
    return { ok: true, status: 206, body: 'mirror' };
  }, async () => {
    const res = await downloads.requestArtifact(async () => {
      throw new Error('signed Hub endpoint must not be used for absolute addresses');
    }, async () => assert.fail('no retry expected'), 'http://mirror.example.com/a.exe', 2048);
    assert.equal(res.status, 206);
    assert.deepEqual(calls[0].headers, { Range: 'bytes=2048-' });
  });
});

test('requestArtifact keeps relative addresses on the authenticated Hub path', async () => {
  let fetchCalls = 0;
  await withFetch(async () => {
    fetchCalls += 1;
    return { ok: true, status: 200, body: 'mirror' };
  }, async () => {
    const res = await downloads.requestArtifact(
      async (relative, init, timeoutMs, normalize) => {
        assert.equal(relative, '/api/v1/client-updates/artifacts/12345678-1234-4234-8234-123456789abc');
        assert.equal(timeoutMs, 30000);
        return normalize({ ok: true, status: 200, body: 'hub' });
      }, async () => assert.fail('no retry expected'),
    '/api/v1/client-updates/artifacts/12345678-1234-4234-8234-123456789abc');
    assert.equal(res.body, 'hub');
    assert.equal(fetchCalls, 0);
  });
});

test('requestArtifact still retries 502/503/504 on the same address only', async () => {
  const seen = [], waits = [];
  const res = await downloads.requestArtifact(async (target) => {
    seen.push(target);
    if (seen.length < 3) return { res: { status: 502, ok: false }, error: new Error('安装包下载失败 HTTP 502') };
    return { res: { ok: true, status: 200, body: 'hub' } };
  }, async (ms) => { waits.push(ms); }, '/api/v1/client-updates/artifacts/12345678-1234-4234-8234-123456789abc');
  assert.equal(res.body, 'hub');
  assert.equal(seen.length, 3);
  assert.deepEqual(waits, [1000, 2000]);
  await assert.rejects(() => downloads.requestArtifact(
    async () => ({ res: { status: 404, ok: false }, error: new Error('安装包下载失败 HTTP 404') }),
    async () => assert.fail('non-retryable statuses throw immediately'), '/api/v1/client-updates/artifacts/12345678-1234-4234-8234-123456789abc'),
  /HTTP 404/);
});
