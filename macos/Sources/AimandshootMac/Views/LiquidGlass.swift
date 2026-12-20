import SwiftUI

// Liquid Glass (macOS 26 and later), following Apple's guidance:
//
// - Glass belongs to the controls layer that floats above content — never to
//   the content itself (the transcript, diffs and test output stay plain).
// - Standard components adopt it on their own: the sidebar, toolbar and
//   inspector get glass from the system, so no custom backgrounds sit behind them.
// - Nearby glass elements share one GlassEffectContainer so they blend and
//   morph together, and glass is never stacked on glass.
// - Tint is kept for the one primary action (Approve: .glassProminent).
//
// The app still runs on macOS 14 and 15 with the earlier look. Every glass
// API is behind `#if compiler(>=6.2)` (Swift 6.2 is the first toolchain whose
// SDK has them — older toolchains can't even see the names) and
// `if #available(macOS 26.0, *)` (the API exists only on macOS 26+ at run time).

enum LiquidGlass {
    /// True when this build has the glass APIs and the Mac runs macOS 26+.
    static var isAvailable: Bool {
        #if compiler(>=6.2)
        if #available(macOS 26.0, *) { return true }
        #endif
        return false
    }
}

extension View {
    /// A glass capsule around a custom control. `interactive` makes it react
    /// to pointer and press like a system control.
    @ViewBuilder
    func glassCapsule(interactive: Bool = false) -> some View {
        #if compiler(>=6.2)
        if #available(macOS 26.0, *) {
            self.glassEffect(interactive ? .regular.interactive() : .regular, in: .capsule)
        } else {
            self
        }
        #else
        self
        #endif
    }

    /// Glass in a rounded rectangle, for a small floating notice.
    @ViewBuilder
    func glassCard(cornerRadius: CGFloat = 16) -> some View {
        #if compiler(>=6.2)
        if #available(macOS 26.0, *) {
            self.glassEffect(.regular, in: .rect(cornerRadius: cornerRadius))
        } else {
            self.background(.bar, in: RoundedRectangle(cornerRadius: cornerRadius))
        }
        #else
        self.background(.bar, in: RoundedRectangle(cornerRadius: cornerRadius))
        #endif
    }

    /// The one tinted, primary action in a group.
    @ViewBuilder
    func primaryActionStyle() -> some View {
        #if compiler(>=6.2)
        if #available(macOS 26.0, *) {
            self.buttonStyle(.glassProminent)
        } else {
            self.buttonStyle(.borderedProminent)
        }
        #else
        self.buttonStyle(.borderedProminent)
        #endif
    }

    /// Secondary actions next to the primary one.
    @ViewBuilder
    func secondaryActionStyle() -> some View {
        #if compiler(>=6.2)
        if #available(macOS 26.0, *) {
            self.buttonStyle(.glass)
        } else {
            self.buttonStyle(.bordered)
        }
        #else
        self.buttonStyle(.bordered)
        #endif
    }

    /// Controls pinned to the bottom edge. On macOS 26 `safeAreaBar` lets the
    /// content scroll underneath with the system's scroll-edge effect.
    @ViewBuilder
    func bottomControls<Bar: View>(@ViewBuilder _ bar: () -> Bar) -> some View {
        #if compiler(>=6.2)
        if #available(macOS 26.0, *) {
            self.safeAreaBar(edge: .bottom) { bar() }
        } else {
            self.safeAreaInset(edge: .bottom, spacing: 0) { bar() }
        }
        #else
        self.safeAreaInset(edge: .bottom, spacing: 0) { bar() }
        #endif
    }
}

/// Groups nearby glass elements so they render and morph as one
/// (GlassEffectContainer); a plain stack before macOS 26.
struct GlassGroup<Content: View>: View {
    var spacing: CGFloat = 10
    @ViewBuilder var content: Content

    var body: some View {
        #if compiler(>=6.2)
        if #available(macOS 26.0, *) {
            GlassEffectContainer(spacing: spacing) { content }
        } else {
            content
        }
        #else
        content
        #endif
    }
}

// CI builds the macOS 26 job with -DREQUIRE_LIQUID_GLASS so a toolchain that
// silently compiles the glass code out fails instead of passing.
#if REQUIRE_LIQUID_GLASS && !compiler(>=6.2)
#error("This toolchain can't build the Liquid Glass UI (needs Swift 6.2 / the macOS 26 SDK)")
#endif
