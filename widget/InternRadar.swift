// Intern Radar — a desktop widget that shows dashboard/index.html, runs the job-board sweep every
// 5 hours (and as soon as the Mac is awake and online if a sweep is overdue), and queues links
// pasted into it for Claude to research (data/inbox.json).
// Build with widget/build.sh.
//
// Project root: $RADAR_ROOT, else `defaults write local.internradar.widget root /path/to/intern-radar`,
// else two levels above the .app bundle. Python: $RADAR_PYTHON, else the "python" default, else
// `python3` on PATH; always started through /usr/bin/env.
//
// Security model: dashboard/index.html is built from data other people control (scraped postings,
// model-written research). The page runs under a nonce CSP, but the bridge below still treats every
// message as hostile: only the dashboard's own main frame may post, every field is validated, keys and
// URLs must be ones the dashboard itself rendered, and the web view can never navigate anywhere else.

import Cocoa
import EventKit
import Network
import UserNotifications
import WebKit

/// WKUserContentController retains its handlers; this proxy keeps that reference weak so the app
/// delegate (and its web view) are not kept alive by a retain cycle.
final class WeakScriptMessageHandler: NSObject, WKScriptMessageHandler {
    weak var target: WKScriptMessageHandler?
    init(_ target: WKScriptMessageHandler) { self.target = target }
    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        target?.userContentController(controller, didReceive: message)
    }
}

/// What the currently built dashboard shows, read from the JSON embedded in index.html. Bridge messages
/// may only refer to these keys / URLs / copyable texts.
struct KnownDashboard {
    struct Entry { let url: String; let title: String; let mailTo: String }
    var entries: [String: Entry] = [:]
    var urls: Set<String> = []
    var copyable: Set<String> = []

    static func normalize(_ text: String) -> String {
        text.replacingOccurrences(of: "\r\n", with: "\n").replacingOccurrences(of: "\r", with: "\n")
    }

    static func load(from page: URL) -> KnownDashboard {
        var known = KnownDashboard()
        guard let html = try? String(contentsOf: page, encoding: .utf8),
              let open = html.range(of: "<script id=\"data\""),
              let gt = html.range(of: ">", range: open.upperBound..<html.endIndex),
              let close = html.range(of: "</script>", range: gt.upperBound..<html.endIndex),
              let data = String(html[gt.upperBound..<close.lowerBound]).data(using: .utf8),
              let object = try? JSONSerialization.jsonObject(with: data),
              let all = object as? [String: Any] else { return known }
        for (key, value) in all {
            guard let o = value as? [String: Any] else { continue }
            let url = o["url"] as? String ?? ""
            let title = "\(o["company"] as? String ?? "") — \(o["role"] as? String ?? "")"
            known.entries[key] = Entry(url: url, title: title, mailTo: o["mailTo"] as? String ?? "")
            if !url.isEmpty { known.urls.insert(url) }
            guard let d = o["details"] as? [String: Any] else { continue }
            for c in d["contacts"] as? [[String: Any]] ?? [] {
                if let e = c["email"] as? String, !e.isEmpty { known.copyable.insert(normalize(e)) }
            }
            if let draft = d["draft"] as? [String: Any], let body = draft["body"] as? String, !body.isEmpty {
                known.copyable.insert(normalize(body))
            }
        }
        return known
    }
}

/// Validation for everything that crosses the JS bridge or comes from data files.
enum Check {
    static let messageTypes: Set<String> = ["link", "mail", "seen", "copy", "applied", "stage"]
    static let stages: Set<String> = ["applied", "assessment", "interview", "offer", "rejected", "withdrawn"]

    /// Control and format characters (newlines, bidi overrides, zero-width) become spaces, runs of
    /// spaces collapse, the result is cut to `max` characters. Text queued for a Claude run is one line.
    static func oneLine(_ text: String, max: Int) -> String {
        var out = ""
        for scalar in text.unicodeScalars.prefix(max * 4) {
            let bad = CharacterSet.controlCharacters.contains(scalar) || scalar == "\u{2028}" || scalar == "\u{2029}"
            out.unicodeScalars.append(bad ? " " : scalar)
        }
        let collapsed = out.split(separator: " ", omittingEmptySubsequences: true).joined(separator: " ")
        return String(collapsed.prefix(max))
    }

    /// A key as the dashboard writes it (often a posting URL): 1...2000 characters, no control characters.
    static func key(_ value: Any?) -> String? {
        guard let k = value as? String, !k.isEmpty, k.count <= 2000,
              !k.unicodeScalars.contains(where: { CharacterSet.controlCharacters.contains($0) }) else { return nil }
        return k
    }

    /// An absolute http(s) URL with a host, at most 2000 characters.
    static func httpURL(_ value: Any?) -> URL? {
        guard let text = value as? String, text.count <= 2000,
              !text.unicodeScalars.contains(where: { CharacterSet.controlCharacters.contains($0) || $0 == " " }),
              // Some board URLs carry characters (| [ ]) that URL(string:) rejects: encode them and retry.
              let url = URL(string: text)
                ?? text.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed).flatMap({ URL(string: $0) }),
              let scheme = url.scheme?.lowercased(),
              scheme == "http" || scheme == "https", let host = url.host, !host.isEmpty else { return nil }
        return url
    }

    /// A link the user may open in the default browser / mail app.
    static func externalURL(_ url: URL) -> URL? {
        switch url.scheme?.lowercased() ?? "" {
        case "http", "https": return httpURL(url.absoluteString)
        case "mailto": return url.absoluteString.count <= 2000 ? url : nil
        default: return nil
        }
    }

    /// YYYY-MM-DD that is a real calendar date.
    static func isoDay(_ value: Any?) -> Date? {
        guard let text = value as? String, text.count == 10,
              text.range(of: "^[0-9]{4}-[0-9]{2}-[0-9]{2}$", options: .regularExpression) != nil else { return nil }
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.calendar = Calendar(identifier: .gregorian)
        f.timeZone = .current
        f.dateFormat = "yyyy-MM-dd"
        f.isLenient = false
        guard let date = f.date(from: text), f.string(from: date) == text else { return nil }
        return date
    }

    static func email(_ value: Any?) -> String? {
        guard let text = value as? String, text.count <= 254,
              !text.contains(where: { $0.isWhitespace }),
              text.range(of: "^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\\.[A-Za-z]{2,24}$",
                         options: .regularExpression) != nil else { return nil }
        return text
    }
}


