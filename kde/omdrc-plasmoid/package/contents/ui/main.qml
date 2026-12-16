import QtQuick
import QtQuick.Layouts
import org.kde.plasma.plasmoid
import org.kde.plasma.core as PlasmaCore
import org.kde.kirigami as Kirigami
import "levels.js" as L
import "dr.js" as DR

/* OMDRC Monitor: level meters, spectrum and cover of what an Open Media DRC
 * box plays, with prev / play-pause / next on hover.  A pure client of
 * omdrcctrl's HTTP endpoints, the same ones the kiosk and the Android app use:
 *
 *   /spectrum/stream?mode=vu|music   levels (and bands), server-sent events
 *   /spectrum/stream?mode=dr         the rolling DR history, new blocks only
 *   /spectrum/settings               the spectrum's dB floor
 *   /k/api/player                    state and current song, polled
 *   /k/api/transport                 play / pause / next / prev
 *   /qconnect/art                    the cover */
PlasmoidItem {
    id: root

    readonly property string host: Plasmoid.configuration.host.trim()
    readonly property int port: Plasmoid.configuration.port
    readonly property string meterStyle: Plasmoid.configuration.meterStyle
    readonly property string meterPair: Plasmoid.configuration.meterPair
    readonly property bool showSpectrum: Plasmoid.configuration.showSpectrum
    readonly property bool spectrumSplit: Plasmoid.configuration.spectrumSplit
    readonly property bool spectrumPeakHold: Plasmoid.configuration.spectrumPeakHold
    readonly property bool animationsPaused: Plasmoid.configuration.animationsPaused

    Plasmoid.contextualActions: [
        PlasmaCore.Action {
            text: i18n("Spectrum peak hold")
            checkable: true
            checked: root.spectrumPeakHold
            enabled: root.showSpectrum
            onTriggered: root.setConfig("spectrumPeakHold", !root.spectrumPeakHold)
        },
        PlasmaCore.Action {
            text: i18n("Pause animations")
            checkable: true
            checked: root.animationsPaused
            enabled: root.wantsLevels
            onTriggered: root.toggleAnimations()
        }
    ]
    readonly property bool spectrumBelow: Plasmoid.configuration.spectrumBelow
    readonly property string coverMode: Plasmoid.configuration.coverMode
    readonly property bool showTitle: Plasmoid.configuration.showTitle
    readonly property string backgroundMode: Plasmoid.configuration.backgroundMode
    readonly property color backgroundColor: Plasmoid.configuration.backgroundColor
    readonly property int backgroundOpacity: Plasmoid.configuration.backgroundOpacity
    readonly property int panelLength: Plasmoid.configuration.panelLength   // 0: automatic
    readonly property int panelInset: Plasmoid.configuration.panelInset
    readonly property int panelMarginStart: Plasmoid.configuration.panelMarginStart
    readonly property int panelMarginEnd: Plasmoid.configuration.panelMarginEnd
    readonly property string paneOrder: Plasmoid.configuration.paneOrder

    readonly property string base: host === "" ? ""
        : "http://" + (host.indexOf(":") >= 0 && host[0] !== "[" ? "[" + host + "]" : host) + ":" + port

    // what the box says
    property var player: ({ state: "stop", title: "", artist: "", album: "", file: "" })
    property bool reachable: false
    property string page: "cover"       // cover | queue | qobuz
    property string artPath: ""
    property int artRequestSerial: 0
    property int emptyArtPolls: 0
    property string simpleSearchQuery: ""
    property bool simpleSearchBusy: false
    property var simpleSearchAnswer: null
    property string qobuzOpenOption: ""
    property bool compactSearchRequested: false
    property bool compactSearchTyping: false
    onCompactSearchRequestedChanged: if (!compactSearchRequested) compactSearchTyping = false
    // Plasma's panel takes keyboard focus while an applet accepts input.
    Plasmoid.status: compactSearchTyping ? PlasmaCore.Types.AcceptingInputStatus
                                         : PlasmaCore.Types.ActiveStatus
    property bool stoppedSearchReady: false
    property bool autoOpenedSearch: false
    property string pollError: ""
    // The box answered but MPD did not: omdrcctrl is up, the daemon is not.
    property bool mpdDown: false
    property string mpdStart: ""        // the box's command to start MPD
    readonly property bool playing: player.state === "play"
    // A disc on the CD / S-PDIF input plays past MPD, which says "stop" meanwhile.
    property bool cdinActive: false
    readonly property string subtitle: [player.artist, player.album].filter(s => s).join(" — ")
    // the record label, and the audio quality as "bits/kHz": MPD's own format
    // while it plays, else what Qobuz says of the album
    readonly property string recordLabel: (albumInfo && albumInfo.label) || player.label || ""
    readonly property string audioQuality: {
        const a = /^(\d+):(\d+):\d+$/.exec(player.audio || "")
        if (a) return a[2] + "/" + Number((Number(a[1]) / 1000).toFixed(1))
        return albumInfo && albumInfo.bits ? albumInfo.bits + "/" + albumInfo.rate : ""
    }
    readonly property bool seekable: Number.isFinite(Number(player.duration)) && Number(player.duration) > 0
                                     && Number.isFinite(Number(player.elapsed))

    property var vu: silentVu()
    property var bands: []
    property var specLeft: []
    property var specRight: []
    property real floorDb: -40
    property var drFrame: null
    property var drBlocks: []
    property int drTrackAge: 0
    property real balanceDb: NaN
    property var balanceSamples: []
    readonly property int drWindow: Plasmoid.configuration.drWindow
    readonly property bool drPerSong: Plasmoid.configuration.drPerSong
    readonly property var drSelected: DR.selected(drBlocks, drTrackAge, drWindow, drPerSong)
    readonly property var drSummary: DR.summary(drFrame, drBlocks, drTrackAge, drWindow, drPerSong)
    readonly property bool drCalculating: drStream.url !== ""
    readonly property bool showDr: Plasmoid.configuration.showDr
    readonly property bool showBalance: Plasmoid.configuration.showBalance
    readonly property string balanceLook: Plasmoid.configuration.balanceLook
    readonly property real balanceWindow: Plasmoid.configuration.balanceWindow
    readonly property bool autoScreenDelay: Plasmoid.configuration.autoScreenDelay
    readonly property int manualScreenDelayMs: Math.max(0, Math.min(3000, Number(Plasmoid.configuration.screenDelayMs) || 0))
    property int estimatedScreenDelayMs: 0
    property bool hasScreenDelayEstimate: false
    readonly property int screenDelayMs: autoScreenDelay
        ? (hasScreenDelayEstimate ? estimatedScreenDelayMs : 0) : manualScreenDelayMs
    // The box-wide chain-delay margin asked for in the settings ("ms@stamp"), sent
    // to the box once Apply/OK stores it - not at start-up: another screen may
    // have changed the box since.
    readonly property string boxMarginRequest: Plasmoid.configuration.boxMarginRequest
    onBoxMarginRequestChanged: {
        const ms = parseInt(boxMarginRequest)
        if (base === "" || !Number.isFinite(ms)) return
        request("POST", "/spectrum/margin", { margin_ms: Math.max(0, Math.min(5000, ms)) },
                function () { root.readSettings() })
    }
    property var delayedFrames: []
    property int receivedFrameSequence: 0
    property int renderedFrameSequence: 0
    // Late frames are dropped, never drawn late (the kiosk's policy, core.js
    // K.streams): the lowest arrival - sent seen is the network at its best plus
    // the clocks' offset, relaxed by 100 ppm against drift.  -1: not seen yet.
    readonly property int frameStaleMs: 100
    property double bestTransitMs: -1
    property double bestTransitAt: 0

    readonly property bool wantsLevels: meterStyle !== "off" || showSpectrum || showDr || showBalance
    readonly property bool wantsLevelStream: meterStyle !== "off" || showSpectrum || showBalance
    readonly property bool wantsCover: coverMode !== "off" || !wantsLevels
    readonly property string coverUrl: !wantsCover || base === "" || !artPath ? "" : base + artPath

    readonly property string problem: host === "" ? i18n("Set the box's address in the widget's settings.")
        : !reachable && mpdDown && mpdStart !== ""
            ? i18n("MPD not running on %1 — start it with: %2", host, mpdStart)
        : !reachable && mpdDown ? i18n("MPD not running on %1", host)
        : !reachable ? i18n("Cannot reach %1:%2 — %3", host, port, pollError)
        : levels.url !== "" && levels.error !== "" ? levels.error
        : drStream.url !== "" && drStream.error !== "" ? drStream.error
        : ""

    Plasmoid.configurationRequired: host === ""
    Plasmoid.backgroundHints: Plasmoid.formFactor === PlasmaCore.Types.Horizontal
        || Plasmoid.formFactor === PlasmaCore.Types.Vertical ? PlasmaCore.Types.NoBackground
        : backgroundMode === "default"
        ? PlasmaCore.Types.DefaultBackground | PlasmaCore.Types.ConfigurableBackground
        : PlasmaCore.Types.NoBackground
    Plasmoid.icon: "audio-volume-high"

    // In a panel, while a track is loaded: the cover and the album's details.
    // Nothing of the widget's own while the pointer is on its buttons or search.
    // Shown for a second only: the tooltip's window takes the pointer, and
    // would keep it from the panel's widgets beneath it.
    property bool panelControlsHovered: false
    property bool tipExpired: false
    readonly property bool inPanel: Plasmoid.formFactor === PlasmaCore.Types.Horizontal
                                    || Plasmoid.formFactor === PlasmaCore.Types.Vertical
    readonly property bool quietTip: inPanel && (panelControlsHovered || compactSearchRequested || tipExpired)
    Timer {
        id: tipTimer
        interval: Kirigami.Units.toolTipDelay + 1000
        onTriggered: root.tipExpired = true
    }
    readonly property bool albumTip: inPanel && !quietTip && problem === "" && !!player.title
    toolTipMainText: quietTip || albumTip ? "" : player.title || i18n("OMDRC Monitor")
    toolTipSubText: quietTip || albumTip ? "" : problem !== "" ? problem
        : subtitle !== "" ? subtitle + (playing ? "" : " (" + stateText() + ")")
        : stateText()
    toolTipItem: albumTip ? albumTipItem : null
    property Item albumTipItem: AlbumTip { app: root }

    // The Qobuz album of the track playing, for the tooltip: the track's own
    // card at once, the album's (description, performers, awards) after.
    property var albumInfo: null
    readonly property string qobuzTrackId: (/\/trackId\/(\d+)/.exec(player.file || "") || [])[1] || ""
    onQobuzTrackIdChanged: {
        albumInfo = null
        const id = qobuzTrackId
        if (!id || base === "") return
        request("GET", "/qobuz/track/" + id, null, function (status, data) {
            if (id !== qobuzTrackId || !data || !data.ok || !data.track) return
            const composer = data.track.composer || ""
            albumInfo = Object.assign({}, data.track.album, { trackComposer: composer })
            const albumId = data.track.album && data.track.album.id
            if (!albumId) return
            request("GET", "/qobuz/album/" + encodeURIComponent(albumId), null, function (status, data) {
                if (id !== qobuzTrackId || !data || !data.ok || !data.album) return
                const info = data.album
                delete info.track_list
                albumInfo = Object.assign(info, { trackComposer: composer })
            }, 30000)
        }, 15000)
    }

    switchWidth: Kirigami.Units.gridUnit * 8
    switchHeight: Kirigami.Units.gridUnit * 5
    preferredRepresentation: Plasmoid.formFactor === PlasmaCore.Types.Planar
                             || Plasmoid.formFactor === PlasmaCore.Types.MediaCenter
                             ? fullRepresentation : compactRepresentation

    compactRepresentation: Item {
        id: compactRoot
        readonly property bool horizontalPanel: Plasmoid.formFactor === PlasmaCore.Types.Horizontal
        readonly property bool verticalPanel: Plasmoid.formFactor === PlasmaCore.Types.Vertical
        // A panel offers no resize handle: the length is a setting, or
        // follows the chosen panes.  The panes share whatever length it is.
        readonly property int length: Math.max(root.panelLength > 0 ? root.panelLength
                                      : horizontalPanel ? compactFace.implicitWidth : compactFace.implicitHeight,
                                      compactFace.compactSearchOpen ? 350 : 0)
        Layout.minimumWidth: horizontalPanel ? length : -1
        Layout.preferredWidth: horizontalPanel ? length : -1
        Layout.maximumWidth: horizontalPanel ? length : -1
        Layout.minimumHeight: verticalPanel ? length : -1
        Layout.preferredHeight: verticalPanel ? length : -1
        Layout.maximumHeight: verticalPanel ? length : -1
        Layout.fillHeight: horizontalPanel

        HoverHandler {
            onHoveredChanged: {
                root.tipExpired = false
                if (hovered) tipTimer.restart(); else tipTimer.stop()
            }
        }

        // Plasma reserves its own panel padding around the compact item. Let
        // the artwork and graphs occupy that space while preserving a chosen
        // inset inside the widget itself.
        Display {
            id: compactFace
            app: root
            compact: true
            horizontalPanel: compactRoot.horizontalPanel
            verticalPanel: compactRoot.verticalPanel
            readonly property real bleed: 7
            // pixels kept clear from the panel's edges (top/left, bottom/right)
            readonly property real marginStart: Math.max(0, Math.min(2 * bleed, root.panelMarginStart))
            readonly property real marginEnd: Math.max(0, Math.min(2 * bleed, root.panelMarginEnd))
            readonly property real across: 2 * bleed - marginStart - marginEnd
            x: verticalPanel ? marginStart - bleed : 0
            y: horizontalPanel ? marginStart - bleed : 0
            width: compactRoot.width + (verticalPanel ? across : 0)
            height: compactRoot.height + (horizontalPanel ? across : 0)
            onActivated: root.expanded = !root.expanded
        }
    }

    fullRepresentation: Display {
        app: root
        // No size hint may depend on the page, or switching views resizes the
        // widget: a larger minimum would force an already-shrunk widget to
        // grow, and on the desktop the applet also follows preferredWidth/
        // Height when it changes. All views fill whatever size the user left
        // (the queue and Qobuz views scroll), so the hints stay constant and
        // only describe the widget's own sensible bounds, once.
        Layout.minimumWidth: Kirigami.Units.gridUnit * 6
        Layout.minimumHeight: Kirigami.Units.gridUnit * 3
        Layout.preferredWidth: Kirigami.Units.gridUnit * 30
        Layout.preferredHeight: Kirigami.Units.gridUnit * 24
    }

    function silentVu() {
        return { left_rms: L.FLOOR, right_rms: L.FLOOR, left_peak: L.FLOOR, right_peak: L.FLOOR }
    }

    function stateText() {
        return player.state === "play" ? i18n("playing")
             : player.state === "pause" ? i18n("paused") : i18n("stopped")
    }

    function request(method, path, body, done, timeoutMs, headers) {
        const xhr = new XMLHttpRequest()
        const url = base + path
        xhr.onreadystatechange = function () {
            if (xhr.readyState !== XMLHttpRequest.DONE) return
            let data = null
            try { data = JSON.parse(xhr.responseText) } catch (e) { }
            if (done) done(xhr.status, data)
        }
        xhr.open(method, url)
        xhr.timeout = timeoutMs || 4000
        if (body !== null) xhr.setRequestHeader("Content-Type", "application/json")
        if (headers) for (const key of Object.keys(headers)) xhr.setRequestHeader(key, headers[key])
        xhr.send(body === null ? null : JSON.stringify(body))
        return xhr
    }

    function poll() {
        if (base === "") { reachable = false; return }
        const asked = base
        request("GET", "/k/api/player", null, function (status, data) {
            if (asked !== base) return
            if (status === 200 && data && data.ok) {
                const was = reachable
                reachable = true
                pollError = ""
                mpdDown = false
                player = data
                if (data.state === "stop" && !cdinActive && !stoppedSearchReady
                        && !stopSearchTimer.running) stopSearchTimer.start()
                else if (data.state !== "stop") {
                    stopSearchTimer.stop()
                    stoppedSearchReady = false
                    compactSearchRequested = false
                    if (autoOpenedSearch && page === "qobuz") page = "cover"
                    autoOpenedSearch = false
                }
                pollArt()
                if (!was) readSettings()
                if (playing || !wantsLevels) cdinActive = false
                else pollCdin()
            } else {
                reachable = false
                // an older box sends no mpd_down, only MPD's refusal as text
                mpdDown = status === 200 && !!data
                    && (data.mpd_down === true || /refused/i.test(data.error || ""))
                mpdStart = mpdDown && data.mpd_start ? data.mpd_start : ""
                pollError = status === 0 ? i18n("no answer")
                          : data && data.error ? data.error : i18n("HTTP %1", status)
            }
        })
    }

    function pollCdin() {
        request("GET", "/cdin/status", null, function (status, data) {
            cdinActive = status === 200 && !!data && data.active === true
        })
    }
    onCdinActiveChanged: {
        if (cdinActive) {
            stopSearchTimer.stop()
            compactSearchRequested = false
            if (autoOpenedSearch && page === "qobuz") page = "cover"
            autoOpenedSearch = false
        }
        else if (reachable && player.state === "stop" && !stoppedSearchReady)
            stopSearchTimer.start()
    }

    function pollArt() {
        const asked = base, serial = ++artRequestSerial
        request("GET", "/qconnect/status", null, function (status, data) {
            if (asked !== base || serial !== artRequestSerial || status !== 200 || !data || !data.ok) return
            const nextArt = data.art || ""
            emptyArtPolls = nextArt ? 0 : emptyArtPolls + 1
            // A track change can briefly report no art before resolving the
            // same album URL. Keep the image through that intermediate poll.
            if (nextArt || emptyArtPolls > 1) artPath = nextArt
        })
    }

    function readSettings() {
        request("GET", "/spectrum/settings", null, function (status, data) {
            if (status !== 200 || !data) return
            if (Number.isFinite(Number(data.floor_db))) floorDb = Number(data.floor_db)
            const margin = data.drc_delay_terms_ms && Number(data.drc_delay_terms_ms.margin)
            if (Number.isFinite(margin)) {
                estimatedScreenDelayMs = Math.max(0, Math.min(3000, Math.round(margin)))
                hasScreenDelayEstimate = true
            }
        })
    }

    // The DR stream (compact): the whole history when the connection does not
    // continue the one held here, else only the blocks that follow, with the
    // window's length to trim to.  Blocks that do not follow on are not guessed
    // at: the history is dropped and the stream asked for all of it again.
    property double drGen: -1
    property double drEnd: 0
    function receiveDrFrame(data) {
        const whole = Array.isArray(data.dr_blocks), added = Array.isArray(data.dr_blocks_add)
        if (added && (data.dr_blocks_gen !== drGen || data.dr_blocks_end - data.dr_blocks_add.length !== drEnd)) {
            drGen = -1
            drEnd = 0
            drStream.restart()
            return
        }
        drFrame = data
        if (data.dr) drTrackAge = Number(data.dr.track_age_blocks) || 0
        if (!whole && !added) return
        let blocks = whole ? data.dr_blocks : drBlocks.concat(data.dr_blocks_add)
        const len = Number(data.dr_blocks_len)
        if (Number.isInteger(len) && blocks.length > len) blocks = len > 0 ? blocks.slice(-len) : []
        drBlocks = blocks
        drGen = Number.isFinite(Number(data.dr_blocks_gen)) ? Number(data.dr_blocks_gen) : -1
        drEnd = Number(data.dr_blocks_end) || 0
    }

    function receiveLevelFrame(data) {
        // Due when it would have arrived with nothing in the way, plus this
        // screen's wait.  Past due by more than frameStaleMs - a network backlog,
        // or a GUI thread (shared by the whole shell) that fell behind - it is
        // dropped, here and again when its timer fires.  A status frame (waiting,
        // an error) is news however old: the box sends it once and keeps it.
        const now = Date.now()
        let origin = now
        const sent = Number(data.sent)
        if (Number.isFinite(sent)) {
            const transit = now - sent
            const relaxed = bestTransitMs < 0 ? transit
                          : bestTransitMs + (now - bestTransitAt) * 1e-4
            bestTransitMs = Math.min(transit, relaxed)
            bestTransitAt = now
            const published = Number(data.published)
            origin = (Number.isFinite(published) ? published : sent) + bestTransitMs
        }
        const live = data.ok === true && data.state === "running"
        const due = origin + screenDelayMs
        if (live && now > due + frameStaleMs) return
        // Always through the timer, even when already due: a burst read in one
        // go from the stream then draws only its newest frame.
        const queue = delayedFrames.slice()
        queue.push({ due: due, live: live, sequence: ++receivedFrameSequence, data: data })
        queue.sort((a, b) => a.due - b.due)
        // Bound memory if a UI thread stalls; old frames are no longer useful
        // once a newer analyzer frame is due.
        if (queue.length > 100) queue.splice(0, queue.length - 100)
        delayedFrames = queue
        scheduleDelayedFrames()
    }

    function scheduleDelayedFrames() {
        if (!delayedFrames.length) { delayedFrameTimer.stop(); return }
        const due = delayedFrames[0].due
        if (delayedFrameTimer.running && delayedFrameTimer.due <= due) return
        delayedFrameTimer.due = due
        delayedFrameTimer.interval = Math.max(1, due - Date.now())
        delayedFrameTimer.restart()
    }

    function drawDelayedFrames() {
        const now = Date.now(), queue = delayedFrames.slice()
        let latest = null, count = 0
        while (count < queue.length && queue[count].due <= now) {
            const f = queue[count]
            if (f.sequence > renderedFrameSequence && (!f.live || now <= f.due + frameStaleMs)
                    && (!latest || f.sequence > latest.sequence))
                latest = f
            count++
        }
        if (count) delayedFrames = queue.slice(count)
        if (latest) {
            renderedFrameSequence = latest.sequence
            applyLevelFrame(latest.data)
        }
        scheduleDelayedFrames()
    }

    function applyLevelFrame(data) {
        if (data.vu && data.vu.left_rms !== undefined) {
            vu = data.vu
            updateBalance(data.vu)
        }
        if (Array.isArray(data.bands) && data.bands.length) {
            const key = JSON.stringify(data.bands)
            if (key !== levels.bandsKey) { levels.bandsKey = key; bands = data.bands }
            specLeft = Array.isArray(data.left) ? data.left : []
            specRight = Array.isArray(data.right) ? data.right : []
        }
    }

    function setConfig(key, value) { Plasmoid.configuration[key] = value }
    function cycleMeterStyle() {
        const styles = ["bars", "needles"], i = styles.indexOf(meterStyle)
        if (meterStyle !== "off") setConfig("meterStyle", styles[(i + 1) % styles.length])
    }
    function cycleDrWindow() {
        const i = DR.WINDOWS.indexOf(drWindow)
        setConfig("drWindow", DR.WINDOWS[(i + 1) % DR.WINDOWS.length])
    }
    function toggleAnimations() { setConfig("animationsPaused", !animationsPaused) }
    function toggleBalanceLook() { setConfig("balanceLook", balanceLook === "split" ? "bar" : "split") }
    function cycleBalanceWindow() {
        const ws = [0.3, 1, 3, 5, 15, 30, 60], i = ws.indexOf(balanceWindow)
        setConfig("balanceWindow", ws[(i + 1) % ws.length])
    }
    // A minute of samples is kept whatever the window, so a longer one has its
    // history at once; they are kept in place, in time order (25 a second: no
    // copy of the minute per frame), and only the window's are summed.
    function updateBalance(vu) {
        const now = Date.now(), l = Number(vu.left_rms), r = Number(vu.right_rms)
        const samples = balanceSamples
        if (samples.length && now - samples[samples.length - 1].at > 1000) samples.length = 0
        if (Number.isFinite(l) && Number.isFinite(r) && Math.max(l, r) > -60)
            samples.push({ at: now, left: Math.pow(10, l / 10), right: Math.pow(10, r / 10) })
        const keep = now - Math.max(60000, balanceWindow * 1000)
        let old = 0
        while (old < samples.length && samples[old].at < keep) old++
        if (old) samples.splice(0, old)
        const start = Math.min(now - balanceWindow * 1000, samples.length ? samples[samples.length - 1].at : now)
        let left = 0, right = 0
        for (let i = samples.length - 1; i >= 0 && samples[i].at >= start; i--) {
            left += samples[i].left
            right += samples[i].right
        }
        balanceDb = left || right ? 10 * Math.log10(Math.max(right, 1e-12) / Math.max(left, 1e-12)) : NaN
    }

    function transport(action) {
        if (action === "toggle") action = playing ? "pause" : "play"
        // Show the change at once; the next poll confirms or corrects it.
        if (action === "play" || action === "pause" || action === "stop")
            player = Object.assign({}, player, { state: action })
        if (action === "stop" && !cdinActive) {
            stoppedSearchReady = false
            stopSearchTimer.restart()
        }
        request("POST", "/k/api/transport", { action: action }, function (status, data) {
            if (!(data && data.ok))
                console.warn("omdrc: transport", action, "failed:", data ? data.error : status)
            poll()
        })
    }

    function seek(seconds) {
        if (!seekable) return
        const value = Math.max(0, Math.min(Number(player.duration), seconds))
        player = Object.assign({}, player, { elapsed: value })
        request("POST", "/k/api/transport", { action: "seek", seconds: value }, function () { poll() })
    }
    function openPage(name) { page = name; expanded = true }
    function dismissCompactSearch() {
        compactSearchRequested = false
        stoppedSearchReady = true
        stopSearchTimer.stop()
    }

    function openQobuzOption(option) {
        qobuzOpenOption = option
        openPage("qobuz")
    }

    function simpleSearch(text) {
        const query = text.trim()
        if (!query || simpleSearchBusy || !base) return
        simpleSearchQuery = query
        simpleSearchBusy = true
        const asked = base
        request("GET", "/qobuz/search?q=" + encodeURIComponent(query) + "&sort=relevance",
                null, function (status, data) {
            if (asked !== base) return
            simpleSearchBusy = false
            simpleSearchAnswer = { query: query, data: data && data.ok ? data : null,
                                   error: data && data.error ? data.error : i18n("Search failed") }
            qobuzOpenOption = ""
            openPage("qobuz")
        }, 120000)
    }

    onBaseChanged: {
        reachable = false
        mpdDown = false
        stopSearchTimer.stop()
        stoppedSearchReady = false
        compactSearchRequested = false
        autoOpenedSearch = false
        ++artRequestSerial
        artPath = ""
        emptyArtPolls = 0
        player = { state: "stop", title: "", artist: "", album: "", file: "" }
        poll()
    }
    Component.onCompleted: poll()

    Timer {
        id: stopSearchTimer
        interval: 2300
        repeat: false
        onTriggered: {
            if (!root.reachable || root.player.state !== "stop" || root.cdinActive) return
            root.stoppedSearchReady = true
            if (Plasmoid.formFactor === PlasmaCore.Types.Horizontal
                    || Plasmoid.formFactor === PlasmaCore.Types.Vertical)
                root.compactSearchRequested = true
            else if (root.page === "cover") {
                root.autoOpenedSearch = true
                root.page = "qobuz"
            }
        }
    }

    Timer {
        interval: root.expanded || Plasmoid.formFactor === PlasmaCore.Types.Planar ? 1500 : 2500
        repeat: true
        running: root.base !== ""
        onTriggered: root.poll()
    }

    Timer {
        id: settingsRefresh
        interval: 5000
        repeat: true
        running: root.reachable
        onTriggered: root.readSettings()
    }

    Timer {
        id: delayedFrameTimer
        property double due: 0
        repeat: false
        onTriggered: root.drawDelayedFrames()
    }

    // Only while there is something to show, and the animations are not
    // paused: the box enables MPD's analyzer FIFO output for as long as anyone
    // listens.
    // compact=1: the box leaves out of a level frame the DR state (the DR stream
    // has it) and the bands while they are the ones last sent on the connection;
    // they are filled back in here, so every frame reaches the views whole.
    SseStream {
        id: levels
        property string bandsKey: ""
        property var lastBands: []
        url: root.base !== "" && root.reachable && root.wantsLevelStream && !root.animationsPaused
             && (root.playing || root.cdinActive)
             ? root.base + "/spectrum/stream?compact=1&mode=" + (root.showSpectrum ? "music" : "vu")
             : ""
        onUrlChanged: if (url === "") {
            root.bestTransitMs = -1
            root.delayedFrames = []
            delayedFrameTimer.stop()
            root.vu = root.silentVu()
            root.specLeft = root.bands.map(() => L.FLOOR)
            root.specRight = root.specLeft
            root.balanceSamples = []
            root.balanceDb = NaN
        }
        onFrame: (data) => {
            if ("bands" in data) lastBands = data.bands
            else data.bands = lastBands
            root.receiveLevelFrame(data)
        }
    }

    // The rolling three-second DR history, on a stream of its own (the level
    // stream carries none of it), sent only when it changes.  Paused with the
    // animations, so the box can rest: the history starts again on resuming.  Every connection
    // says which history is held here, so the bounded streams' rotation every
    // few seconds sends the new blocks only, not the whole window again.
    SseStream {
        id: drStream
        url: root.base !== "" && root.reachable && root.showDr && !root.animationsPaused
             && (root.playing || root.cdinActive) ? root.base + "/spectrum/stream?compact=1&mode=dr" : ""
        query: "dr_gen=" + root.drGen + "&dr_end=" + root.drEnd
        onUrlChanged: if (url === "") {
            root.drFrame = null
            root.drBlocks = []
            root.drTrackAge = 0
            root.drGen = -1
            root.drEnd = 0
        }
        onFrame: (data) => root.receiveDrFrame(data)
    }
}
