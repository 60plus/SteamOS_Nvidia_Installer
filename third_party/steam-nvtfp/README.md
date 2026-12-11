# Native Steam NVIDIA compositor

Source: https://github.com/alessandrorebosio/steam-nvtfp

Pinned commit: `ec0bc2c6665f3b34d5ffe8150102463219050130`.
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
