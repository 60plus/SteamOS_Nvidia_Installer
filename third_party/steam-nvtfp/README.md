# Native Steam NVIDIA compositor

Source: https://github.com/alessandrorebosio/steam-nvtfp

Upstream release: `v0.1.0`. Pinned commit: `7d6e438a994cd4da7b22187ff50582f0e5303367`.
This is a community workaround, not an official Valve implementation.

Alessandro Rebosio developed the GPU copy path from the earlier pixmap shim
by kjvkjvop-lang and the pixmap lifecycle fix by 60plus. Upstream's original
license notice is retained in `LICENSE`. The 60plus contribution and local
integration changes are covered by this project's MIT license.

Local changes limit the preload and interception to the main WebHelper process
and write cumulative health counters for diagnostics. The GPU copy algorithm
is unchanged. `source.json` records the vendored source hashes.

Build with `tools/build-native-compositor.sh`. The normal image build includes
this component, and signed desktop updates embed its verified payload in the
existing support-script member so older updater versions can install it.

The managed launcher retains `NVTFP_NO_CPU=1`. CPU fallback remains available
in the upstream library but is disabled in this integration.

The managed launcher uses both CEF GPU flags. In the main WebHelper, the same
GLX window and context can move between two X connections. If the first
connection owns the window and receives the swap, the hook aligns the binding
after presenting that frame. Subsequent frames use the existing binding until
another matching handoff. A failed change attempts to restore the previous
binding. The hook skips native texture-from-pixmap support, unrelated contexts,
separate read and draw targets, and displays without Xlib locking.