/// The C flock(2) call. In Swift the name `flock` resolves to the `struct flock` type, so the function is
/// bound by its symbol name. Same lock semantics as Python's fcntl.flock on data/.state.lock.
@_silgen_name("flock") private func cFlock(_ fd: Int32, _ operation: Int32) -> Int32
final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate,
                         WKScriptMessageHandler, UNUserNotificationCenterDelegate {
    let root = AppDelegate.resolveRoot()
    let sweepInterval: TimeInterval = 5 * 3600
    let retryAfterFailure: TimeInterval = 15 * 60
    let compactHeight: CGFloat = 112
    let defaults = UserDefaults.standard

    var window: NSWindow!
    var web: WKWebView!
    var statusItem: NSStatusItem?
    var sweepMenuItem: NSMenuItem?
    var summaryMenuItem: NSMenuItem?
    var floatMenuItem: NSMenuItem!
    var collapseButton: NSButton!
    let monitor = NWPathMonitor()
    var online = false
    var sweeping = false
    var lastAttempt = Date.distantPast
    var loadedVersion = Date.distantPast
    var sweepFailed = false
    var napGuard: NSObjectProtocol?
    let events = EKEventStore()
    var remindersAllowed = false
    let maxBannersPerDay = 3
    /// Serial queue for the JSON files the widget writes (inbox, applied, stages, seen).
    let io = DispatchQueue(label: "local.internradar.io", qos: .userInitiated)
    var known = KnownDashboard()
    var rebuildWork: DispatchWorkItem?
    var buildRunning = false
    var buildAgain = false

    /// $RADAR_ROOT, else the "root" user default, else two folders above the .app bundle.
    static func resolveRoot() -> URL {
        let env = ProcessInfo.processInfo.environment["RADAR_ROOT"] ?? ""
        let saved = UserDefaults.standard.string(forKey: "root") ?? ""
        for candidate in [env, saved] where !candidate.isEmpty {
            return URL(fileURLWithPath: (candidate as NSString).expandingTildeInPath, isDirectory: true)
        }
        return Bundle.main.bundleURL.deletingLastPathComponent().deletingLastPathComponent()
    }

    var sweepScript: URL { root.appendingPathComponent("tools/run_sweep.sh") }
    var rootLooksRight: Bool { FileManager.default.isReadableFile(atPath: sweepScript.path) }

    /// $RADAR_PYTHON, else the "python" user default, else the first full Python install found
    /// (Anaconda, Homebrew, python.org), else python3 from PATH (run through /usr/bin/env).
    /// launchd's PATH only has /usr/bin, whose python3 is a stub when the command-line tools are missing.
    var pythonPath: String {
        let env = ProcessInfo.processInfo.environment["RADAR_PYTHON"] ?? ""
        let saved = defaults.string(forKey: "python") ?? ""
        for candidate in [env, saved] where !candidate.isEmpty && !candidate.contains("=") {
            return (candidate as NSString).expandingTildeInPath
        }
        for path in ["/opt/anaconda3/bin/python3", "/opt/homebrew/bin/python3", "/usr/local/bin/python3"]
        where FileManager.default.isExecutableFile(atPath: path) {
            return path
        }
        return "python3"
    }

    func childEnvironment() -> [String: String] {
        var env = ProcessInfo.processInfo.environment
        env["RADAR_ROOT"] = root.path
        env["RADAR_PYTHON"] = pythonPath
        if (env["PATH"] ?? "").isEmpty { env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin" }
        return env
    }

    func pythonProcess(_ script: String) -> Process {
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        task.arguments = [pythonPath, root.appendingPathComponent(script).path]
        task.environment = childEnvironment()
        task.currentDirectoryURL = root
        return task
    }

    func sweepProcess() -> Process {
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/bin/zsh")
        task.arguments = [sweepScript.path]
        task.environment = childEnvironment()
        task.currentDirectoryURL = root
        return task
    }

    var page: URL { root.appendingPathComponent("dashboard/index.html") }
    var dataDir: URL { root.appendingPathComponent("data") }
    var logFile: URL { dataDir.appendingPathComponent("sweep_log.json") }

    // MARK: launch

    func applicationDidFinishLaunching(_ note: Notification) {
        buildMainMenu()
        buildWindow()
        buildStatusMenu()
        monitor.pathUpdateHandler = { [weak self] path in
            DispatchQueue.main.async {
                self?.online = path.status == .satisfied
                self?.sweepIfDue()
            }
        }
        monitor.start(queue: DispatchQueue.global(qos: .utility))
        NSWorkspace.shared.notificationCenter.addObserver(
            self, selector: #selector(woke), name: NSWorkspace.didWakeNotification, object: nil)
        Timer.scheduledTimer(withTimeInterval: 60, repeats: true) { [weak self] _ in self?.tick() }
        // Keep the one-minute timer honest while the widget sits behind other windows.
        napGuard = ProcessInfo.processInfo.beginActivity(options: [.userInitiatedAllowingIdleSystemSleep],
                                                         reason: "Intern Radar schedule and alerts")
        setUpNotifications()
        requestReminders()
        reload()
    }

    /// An Edit menu is what makes ⌘V / ⌘C / ⌘A work inside the link box.
    func buildMainMenu() {
        let main = NSMenu()
        let editItem = NSMenuItem()
        let edit = NSMenu(title: "Edit")
        edit.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit
        main.addItem(editItem)
        NSApp.mainMenu = main
    }

    func buildWindow() {
        let screen = (NSScreen.main ?? NSScreen.screens[0]).visibleFrame
        let size = NSSize(width: 400, height: min(560, screen.height - 32))
        let origin = NSPoint(x: screen.maxX - size.width - 16, y: screen.maxY - size.height - 16)
        // Titled + full-size content: native rounded corners, drag by the top strip, resize by any edge.
        window = NSWindow(contentRect: NSRect(origin: origin, size: size),
                          styleMask: [.titled, .fullSizeContentView, .resizable],
                          backing: .buffered, defer: false)
        window.titlebarAppearsTransparent = true
        window.titleVisibility = .hidden
        for kind in [NSWindow.ButtonType.closeButton, .miniaturizeButton, .zoomButton] {
            window.standardWindowButton(kind)?.isHidden = true
        }
        window.delegate = self
        window.isReleasedWhenClosed = false
        window.minSize = NSSize(width: 330, height: compactHeight)
        window.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
        window.isOpaque = false
        window.backgroundColor = .clear
        window.hasShadow = true
        applyLevel()

        let glass = NSVisualEffectView()
        glass.material = .popover
        glass.blendingMode = .behindWindow
        glass.state = .active

        let config = WKWebViewConfiguration()
        config.userContentController.add(WeakScriptMessageHandler(self), name: "radar")
        config.preferences.javaScriptCanOpenWindowsAutomatically = false
        web = WKWebView(frame: NSRect(origin: .zero, size: size), configuration: config)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.setValue(false, forKey: "drawsBackground")
        web.autoresizingMask = [.width, .height]
        glass.addSubview(web)
        window.contentView = glass
        web.frame = glass.bounds

        // Collapse / expand button in the top-right corner of the drag strip.
        collapseButton = NSButton(title: "", target: self, action: #selector(toggleCompact))
        collapseButton.isBordered = false
        collapseButton.contentTintColor = .secondaryLabelColor
        collapseButton.frame = NSRect(x: 0, y: 0, width: 34, height: 28)
        let accessory = NSTitlebarAccessoryViewController()
        accessory.view = collapseButton
        accessory.layoutAttribute = .trailing
        window.addTitlebarAccessoryViewController(accessory)

        // Restores the position and size from the last run, if any.
        window.setFrameAutosaveName("InternRadarWidget")
        refreshCollapseIcon()
        window.orderFront(nil)
    }

    func buildStatusMenu() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem = item
        item.button?.title = "◎ Radar"
        let menu = NSMenu()
        summaryMenuItem = menu.addItem(withTitle: "Nothing waiting on you", action: #selector(showWidget), keyEquivalent: "")
        menu.addItem(.separator())
        menu.addItem(withTitle: "Show / hide widget", action: #selector(toggleWindow), keyEquivalent: "")
        menu.addItem(withTitle: "Collapse / expand", action: #selector(toggleCompact), keyEquivalent: "")
        floatMenuItem = menu.addItem(withTitle: "Keep above other windows", action: #selector(toggleFloat), keyEquivalent: "")
        menu.addItem(withTitle: "Move to top-right corner", action: #selector(resetPosition), keyEquivalent: "")
        menu.addItem(.separator())
        sweepMenuItem = menu.addItem(withTitle: "Sweep now", action: #selector(sweepNow), keyEquivalent: "")
        menu.addItem(withTitle: "Open dashboard in browser", action: #selector(openInBrowser), keyEquivalent: "")
        menu.addItem(.separator())
        menu.addItem(withTitle: "Quit Intern Radar", action: #selector(quit), keyEquivalent: "")
        for item in menu.items { item.target = self }
        floatMenuItem.state = defaults.bool(forKey: "float") ? .on : .off
        item.menu = menu
    }

    // MARK: window behaviour

    var isCompact: Bool { window.frame.height <= compactHeight + 1 }

    func applyLevel() {
        // Default: above the desktop icons, below every normal window. Optional: float on top.
        window.level = defaults.bool(forKey: "float")
            ? .floating
            : NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.desktopIconWindow)) + 1)
    }

    func refreshCollapseIcon() {
        let name = isCompact ? "chevron.down" : "chevron.up"
        collapseButton.image = NSImage(systemSymbolName: name, accessibilityDescription: isCompact ? "Expand" : "Collapse")
        collapseButton.toolTip = isCompact ? "Expand" : "Collapse to the counters"
    }

    @objc func toggleCompact() {
        var frame = window.frame
        let top = frame.maxY
        if isCompact {
            let saved = defaults.double(forKey: "expandedHeight")
            frame.size.height = saved > compactHeight + 40 ? saved : 560
        } else {
            defaults.set(Double(frame.height), forKey: "expandedHeight")
            frame.size.height = compactHeight
        }
        frame.origin.y = top - frame.height   // keep the top edge where it is
        window.setFrame(frame, display: true, animate: true)
        refreshCollapseIcon()
    }

    @objc func toggleFloat() {
        defaults.set(!defaults.bool(forKey: "float"), forKey: "float")
        floatMenuItem.state = defaults.bool(forKey: "float") ? .on : .off
        applyLevel()
        window.orderFront(nil)
    }

    @objc func resetPosition() {
        let screen = (window.screen ?? NSScreen.main ?? NSScreen.screens[0]).visibleFrame
        var frame = window.frame
        frame.origin = NSPoint(x: screen.maxX - frame.width - 16, y: screen.maxY - frame.height - 16)
        window.setFrame(frame, display: true, animate: true)
        window.orderFront(nil)
    }

    func windowShouldZoom(_ window: NSWindow, toFrame newFrame: NSRect) -> Bool { false }
    func windowDidResize(_ notification: Notification) { if collapseButton != nil { refreshCollapseIcon() } }

    // MARK: page

    /// Health note for troubleshooting: ~/Library/Logs/InternRadar.status
    func report(_ text: String) {
        let url = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/InternRadar.status")
        try? "\(Date()) \(text)\n".write(to: url, atomically: true, encoding: .utf8)
    }

    func showMessage(_ html: String) {
        web.loadHTMLString("<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; style-src 'unsafe-inline'\">"
            + "<body style='font:13px -apple-system;padding:44px 18px;color:#888'>\(html)</body>", baseURL: nil)
    }

    static func htmlEscape(_ text: String) -> String {
        text.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
            .replacingOccurrences(of: ">", with: "&gt;").replacingOccurrences(of: "\"", with: "&quot;")
    }

    func reload() {
        guard rootLooksRight else {
            let path = AppDelegate.htmlEscape(root.path)
            showMessage("Intern Radar can't find <b>tools/run_sweep.sh</b> in<br><code>\(path)</code><br><br>"
                + "If macOS asked for access to the folder, choose Allow and reopen the widget. Otherwise point it at "
                + "the project: set RADAR_ROOT, or run<br><code>defaults write local.internradar.widget root "
                + "/path/to/intern-radar</code><br>and reopen Intern Radar.")
            report("project root \(root.path) has no readable tools/run_sweep.sh")
            return
        }
        guard FileManager.default.isReadableFile(atPath: page.path) else {
            showMessage("Intern Radar can't read its dashboard yet.<br><br>If macOS asked for access to the "
                + "Desktop folder, choose Allow, then pick “Sweep now” from the ◎ Radar menu.")
            report("cannot read \(page.path) (Desktop access not granted?)")
            return
        }
        loadedVersion = modified(page)
        web.loadFileURL(page, allowingReadAccessTo: page.deletingLastPathComponent())
        let pageURL = page
        io.async { [weak self] in
            let fresh = KnownDashboard.load(from: pageURL)
            DispatchQueue.main.async { self?.known = fresh }
        }
        refreshAlerts()
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        let js = "document.title + ' | tabs=' + document.querySelectorAll('.tab').length + ' | widget=' + document.documentElement.classList.contains('widget')"
        webView.evaluateJavaScript(js) { [weak self] result, _ in
            guard let self = self else { return }
            self.report("page shown: \(result ?? "?") | visible=\(self.window.isVisible) frame=\(self.window.frame)")
        }
    }

    /// The dashboard file itself (fragments ignored), compared as standardized file URLs.
    func isDashboard(_ url: URL?) -> Bool {
        guard let url = url, url.isFileURL, url.query == nil else { return false }
        return url.standardizedFileURL.resolvingSymlinksInPath().path
            == page.standardizedFileURL.resolvingSymlinksInPath().path
    }

    func modified(_ url: URL) -> Date {
        let attrs = try? FileManager.default.attributesOfItem(atPath: url.path)
        return (attrs?[.modificationDate] as? Date) ?? .distantPast
    }

    func tick() {
        if modified(page) > loadedVersion { reload() } else { refreshAlerts() }
        sweepIfDue()
    }

    /// The page that holds the message bridge never leaves the dashboard: only the dashboard file and
    /// about:blank load in the main frame; subframes and every other scheme are cancelled. A link the
    /// user clicks (http/https/mailto) opens in the default browser or mail app instead.
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { decisionHandler(.cancel); return }
        let mainFrame = action.targetFrame?.isMainFrame ?? false
        if mainFrame && action.navigationType != .linkActivated
            && (isDashboard(url) || url.absoluteString == "about:blank") {
            decisionHandler(.allow)
            return
        }
        if mainFrame && action.navigationType == .linkActivated && isDashboard(url) {
            decisionHandler(.allow)    // an in-page #fragment link
            return
        }
        decisionHandler(.cancel)
        if action.navigationType == .linkActivated, let external = Check.externalURL(url) {
            NSWorkspace.shared.open(external)
        }
    }

    /// target=_blank / window.open never create a second web view; a clicked http(s) link opens in the browser.
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if action.navigationType == .linkActivated, let url = action.request.url, let link = Check.httpURL(url.absoluteString) {
            NSWorkspace.shared.open(link)
        }
        return nil
    }

    // MARK: messages from the page

    /// Every message is validated: it must come from the dashboard's own main frame in our web view,
    /// have an allow-listed type, and refer only to keys / URLs / texts the current dashboard rendered.
    /// Anything else is dropped silently.
    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "radar", message.webView === web, message.frameInfo.isMainFrame,
              isDashboard(message.frameInfo.request.url),
              let body = message.body as? [String: Any],
              let type = body["type"] as? String, Check.messageTypes.contains(type) else { return }
        switch type {
        case "link":
            guard let raw = body["text"] as? String else { return }
            let text = Check.oneLine(raw, max: 2000)
            if !text.isEmpty { queueLink(text) }
        case "mail":
            guard let key = Check.key(body["key"]), let entry = known.entries[key] else { return }
            // The address is never taken from the page: the dashboard's own data names it, and the
            // Claude run that drafts the email looks it up again. A page value must at least agree.
            let pageEmail = body["email"] as? String ?? ""
            let email = Check.email(entry.mailTo) ?? ""
            if !pageEmail.isEmpty && pageEmail != email { return }
            queueMail(key, title: entry.title, email: email)
        case "seen":
            guard let key = Check.key(body["key"]), known.entries[key] != nil,
                  let rawStamp = body["stamp"] as? String else { return }
            let stamp = Check.oneLine(rawStamp, max: 40)
            onIO({ me in
                me.withStateLock {
                    var seen = (me.readJSON("seen.json") as? [String: Any]) ?? [:]
                    seen[key] = stamp
                    me.writeJSON(seen, "seen.json")
                }
            }, then: { me in me.rebuildDashboard() })
        case "copy":
            guard let text = body["text"] as? String, !text.isEmpty, text.count <= 4000,
                  known.copyable.contains(KnownDashboard.normalize(text)) else { return }
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(text, forType: .string)
        case "applied":
            // Stored exactly as the dashboard wrote it, so applied.json keys match the posting URLs.
            guard let url = body["url"] as? String, Check.httpURL(url) != nil, known.urls.contains(url),
                  let on = body["on"] as? Bool else { return }
            onIO({ me in me.markApplied(url, on) }, then: { me in me.rebuildDashboard() })
        case "stage":
            guard let key = Check.key(body["key"]), let entry = known.entries[key] else { return }
            let stage = body["stage"] as? String ?? "applied"
            guard Check.stages.contains(stage) else { return }
            let dueText = body["due"] as? String ?? ""
            let due = Check.isoDay(dueText)
            guard dueText.isEmpty || due != nil else { return }
            let note = Check.oneLine(body["note"] as? String ?? "", max: 200)
            setStage(key, entry: entry, stage: stage, dueText: due == nil ? "" : dueText, due: due, note: note)
        default:
            break
        }
    }

    /// Runs `work` on the serial I/O queue, then `then` back on the main thread.
    func onIO(_ work: @escaping (AppDelegate) -> Void, then: ((AppDelegate) -> Void)? = nil) {
        io.async { [weak self] in
            guard let self = self else { return }
            work(self)
            if let then = then { DispatchQueue.main.async { [weak self] in if let self = self { then(self) } } }
        }
    }

    /// The same advisory lock the Python tools take (common.file_lock -> data/.state.lock), so a Claude
    /// run, a rebuild and a widget click never interleave read-modify-write cycles. Waits up to 10 s,
    /// then goes ahead anyway rather than losing the click. Call on the I/O queue, never on main.
    func withStateLock(_ body: () -> Void) {
        try? FileManager.default.createDirectory(at: dataDir, withIntermediateDirectories: true)
        let fd = Darwin.open(dataDir.appendingPathComponent(".state.lock").path, O_RDWR | O_CREAT, 0o644)
        guard fd >= 0 else { body(); return }
        defer { Darwin.close(fd) }
        let deadline = Date().addingTimeInterval(10)
        var locked = false
        while !locked {
            if cFlock(fd, LOCK_EX | LOCK_NB) == 0 { locked = true; break }
            if Date() >= deadline { report("state lock busy for 10 s; writing anyway"); break }
            usleep(100_000)
        }
        defer { if locked { _ = cFlock(fd, LOCK_UN) } }
        body()
    }

    func readJSON(_ name: String) -> Any? {
        guard let data = try? Data(contentsOf: dataDir.appendingPathComponent(name)) else { return nil }
        return try? JSONSerialization.jsonObject(with: data)
    }

    func writeJSON(_ value: Any, _ name: String) {
        try? FileManager.default.createDirectory(at: dataDir, withIntermediateDirectories: true)
        if let data = try? JSONSerialization.data(withJSONObject: value, options: [.prettyPrinted]) {
            try? data.write(to: dataDir.appendingPathComponent(name), options: .atomic)
        }
    }

    func stamp() -> String {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyy-MM-dd'T'HH:mm"
        return f.string(from: Date())
    }

    /// A link (or note) pasted into the widget: stored for Claude to research on its next check.
    func queueLink(_ text: String) {
        let added = stamp()
        onIO({ me in
            me.withStateLock {
                var inbox = (me.readJSON("inbox.json") as? [[String: Any]]) ?? []
                inbox.append(["id": String(UUID().uuidString.prefix(8)), "text": text, "added": added, "status": "queued"])
                me.writeJSON(inbox, "inbox.json")
            }
        }, then: { me in me.rebuildDashboard() })
    }

    /// "Start cold email" pressed on an opportunity page: queued for Claude to draft (never sent from here).
    /// Only the key, the dashboard's own title and a format-checked address are stored.
    func queueMail(_ key: String, title: String, email: String) {
        let added = stamp()
        let shown = Check.oneLine(title, max: 300)
        onIO({ me in
            me.withStateLock {
                var inbox = (me.readJSON("inbox.json") as? [[String: Any]]) ?? []
                let waiting = inbox.contains { ($0["key"] as? String) == key && ($0["status"] as? String) != "done" }
                if waiting { return }
                inbox.append(["id": String(UUID().uuidString.prefix(8)), "type": "mail", "key": key, "email": email,
                              "text": "Cold email: \(shown)" + (email.isEmpty ? "" : " → \(email)"),
                              "added": added, "status": "queued"])
                me.writeJSON(inbox, "inbox.json")
            }
        }, then: { me in me.rebuildDashboard() })
    }

    /// Where an application stands (applied / assessment / interview / offer / rejected), with an optional deadline.
    /// URL and title come from the dashboard's own data for `key`, never from the page.
    func setStage(_ key: String, entry: KnownDashboard.Entry, stage: String, dueText: String, due: Date?, note: String) {
        let now = stamp()
        let link = Check.httpURL(entry.url) != nil ? entry.url : ""
        onIO({ me in
            me.withStateLock {
                var stages = (me.readJSON("stages.json") as? [String: Any]) ?? [:]
                stages[key] = ["stage": stage, "due": dueText, "note": note, "updated": now]
                me.writeJSON(stages, "stages.json")
                if !link.isEmpty {
                    var applied = (me.readJSON("applied.json") as? [String: Any]) ?? [:]
                    if !(applied[link] is String) { applied[link] = String(now.prefix(10)) }
                    me.writeJSON(applied, "applied.json")
                }
            }
        }, then: { me in
            if let date = due, ["applied", "assessment", "interview"].contains(stage) {
                me.addDeadlineReminder(key: key, title: Check.oneLine(entry.title, max: 200), stage: stage,
                                       due: date, dueText: dueText, link: link)
            }
            me.rebuildDashboard()
        })
    }

    /// A dated step (assessment, interview) goes straight into Reminders so it reaches the phone.
    func addDeadlineReminder(key: String, title: String, stage: String, due: Date, dueText: String, link: String) {
        guard remindersAllowed, let list = events.defaultCalendarForNewReminders() else { return }
        var state = (readJSON("alert_state.json") as? [String: Any]) ?? [:]
        let mark = "rem:\(key):\(stage):\(dueText)"
        if state[mark] != nil { return }
        let reminder = EKReminder(eventStore: events)
        reminder.calendar = list
        reminder.title = "\(stage.capitalized) due: \(title)"
        if let url = Check.httpURL(link) {
            reminder.url = url
            reminder.notes = url.absoluteString
        }
        var parts = Calendar.current.dateComponents([.year, .month, .day], from: due)
        parts.hour = 9
        reminder.dueDateComponents = parts
        // Alarm the evening before, and again on the morning itself.
        if let morning = Calendar.current.date(from: parts) {
            reminder.addAlarm(EKAlarm(absoluteDate: morning.addingTimeInterval(-15 * 3600)))
            reminder.addAlarm(EKAlarm(absoluteDate: morning))
        }
        if (try? events.save(reminder, commit: true)) != nil {
            state[mark] = ["created": stamp()]
            writeJSON(state, "alert_state.json")
        }
    }

    /// Call on the I/O queue.
    func markApplied(_ url: String, _ on: Bool) {
        withStateLock {
            var applied = (readJSON("applied.json") as? [String: Any]) ?? [:]
            if on { applied[url] = String(stamp().prefix(10)) } else { applied[url] = false }
            writeJSON(applied, "applied.json")
        }
    }

    /// Debounced: clicks within 300 ms share one rebuild. Only one build process runs at a time; a
    /// request that arrives while one runs starts exactly one more when it finishes.
    func rebuildDashboard() {
        rebuildWork?.cancel()
        let work = DispatchWorkItem { [weak self] in self?.startBuild() }
        rebuildWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.3, execute: work)
    }

    private func startBuild() {
        if buildRunning { buildAgain = true; return }
        guard rootLooksRight else { reload(); return }
        buildRunning = true
        let task = pythonProcess("tools/build_dashboard.py")
        task.terminationHandler = { [weak self] proc in
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.buildRunning = false
                if proc.terminationStatus != 0 { self.report("dashboard build failed, exit \(proc.terminationStatus)") }
                self.reload()
                if self.buildAgain {
                    self.buildAgain = false
                    self.startBuild()
                }
            }
        }
        do { try task.run() } catch {
            buildRunning = false
            report("could not start \(pythonPath) for the dashboard build: \(error)")
        }
    }

    // MARK: sweep schedule

    func lastEntry() -> [String: Any]? {
        (readJSON("sweep_log.json") as? [[String: Any]])?.last
    }

    func lastSweep() -> Date {
        guard let text = lastEntry()?["time"] as? String else { return .distantPast }
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyy-MM-dd'T'HH:mm"
        return f.date(from: text) ?? .distantPast
    }

    func sweepIfDue() {
        guard online, !sweeping else { return }
        let now = Date()
        guard now.timeIntervalSince(lastSweep()) >= sweepInterval,
              now.timeIntervalSince(lastAttempt) >= retryAfterFailure else { return }
        runSweep()
    }

    func runSweep() {
        guard !sweeping else { return }
        guard rootLooksRight else { reload(); return }
        sweeping = true
        lastAttempt = Date()
        sweepMenuItem?.title = "Sweeping…"
        let task = sweepProcess()
        task.terminationHandler = { [weak self] proc in
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.sweeping = false
                self.sweepMenuItem?.title = "Sweep now"
                let code = proc.terminationStatus
                // 75 = another sweep (a Claude run) already holds the lock; that is fine.
                self.sweepFailed = code != 0 && code != 75
                if self.sweepFailed { self.report("sweep failed with exit code \(code); see data/sweep.out") }
                self.reload()
            }
        }
        do { try task.run() } catch {
            sweeping = false
            sweepMenuItem?.title = "Sweep now"
            report("could not start the sweep: \(error)")
        }
    }

    // MARK: alerts — menu-bar count, one notification per qualified match, digest, Reminders

    func setUpNotifications() {
        let center = UNUserNotificationCenter.current()
        center.delegate = self
        let open = UNNotificationAction(identifier: "open", title: "Open posting", options: [.foreground])
        let applied = UNNotificationAction(identifier: "applied", title: "I applied", options: [])
        let skip = UNNotificationAction(identifier: "skip", title: "Not applying", options: [])
        center.setNotificationCategories([
            UNNotificationCategory(identifier: "role", actions: [open, applied, skip], intentIdentifiers: [], options: []),
            UNNotificationCategory(identifier: "note", actions: [], intentIdentifiers: [], options: []),
        ])
        center.requestAuthorization(options: [.alert, .sound, .badge]) { _, _ in }
    }

    func requestReminders() {
        let done: (Bool, Error?) -> Void = { ok, _ in DispatchQueue.main.async { self.remindersAllowed = ok } }
        if #available(macOS 14.0, *) { events.requestFullAccessToReminders(completion: done) }
        else { events.requestAccess(to: .reminder, completion: done) }
    }

    func isoDate(_ text: String) -> Date? {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        for format in ["yyyy-MM-dd'T'HH:mm", "yyyy-MM-dd"] {
            f.dateFormat = format
            if let d = f.date(from: String(text.prefix(format == "yyyy-MM-dd" ? 10 : 16))) { return d }
        }
        return nil
    }

    func refreshAlerts() {
        guard let alerts = readJSON("alerts.json") as? [String: Any] else { return }
        let counts = alerts["counts"] as? [String: Int] ?? [:]
        let apply = (counts["apply"] ?? 0) + (counts["deadlines"] ?? 0), fresh = counts["unreviewed"] ?? 0
        let mail = (counts["drafts"] ?? 0) + (counts["replies"] ?? 0) + (counts["followups"] ?? 0)
        let healthOK = (alerts["health"] as? [String: Any])?["ok"] as? Bool ?? true
        let stale = Date().timeIntervalSince(lastSweep()) > 12 * 3600
        var title = "◎"
        if apply + fresh > 0 { title += " \(apply + fresh)" }
        if mail > 0 { title += " ✉\(mail)" }
        if !healthOK || stale || sweepFailed { title += " ⚠" }
        statusItem?.button?.title = title == "◎" ? "◎ Radar" : title
        var summary = alerts["digest"] as? String ?? "Nothing waiting on you"
        if stale { summary = "⚠ No successful sweep for over 12 hours — " + summary }
        else if sweepFailed { summary = "⚠ Last sweep failed — " + summary }
        summaryMenuItem?.title = summary

        scheduleDigest(alerts["digest"] as? String ?? "", anything: apply + fresh + mail > 0)
        notifyDue(alerts["items"] as? [[String: Any]] ?? [])
    }

    /// One notification at 8:30 the next morning with everything waiting; replaced on every refresh.
    func scheduleDigest(_ text: String, anything: Bool) {
        let center = UNUserNotificationCenter.current()
        center.removePendingNotificationRequests(withIdentifiers: ["digest"])
        guard anything else { return }
        let content = UNMutableNotificationContent()
        content.title = "Intern Radar — today"
        content.body = text
        content.sound = .default
        content.categoryIdentifier = "note"
        var at = DateComponents()
        at.hour = 8
        at.minute = 30
        center.add(UNNotificationRequest(identifier: "digest", content: content,
                                         trigger: UNCalendarNotificationTrigger(dateMatching: at, repeats: false)))
    }

    /// Strong / good matches: notify when found, again a day later, then put it in Reminders (which
    /// reaches the iPhone through iCloud). New unreviewed roles, drafts and replies notify once.
    func notifyDue(_ items: [[String: Any]]) {
        let now = Date()
        let hour = Calendar.current.component(.hour, from: now)
        guard hour >= 8 && hour < 23 else { return }                    // quiet hours; the digest covers them
        var state = (readJSON("alert_state.json") as? [String: Any]) ?? [:]
        let today = String(stamp().prefix(10))
        var day = state["_day"] as? [String: Any] ?? [:]
        var sentToday = (day["date"] as? String == today) ? (day["count"] as? Int ?? 0) : 0
        var changed = false

        for item in items {
            guard sentToday < maxBannersPerDay,
                  let key = item["key"] as? String, let kind = item["kind"] as? String else { continue }
            var entry = state[key] as? [String: Any] ?? [:]
            if entry["muted"] as? Bool == true { continue }
            let count = entry["count"] as? Int ?? 0
            let last = (entry["last"] as? String).flatMap(isoDate) ?? .distantPast
            let since = (item["since"] as? String).flatMap(isoDate) ?? now
            var prefix: String? = nil
            switch kind {
            case "match":
                if count == 0 { prefix = "" }
                else if count == 1, now.timeIntervalSince(last) >= 24 * 3600 { prefix = "Still open: " }
                else if count == 2, now.timeIntervalSince(last) >= 24 * 3600 {
                    prefix = "Added to Reminders: "
                    addReminder(item)
                }
            case "unreviewed":
                if count == 0, now.timeIntervalSince(since) >= 6 * 3600 { prefix = "New role: " }
            default:
                if count == 0 { prefix = "" }
            }
            guard let lead = prefix else { continue }
            post(item, titlePrefix: lead, role: kind == "match" || kind == "unreviewed")
            if kind == "deadline" { NSSound.beep() }
            entry["count"] = count + 1
            entry["last"] = stamp()
            state[key] = entry
            sentToday += 1
            changed = true
        }
        if changed {
            day = ["date": today, "count": sentToday]
            state["_day"] = day
            writeJSON(state, "alert_state.json")
        }
    }

    func post(_ item: [String: Any], titlePrefix: String, role: Bool) {
        let content = UNMutableNotificationContent()
        content.title = titlePrefix + (item["title"] as? String ?? "Intern Radar")
        content.subtitle = item["subtitle"] as? String ?? ""
        content.body = item["body"] as? String ?? ""
        content.sound = .default
        content.categoryIdentifier = role ? "role" : "note"
        content.userInfo = ["key": item["key"] as? String ?? "", "url": item["url"] as? String ?? ""]
        UNUserNotificationCenter.current().add(
            UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil))
    }

    func addReminder(_ item: [String: Any]) {
        guard remindersAllowed, let list = events.defaultCalendarForNewReminders() else { return }
        let reminder = EKReminder(eventStore: events)
        reminder.calendar = list
        reminder.title = "Apply: " + (item["title"] as? String ?? "internship")
        let link = Check.httpURL(item["url"])
        reminder.notes = [item["subtitle"] as? String ?? "", link?.absoluteString ?? ""]
            .filter { !$0.isEmpty }.joined(separator: "\n")
        if let link = link { reminder.url = link }
        var due = Calendar.current.dateComponents([.year, .month, .day], from: Date().addingTimeInterval(24 * 3600))
        due.hour = 9
        reminder.dueDateComponents = due
        if let when = Calendar.current.date(from: due) { reminder.addAlarm(EKAlarm(absoluteDate: when)) }
        try? events.save(reminder, commit: true)
    }

    func mute(_ key: String) {
        var state = (readJSON("alert_state.json") as? [String: Any]) ?? [:]
        var entry = state[key] as? [String: Any] ?? [:]
        entry["muted"] = true
        state[key] = entry
        writeJSON(state, "alert_state.json")
    }

    // Show banners even while the widget is the active app.
    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler done: @escaping (UNNotificationPresentationOptions) -> Void) {
        done([.banner, .sound, .list])
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse,
                                withCompletionHandler done: @escaping () -> Void) {
        let info = response.notification.request.content.userInfo
        let key = info["key"] as? String ?? "", link = info["url"] as? String ?? ""
        DispatchQueue.main.async {
            switch response.actionIdentifier {
            case "applied":
                self.mute(key)
                if Check.httpURL(link) != nil {
                    self.onIO({ me in me.markApplied(link, true) }, then: { me in me.rebuildDashboard() })
                }
            case "skip":
                self.mute(key)
            default:   // tapped the banner or chose "Open posting"
                if let url = Check.httpURL(link) { NSWorkspace.shared.open(url) }
                self.showWidget()
            }
            done()
        }
    }

    // MARK: headless sweep (launchd runs `InternRadar --sweep` every 30 minutes)

    /// Runs one sweep if it is due and the Mac is online, without any window. Keeps sweeps going when the
    /// widget has been quit. Returns the process exit code.
    func headlessSweep(force: Bool) -> Int32 {
        let logURL = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Logs/InternRadar.sweep.status")
        func note(_ text: String) { try? "\(Date()) \(text)\n".write(to: logURL, atomically: true, encoding: .utf8) }
        guard rootLooksRight else {
            note("no readable tools/run_sweep.sh in \(root.path): set RADAR_ROOT or the 'root' default, "
                 + "or grant Intern Radar access to that folder")
            return 2
        }
        let age = Date().timeIntervalSince(lastSweep())
        if !force && age < sweepInterval {
            note("not due: last sweep \(Int(age / 60)) min ago")
            return 0
        }
        // The handler runs on its own serial queue and may fire more than once: the flag is guarded by a
        // lock and the semaphore is signalled only for the first update.
        let gate = DispatchSemaphore(value: 0)
        let lock = NSLock()
        var reachable = false
        var signalled = false
        monitor.pathUpdateHandler = { path in
            lock.lock()
            reachable = path.status == .satisfied
            let first = !signalled
            signalled = true
            lock.unlock()
            if first { gate.signal() }
        }
        monitor.start(queue: DispatchQueue(label: "local.internradar.netcheck"))
        _ = gate.wait(timeout: .now() + 8)
        monitor.cancel()
        lock.lock()
        let isOnline = reachable
        lock.unlock()
        guard isOnline else { note("offline; will try again"); return 0 }

        let task = sweepProcess()
        do { try task.run() } catch { note("could not start the sweep: \(error)"); return 3 }
        task.waitUntilExit()
        let code = task.terminationStatus
        note(code == 0 ? "sweep finished" : (code == 75 ? "another sweep was already running" : "sweep failed, exit \(code)"))

        // If the widget is running it sends the alerts; otherwise send them from here.
        let others = NSRunningApplication.runningApplications(withBundleIdentifier: Bundle.main.bundleIdentifier ?? "")
            .filter { $0.processIdentifier != ProcessInfo.processInfo.processIdentifier }
        if others.isEmpty, code == 0, let alerts = readJSON("alerts.json") as? [String: Any] {
            setUpNotifications()
            scheduleDigest(alerts["digest"] as? String ?? "", anything: !((alerts["items"] as? [[String: Any]] ?? []).isEmpty))
            notifyDue(alerts["items"] as? [[String: Any]] ?? [])
            RunLoop.current.run(until: Date().addingTimeInterval(4))
        }
        return (code == 0 || code == 75) ? 0 : code
    }

    // MARK: actions

    @objc func woke() { DispatchQueue.main.asyncAfter(deadline: .now() + 20) { self.tick() } }
    @objc func sweepNow() { lastAttempt = .distantPast; runSweep() }
    @objc func toggleWindow() { window.isVisible ? window.orderOut(nil) : window.orderFront(nil) }
    @objc func showWidget() { window.orderFrontRegardless() }
    @objc func openInBrowser() { NSWorkspace.shared.open(page) }
    @objc func quit() { NSApp.terminate(nil) }
}

if CommandLine.arguments.contains("--sweep") {
    exit(AppDelegate().headlessSweep(force: CommandLine.arguments.contains("--force")))
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
