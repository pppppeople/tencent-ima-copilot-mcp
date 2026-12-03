(function () {
  if (window.__kouziImaAuthHelperInstalled) return;
  window.__kouziImaAuthHelperInstalled = true;

  const endpoint = 'http://127.0.0.1:8787/ima-auth';
  let sentKey = '';
  const inFlight = new Set();

  async function credentialKey(bkn, cookie) {
    const bytes = new TextEncoder().encode(JSON.stringify([bkn, cookie]));
    const digest = await crypto.subtle.digest('SHA-256', bytes);
    return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
  }

  function shouldSend(key, lastSuccess, pending) {
    return key !== lastSuccess && !pending.has(key);
  }

  function normalizeHeaders(headers) {
    const out = {};
    if (!headers) return out;
    if (typeof Headers !== 'undefined' && headers instanceof Headers) {
      headers.forEach((value, key) => {
        out[String(key).toLowerCase()] = String(value);
      });
      return out;
    }
    if (Array.isArray(headers)) {
      for (const item of headers) {
        if (Array.isArray(item) && item.length >= 2) {
          out[String(item[0]).toLowerCase()] = String(item[1]);
        }
      }
      return out;
    }
    for (const key of Object.keys(headers)) {
      out[String(key).toLowerCase()] = String(headers[key]);
    }
    return out;
  }

  function shouldCapture(url) {
    return String(url || '').includes('/cgi-bin/assistant/qa');
  }

  async function sendAuth(headers) {
    const normalized = normalizeHeaders(headers);
    const bkn = normalized['x-ima-bkn'];
    const cookie = normalized['x-ima-cookie'];
    if (!bkn || !cookie) return;

    let key;
    try {
      key = await credentialKey(bkn, cookie);
    } catch (error) {
      console.warn('[Kouzi IMA] credential digest failed', error);
      return;
    }
    if (!shouldSend(key, sentKey, inFlight)) return;
    inFlight.add(key);
    try {
      const response = await fetch(endpoint, {
        method: 'POST',
        headers: { 'content-type': 'application/json', 'x-ima-receiver': '1' },
        body: JSON.stringify({ bkn, cookie })
      });
      if (response.ok) {
        sentKey = key;
        console.info('[Kouzi IMA] auth updated');
      } else {
        console.warn('[Kouzi IMA] auth update failed', response.status);
      }
    } catch (error) {
      console.warn('[Kouzi IMA] receiver unavailable', error);
    } finally {
      inFlight.delete(key);
    }
  }

  const oldFetch = window.fetch;
  window.fetch = function patchedFetch(input, init) {
    try {
      const url = String((input && input.url) || input || '');
      if (shouldCapture(url)) {
        sendAuth((init && init.headers) || (input && input.headers));
      }
    } catch (_) {
      // Keep IMA behavior untouched even if the helper fails.
    }
    return oldFetch.apply(this, arguments);
  };

  const proto = XMLHttpRequest.prototype;
  const oldOpen = proto.open;
  const oldSetRequestHeader = proto.setRequestHeader;
  const oldSend = proto.send;

  proto.open = function patchedOpen(method, url) {
    this.__kouziImaUrl = String(url || '');
    this.__kouziImaHeaders = {};
    return oldOpen.apply(this, arguments);
  };

  proto.setRequestHeader = function patchedSetRequestHeader(key, value) {
    try {
      this.__kouziImaHeaders[String(key).toLowerCase()] = String(value);
    } catch (_) {
      // Ignore helper errors.
    }
    return oldSetRequestHeader.apply(this, arguments);
  };

  proto.send = function patchedSend() {
    try {
      if (shouldCapture(this.__kouziImaUrl)) {
        sendAuth(this.__kouziImaHeaders);
      }
    } catch (_) {
      // Ignore helper errors.
    }
    return oldSend.apply(this, arguments);
  };

  console.info('[Kouzi IMA] helper installed');
})();
