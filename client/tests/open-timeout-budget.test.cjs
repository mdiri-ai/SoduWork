'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

test('renderer OPEN_TIMEOUT_MS does not undercut main process OPEN_TIMEOUT_MS (#1541)', () => {
  const root = path.resolve(__dirname, '..');
  const ipcSrc = fs.readFileSync(path.join(root, 'main/pi-session/ipc.js'), 'utf8');
  const panelSrc = fs.readFileSync(path.join(root, 'components/panels/panels-chat.js'), 'utf8');
  const cardSrc = fs.readFileSync(path.join(root, 'components/panels/chat-work-cards.js'), 'utf8');

  const mainMs = Number(ipcSrc.match(/const OPEN_TIMEOUT_MS = (\d+);/)?.[1]);
  const rendererMs = Number(panelSrc.match(/const OPEN_TIMEOUT_MS = (\d+);/)?.[1]);
  const fallbackMs = Number(cardSrc.match(/ctx\.OPEN_TIMEOUT_MS \|\| (\d+)/)?.[1]);

  assert.ok(Number.isFinite(mainMs) && mainMs > 0, 'main OPEN_TIMEOUT_MS must be defined');
  assert.ok(rendererMs >= mainMs, `renderer OPEN_TIMEOUT_MS (${rendererMs}) must be >= main (${mainMs})`);
  assert.ok(fallbackMs >= mainMs, `work-card fallback OPEN_TIMEOUT_MS (${fallbackMs}) must be >= main (${mainMs})`);
});
