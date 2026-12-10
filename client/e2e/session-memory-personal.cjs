'use strict';
const electron = require('electron');
if (typeof electron === 'string') {
  const result = require('node:child_process').spawnSync(electron, [__filename], { stdio: 'inherit', windowsHide: true, env: { ...process.env, ELECTRON_RUN_AS_NODE: undefined, NODE_OPTIONS: undefined } });
  process.exit(result.status ?? 1);
}
const { app, BrowserWindow, ipcMain } = electron;
const fs = require('node:fs'), path = require('node:path'), assert = require('node:assert/strict');
require('./lib/isolated-profile.cjs').isolateProfile(app, 'session-memory-personal');
let win, item = null, revision = 0, listDelay = 0, failedUpdate = false;
let account = 'fixture-a', deferDelete = false, failedDelete = false, releaseDelete;
const deletions = [];
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const js = code => win.webContents.executeJavaScript(code);
async function until(code) { for (let i=0;i<160;i++) { if (await js(code)) return; await sleep(20); } throw Error('timeout: '+code); }
function record(patch={}) { return { id:'personal-singleton', title:'个人记忆', content:'', relativePath:'personal.md', fileName:'personal.md', revision, scope:'personal', ...patch }; }
function handlers() {
  ipcMain.handle('memory-dimension-list', async () => { if (listDelay) await sleep(listDelay); return { ok:true, accountKey: account, items:item?[(({content,...metadata})=>metadata)(item)]:[], hasMore:false }; });
  ipcMain.handle('memory-dimension-get', async (_e,q) => ({ ok:true, item }));
  ipcMain.handle('memory-dimension-create', async (_e,body) => { if (!item) { item=record({content:body.content,revision:++revision}); } return {ok:true,created:false,item}; });
  ipcMain.handle('memory-dimension-update', async (_e,q,body) => { if (failedUpdate) return {ok:false,reason:'模拟保存失败'}; item=record({id:q.id,content:body.content,revision:++revision}); return {ok:true,item}; });
  ipcMain.handle('memory-dimension-delete', async (_event, target) => {
    const removed = item;
    deletions.push({ account, id: target.id });
    if (deferDelete) await new Promise(resolve => { releaseDelete = resolve; });
    if (failedDelete) return { ok: false, reason: '模拟删除失败' };
    if (item === removed) item = null;
    return { ok: true };
  });
  for (const name of ['memory-dimension-archive','memory-dimension-restore','memory-dimension-context']) ipcMain.handle(name, async () => ({ok:true,item}));
  for (const name of ['session-memory-preview','session-memory-cancel','session-memory-confirm','session-memory-list','session-memory-get','session-memory-options','session-memory-update','session-memory-archive','session-memory-restore','session-memory-delete']) ipcMain.handle(name, async () => ({ok:false,reason:'fixture'}));
}
const deleteButton = "document.querySelector('[data-dim-delete]')";
const cancel = "document.querySelector('.app-confirm-cancel')";
const confirm = "document.querySelector('.app-confirm-submit')";
const dialog = "document.querySelector('.app-confirm-dialog')";
async function openDelete() {
  await until(`(() => {
    const button = ${deleteButton};
    if (!button) return false;
    button.focus();
    button.click();
    button.click();
    return document.querySelectorAll('dialog.app-confirm-dialog:modal').length === 1;
  })()`);
}
async function closeDelete(button) {
  await js(`${button}.click()`);
  await until(`!${dialog}`);
}
async function verifyDeletion() {
  listDelay = 0;
  await openDelete();
  assert.equal(await js(`${dialog}.querySelector('.app-confirm-title').textContent`), '删除个人记忆？');
  assert.equal(await js(`${dialog}.querySelector('.app-confirm-message').textContent`), '将删除当前账号在本机的 personal.md。');
  assert.equal(await js(`${dialog}.querySelector('.app-confirm-detail').textContent`), '旧记忆不会自动恢复，历史会话会保留。');
  assert.equal(await js(`${cancel}.textContent`), '取消');
  assert.equal(await js(`${confirm}.textContent`), '删除文件');
  assert.equal(await js(`${confirm}.classList.contains('app-confirm-danger')`), true);
  assert.equal(await js(`document.activeElement === ${cancel}`), true);
  await closeDelete(cancel);
  assert.equal(await js(`document.activeElement === ${deleteButton}`), true);
  assert.equal(deletions.length, 0);

  await openDelete();
  win.webContents.sendInputEvent({ type: 'keyDown', keyCode: 'Escape' });
  win.webContents.sendInputEvent({ type: 'keyUp', keyCode: 'Escape' });
  await until(`!${dialog}`);
  assert.equal(deletions.length, 0);

  await openDelete();
  await js(`
    testMemoryConnection = 'another-hub/fixture-b';
    window.dispatchEvent(new Event('soduwork-data-scope-changed'));
    testMemoryConnection = 'original-hub/fixture-a';
    window.dispatchEvent(new Event('soduwork-data-scope-changed'));
  `);
  await closeDelete(confirm);
  assert.equal(deletions.length, 0);

  await openDelete();
  item = record({ revision: ++revision, content: 'A replacement view of the same personal.md' });
  await js('closeSessionMemoryPanel(); openSessionMemoryPanel();');
  await until("document.querySelector('[data-personal-content]').value.includes('A replacement view')");
  await closeDelete(confirm);
  assert.equal(deletions.length, 0);

  deferDelete = true;
  await openDelete();
  await closeDelete(confirm);
  for (let attempt = 0; !releaseDelete && attempt < 100; attempt++) await sleep(10);
  assert.equal(deletions.length, 1);
  assert.equal(typeof releaseDelete, 'function');
  account = 'fixture-b';
  item = record({ revision: ++revision, content: 'Another account keeps its memory' });
  await js(`
    testMemoryConnection = 'another-hub/fixture-b';
    window.dispatchEvent(new Event('soduwork-data-scope-changed'));
    closeSessionMemoryPanel();
    openSessionMemoryPanel();
    document.querySelector('[data-message]').textContent = 'New account message';
  `);
  await until("document.querySelector('[data-personal-content]').value === 'Another account keeps its memory'");
  deferDelete = false;
  releaseDelete();
  await js(`
    const editor = document.querySelector('[data-personal-content]');
    editor.value = 'An unsaved draft in this account';
    editor.dispatchEvent(new Event('input', { bubbles: true }));
  `);
  await openDelete();
  assert.equal(await js("document.querySelector('[data-message]').textContent"), 'New account message');
  assert.equal(deletions.length, 1);
  failedDelete = true;
  await closeDelete(confirm);
  await until("document.querySelector('[data-message]').textContent === '模拟删除失败'");
  assert.equal(await js("document.querySelector('[data-personal-content]').value"), 'An unsaved draft in this account');
  assert.equal(item.content, 'Another account keeps its memory');
  failedDelete = false;
  await openDelete();
  item = record({ revision: ++revision, content: 'A background update while the draft is open' });
  await closeDelete(confirm);
  await until("document.querySelector('[data-message]').textContent === '个人记忆已删除'");
  assert.equal(item, null);
  assert.deepEqual(deletions, [
    { account: 'fixture-a', id: 'personal-singleton' },
    { account: 'fixture-b', id: 'personal-singleton' },
    { account: 'fixture-b', id: 'personal-singleton' },
  ]);
}
async function run() {
  handlers();
  win = new BrowserWindow({show:false,width:920,height:720,webPreferences:{preload:path.join(__dirname,'../preload.js'),contextIsolation:true,nodeIntegration:false,backgroundThrottling:false}});
  await win.loadFile(path.join(__dirname,'fixtures/session-memory.html'));
  await until('window.ready===true');
  const confirmation = path.join(__dirname, '../components/shared/app-confirm-dialog');
  await js(fs.readFileSync(confirmation + '.js', 'utf8'));
  await win.webContents.insertCSS(fs.readFileSync(confirmation + '.css', 'utf8'));
  await js("window.testMemoryConnection = 'original-hub/fixture-a'; window.SoduWorkAPI = { taskStorageKey: () => testMemoryConnection }; void 0;");
  await js('openSessionMemoryPanel()');
  await until("!!document.querySelector('[data-personal-form]')");
  assert.equal(await js("!!document.querySelector('[data-search]')"),false);
  assert.equal(await js("!!document.querySelector('[data-create]')"),false);
  assert.equal(await js("!!document.querySelector('[data-personal-form] textarea')"),true);
  await js("document.querySelector('[data-personal-content]').value='draft survives delayed list';document.querySelector('[data-personal-content]').dispatchEvent(new Event('input',{bubbles:true}))");
  listDelay=120; await js('openSessionMemoryPanel()'); await sleep(160);
  assert.equal(await js("document.querySelector('[data-personal-content]').value"),'draft survives delayed list');
  await js("document.querySelector('[data-personal-content]').value='first saved memory';document.querySelector('[data-personal-content]').dispatchEvent(new Event('input',{bubbles:true}));document.querySelector('[data-personal-form]').requestSubmit()");
  await until("document.querySelector('[data-message]').textContent.includes('personal.md')");
  assert.equal(revision,1); assert.equal(await js("document.querySelector('[data-personal-content]').value"),'first saved memory');
  await js("document.querySelector('[data-personal-content]').value='failed update stays visible';document.querySelector('[data-personal-content]').dispatchEvent(new Event('input',{bubbles:true}))");
  failedUpdate=true; await js("document.querySelector('[data-personal-form]').requestSubmit()"); await until("document.querySelector('[data-message]').classList.contains('is-error')");
  assert.equal(await js("document.querySelector('[data-personal-content]').value"),'failed update stays visible');
  failedUpdate=false; await js("document.querySelector('[data-personal-form]').requestSubmit()"); await until("!document.querySelector('[data-message]').classList.contains('is-error')");
  assert.equal(revision,2); assert.equal(item.content,'failed update stays visible');
  win.setSize(560,720); await sleep(100);
  const overflow=await js("[...document.querySelectorAll('.cmem-panel,.cmem-detail,.cmem-form')].map(n=>({w:n.clientWidth,s:n.scrollWidth}))");
  assert.ok(overflow.every(x=>x.s<=x.w+2),JSON.stringify(overflow));
  await verifyDeletion();
  console.log(JSON.stringify({ok:true,cases:['single personal editor','draft survives delayed load','failed save keeps draft','retry persists singleton','narrow viewport no horizontal overflow','cancel and Escape preserve the file','changed scope or replaced view cannot delete','late replies preserve the new account view','a failed deletion preserves the draft and permits retry','confirm deletes once with a stale unsaved draft'],revision}));
}
app.whenReady().then(run).catch(e=>{console.error(JSON.stringify({ok:false,error:e.stack}));process.exitCode=1}).finally(()=>{if(win&&!win.isDestroyed())win.destroy();app.exit(process.exitCode||0)});
