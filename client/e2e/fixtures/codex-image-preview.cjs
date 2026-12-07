'use strict';

const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const { nativeImage } = require('electron');
const { createRunnerRuntimeAdapter, getRunnerSessionDetails } = require('../../main/agent-runtime/runner-adapter');

// Feed native tool notifications through the same ACP bridge and stream
// serializer used by the Runner. No provider account is needed.
function imageEvents(cwd, turn, bytes) {
  const python = process.env.SODUWORK_TEST_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
  const script = `
import base64, json, sys
from pathlib import Path
from unittest.mock import patch
from app.services import acp_bridge, local_stream

root, turn = Path(sys.argv[1]), int(sys.argv[2])
call = f"draw-{turn}"
bridge = acp_bridge.AcpBridge([], str(root), "codex", "workspace", session_id="fixture")
bridge.prompt_active = True
data = sys.stdin.buffer.read()
result = {"result": base64.b64encode(data).decode("ascii")}
if turn == 2:
    original = root / "generated_images" / "fixture" / (call + ".png")
    original.parent.mkdir(parents=True)
    original.write_bytes(data)
    result = {"savedPath": str(original)}
events = []
with patch.object(acp_bridge, "_emit", events.append):
    for update in ({"sessionUpdate": "tool_call", "kind": "other", "title": "Image generation"},
                   {"sessionUpdate": "tool_call_update", "status": "completed", "rawOutput": result}):
        bridge._incoming({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": "fixture", "update": {**update, "toolCallId": call}}})
print(json.dumps([row for event in events for row in local_stream._items_from(event)]))
`;
  const output = execFileSync(python, ['-c', script, cwd, String(turn)], {
    cwd: path.resolve(__dirname, '../../../hub-backend'), input: bytes, encoding: 'utf8', windowsHide: true, timeout: 15000,
    env: { ...process.env, CODEX_HOME: cwd },
  });
  return JSON.parse(output);
}

