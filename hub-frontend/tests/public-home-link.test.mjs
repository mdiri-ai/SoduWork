import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

/*
 * Protect the "return to the public homepage" entries: the console must keep the
 * public landing reachable without logging out, via `?view=public`.
 */
const root = path.dirname(path.dirname(fileURLToPath(import.meta.url)))
const app = fs.readFileSync(path.join(root, 'src', 'App.jsx'), 'utf8')
const ui = fs.readFileSync(path.join(root, 'src', 'ui.jsx'), 'utf8')
const design = fs.readFileSync(path.join(root, 'src', 'design-system.css'), 'utf8')
const publicPages = fs.readFileSync(path.join(root, 'src', 'locales', 'public-pages.js'), 'utf8')
const extraLanguages = fs.readFileSync(path.join(root, 'src', 'locales', 'extra-languages.js'), 'utf8')

test('`?view=public` 强制公开首页：检测、清理与渲染分支都在', () => {
  assert.match(app, /wantsPublicView/, '要检测 ?view=public 查询参数')
  assert.match(app, /clearPublicView/, '回到管理台后要清掉查询参数')
  assert.match(app, /useState\(wantsPublicView\)/, '初始状态要按当前 URL 决定')
  assert.match(app, /if \(!authed \|\| publicView\) \{/, '公开视图要和未登录一样渲染公开首页')
  assert.match(app, /exitPublicView/, '回到管理台的入口要调用 exitPublicView')
})

test('管理台内至少三处可见入口：品牌、顶栏图标与无权限页', () => {
  assert.match(app, /className="brand brand-home"[^>]*target="_blank" rel="noreferrer"/, '侧边栏品牌要指向公开首页（新标签页）')
  assert.match(app, /className="icon-btn top-home"[^>]*target="_blank" rel="noreferrer"/, '顶栏要有首页图标按钮')
  assert.match(app, /className="btn btn-ghost" href=\{publicHomeHref\} target="_blank" rel="noreferrer"/, '无权限页要给出公开首页链接')
  const hrefs = app.match(/href=\{publicHomeHref\}/g) || []
  assert.ok(hrefs.length >= 3, '公开首页链接至少要在品牌、顶栏与无权限页各出现一次')
})

test('登录成功后回到管理台，不会停在公开首页', () => {
  const login = app.match(/<Login [^>]*onLogin=\{\(\) => \{[^}]*\}\}/)
  assert.ok(login, 'Login 的 onLogin 回调要存在')
  assert.match(login[0], /exitPublicView/, '登录成功要退出公开视图并回到管理台')
})

test('home 图标在共享图标表里，供顶栏按钮使用', () => {
  assert.match(ui, /\n  home: '<path d="M3\.5 10\.5 12 3\.5l8\.5 7"\/><path d="M5\.5 9v12h13V9"\/><path d="M9\.5 21v-6\.5h5V21"\/>',/)
})

test('入口文案三语齐全（英/日/韩）', () => {
  for (const phrase of ['查看公开首页', '查看公开首页（新标签页）']) {
    assert.match(publicPages, new RegExp(`'${phrase}': '`, 'u'), `英文要收录「${phrase}」`)
    assert.match(extraLanguages, new RegExp(`'${phrase}': '[^']*'`, 'u'), `日韩翻译要收录「${phrase}」`)
  }
  assert.match(extraLanguages, /'查看公开首页': '公開ホームページを見る'/, '日语翻译要落地')
  assert.match(extraLanguages, /'查看公开首页': '공개 홈페이지 보기'/, '韩语翻译要落地')
})

test('hover 不改变元素自身盒子（本项目的边缘闪烁老坑）', () => {
  const blocks = design.match(/[^}]*:hover[^{]*\{[^}]*\}/g) || []
  const offenders = blocks.filter((block) =>
    /(?:^|[;{\s])(width|height|padding|margin|border-width|font-size)\s*:/.test(
      block.slice(block.indexOf('{'))))
  assert.deepEqual(offenders.map((x) => x.split('{')[0].trim()), [],
    'hover 改动自身盒子会让边缘反复重排闪烁')
})
