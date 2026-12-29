const parseViewport = str => str
    ?.split(/[,;\s]/) // NOTE: technically, only the comma is valid
    ?.filter(x => x)
    ?.map(x => x.split('=').map(x => x.trim()))

const getViewport = (doc, viewport) => {
    // use `viewBox` for SVG
    if (doc.documentElement.localName === 'svg') {
        const [, , width, height] = doc.documentElement
            .getAttribute('viewBox')?.split(/\s/) ?? []
        return { width, height }
    }

    // get `viewport` `meta` element
    const meta = parseViewport(doc.querySelector('meta[name="viewport"]')
        ?.getAttribute('content'))
    if (meta) return Object.fromEntries(meta)

    // fallback to book's viewport
    if (typeof viewport === 'string') return parseViewport(viewport)
    if (viewport?.width && viewport.height) return viewport

    // if no viewport (possibly with image directly in spine), get image size
    const img = doc.querySelector('img')
    if (img) return { width: img.naturalWidth, height: img.naturalHeight }

    // just show *something*, i guess...
    console.warn(new Error('Missing viewport properties'))
    return { width: 1000, height: 2000 }
}

export class FixedLayout extends HTMLElement {
    static observedAttributes = ['zoom', 'flow']
    #root = this.attachShadow({ mode: 'closed' })
    #sheet
    #observer = new ResizeObserver(() => this.#render())
    #spreads
    #index = -1
    defaultViewport
    spread
    #portrait = false
    #left
    #right
    #center
    #side
    #zoom
    #flow = 'paginated'
    #scrollObserver = null
    #scrollPages = []
    #defaultAspect = 1.414
    #onScrollBound = () => this.#onScroll()
    #scrollRaf = 0
    constructor() {
        super()

        this.#sheet = new CSSStyleSheet()
        this.#root.adoptedStyleSheets = [this.#sheet]
        this.#applyHostStyle()

        this.#observer.observe(this)
    }
    #applyHostStyle() {
        if (this.#flow === 'scrolled') {
            this.#sheet.replaceSync(`:host {
                width: 100%;
                height: 100%;
                display: flex;
                flex-direction: column;
                justify-content: flex-start;
                align-items: center;
                gap: 12px;
                padding: 12px 0;
                box-sizing: border-box;
                overflow: auto;
            }`)
        } else {
            this.#sheet.replaceSync(`:host {
                width: 100%;
                height: 100%;
                display: flex;
                justify-content: center;
                align-items: center;
                overflow: auto;
            }`)
        }
    }
    attributeChangedCallback(name, _, value) {
        switch (name) {
            case 'zoom':
                this.#zoom = value !== 'fit-width' && value !== 'fit-page'
                    ? parseFloat(value) : value
                this.#render()
                break
            case 'flow': {
                const nextFlow = value === 'scrolled' ? 'scrolled' : 'paginated'
                if (nextFlow === this.#flow) return
                const cur = this.book && this.#spreads ? Math.max(0, this.index) : 0
                this.#flow = nextFlow
                this.#applyHostStyle()
                if (!this.book) break
                if (this.#flow === 'scrolled') {
                    this.#mountScrolled(cur)
                } else {
                    this.#teardownScrolled()
                    this.#index = -1
                    const section = this.book.sections[cur]
                    if (section) {
                        const sp = this.getSpreadOf(section)
                        if (sp) this.goToSpread(sp.index, sp.side, 'page')
                    }
                }
                break
            }
        }
    }
    #teardownScrolled() {
        this.#scrollObserver?.disconnect()
        this.#scrollObserver = null
        this.#scrollPages = []
        this.removeEventListener('scroll', this.#onScrollBound)
        if (this.#scrollRaf) {
            cancelAnimationFrame(this.#scrollRaf)
            this.#scrollRaf = 0
        }
    }
    #scrolledPageWidth(pageWidth) {
        const rectW = this.getBoundingClientRect().width || 800
        const availW = Math.max(200, rectW - 24)
        if (typeof this.#zoom === 'number' && !isNaN(this.#zoom) && pageWidth > 0)
            return pageWidth * this.#zoom
        return availW
    }
    #applyScrolledFrameSize(entry) {
        const w = this.#scrolledPageWidth(entry.width || 0)
        const aspect = entry.aspect || this.#defaultAspect
        const h = w * aspect
        Object.assign(entry.slot.style, {
            width: `${w}px`,
            height: `${h}px`,
            flexShrink: '0',
            overflow: 'hidden',
            position: 'relative',
            background: 'rgba(128,128,128,0.08)',
        })
        if (entry.frame?.iframe && entry.width > 0 && entry.height > 0) {
            const scale = w / entry.width
            const { iframe, onZoom } = entry.frame
            if (onZoom) onZoom({ doc: iframe.contentDocument, scale })
            const iframeScale = onZoom ? scale : 1
            Object.assign(iframe.style, {
                width: `${entry.width * iframeScale}px`,
                height: `${entry.height * iframeScale}px`,
                transform: onZoom ? 'none' : `scale(${scale})`,
                transformOrigin: 'top left',
                display: 'block',
            })
            Object.assign(entry.frame.element.style, {
                width: `${entry.width * scale}px`,
                height: `${entry.height * scale}px`,
                overflow: 'hidden',
                display: 'block',
            })
        }
    }
    async #loadScrolledPage(entry) {
        if (entry.loading || entry.frame || this.#flow !== 'scrolled') return
        entry.loading = true
        try {
            const section = this.book.sections[entry.index]
            const src = await section?.load?.()
            if (this.#flow !== 'scrolled' || !entry.slot.isConnected) return
            const frame = await this.#createFrame({ index: entry.index, src }, entry.slot)
            if (this.#flow !== 'scrolled' || !entry.slot.isConnected) return
            entry.frame = frame
            if (frame.width > 0 && frame.height > 0) {
                entry.width = frame.width
                entry.height = frame.height
                const aspect = frame.height / frame.width
                entry.aspect = aspect
                if (this.#scrollPages.every(p => p === entry || !p.frame)) {
                    this.#defaultAspect = aspect
                    for (const p of this.#scrollPages) this.#applyScrolledFrameSize(p)
                    return
                }
            }
            this.#applyScrolledFrameSize(entry)
        } finally {
            entry.loading = false
        }
    }
    #mountScrolled(initialIndex = 0) {
        this.#teardownScrolled()
        this.#left = this.#right = this.#center = null
        this.#root.replaceChildren()
        this.#scrollPages = this.book.sections.map((_, i) => {
            const slot = document.createElement('div')
            slot.dataset.pageIndex = String(i)
            const entry = { index: i, slot, frame: null, loading: false, width: 0, height: 0, aspect: null }
            this.#applyScrolledFrameSize(entry)
            this.#root.append(slot)
            return entry
        })
        if (typeof IntersectionObserver !== 'undefined') {
            this.#scrollObserver = new IntersectionObserver(entries => {
                for (const io of entries) {
                    if (!io.isIntersecting) continue
                    const idx = Number(io.target.dataset.pageIndex)
                    const page = this.#scrollPages[idx]
                    if (page) this.#loadScrolledPage(page)
                }
            }, { root: this, rootMargin: '400px 0px' })
            for (const p of this.#scrollPages) this.#scrollObserver.observe(p.slot)
        }
        this.addEventListener('scroll', this.#onScrollBound, { passive: true })
        const clamped = Math.max(0, Math.min(this.#scrollPages.length - 1, initialIndex))
        this.#index = clamped
        const target = this.#scrollPages[clamped]
        if (target) {
            this.#loadScrolledPage(target)
            target.slot.scrollIntoView?.({ block: 'start' })
        }
        this.#reportLocation('page')
    }
    #onScroll() {
        if (this.#flow !== 'scrolled' || this.#scrollRaf) return
        this.#scrollRaf = requestAnimationFrame(() => {
            this.#scrollRaf = 0
            if (this.#flow !== 'scrolled' || !this.#scrollPages.length) return
            const hostTop = this.getBoundingClientRect().top
            const targetY = hostTop + this.clientHeight * 0.25
            let best = this.#index
            let bestDist = Infinity
            for (const p of this.#scrollPages) {
                const r = p.slot.getBoundingClientRect()
                const dist = r.top <= targetY && r.bottom >= targetY
                    ? 0 : Math.abs(r.top - targetY)
                if (dist < bestDist) { bestDist = dist; best = p.index }
            }
            if (best !== this.#index) {
                this.#index = best
                this.#reportLocation('scroll')
            }
        })
    }
    async #createFrame({ index, src: srcOption }, parent = this.#root) {
        const srcOptionIsString = typeof srcOption === 'string'
        const src = srcOptionIsString ? srcOption : srcOption?.src
        const onZoom = srcOptionIsString ? null : srcOption?.onZoom
        const element = document.createElement('div')
        element.setAttribute('dir', 'ltr')
        const iframe = document.createElement('iframe')
        if (src && index != null && index >= 0) iframe.dataset.sectionIndex = String(index)
        element.append(iframe)
        Object.assign(iframe.style, {
            border: '0',
            display: 'none',
            overflow: 'hidden',
        })
        // `allow-scripts` is needed for events because of WebKit bug
        // https://bugs.webkit.org/show_bug.cgi?id=218086
        iframe.setAttribute('sandbox', 'allow-same-origin allow-scripts')
        iframe.setAttribute('scrolling', 'no')
        iframe.setAttribute('part', 'filter')
        parent.append(element)
        if (!src) return { blank: true, element, iframe }
        return new Promise(resolve => {
            iframe.addEventListener('load', () => {
                const doc = iframe.contentDocument
                this.dispatchEvent(new CustomEvent('load', { detail: { doc, index } }))
                const { width, height } = getViewport(doc, this.defaultViewport)
                resolve({
                    element, iframe,
                    width: parseFloat(width),
                    height: parseFloat(height),
                    onZoom,
                })
            }, { once: true })
            iframe.src = src
        })
    }
    #render(side = this.#side) {
        if (this.#flow === 'scrolled') {
            for (const p of this.#scrollPages) this.#applyScrolledFrameSize(p)
            return
        }
        if (!side) return
        const left = this.#left ?? {}
        const right = this.#center ?? this.#right ?? {}
        const target = side === 'left' ? left : right
        const { width, height } = this.getBoundingClientRect()
        const portrait = this.spread !== 'both' && this.spread !== 'portrait'
            && height > width
        this.#portrait = portrait
        const blankWidth = left.width ?? right.width ?? 0
        const blankHeight = left.height ?? right.height ?? 0

        const scale = typeof this.#zoom === 'number' && !isNaN(this.#zoom)
            ? this.#zoom
            : (this.#zoom === 'fit-width'
                ? (portrait || this.#center
                    ? width / (target.width ?? blankWidth)
                    : width / ((left.width ?? blankWidth) + (right.width ?? blankWidth)))
                : (portrait || this.#center
                    ? Math.min(
                        width / (target.width ?? blankWidth),
                        height / (target.height ?? blankHeight))
                    : Math.min(
                        width / ((left.width ?? blankWidth) + (right.width ?? blankWidth)),
                        height / Math.max(
                            left.height ?? blankHeight,
                            right.height ?? blankHeight)))
            ) || 1

        const transform = frame => {
            let { element, iframe, width, height, blank, onZoom } = frame
            if (!iframe) return
            if (onZoom) onZoom({ doc: frame.iframe.contentDocument, scale })
            const iframeScale = onZoom ? scale : 1
            Object.assign(iframe.style, {
                width: `${width * iframeScale}px`,
                height: `${height * iframeScale}px`,
                transform: onZoom ? 'none' : `scale(${scale})`,
                transformOrigin: 'top left',
                display: blank ? 'none' : 'block',
            })
            Object.assign(element.style, {
                width: `${(width ?? blankWidth) * scale}px`,
                height: `${(height ?? blankHeight) * scale}px`,
                overflow: 'hidden',
                display: 'block',
                flexShrink: '0',
                marginBlock: 'auto',
            })
            if (portrait && frame !== target) {
                element.style.display = 'none'
            }
        }
        if (this.#center) {
            transform(this.#center)
        } else {
            transform(left)
            transform(right)
        }
    }
    async #showSpread({ left, right, center, side }) {
        this.#root.replaceChildren()
        this.#left = null
        this.#right = null
        this.#center = null
        if (center) {
            this.#center = await this.#createFrame(center)
            this.#side = 'center'
            this.#render()
        } else {
            this.#left = await this.#createFrame(left)
            this.#right = await this.#createFrame(right)
            this.#side = this.#left.blank ? 'right'
                : this.#right.blank ? 'left' : side
            this.#render()
        }
    }
    #goLeft() {
        if (this.#center || this.#left?.blank) return
        if (this.#portrait && this.#left?.element?.style?.display === 'none') {
            this.#side = 'left'
            this.#render()
            this.#reportLocation('page')
            return true
        }
    }
    #goRight() {
        if (this.#center || this.#right?.blank) return
        if (this.#portrait && this.#right?.element?.style?.display === 'none') {
            this.#side = 'right'
            this.#render()
            this.#reportLocation('page')
            return true
        }
    }
    open(book) {
        this.book = book
        const { rendition } = book
        this.spread = rendition?.spread
        this.defaultViewport = rendition?.viewport

        const rtl = book.dir === 'rtl'
        const ltr = !rtl
        this.rtl = rtl

        if (rendition?.spread === 'none')
            this.#spreads = book.sections.map(section => ({ center: section }))
        else this.#spreads = book.sections.reduce((arr, section, i) => {
            const last = arr[arr.length - 1]
            const { pageSpread } = section
            const newSpread = () => {
                const spread = {}
                arr.push(spread)
                return spread
            }
            if (pageSpread === 'center') {
                const spread = last.left || last.right ? newSpread() : last
                spread.center = section
            }
            else if (pageSpread === 'left') {
                const spread = last.center || last.left || ltr && i ? newSpread() : last
                spread.left = section
            }
            else if (pageSpread === 'right') {
                const spread = last.center || last.right || rtl && i ? newSpread() : last
                spread.right = section
            }
            else if (ltr) {
                if (last.center || last.right) newSpread().left = section
                else if (last.left || !i) last.right = section
                else last.left = section
            }
            else {
                if (last.center || last.left) newSpread().right = section
                else if (last.right || !i) last.left = section
                else last.right = section
            }
            return arr
        }, [{}])
    }
    get index() {
        if (this.#flow === 'scrolled') return Math.max(0, this.#index)
        const spread = this.#spreads[this.#index]
        const section = spread?.center ?? (this.#side === 'left'
            ? spread.left ?? spread.right : spread.right ?? spread.left)
        return this.book.sections.indexOf(section)
    }
    #reportLocation(reason) {
        this.dispatchEvent(new CustomEvent('relocate', { detail:
            { reason, range: null, index: this.index, fraction: 0, size: 1 } }))
    }
    getSpreadOf(section) {
        const spreads = this.#spreads
        for (let index = 0; index < spreads.length; index++) {
            const { left, right, center } = spreads[index]
            if (left === section) return { index, side: 'left' }
            if (right === section) return { index, side: 'right' }
            if (center === section) return { index, side: 'center' }
        }
    }
    async goToSpread(index, side, reason) {
        if (index < 0 || index > this.#spreads.length - 1) return
        if (index === this.#index) {
            this.#render(side)
            return
        }
        this.#index = index
        const spread = this.#spreads[index]
        if (spread.center) {
            const index = this.book.sections.indexOf(spread.center)
            const src = await spread.center?.load?.()
            await this.#showSpread({ center: { index, src } })
        } else {
            const indexL = this.book.sections.indexOf(spread.left)
            const indexR = this.book.sections.indexOf(spread.right)
            const srcL = await spread.left?.load?.()
            const srcR = await spread.right?.load?.()
            const left = { index: indexL, src: srcL }
            const right = { index: indexR, src: srcR }
            await this.#showSpread({ left, right, side })
        }
        this.#reportLocation(reason)
    }
    async select(target) {
        await this.goTo(target)
        // TODO
    }
    async goTo(target) {
        const { book } = this
        const resolved = await target
        const section = book.sections[resolved.index]
        if (!section) return
        if (this.#flow === 'scrolled') {
            if (!this.#scrollPages.length) this.#mountScrolled(resolved.index)
            const entry = this.#scrollPages[resolved.index]
            if (!entry) return
            this.#index = resolved.index
            await this.#loadScrolledPage(entry)
            entry.slot.scrollIntoView?.({ block: 'start' })
            this.#reportLocation('page')
            return
        }
        const { index, side } = this.getSpreadOf(section)
        await this.goToSpread(index, side)
    }
    async next() {
        if (this.#flow === 'scrolled')
            return this.goTo({ index: Math.min(this.book.sections.length - 1, this.#index + 1) })
        const s = this.rtl ? this.#goLeft() : this.#goRight()
        if (!s) return this.goToSpread(this.#index + 1, this.rtl ? 'right' : 'left', 'page')
    }
    async prev() {
        if (this.#flow === 'scrolled')
            return this.goTo({ index: Math.max(0, this.#index - 1) })
        const s = this.rtl ? this.#goRight() : this.#goLeft()
        if (!s) return this.goToSpread(this.#index - 1, this.rtl ? 'left' : 'right', 'page')
    }
    getContents() {
        return Array.from(this.#root.querySelectorAll('iframe'))
            .filter(frame => frame.contentDocument
                && frame.dataset.sectionIndex != null
                && Number(frame.dataset.sectionIndex) >= 0)
            .map(frame => ({
                doc: frame.contentDocument,
                index: Number(frame.dataset.sectionIndex),
            }))
    }
    destroy() {
        this.#teardownScrolled()
        this.#observer.unobserve(this)
    }
}

customElements.define('foliate-fxl', FixedLayout)
