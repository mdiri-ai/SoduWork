'use strict';

/*
 * Retry only the same signed artifact address: the authenticated Hub endpoint
 * or an absolute http(s) mirror fixed at publish time. A failing node must
 * never send the updater to a different installer or an unsigned fallback.
 */
const RESPONSE_TIMEOUT_MS = 30000;

// A plain mirror gets no device credentials on purpose: the Ed25519 signed
// manifest plus the fail-closed SHA-256 check already protect the artifact, so
// the mirror itself needs no TLS and no Hub session.
async function requestDirect(url, offset = 0) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), RESPONSE_TIMEOUT_MS);
  try {
    const res = await fetch(url, {
      headers: offset ? { Range: `bytes=${offset}-` } : {},
      redirect: 'follow',
      signal: controller.signal,
    });
    if ((res.ok && res.body) || (offset > 0 && res.status === 416)) return { res };
    let detail = '';
    try {
      const data = JSON.parse(await res.text());
      if (typeof data.detail === 'string') detail = data.detail.slice(0, 600);
    } catch (_) { /* a plain server can return a non-JSON error page */ }
    return { res, error: new Error('安装包下载失败 HTTP ' + res.status + (detail ? '：' + detail : '')) };
  } catch (error) {
    if (error && error.name === 'AbortError') throw new Error('安装包下载超时');
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

async function requestArtifact(request, wait, target, offset = 0) {
  const direct = /^https?:\/\//i.test(String(target || ''));
  for (let attempt = 0; ; attempt++) {
    const response = direct ? await requestDirect(target, offset) : await request(
      target, offset ? { headers: { Range: `bytes=${offset}-` } } : {}, RESPONSE_TIMEOUT_MS,
      async res => {
        if ((res.ok && res.body) || (offset > 0 && res.status === 416)) return { res };
        let detail = '';
        try {
          const data = JSON.parse(await res.text());
          if (typeof data.detail === 'string') detail = data.detail.slice(0, 600);
        } catch (_) { /* a proxy can return a non-JSON error page */ }
        return { res, error: new Error('安装包下载失败 HTTP ' + res.status + (detail ? '：' + detail : '')) };
      });
    if (!response.error) return response.res;
    if (attempt >= 2 || ![502, 503, 504].includes(response.res.status)) throw response.error;
    await wait(1000 * (attempt + 1));
  }
}

module.exports = { requestArtifact, requestDirect };
