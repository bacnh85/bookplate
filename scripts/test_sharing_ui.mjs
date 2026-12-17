import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const indexHtml = fs.readFileSync(path.join(root, 'web/index.html'), 'utf8')
const readerHtml = fs.readFileSync(path.join(root, 'web/reader.html'), 'utf8')
const appJs = fs.readFileSync(path.join(root, 'web/app.js'), 'utf8')
const readerJs = fs.readFileSync(path.join(root, 'web/reader.js'), 'utf8')
const swJs = fs.readFileSync(path.join(root, 'web/sw.js'), 'utf8')
const appCss = fs.readFileSync(path.join(root, 'web/app.css'), 'utf8')

// 1. index.html share modal + collection sharing IDs
for (const id of [
  'share-dialog',
  'share-tab-user',
  'share-tab-public',
  'share-user-tab',
  'share-public-tab',
  'share-form',
  'public-link-form',
  'pl-label',
  'pl-expires',
  'pl-max-dl',
  'pl-password',
  'pl-created',
  'pl-created-url',
  'pl-copy-url',
  'pl-links-list',
  'collection-share',
  'collection-share-dialog',
  'col-share-form',
  'col-share-user',
  'col-share-can-edit',
  'col-shares-list',
  'col-public-link-btn',
]) {
  assert.match(indexHtml, new RegExp(`id="${id}"`), `index.html missing #${id}`)
}

// 2. reader.html Book Club annotation IDs
for (const id of ['note-shared', 'anno-include-shared']) {
  assert.match(readerHtml, new RegExp(`id="${id}"`), `reader.html missing #${id}`)
}

// 3. app.js wiring
assert.match(appJs, /\/api\/public-links/, 'app.js must call /api/public-links')
assert.match(appJs, /\/api\/collections\/\$\{[^}]+\}\/shares/, 'app.js must call /api/collections/{id}/shares')
assert.match(appJs, /editable_only=1/, 'app.js must pass editable_only=1 for add-to-collection')
assert.match(appJs, /col-shared-pill/, 'app.js must render shared pill for shared collections')
assert.match(appJs, /#collection-share/, 'app.js must wire #collection-share')
assert.match(appJs, /#public-link-form/, 'app.js must wire #public-link-form')

// 4. reader.js wiring
assert.match(readerJs, /include_shared=1/, 'reader.js must fetch ?include_shared=1')
assert.match(readerJs, /#note-shared/, 'reader.js must wire #note-shared')
assert.match(readerJs, /#anno-include-shared/, 'reader.js must wire #anno-include-shared')
assert.match(readerJs, /anno-author/, 'reader.js must render author badge for shared annotations')

// 5. sw.js excludes /s/ and public-links
assert.match(swJs, /path\.startsWith\("\/s\/"\)/, 'sw.js must skip caching /s/ routes')
assert.match(swJs, /public-links/, 'sw.js must skip caching /api/public-links')

// 6. app.css styles present
for (const cls of ['.col-shared-pill', '.share-tabs', '.pl-url-row', '.note-share-row', '.anno-club-toggle', '.anno-author']) {
  assert.ok(appCss.includes(cls), `app.css missing ${cls}`)
}

console.log('sharing UI checks passed')
