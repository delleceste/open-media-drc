/* The seek ring on a cover (Now upright, the Qobuz page's full player).
 *
 * Two steps, so a stray touch on the cover never moves the music: the first touch
 * is held, undecided, until it lifts or moves. Lifted without moving (a tap), it
 * brings up a ring inscribed in the cover, 12 o'clock the start of the track,
 * clockwise to the end, the knob where it is now -- or, if the ring was already up,
 * puts it away. Moved instead (a swipe, from any point inside the cover, down or
 * otherwise) it never shows the ring; it tracks as a downward swipe-to-minimize
 * instead (onPull/onMinimize below), putting an already-shown ring away rather than
 * dragging it along. While the ring is up, a slide that *starts on the ring* moves
 * the knob round it (it stops at the start and the end, it never jumps across) and
 * lifting the finger seeks there; the knob first jumps to where the finger lands,
 * so a touch on the ring at any point, slid or not, seeks to that point.
 * Untouched, the ring goes away by itself after ten seconds (five after a seek). flash() shows it for a moment and fades it out, so the user knows it
 * is there.
 *
 *   new K.SeekRing(box, { usable(), elapsed(), duration(), seek(seconds) })
 * Optional onMinimize is called on a downward swipe past a threshold, and
 * onPull(distance) moves the player with the finger as that swipe happens;
 * a tap always just reveals (or puts away) the ring, never minimizes -- or, with
 * an optional onTap, calls that instead (a shown ring is still put away).
 * Optional onScroll(up) and onScrollEnd(velocity) take the vertical swipes off the
 * ring that are not a pull: an upward one, or any once scrolled() says the page under
 * the cover is scrolled (up: pixels moved up since the touch, velocity: px/ms upward).
 * Optional sideways: true leaves a sideways swipe off the ring to the pager
 * (K.pagerSwipe on the sheet the cover is in); a slide on the ring stays its own.
 * `box` is the cover's element (position: relative); the ring is added to it. */
