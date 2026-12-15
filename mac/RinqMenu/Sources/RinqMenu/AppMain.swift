import AppKit
import QuartzCore
import SwiftUI

// RinqMenu: a menu-bar item showing the configured quota rings. Hovering the
// item opens a native SwiftUI popover preview immediately; clicking pins it.
// The popover shows the dashboard and a Settings tab for adding provider keys,
// viewing connection state, and managing ring order. Data comes from the rinq daemon
// (http://127.0.0.1:<port>).
@MainActor
final class AppDelegate: NSResponder, NSApplicationDelegate, NSPopoverDelegate {
    private var item: NSStatusItem!
    private var popover: NSPopover?
    private var store: Store!
    private var timer: Timer?
    private var idleCloseWorkItem: DispatchWorkItem?
    private var popoverEventMonitor: Any?
    private var hoverCloseWorkItem: DispatchWorkItem?
    /// True while the popover was opened by hovering the status item rather
    /// than clicking it. Preview popovers close when the pointer leaves both
    /// the item and the popover; click-opened popovers stay until dismissed.
    private var popoverIsPreview = false
    private static let idleCloseInterval: TimeInterval = 10
    /// Grace period between the pointer leaving the status item and closing a
    /// preview popover, so the pointer can travel into the popover first.
    private static let hoverCloseDelay: TimeInterval = 0.35

