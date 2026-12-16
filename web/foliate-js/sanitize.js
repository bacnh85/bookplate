const DANGEROUS_TAGS = new Set([
    'script', 'iframe', 'frame', 'frameset', 'object', 'embed', 'applet',
    'base', 'foreignobject', 'template', 'form',
])

const URL_ATTRS = new Set([
    'href', 'src', 'action', 'formaction', 'poster', 'data',
])

const BLOCKED_META_HTTP_EQUIV = new Set([
    'refresh', 'set-cookie', 'content-security-policy',
])

const CSP_CONTENT = "default-src 'self' blob: data:; style-src 'self' 'unsafe-inline' blob: data:; script-src 'none'; object-src 'none'; base-uri 'none';"

function isDangerousUrl(raw) {
    const cleaned = String(raw ?? '').replace(/[\u0000-\u0020]+/g, '')
    return /^(?:javascript|vbscript):/i.test(cleaned)
        || /^data:(?:text\/(?:html|xml)|application\/(?:xhtml|xml|svg\+xml)|image\/svg\+xml)/i.test(cleaned)
}

function isSafeStylesheetPI(node) {
    if ((node.target || '').toLowerCase() !== 'xml-stylesheet') return false
    const data = String(node.data || '')
    if (!/\btype\s*=\s*(['"])text\/css\1/i.test(data)) return false
    const hrefMatch = data.match(/\bhref\s*=\s*(['"])([^'"]*)\1/i)
    if (hrefMatch && isDangerousUrl(hrefMatch[2])) return false
    return true
}

function stripProcessingInstructions(root) {
    if (!root || !root.childNodes) return
    for (const node of [...root.childNodes]) {
        if (node.nodeType === 7 && !isSafeStylesheetPI(node)) {
            node.remove()
        } else if (node.childNodes && node.childNodes.length) {
            stripProcessingInstructions(node)
        }
    }
}

export function sanitizeDocument(doc, mediaType = '') {
    if (!doc || !doc.documentElement) return doc

    stripProcessingInstructions(doc)

    const toRemove = []
    for (const el of doc.querySelectorAll('*')) {
        const tag = (el.localName || el.tagName || '').toLowerCase()
        if (DANGEROUS_TAGS.has(tag)) {
            toRemove.push(el)
            continue
        }
        if (tag === 'meta') {
            const equiv = (el.getAttribute('http-equiv') || '').trim().toLowerCase()
            if (BLOCKED_META_HTTP_EQUIV.has(equiv)) {
                toRemove.push(el)
                continue
            }
        }
    }
    for (const el of toRemove) el.remove()

    for (const el of doc.querySelectorAll('*')) {
        const tag = (el.localName || el.tagName || '').toLowerCase()
        for (const attr of [...el.attributes]) {
            const name = attr.name.toLowerCase()
            const local = (attr.localName || attr.name).toLowerCase()
            if (name.startsWith('on') || name === 'srcdoc') {
                el.removeAttributeNode(attr)
                continue
            }
            if ((URL_ATTRS.has(name) || local === 'href') && isDangerousUrl(attr.value)) {
                el.removeAttributeNode(attr)
                continue
            }
            if ((tag === 'animate' || tag === 'set') && name === 'attributename') {
                const targetAttr = attr.value.trim().toLowerCase()
                if (targetAttr === 'href' || targetAttr.endsWith(':href') || targetAttr.startsWith('on')) {
                    el.removeAttributeNode(attr)
                }
            }
        }
    }

    const rootTag = (doc.documentElement.localName || doc.documentElement.tagName || '').toLowerCase()
    if (mediaType !== 'image/svg+xml' && rootTag === 'html') {
        const ns = doc.documentElement.namespaceURI
        const create = (tag) => ns ? doc.createElementNS(ns, tag) : doc.createElement(tag)
        let head = doc.head || [...doc.documentElement.children]
            .find((c) => (c.localName || c.tagName || '').toLowerCase() === 'head')
        if (!head) {
            head = create('head')
            doc.documentElement.prepend(head)
        }
        const meta = create('meta')
        meta.setAttribute('http-equiv', 'Content-Security-Policy')
        meta.setAttribute('content', CSP_CONTENT)
        head.prepend(meta)
    }

    return doc
}