(() => {
const h = K.h;
const RING_R = 44;            // in the ring's 100 x 100 viewBox
const RING_GRAB = 0.11;       // how far off the ring a slide may start, as a share of the cover's width
const RING_IDLE_MS = 10000;   // the ring goes away this long after the last touch
const RING_SEEKED_MS = 5000;  // and this long after a slide on it seeks
const STEP_IDLE_MS = 8000;    // << / >> taps this close together keep seeking from where they got to
const RING_C = 2 * Math.PI * RING_R;
const SVG = 'http://www.w3.org/2000/svg';
const svg = (tag, attrs) => { const e = document.createElementNS(SVG, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); return e; };

// A finger that lands on a playback button and then slides is a swipe of the page (a scroll, the player sheet's
// drag, a cover fling), never a press: past this many pixels the button does nothing.
const SWIPE_PX = 10;
// The playback buttons everywhere: the Qobuz player and strip, Now's row and state chip, the enlarged cover's row.
K.TRANSPORT_SELECTOR = '.qz-pbtn, .now-skip, .now-step, .chip.state, .cover-max-ctl';
// One guard for all of them: a click that ends a slide (some sheets take the touch, touch-action: none, so the
// browser still delivers it) is swallowed before the button's own handler runs.
K.swipeGuard = { start: null, moved: false };
document.addEventListener('pointerdown', e => {
    K.swipeGuard.start = { x: e.clientX, y: e.clientY, id: e.pointerId };
    K.swipeGuard.moved = false;
}, true);
document.addEventListener('pointermove', e => {
    const s = K.swipeGuard.start;
    if (s && e.pointerId === s.id && Math.hypot(e.clientX - s.x, e.clientY - s.y) > SWIPE_PX) K.swipeGuard.moved = true;
}, true);
document.addEventListener('pointercancel', () => { K.swipeGuard.moved = true; }, true);   // the browser scrolled
document.addEventListener('click', e => {
    if (!e.detail || !K.swipeGuard.moved || !e.target.closest?.(K.TRANSPORT_SELECTOR)) return;
    e.stopImmediatePropagation();
    e.preventDefault();
}, true);

// Press-and-hold repeat for a << / >> button.  Nothing happens as the finger lands (it may be starting a swipe):
// a tap seeks once on release; a finger held still for a moment seeks and goes on seeking (the step grows with the
// pace, SeekRing.step); a finger that slides cancels it all.  A keyboard activation (click without a pointer) seeks
// once.
K.holdRepeat = (el, fn) => {
    let delay = null, tick = null, press = null;
    const stop = () => { clearTimeout(delay); clearInterval(tick); delay = tick = null; };
    el.addEventListener('pointerdown', e => {
        if (e.button !== 0) return;
        stop();
        press = { x: e.clientX, y: e.clientY, id: e.pointerId, fired: false };
        delay = setTimeout(() => {
            if (!press) return;
            press.fired = true;
            fn();
            tick = setInterval(fn, 220);
        }, 350);
    });
    el.addEventListener('pointermove', e => {
        if (press && e.pointerId === press.id && Math.hypot(e.clientX - press.x, e.clientY - press.y) > SWIPE_PX) {
            stop(); press = null;
        }
    });
    el.addEventListener('pointerup', e => {
        stop();
        if (press && e.pointerId === press.id && !press.fired) fn();
        press = null;
    });
    for (const t of ['pointercancel', 'pointerleave']) el.addEventListener(t, () => { stop(); press = null; });
    el.addEventListener('contextmenu', e => e.preventDefault());
    el.addEventListener('click', e => { e.stopImmediatePropagation(); if (!e.detail) fn(); }, true);
    return el;
};

K.SeekRing = class {
    constructor(box, o) {
        this.box = box; this.o = o;
        this.el = h('div', { class: 'seek-ring', hidden: true });
        const s = svg('svg', { viewBox: '0 0 100 100' });
        s.append(svg('circle', { class: 'sr-track', cx: 50, cy: 50, r: RING_R }));
        this.arc = svg('circle', { class: 'sr-arc', cx: 50, cy: 50, r: RING_R, transform: 'rotate(-90 50 50)', 'stroke-dasharray': `0 ${RING_C}` });
        this.knob = svg('circle', { class: 'sr-knob', cx: 50, cy: 50 - RING_R, r: 4.2 });
        s.append(this.arc, this.knob);
        this.time = h('div', { class: 'sr-time' });
        this.el.append(s, this.time);
        box.append(this.el);
        this.wire();
    }

    get shown() { return !this.el.hidden; }
    frac() { return this.o.elapsed() / this.o.duration(); }
    show() { this.el.classList.remove('fading'); this.el.hidden = false; this.paint(this.frac()); }
    hide() { clearTimeout(this.timer); this.el.classList.remove('fading'); this.el.hidden = true; }
    hideLater(ms) { clearTimeout(this.timer); this.timer = setTimeout(() => this.hide(), ms); }

    // Shared tap rhythm for the << / >> buttons: every tap seeks at once, 5 s for the
    // first of a run, then more the faster the taps follow each other (up to 8 x).
    step(direction, songid) {
        if (!this.o.usable()) return null;
        const now = performance.now(), previous = this.taps;
        const repeat = previous && previous.direction === direction && previous.songid === songid && now - previous.at < STEP_IDLE_MS;
        const interval = previous ? now - previous.at : 0;
        const amount = repeat ? 5 * Math.max(1, Math.min(8, 600 / Math.max(75, interval))) : 5;
        this.taps = { direction, songid, at: now, count: repeat ? previous.count + 1 : 1 };
        this.show(); this.hideLater(Math.max(STEP_IDLE_MS, RING_IDLE_MS));
        return K.clamp(this.o.elapsed() + direction * amount, 0, Math.max(0, this.o.duration() - 1));
    }

    // shown for `ms`, then faded out (kiosk.css) -- untouched meanwhile
    flash(ms = 1000) {
        if (!this.o.usable()) return;
        this.show();
        clearTimeout(this.timer);
        this.timer = setTimeout(() => {
            this.el.classList.add('fading');
            this.timer = setTimeout(() => this.hide(), 600);
        }, ms);
    }

    paint(f) {
        const d = this.o.duration();
        this.arc.setAttribute('stroke-dasharray', `${(f * RING_C).toFixed(2)} ${RING_C}`);
        const a = f * 2 * Math.PI;
        this.knob.setAttribute('cx', (50 + RING_R * Math.sin(a)).toFixed(2));
        this.knob.setAttribute('cy', (50 - RING_R * Math.cos(a)).toFixed(2));
        this.time.textContent = d > 0 ? `${K.fmtClock(f * d)} / ${K.fmtClock(d)}` : '';
    }

    destroy() {
        this.hide(); this.taps = null;
        try { window.OmdrcApp && window.OmdrcApp.setPageScrolled(false); } catch {}
    }

    wire() {
        const box = this.box;
        box.addEventListener('contextmenu', e => e.preventDefault());
        let g = null;
        // is the finger on the ring (the circle's radius, give or take RING_GRAB)?
        const onRing = e => {
            const r = box.getBoundingClientRect();
            const d = Math.hypot(e.clientX - (r.left + r.width / 2), e.clientY - (r.top + r.height / 2));
            return Math.abs(d - r.width * RING_R / 100) <= Math.max(18, r.width * RING_GRAB);
        };
        const fracAt = e => {
            const r = box.getBoundingClientRect();
            const a = Math.atan2(e.clientX - (r.left + r.width / 2), -(e.clientY - (r.top + r.height / 2)));
            return (a / (2 * Math.PI) + 1) % 1;
        };
        box.addEventListener('pointerdown', e => {
            if (e.button !== 0) return;
            const usable = this.o.usable();
            if (!usable && !this.o.onMinimize && !this.o.onTap) return;   // nothing this gesture could do
            e.preventDefault();
            try { window.OmdrcApp && window.OmdrcApp.setPageScrolled(true); } catch {}   // not pull-to-reload
            if (usable && this.shown && !this.el.classList.contains('fading') && onRing(e)) {
                // the ring is up and the finger lands on it: the knob comes there, a slide drags it
                g = { id: e.pointerId, x: e.clientX, y: e.clientY, f: fracAt(e), moved: false };
                e.stopPropagation();                         // never a page swipe
                this.el.classList.add('active');           // drawn thick only while the finger is on it
                try { box.setPointerCapture(e.pointerId); } catch {}
                clearTimeout(this.timer);
                this.paint(g.f);
                return;
            }
            // anywhere else on the cover: wait for pointerup/pointermove to tell a tap
            // (reveals, or puts away, the ring) from a swipe down (minimizes instead;
            // the ring never appears for it, from any point inside the cover)
            g = { id: e.pointerId, x: e.clientX, y: e.clientY, cover: true, moved: false, dy: 0,
                wasShown: this.shown && !this.el.classList.contains('fading'), lastY: e.clientY, lastT: performance.now(), v: 0 };
            try { box.setPointerCapture(e.pointerId); } catch {}
        });
        box.addEventListener('pointermove', e => {
            if (!g || e.pointerId !== g.id) return;
            if (!g.moved && Math.hypot(e.clientX - g.x, e.clientY - g.y) < 8) return;
            if (!g.moved && g.cover && this.o.sideways && Math.abs(e.clientX - g.x) > 1.4 * Math.abs(e.clientY - g.y)) {
                g = null;                                    // the pager's swipe now
                try { window.OmdrcApp && window.OmdrcApp.setPageScrolled(false); } catch {}
                return;
            }
            if (!g.moved && g.cover && this.o.onScroll)    // decided once: a scroll, or a pull down
                g.scroll = e.clientY < g.y || !!(this.o.scrolled && this.o.scrolled());
            g.moved = true;
            if (g.cover) {
                if (g.wasShown) this.hide();   // a swipe puts a shown ring away, it never drags along with it
                if (g.scroll) {
                    const t = performance.now();
                    g.v = (g.lastY - e.clientY) / Math.max(1, t - g.lastT);
                    g.lastY = e.clientY; g.lastT = t;
                    this.o.onScroll(g.y - e.clientY);
                    return;
                }
                g.dy = Math.max(0, e.clientY - g.y);
                if (this.o.onPull) this.o.onPull(g.dy);
                return;
            }
            // the nearest of a, a - 1, a + 1 to where the knob is: no jump across 12 o'clock
            const a = fracAt(e);
            const near = [a - 1, a, a + 1].reduce((b, c) => Math.abs(c - g.f) < Math.abs(b - g.f) ? c : b);
            g.f = K.clamp(near, 0, 1);
            this.paint(g.f);
        });
        const end = e => {
            try { window.OmdrcApp && window.OmdrcApp.setPageScrolled(false); } catch {}
            if (!g || e.pointerId !== g.id) return;
            const d = g; g = null;
            this.el.classList.remove('active');
            if (d.cover) {
                if (!d.moved) {   // a tap: reveal the ring, or put an already-shown one away
                    // onTap answers false when it has nothing to open (no cover): the ring then
                    if (d.wasShown) this.hide();
                    else if (this.o.onTap && this.o.onTap() !== false) {}
                    else if (this.o.usable()) { this.show(); this.hideLater(RING_IDLE_MS); }
                } else if (d.scroll) this.o.onScrollEnd && this.o.onScrollEnd(performance.now() - d.lastT < 80 ? d.v : 0);
                else if (e.type === 'pointerup' && d.dy > 40) this.o.onMinimize && this.o.onMinimize();
                else if (this.o.onPull) this.o.onPull(0);
                return;
            }
            if (e.type === 'pointerup') this.o.seek(d.f * this.o.duration());
            else this.paint(this.frac());              // cancelled: the knob goes back
            this.hideLater(RING_SEEKED_MS);
        };
        box.addEventListener('pointerup', end);
        box.addEventListener('pointercancel', end);
    }
};

// The cover full screen (a tap on the cover of now.js, qobuz.js: their SeekRing's
// onTap), with its own seek ring; a top-right "Close" button, or a swipe up, closes it.
//   K.coverOpener(() => src, o, getMeta)   -> a function that opens it, if there is a cover
//                                            (false when there is none)
//   K.openCoverMax(src, { usable(), elapsed(), duration(), seek(seconds) }, meta)
// `getMeta`/`meta` is optional: { title, facts, albumId, transport: { playing(), action(name) } }.
// `albumId` looks up the facts line (label, year) itself when the caller does not
// already have it to hand; `transport` draws the same prev/play-pause/stop/next
// row as the main player, acting through `action('prev' | 'play' | 'pause' | 'stop' | 'next')`.
// `live()`, asked again every half second while open, follows the player:
// { title, artist, album, albumId, chips: [{ text, cls, color }] } (the track, its
// artist, the album; the label and year come from albumId; chips: format, DRC).
K.coverOpener = (getSrc, o, getMeta) => () => {
    const src = getSrc();
    if (!src) return false;
    K.openCoverMax(src, o, getMeta ? getMeta() : {});
    return true;
};

K.openCoverMax = (src, o, meta = {}) => {
    let closed = false;
    const art = h('div', { class: 'cover-max-art' }, h('img', { src, alt: '' }));
    let liveTimer = null;
    const close = () => { closed = true; clearInterval(liveTimer); ring.destroy(); document.removeEventListener('keydown', onKey); scrim.remove(); };
    const onKey = e => { if (e.key === 'Escape') close(); };
    const titleEl = h('div', { class: 'cover-max-title' }, meta.title || '');
    const artistEl = h('div', { class: 'cover-max-artist' });
    const albumEl = h('div', { class: 'cover-max-facts' });
    const factsEl = h('div', { class: 'cover-max-facts' }, meta.facts || '');
    const chipsEl = h('div', { class: 'cover-max-chips' });
    const info = h('div', { class: 'cover-max-info' }, titleEl, artistEl, albumEl, factsEl, chipsEl);
    // the label and year of an album, looked up once per album shown
    let factsFor = null;
    const lookFacts = (albumId, useTitle) => {
        if (!albumId || albumId === factsFor) return;
        factsFor = albumId;
        K.qobuzAlbumFacts(albumId).then(a => {
            if (closed || factsFor !== albumId) return;
            if (a && a.title && useTitle) titleEl.textContent = a.title;
            factsEl.textContent = a ? [a.label, a.year].filter(Boolean).join(' · ') : '';
        });
    };
    let chipsKey = '';
    const setText = (el, text) => { if (el.textContent !== (text || '')) el.textContent = text || ''; };
    const paintLive = () => {
        const m = meta.live();
        if (!m) return;
        setText(titleEl, m.title); setText(artistEl, m.artist); setText(albumEl, m.album);
        if ((m.albumId || null) !== factsFor) { factsEl.textContent = ''; factsFor = null; lookFacts(m.albumId, false); }
        const chips = (m.chips || []).filter(c => c && c.text);
        const key = JSON.stringify(chips);
        if (key !== chipsKey) {
            chipsKey = key;
            K.clear(chipsEl).append(...chips.map(c => h('span', { class: 'chip ' + (c.cls || ''), style: c.color ? `color: ${c.color}` : null }, c.text)));
        }
    };
    let controls = null;
    // << / >> seek at once, further the faster they are tapped; the target is kept here
    // so rapid taps build on each other before the player's own position catches up, and
    // the requests go one at a time, the newest target last
    let held = null, sending = false, pending = null;
    const flush = async () => {
        if (sending) return;
        sending = true;
        try { while (pending !== null) { const s = pending; pending = null; await o.seek(s); } }
        finally { sending = false; }
    };
    const ro = { ...o, elapsed: () => held && performance.now() - held.at < 2500 ? held.seconds : o.elapsed() };
    const nudge = dir => {
        if (closed || !o.usable()) return;
        const s = ring.step(dir, 'max');
        if (s === null) return;
        held = { seconds: s, at: performance.now() };
        ring.paint(s / o.duration());
        pending = s; flush();
    };
    const stepBtn = (dir, label, text) => K.holdRepeat(h('button', { type: 'button', class: 'btn cover-max-ctl cover-max-step', title: label, 'aria-label': label }, text), () => nudge(dir));
    if (meta.transport || o.usable()) {
        const t = meta.transport;
        let playing = t ? !!t.playing() : false;
        const act = (icon, label, fn) => h('button', { type: 'button', class: 'btn cover-max-ctl', title: label, 'aria-label': label, onclick: fn }, K.tIcon(icon));
        const toggle = act(playing ? 'pause' : 'play', 'Play / pause', () => {
            playing = !playing;                               // optimistic; the next poll confirms
            K.clear(toggle).append(K.tIcon(playing ? 'pause' : 'play'));
            t.action(playing ? 'play' : 'pause');
        });
        controls = h('div', { class: 'cover-max-controls' },
            o.usable() ? stepBtn(-1, 'Seek backward within this track', '<<') : null,
            ...(t ? [act('prev', 'Previous track', () => t.action('prev')), toggle,
                act('stop', 'Stop', () => { playing = false; K.clear(toggle).append(K.tIcon('play')); t.action('stop'); }),
                act('next', 'Next track', () => t.action('next'))] : []),
            o.usable() ? stepBtn(1, 'Seek forward within this track', '>>') : null);
    }
    // closed by a tap on the backdrop, one that also began there: the tap on the page's own
    // cover that opened this ends with a click hit-tested here, on the new backdrop
    let downOnScrim = false;
    const scrim = h('div', { class: 'scrim cover-max', onpointerdown: e => { downOnScrim = e.target === scrim; },
        onclick: e => { if (e.target === scrim && downOnScrim) close(); } },
        h('div', { class: 'cover-max-top' },
            h('button', { type: 'button', class: 'btn cover-max-close', title: 'Close', onclick: close }, K.tIcon('close'), h('span', {}, 'Close'))),
        art, info, controls);
    const ring = new K.SeekRing(art, ro);
    scrim.backClose = close;          // Android Back closes it (a synthetic click would not pass the backdrop test)
    // a swipe up, from anywhere but a knob being dragged, closes it like Close; touch events
    // so the page's own scrolling (a short screen) keeps working
    let sw = null;
    scrim.addEventListener('touchstart', e => {
        sw = e.touches.length === 1 && !ring.el.classList.contains('active') ? { x: e.touches[0].clientX, y: e.touches[0].clientY } : null;
    }, { passive: true });
    scrim.addEventListener('touchend', e => {
        const t = e.changedTouches[0];
        if (sw && t && sw.y - t.clientY > 70 && sw.y - t.clientY > 1.5 * Math.abs(t.clientX - sw.x)) close();
        sw = null;
    }, { passive: true });
    scrim.addEventListener('touchcancel', () => { sw = null; }, { passive: true });
    document.addEventListener('keydown', onKey);
    document.getElementById('overlay-root').append(scrim);
    if (meta.live) { paintLive(); liveTimer = setInterval(paintLive, 500); }
    else lookFacts(meta.albumId, true);
    // the ring shows for a moment and fades, so it is known to be there; then it stays
    // hidden until a touch on the cover asks for it (this file's header)
    ring.flash(2000);
};
})();
