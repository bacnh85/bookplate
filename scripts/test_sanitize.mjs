import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { sanitizeDocument } from '../web/foliate-js/sanitize.js'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')

// Minimal mock DOM for testing sanitizeDocument in Node without external packages
class MockAttr {
  constructor(name, value, localName = null) {
    this.name = name
    this.value = value
    this.localName = localName || name.split(':').pop()
  }
}

class MockPI {
  constructor(target, data) {
    this.nodeType = 7
    this.target = target
    this.data = data
    this.parent = null
  }
  remove() {
    if (this.parent) this.parent.childNodes = this.parent.childNodes.filter((x) => x !== this)
  }
}

class MockElement {
  constructor(tag, attrs = {}, ns = 'http://www.w3.org/1999/xhtml') {
    this.nodeType = 1
    this.tagName = tag
    this.localName = tag.split(':').pop()
    this.namespaceURI = ns
    this.children = []
    this.childNodes = []
    this.parent = null
    this.attributes = Object.entries(attrs).map(([k, v]) => new MockAttr(k, v))
  }
  getAttribute(name) {
    const a = this.attributes.find((x) => x.name.toLowerCase() === name.toLowerCase())
    return a ? a.value : null
  }
  setAttribute(name, value) {
    const a = this.attributes.find((x) => x.name.toLowerCase() === name.toLowerCase())
    if (a) a.value = value
    else this.attributes.push(new MockAttr(name, value))
  }
  removeAttributeNode(attr) {
    this.attributes = this.attributes.filter((x) => x !== attr)
  }
  append(...nodes) {
    for (const n of nodes) {
      n.parent = this
      this.childNodes.push(n)
      if (n.nodeType === 1) this.children.push(n)
    }
  }
  prepend(...nodes) {
    for (let i = nodes.length - 1; i >= 0; i--) {
      nodes[i].parent = this
      this.childNodes.unshift(nodes[i])
      if (nodes[i].nodeType === 1) this.children.unshift(nodes[i])
    }
  }
  remove() {
    if (this.parent) {
      this.parent.children = this.parent.children.filter((x) => x !== this)
      this.parent.childNodes = this.parent.childNodes.filter((x) => x !== this)
    }
  }
  querySelectorAll(sel) {
    assert.equal(sel, '*')
    const out = []
    const walk = (node) => {
      for (const c of node.children) {
        out.push(c)
        walk(c)
      }
    }
    walk(this)
    return out
  }
}

class MockDocument {
  constructor(rootEl, headEl = null, extraNodes = []) {
    this.documentElement = rootEl
    this.head = headEl
    this.childNodes = [...extraNodes, rootEl]
    for (const n of this.childNodes) n.parent = this
  }
  createElement(tag) { return new MockElement(tag, {}, null) }
  createElementNS(ns, tag) { return new MockElement(tag, {}, ns) }
  querySelectorAll(sel) {
    return [this.documentElement, ...this.documentElement.querySelectorAll(sel)]
  }
}

// 1. Test XSS payload sanitization
const head = new MockElement('head')
const badMeta = new MockElement('meta', { 'http-equiv': 'Refresh', content: '0;url=javascript:alert(1)' })
head.append(badMeta)

const body = new MockElement('body')
const script = new MockElement('SCRIPT')
const iframe = new MockElement('iframe', { srcdoc: '<script>alert(1)</script>' })
const obj = new MockElement('object', { data: 'evil.swf' })
const foreign = new MockElement('svg:foreignObject', {}, 'http://www.w3.org/2000/svg')
const img = new MockElement('img', { src: 'blob:safe', onError: 'alert(1)', onclick: 'steal()' })
const jsLink = new MockElement('a', { href: ' \x01javaScript:alert(1)' })
const svgDataLink = new MockElement('a', { 'xlink:href': 'data:image/svg+xml,<svg/>' })
const safeLink = new MockElement('a', { href: 'https://example.com' })
const anim = new MockElement('animate', { attributeName: 'href', to: 'javascript:alert(1)' }, 'http://www.w3.org/2000/svg')

const tpl = new MockElement('template')
const form = new MockElement('form', { action: 'https://evil.example' })
const xmlDataLink = new MockElement('a', { href: 'data:text/xml,<root/>' })
const xslPI = new MockPI('xml-stylesheet', 'type="text/xsl" href="evil.xsl"')
const cssPI = new MockPI('xml-stylesheet', 'type="text/css" href="blob:ok"')