    func applicationDidFinishLaunching(_ note: Notification) {
        item = NSStatusBar.system.statusItem(withLength: 30)
        item.button?.target = self
        item.button?.action = #selector(toggle(_:))
        installHoverTracking()
        // An .accessory agent app has no application menu, so the standard
        // clipboard key equivalents are never routed to the first responder and
        // an API key cannot be pasted into the Settings field. Install a main
        // menu with an Edit menu to restore Cut/Copy/Paste/Select All.
        NSApp.mainMenu = Self.makeMainMenu()
        store = Store()
        render(rings: [], alerts: [])
        timer = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in
            Task { @MainActor in
                guard let self else { return }
                let shouldPresent = await self.store.refresh()
                self.render(rings: self.store.status?.rings ?? [], alerts: self.store.alerts)
                if shouldPresent { self.presentAlertPopover() }
            }
        }
        Task {
            // DMG installs bootstrap an app-managed daemon before the first
            // refresh; repo installs keep their launchd daemon untouched.
            await DaemonSetup.ensureDaemon(port: store.port)
            let shouldPresent = await store.refresh()
            render(rings: store.status?.rings ?? [], alerts: store.alerts)
            if shouldPresent { presentAlertPopover() }
        }
    }

    /// A click promotes the current preview without rebuilding its content.
    @objc private func toggle(_ sender: Any?) {
        if let pop = popover, pop.isShown {
            guard popoverIsPreview else { pop.performClose(sender); return }
            pinPreview()
            // AppKit may dismiss a transient preview after dispatching the status click.
            DispatchQueue.main.async { [weak self] in
                guard let self, self.popover === pop, !pop.isShown else { return }
                self.openPopover(preview: false)
            }
        } else {
            openPopover(preview: false)
        }
        Task {
            _ = await store.refresh()
            render(rings: store.status?.rings ?? [], alerts: store.alerts)
        }
    }

    /// Only deliberate interaction should move keyboard focus into a preview.
    private func pinPreview() {
        popoverIsPreview = false
        hoverCloseWorkItem?.cancel()
        hoverCloseWorkItem = nil
        scheduleIdleClose()
        NSApp.activate(ignoringOtherApps: true)
    }

    private func openPopover(preview: Bool) {
        popoverIsPreview = preview
        hoverCloseWorkItem?.cancel()
        hoverCloseWorkItem = nil
        let screenSize = item.button?.window?.screen?.visibleFrame.size
            ?? NSScreen.main?.visibleFrame.size
            ?? NSSize(width: 1440, height: 900)
        let initialLayout = PopoverLayout.make(
            rings: store.status?.rings ?? [],
            visibleScreenSize: screenSize,
            hasAlerts: !store.alerts.isEmpty
        )
        let root = NSHostingController(rootView: RootView(
            store: store,
            visibleScreenSize: screenSize,
            onLayoutChange: { [weak self] layout in
                self?.resizePopover(layout)
            },
            onAlertsDismissed: { [weak self] in
                guard let self else { return }
                self.render(rings: self.store.status?.rings ?? [], alerts: self.store.alerts)
            }
        ))
        let pop = NSPopover()
        pop.behavior = .transient
        pop.delegate = self
        pop.contentSize = NSSize(width: initialLayout.width, height: initialLayout.height)
        pop.contentViewController = root
        popover = pop
        pop.show(relativeTo: item.button!.bounds, of: item.button!, preferredEdge: .minY)
        // Hover previews use the latest scheduled snapshot without taking focus.
        if !preview { NSApp.activate(ignoringOtherApps: true) }

        // Replace the popover's vibrant backdrop with a solid window-background
        // layer so the SwiftUI content (including the segmented control) reads
        // cleanly. Runs after show() once the layer tree exists.
        DispatchQueue.main.async {
            if let window = pop.contentViewController?.view.window,
               let content = window.contentView {
                Self.configurePopoverBackground(content)
                self.installPopoverTracking(in: content)
            }
        }
        startIdleAutoClose()
    }

    // MARK: - Hover preview

    // Hovering the status item opens the popover immediately as a preview;
    // there is no tooltip delay. A preview popover closes shortly after the
    // pointer leaves both the status item and the popover. Clicking the item
    // pins the popover open instead.
    private func installHoverTracking() {
        guard let button = item.button else { return }
        button.addTrackingArea(NSTrackingArea(
            rect: .zero,
            options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
            owner: self
        ))
    }

    private func installPopoverTracking(in content: NSView) {
        content.addTrackingArea(NSTrackingArea(
            rect: .zero,
            options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
            owner: self
        ))
    }

    override func mouseEntered(with event: NSEvent) {
        hoverCloseWorkItem?.cancel()
        hoverCloseWorkItem = nil
        if popover?.isShown != true { openPopover(preview: true) }
    }

    override func mouseExited(with event: NSEvent) {
        scheduleHoverClose()
    }

    private func scheduleHoverClose() {
        guard popoverIsPreview, popover?.isShown == true else { return }
        hoverCloseWorkItem?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self, self.popoverIsPreview,
                  let pop = self.popover, pop.isShown else { return }
            if self.pointerIsOverItemOrPopover() { return }
            pop.performClose(nil)
        }
        hoverCloseWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.hoverCloseDelay, execute: work)
    }

    private func pointerIsOverItemOrPopover() -> Bool {
        let mouse = NSEvent.mouseLocation
        if let button = item.button, let window = button.window {
            let frame = window.convertToScreen(button.convert(button.bounds, to: nil))
            if frame.contains(mouse) { return true }
        }
        if let popoverWindow = popover?.contentViewController?.view.window,
           popoverWindow.frame.contains(mouse) {
            return true
        }
        return false
    }


    // MARK: - Idle auto-close

    // The popover closes itself after `idleCloseInterval` seconds without user
    // interaction. A local event monitor resets the deadline on any click,
    // scroll, key press, drag, or pointer movement inside the popover window.
    // An open alert popover is kept until the user interacts, so a quota alert
    // is not hidden before it is seen.
    private func startIdleAutoClose() {
        installPopoverEventMonitor()
        scheduleIdleClose()
    }

    private func scheduleIdleClose() {
        idleCloseWorkItem?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self, let pop = self.popover, pop.isShown else { return }
            // Keep an alerting popover open until the alert is acknowledged;
            // re-arm the timer so it closes once the alert clears.
            if !self.store.alerts.isEmpty {
                self.scheduleIdleClose()
                return
            }
            pop.performClose(nil)
        }
        idleCloseWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.idleCloseInterval, execute: work)
    }

    private func installPopoverEventMonitor() {
        guard popoverEventMonitor == nil else { return }
        let mask: NSEvent.EventTypeMask = [
            .leftMouseDown, .leftMouseUp, .rightMouseDown, .rightMouseUp,
            .otherMouseDown, .otherMouseUp,
            .leftMouseDragged, .scrollWheel, .keyDown, .mouseMoved,
        ]
        popoverEventMonitor = NSEvent.addLocalMonitorForEvents(matching: mask) { [weak self] event in
            guard let self, self.isEventInPopover(event) else { return event }
            if self.popoverIsPreview && event.type == .leftMouseDown {
                self.pinPreview()
            }
            // Acknowledge an active quota alert when a click completes inside
            // the popover, including clicks that land on controls. Waiting for
            // mouse-up lets the control finish its action before the alert
            // slot disappears and the window resizes.
            if event.type == .leftMouseUp
                || event.type == .rightMouseUp
                || event.type == .otherMouseUp {
                if self.store.dismissAlerts() {
                    self.render(
                        rings: self.store.status?.rings ?? [],
                        alerts: self.store.alerts
                    )
                }
            }
            self.scheduleIdleClose()
            return event
        }
    }

    private func isEventInPopover(_ event: NSEvent) -> Bool {
        guard let popoverWindow = popover?.contentViewController?.view.window else { return false }
        return event.window === popoverWindow
    }

    private func cancelIdleAutoClose() {
        idleCloseWorkItem?.cancel()
        idleCloseWorkItem = nil
        if let monitor = popoverEventMonitor {
            NSEvent.removeMonitor(monitor)
            popoverEventMonitor = nil
        }
    }

    func popoverDidClose(_ notification: Notification) {
        cancelIdleAutoClose()
        hoverCloseWorkItem?.cancel()
        hoverCloseWorkItem = nil
        popoverIsPreview = false
    }

    // MARK: - Main menu

    // Build a minimal main menu whose only purpose is a standard Edit menu.
    // The clipboard items send nil-target selectors (cut:/copy:/paste:/
    // selectAll:) so AppKit routes them to whatever control is first responder,
    // which lets the API key SecureField accept Cmd-V paste and the shortcuts.
    static func makeMainMenu() -> NSMenu {
        let mainMenu = NSMenu()

        let appMenuItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(
            withTitle: "Quit Rinq", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"
        )
        appMenuItem.submenu = appMenu
        mainMenu.addItem(appMenuItem)

        let editMenuItem = NSMenuItem()
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(
            withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a"
        )
        editMenuItem.submenu = editMenu
        mainMenu.addItem(editMenuItem)

        return mainMenu
    }

    /// A new alert must survive pointer exit even when a preview is already open.
    private func presentAlertPopover() {
        if popover?.isShown == true {
            popoverIsPreview = false
            hoverCloseWorkItem?.cancel()
            hoverCloseWorkItem = nil
        } else {
            openPopover(preview: false)
        }
    }

    private func resizePopover(_ layout: PopoverLayout) {
        guard let popover else { return }
        let size = NSSize(width: layout.width, height: layout.height)
        guard popover.contentSize != size else { return }
        guard let window = popover.contentViewController?.view.window else {
            popover.contentSize = size
            return
        }
        // NSPopover snaps its window to a new content size. Capture the target
        // frame, restore the old one, and animate between them so dismissing an
        // alert moves the quota rows and footer smoothly instead of jumping.
        let oldFrame = window.frame
        popover.contentSize = size
        let newFrame = window.frame
        window.setFrame(oldFrame, display: false)
        NSAnimationContext.runAnimationGroup { context in
            context.duration = 0.2
            context.timingFunction = CAMediaTimingFunction(name: .easeInEaseOut)
            window.animator().setFrame(newFrame, display: true)
        }
    }

    static func configurePopoverBackground(_ content: NSView) {
        content.wantsLayer = true
        content.layer?.backgroundColor = NSColor.windowBackgroundColor.cgColor
        configureVisualEffects(in: content)
    }

    private static func configureVisualEffects(in view: NSView) {
        for subview in view.subviews {
            if let effect = subview as? NSVisualEffectView {
                effect.material = .windowBackground
                effect.blendingMode = .withinWindow
                effect.state = .inactive
            }
            configureVisualEffects(in: subview)
        }
    }

    private func render(rings: [Ring], alerts: [QuotaAlert]) {
        // The menu-bar icon shows one horizontal progress bar per quota. The
        // popover keeps its full Activity-style ring visualization.
        let visibleRings = RingPresentation.quotaRings(rings)
        let pcts = visibleRings.map { pct($0) }
        let alertLevels = visibleRings.map { ring in
            alerts.first(where: { $0.ringID == ring.id })?.level
        }
        item.button?.image = Self.progressBarImage(pcts: pcts, alertLevels: alertLevels)
    }

    private func pct(_ r: Ring) -> Int {
        r.fillPercent
    }

    static func progressBarImage(
        pcts: [Int],
        alertLevels: [QuotaAlertLevel?] = []
    ) -> NSImage {
        let imageSize = NSSize(width: 24, height: 18)
        let image = NSImage(size: imageSize)
        image.lockFocus()
        let palette: [NSColor] = [
            NSColor(calibratedRed: 0.00, green: 0.52, blue: 1.00, alpha: 1),
            NSColor(calibratedRed: 0.53, green: 0.37, blue: 1.00, alpha: 1),
            NSColor(calibratedRed: 0.08, green: 0.82, blue: 0.40, alpha: 1),
            NSColor(calibratedRed: 1.00, green: 0.58, blue: 0.04, alpha: 1),
            NSColor(calibratedRed: 0.00, green: 0.76, blue: 0.82, alpha: 1),
            NSColor(calibratedRed: 1.00, green: 0.26, blue: 0.22, alpha: 1),
            NSColor(calibratedRed: 1.00, green: 0.22, blue: 0.50, alpha: 1),
            NSColor(calibratedRed: 1.00, green: 0.82, blue: 0.04, alpha: 1),
        ]
        let visiblePcts = pcts.isEmpty ? [0] : pcts
        let layout = MenuBarLayout.make(
            ringCount: visiblePcts.count,
            imageWidth: imageSize.width,
            imageHeight: imageSize.height
        )
        for (i, pct) in visiblePcts.enumerated() {
            let color: NSColor
            if alertLevels.indices.contains(i), let level = alertLevels[i] {
                switch level {
                case .extreme: color = .systemPink
                case .critical: color = .systemRed
                case .warning: color = .systemOrange
                }
            } else {
                color = palette[i % palette.count]
            }
            let y = imageSize.height - layout.top - layout.barHeight
                - CGFloat(i) * (layout.barHeight + layout.gap)
            let trackRect = NSRect(
                x: 1,
                y: y,
                width: layout.barWidth,
                height: layout.barHeight
            )
            color.withAlphaComponent(0.42).setFill()
            NSBezierPath(
                roundedRect: trackRect,
                xRadius: layout.barHeight / 2,
                yRadius: layout.barHeight / 2
            ).fill()

            let progress = CGFloat(max(0, min(100, pct))) / 100
            guard progress > 0 else { continue }
            let fillRect = NSRect(
                x: trackRect.minX,
                y: trackRect.minY,
                width: max(layout.barHeight, trackRect.width * progress),
                height: trackRect.height
            )
            color.withAlphaComponent(0.96).setFill()
            NSBezierPath(
                roundedRect: fillRect,
                xRadius: layout.barHeight / 2,
                yRadius: layout.barHeight / 2
            ).fill()
        }
        image.unlockFocus()
        // Preserve per-provider colors instead of letting macOS template the
        // stacked bars into a single monochrome symbol.
        image.isTemplate = false
        return image
    }
}

@main
struct RinqMenuMain {
    static func main() {
        let app = NSApplication.shared
        let delegate = MainActor.assumeIsolated { AppDelegate() }
        app.delegate = delegate
        app.setActivationPolicy(.accessory)
        app.run()
    }
}