async function run({ ipcMain, sessions, root, phase, win, js, until, screenshot, history, identity }) {
  const ref = 'chat-codex-1234', cwd = path.join(root, 'temp', ref);
  const receipt = path.join(root, 'codex-images.json'), live = phase === 'live';
  let handle, session, chat, turn = 0, started, complete, releaseIndex;
  const events = [], names = [];
  const colors = [[170, 100, 40, 255], [54, 141, 220, 255]];
  const firstIndex = new Promise(resolve => { releaseIndex = resolve; });
  async function rpc(op, input) {
    if (op === 'runtime.models') return { ok: true, data: { ok: true, catalogAvailable: true, models: [{ id: 'fixture' }] } };
    if (op === 'job.dispatch' || op === 'job.comment') {
      turn++; started = Date.now();
      const width = 148 + turn * 2, height = 45;
      const pixels = Buffer.alloc(width * height * 4, Buffer.from(colors[turn - 1]));
      const bytes = nativeImage.createFromBitmap(pixels, { width, height }).toPNG();
      const toolEvents = imageEvents(cwd, turn, bytes);
      const out = toolEvents.find(item => item.kind === 'out');
      assert.match(out.text, /^Generated image: /);
      assert.match(out.generatedImageSha256, /^[0-9a-f]{64}$/);
      if (turn === 1) delete out.generatedImageSha256; // An older Runner sent only the fingerprinted filename.
      const name = out.text.slice('Generated image: '.length);
      names.push(name);
      const answer = turn === 1 ? '[' + name + '](' + name + ')' :
        '画好了。\n\n```soduwork-media\n{"type":"image","items":[]}\n```';
      const seq = events.length + 1;
      events.push({ seq, kind: 'user', text: input.ctx?.conversationUserText || input.text,
        submissionId: input.ctx?.conversationSubmissionId || input.conversationSubmissionId, at: new Date(started).toISOString() },
      ...toolEvents.map((item, index) => ({ ...item, seq: seq + index + 1 })),
      { seq: seq + toolEvents.length + 1, kind: 'say', text: answer });
      return { ok: true, data: { ok: true, ref: handle.sessionId } };
    }
    if (op === 'job.session') return { ok: true, data: { status: 'done', round: turn, started: started / 1000,
      ended: Date.now() / 1000, items: events.filter(item => item.seq > (input.since || 0)) } };
    return { ok: true, data: {} };
  }
  if (live) {
    fs.mkdirSync(cwd, { recursive: true });
    const adapter = createRunnerRuntimeAdapter({ runtimeSpec: require('../../main/agent-runtime/runtime-catalog').runtime('codex'),
      modelConfig: { fetchModel: async () => ({ ok: true, model: { id: 'fixture', key: 'fixture' } }) }, runnerRuntime: { rpc } });
    session = await adapter.createSession({ native: { runner: { openOptions: { ref, cwd, scratchWorkRoot: root,
      workspaceBinding: { ...require('../../main/conversation/workspace-binding.cjs').capture(cwd), scratchRef: ref } } } } });
    handle = getRunnerSessionDetails(session).handle;
    chat = handle.sessionId;
    history.observe(handle, identity);
    const capture = handle.captureArtifactTurn, outputs = handle.outputSnapshotAsync.bind(handle);
    let indexed = false;
    handle.outputSnapshotAsync = () => indexed ? outputs() : Promise.resolve({ files: [], delivery: { items: [] } });
    handle.captureArtifactTurn = async journal => {
      if (!indexed) {
        win.webContents.send('pi-session-event', { ref, kind: 'file-changes', snapshot: handle.snapshot() });
        await firstIndex;
      }
      await capture(journal);
      indexed = true;
    };
    handle.on((event, snapshot) => win.webContents.send('pi-session-event', { ...event, ref, sessionId: chat, snapshot }));
    ipcMain.handle('pi-session-send', (_event, target, text, attachments, options) => {
      assert.equal(target, handle.ref);
      const sent = session.send({ text, attachments, options: { submissionId: options.submissionId } });
      assert.ok(sent.accepted, sent.result?.reason);
      complete = sent.completion;
      return { ok: true, accepted: true, snapshot: handle.snapshot() };
    });
  } else {
    chat = JSON.parse(fs.readFileSync(receipt, 'utf8')).chat;
    handle = await history.open(chat, { historyPreview: true });
    assert.ok(handle);
  }
  let opens = 0;
  ipcMain.handle('pi-session-open', (_event, options) => {
    assert.equal(options.chatId, chat);
    opens++;
    sessions.set(handle.ref, handle);
    return { ok: true, ref: handle.ref, sessionId: chat, cwd, adapterId: 'codex', model: { id: 'fixture', label: 'Fixture' },
      localReplica: Boolean(handle.localReplica), snapshot: handle.snapshot() };
  });
  const send = text => js('(()=>{const input=document.querySelector("#nchatInput"); input.value=' + JSON.stringify(text) +
    '; input.dispatchEvent(new Event("input",{bubbles:true})); document.querySelector("#nchatSend").click()})()');
  const verifyPaint = async (label, color) => {
    // A hidden window can decode the right image before its compositor presents
    // the new frame. Sample the visible preview, independent of display scale.
    await until(async () => {
      const center = await js(`(() => {
        const image = document.querySelector('.ncw-image img');
        if (!image) return null;
        const r = image.getBoundingClientRect(), x = Math.floor(r.x + r.width / 2), y = Math.floor(r.y + r.height / 2);
        return document.elementFromPoint(x, y) === image ? { x, y, width: 2, height: 2 } : null;
      })()`);
      if (!center) return false;
      const pixel = (await win.webContents.capturePage(center)).toBitmap();
      return color.slice(0, 3).every((value, i) => Math.abs(pixel[i] - value) <= 4);
    }, label + ' image pixels in the right pane');
    await screenshot(label);
  };
  const replies = () => js(`Array.from(document.querySelectorAll('#nchatList .nmsg.ai[data-message-owner]'), message => ({
    errors:message.querySelectorAll('[data-media-diagnostic]').length,
    images:[...message.querySelectorAll('[data-output-image]')].map(card => [card.dataset.outputImage,card.querySelector('img')?.naturalWidth])
  }))`);
  try {
    await js('SoduWorkAPI.myModels=async()=>({usable:[{name:"fixture",label:"Fixture"}]}); NativeChat.enter("",' +
      JSON.stringify(chat) + ',{adapterId:"codex"})');
    await until(() => js('NativeChat.sessionInfo()?.sessionId===' + JSON.stringify(chat)), 'opening the Codex conversation');
    if (live) {
      await send('Draw a puppy.');
      const link = '#nchatList .nmsg.ai .ntext [data-open-app]';
      await until(() => js('!!document.querySelector(' + JSON.stringify(link) + ')'), 'the first PNG link before its archive is ready');
      await js('document.querySelector(' + JSON.stringify(link) + ').click()');
      await until(() => js('!!document.querySelector(".ncw-image")'), 'opening the journal-only PNG');
      const imageTabs = () => js('[...document.querySelectorAll("[data-wb-tab-label]")].filter(n=>n.textContent.endsWith(".png")).map(n=>n.dataset.wbTabLabel)');
      const opened = await imageTabs();
      assert.equal(opened.length, 1);
      releaseIndex();
      assert.equal((await complete).ok, true);
      await until(() => js('document.querySelector(".ncw-image img")?.naturalWidth===150'), 'the selected tab decoding the first image');
      assert.deepEqual(await imageTabs(), opened, 'the PNG loads in the originally selected tab');
      await verifyPaint('first-tab', colors[0]);
      await send('Draw a cat.');
      await until(() => turn === 2, 'dispatching a follow-up to the same Runner session');
      assert.equal((await complete).ok, true);
    }
    let state;
    try {
      await until(async () => {
        state = await replies();
        return state.length === 2 && state.every((reply, i) => !reply.errors && reply.images.length === 1 &&
          reply.images[0][1] === 150 + i * 2 && reply.images[0][0].startsWith('version:'));
      }, 'a decoded image on each reply');
    } catch (error) { throw Error(error.message + ': ' + JSON.stringify(state)); }
    const ids = state.map(reply => reply.images[0][0]);
    assert.notEqual(ids[0], ids[1]);
    await js(`(() => {
      const card = [...document.querySelectorAll('#nchatList [data-output-image]')].at(-1);
      card.scrollIntoView({block:'center'}); card.click();
    })()`);
    await until(() => js('document.querySelector(".ncw-image img")?.naturalWidth===152'), 'the second image opening in the right pane');
    assert.equal(opens, 1, 'one open for both turns');
    assert.deepEqual(await js('window.errors'), []);
    if (live) {
      fs.writeFileSync(receipt, JSON.stringify({ chat, ids }));
      for (const name of names) fs.unlinkSync(path.join(cwd, name));
    } else assert.deepEqual(ids, JSON.parse(fs.readFileSync(receipt, 'utf8')).ids);
    await verifyPaint(phase, colors[1]);
    console.log('Codex image preview', phase, 'passed: two replies, two distinct decoded originals.');
  } finally {
    releaseIndex();
    await session?.dispose();
  }
}
module.exports = { run };