body.append(script, iframe, obj, foreign, tpl, form, img, jsLink, svgDataLink, xmlDataLink, safeLink, anim)
const html = new MockElement('html')
html.append(head, body)
const doc = new MockDocument(html, head, [xslPI, cssPI])

sanitizeDocument(doc, 'application/xhtml+xml')

assert.equal(doc.childNodes.includes(xslPI), false, 'xsl xml-stylesheet PI must be removed')
assert.equal(doc.childNodes.includes(cssPI), true, 'safe text/css xml-stylesheet PI kept')
assert.equal(body.children.includes(script), false, 'script must be removed')
assert.equal(body.children.includes(iframe), false, 'iframe must be removed')
assert.equal(body.children.includes(obj), false, 'object must be removed')
assert.equal(body.children.includes(foreign), false, 'foreignObject must be removed')
assert.equal(body.children.includes(tpl), false, 'template must be removed')
assert.equal(body.children.includes(form), false, 'form must be removed')
assert.equal(head.children.includes(badMeta), false, 'meta refresh must be removed')
assert.equal(img.getAttribute('onError'), null, 'onError must be stripped')
assert.equal(img.getAttribute('onclick'), null, 'onclick must be stripped')
assert.equal(img.getAttribute('src'), 'blob:safe', 'safe blob src kept')
assert.equal(jsLink.getAttribute('href'), null, 'javascript: href must be stripped')
assert.equal(svgDataLink.getAttribute('xlink:href'), null, 'data:image/svg+xml xlink:href must be stripped')
assert.equal(xmlDataLink.getAttribute('href'), null, 'data:text/xml href must be stripped')
assert.equal(safeLink.getAttribute('href'), 'https://example.com', 'https link kept')
assert.equal(anim.getAttribute('attributeName'), null, 'animate attributeName=href must be stripped')

const cspMeta = head.children[0]
assert.equal(cspMeta.tagName, 'meta')
assert.equal(cspMeta.getAttribute('http-equiv'), 'Content-Security-Policy')
assert.match(cspMeta.getAttribute('content'), /script-src 'none'/)
assert.match(cspMeta.getAttribute('content'), /style-src 'self' 'unsafe-inline' blob: data:/)

// SVG-rooted XHTML must not inject <head> in SVG namespace
const svgRoot = new MockElement('svg', {}, 'http://www.w3.org/2000/svg')
const svgScript = new MockElement('script', {}, 'http://www.w3.org/2000/svg')
svgRoot.append(svgScript)
const svgDoc = new MockDocument(svgRoot)
sanitizeDocument(svgDoc, 'application/xhtml+xml')
assert.equal(svgRoot.children.length, 0, 'SVG-root script removed and no SVG <head> injected')

// 2. Test static frontend hygiene
const indexHtml = fs.readFileSync(path.join(root, 'web/index.html'), 'utf8')
const readerHtml = fs.readFileSync(path.join(root, 'web/reader.html'), 'utf8')
const appJs = fs.readFileSync(path.join(root, 'web/app.js'), 'utf8')
const readerJs = fs.readFileSync(path.join(root, 'web/reader.js'), 'utf8')
const epubJs = fs.readFileSync(path.join(root, 'web/foliate-js/epub.js'), 'utf8')
const viewJs = fs.readFileSync(path.join(root, 'web/foliate-js/view.js'), 'utf8')

assert.match(epubJs, /isXmlLike/, 'epub.js must sanitize XML media types')
assert.match(viewJs, /'noopener,noreferrer'/, 'view.js external links must pass noopener,noreferrer')

assert.doesNotMatch(indexHtml, /\son[a-z]+\s*=/i, 'index.html must not contain inline event handlers')
assert.doesNotMatch(readerHtml, /<script(?![^>]*\bsrc=)/i, 'reader.html must not contain inline scripts')
assert.doesNotMatch(appJs, /\bonerror\s*=\s*["']/i, 'app.js must not inject inline onerror attributes')
assert.doesNotMatch(appJs, /localStorage\.(get|set)Item\(\s*["']token["']/, 'app.js must not store/read JWT in localStorage')
assert.doesNotMatch(readerJs, /localStorage\.(get|set)Item\(\s*["']token["']/, 'reader.js must not read JWT from localStorage')

console.log('sanitize + frontend hygiene checks passed')
