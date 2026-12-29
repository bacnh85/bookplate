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
  'collection-leave',
  'collection-share-dialog',
  'col-share-form',
  'col-share-user',
  'col-share-can-edit',
  'col-shares-list',
  'col-public-link-btn',
  'trash-count-badge',
  'trash-search',
  'trash-restore-all-btn',
  'my-public-links-sec',
  'my-public-links-list',
  'my-public-links-empty',
  'my-public-links-error',
]) {
  assert.match(indexHtml, new RegExp(`id="${id}"`), `index.html missing #${id}`)
}

// 1b. #sd-export-obsidian must live outside #sd-edit-sec so shared-book recipients can export
const editSecMatch = indexHtml.match(/<section id="sd-edit-sec"[\s\S]*?<\/section>/)
assert.ok(editSecMatch, 'index.html missing #sd-edit-sec')
assert.ok(
  !editSecMatch[0].includes('id="sd-export-obsidian"'),
  '#sd-export-obsidian must be moved out of #sd-edit-sec'
)
assert.match(indexHtml, /id="sd-export-obsidian"/, 'index.html must still contain #sd-export-obsidian')

// 2. reader.html Book Club annotation IDs & glossary-aligned copy
for (const id of ['note-shared', 'anno-include-shared']) {
  assert.match(readerHtml, new RegExp(`id="${id}"`), `reader.html missing #${id}`)
}
assert.match(readerHtml, /Share with Book Club/, 'reader.html should align share checkbox copy with Book Club')
assert.match(readerHtml, /household/i, 'reader.html should clarify Book Club is household-wide opt-in')

// 3. app.js wiring
assert.match(appJs, /\/api\/public-links/, 'app.js must call /api/public-links')
assert.match(appJs, /loadMyPublicLinks/, 'app.js must load My Public Links in Settings')
assert.match(appJs, /only books accessible to the collection owner/i, 'app.js must explain owner-only rule for shared collections')
assert.match(appJs, /Shared by/, 'app.js must mark shared collections inside Add to Collection modal')
assert.match(appJs, /\(deleted book\)|\(deleted collection\)|Orphaned/, 'app.js must indicate orphaned public links')
assert.match(appJs, /\/api\/collections\/\$\{[^}]+\}\/shares/, 'app.js must call /api/collections/{id}/shares')
assert.match(appJs, /editable_only=1/, 'app.js must pass editable_only=1 for add-to-collection')
assert.match(appJs, /col-shared-pill/, 'app.js must render shared pill for shared collections')
assert.match(appJs, /#collection-share/, 'app.js must wire #collection-share')
assert.match(appJs, /#collection-leave/, 'app.js must wire #collection-leave')
assert.match(appJs, /\/shares\/me/, 'app.js must call /shares/me to leave a shared collection')
assert.match(appJs, /Remove shared book/, 'app.js must expose Remove shared book for direct-share recipients')
assert.match(appJs, /Restored from Trash/, 'app.js must surface Restored from Trash on re-upload')
assert.match(appJs, /\/api\/trash\/restore-all/, 'app.js must call /api/trash/restore-all')
assert.ok(!appJs.includes('added_by === me_id'), 'app.js must check Shelf Owner (b.own), not added_by')
assert.ok(!appJs.includes('"Remove from shelf"'), 'permanent removal should happen only from Trash')
assert.match(appJs, /#public-link-form/, 'app.js must wire #public-link-form')

// 4. reader.js wiring & duplicate-CFI overlay key tracking
const viewJs = fs.readFileSync(path.join(root, 'web/foliate-js/view.js'), 'utf8')
assert.match(readerJs, /include_shared=1/, 'reader.js must fetch ?include_shared=1')
assert.match(readerJs, /#note-shared/, 'reader.js must wire #note-shared')
assert.match(readerJs, /#anno-include-shared/, 'reader.js must wire #anno-include-shared')
assert.match(readerJs, /anno-author/, 'reader.js must render author badge for shared annotations')
assert.match(readerJs, /annosByKey/, 'reader.js must index annotations by unique overlay key')
assert.match(viewJs, /annotation\.key\s*\?\?\s*value/, 'view.js must support distinct annotation.key for duplicate CFIs')

// 5. sw.js excludes /s/
assert.match(swJs, /path\.startsWith\("\/s\/"\)/, 'sw.js must skip caching /s/ routes')

// 6. app.css styles present
for (const cls of ['.col-shared-pill', '.share-tabs', '.pl-url-row', '.note-share-row', '.anno-club-toggle', '.anno-author']) {
  assert.ok(appCss.includes(cls), `app.css missing ${cls}`)
}

console.log('sharing UI checks passed')
