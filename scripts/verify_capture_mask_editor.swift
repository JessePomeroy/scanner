import AppKit
import SwiftUI

private enum VerificationError: Error {
    case failed(String)
}

private final class Outline: ObservableObject {
    @Published var points: [NormalizedMaskPoint] = []
}

private struct Screen: View {
    @ObservedObject var outline: Outline

    var body: some View {
        CaptureMaskEditorView(
            polygon: $outline.points,
            controlSafeAreaInsets: EdgeInsets(),
            onCancel: {},
            onConfirm: { _ in }
        )
    }
}

/// The screen redraws on every finger movement, so its size must not grow with the outline.
@main
@MainActor
private enum CaptureMaskEditorVerifier {
    static func main() throws {
        let outline = Outline()
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 400, height: 800),
            styleMask: [.borderless],
            backing: .buffered,
            defer: false
        )
        let view = NSHostingView(rootView: Screen(outline: outline))
        window.contentView = view
        window.orderFrontRegardless()

        let short = layerCount(points: 20, outline: outline, view: view)
        let long = layerCount(points: 1_200, outline: outline, view: view)
        print("Layers with 20 points: \(short), with 1,200 points: \(long)")
        guard long <= short + 4 else {
            throw VerificationError.failed("The screen grew from \(short) to \(long) layers with the outline")
        }
        print("Capture mask editor verification passed")
    }

    private static func layerCount(points: Int, outline: Outline, view: NSView) -> Int {
        outline.points = (0..<points).map { index in
            let angle = Double(index) / Double(points) * 2 * .pi
            return NormalizedMaskPoint(x: 0.5 + 0.4 * cos(angle), y: 0.5 + 0.4 * sin(angle))
        }
        RunLoop.main.run(until: Date().addingTimeInterval(0.5))
        view.layoutSubtreeIfNeeded()
        view.displayIfNeeded()
        CATransaction.flush()
        return count(view.layer)
    }

    private static func count(_ layer: CALayer?) -> Int {
        guard let layer else { return 0 }
        return 1 + (layer.sublayers ?? []).map(count).reduce(0, +)
    }
}
