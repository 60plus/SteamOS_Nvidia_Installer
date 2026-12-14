# Installer safeguards in 0.3.4

## Package signatures

Image builds and driver rebuilds download the detached `.sig` for each pinned
Arch driver package. Pacman installs those local packages with
`LocalFileSigLevel = Required TrustedOnly`, even when the recovery image sets
`Optional`. Missing signatures, modified packages and untrusted signing keys
stop the transaction. An outdated keyring must be updated through a trusted
route; verification is not silently replaced with a checksum downloaded from
the same server.

The existing explicit `--skip-sigcheck` option remains a build-time diagnostic
opt-in with a warning. It does not disable signature verification in subsequent
automatic driver repairs. Cached builds from the old policy are not reused as
signature-verified builds. Project release manifest signatures remain separate.

## Installation permissions

The privileged disk installer requires the running recovery disk's supported
five-partition layout: `esp`, `efi-A`, `rootfs-A`, `var-A`, `home`. It checks the
actual running root and repeats target validation before destructive operations.
An installed A/B system is rejected even when it runs from an external USB disk.
Unknown recovery layouts are rejected for review.

Recovery builds retain the narrow passwordless installer helper. Updating an
installed slot removes its installer sudo rule instead of restoring it. The
privileged layout guard also rejects a call from an installed root that still
contains a rule copied from recovery. Other sudo rules are not changed.

## Steam startup fallback

The supervisor records failed startup attempts in the Steam user's state
directory. Since 0.3.5, a failed launch invalidates the session token.
Only the main WebHelper that loaded the library can be restarted by this
fallback. A browser already running without the library stays open.

Two failed launches of the same configuration hold GPU injection off on later
starts. A changed Steam browser or integration permits a new attempt. A healthy
browser is observed for 30 seconds before clearing previous failures. Bootstrap
gets up to ten minutes if no browser appears; a loaded shim with no GPU health
has the existing two-minute limit. A stopped launcher or a different boot is
not treated as a missing-browser timeout. Runtime copy errors after a healthy
startup are reported without automatically interrupting the interface.

Fallback can bring back Steam's black popup backgrounds. It prioritises a usable
interface while the compatibility problem is investigated. It is a bounded
recovery mechanism, not proof that every future Steam update will work.

To explicitly retry the same configuration, run as the Steam user, without sudo:

```sh
/usr/bin/python3 -I /usr/lib/steamos-nvidia/native-compositor.py reset-fallback
```

Then restart the Steam session. Unknown vendor wrappers are never overwritten.

## Interrupted workspaces

The update and repatch paths reclaim only their recognised temporary image
names after taking the corresponding operation lock, before checking space.
Cleanup requires root-owned regular files with one link in the protected home
directory. It preserves loop-backed files, open files, locked files, symlinks,
hardlinks and unrelated names. Loop checks use device/inode identity. If usage
cannot be inspected safely, cleanup is skipped and normal free-space checks
remain in force.

## Build fixture and validation

The full-build fixture now copies the baseline configuration and build-root
preparation script. It also detaches its loop device if formatting or mounting
fails. A separate test exercises fixture setup before any disk command.

`tests/integration/package_signatures.sh` exercises real pacman installation in
a disposable Arch container with fresh test keys and temporary databases.
`tests/integration/complete_build_fixture.py` exercises actual partition, loop,
Btrfs and OverlayFS orchestration. Its compilers and final image builder remain
fixtures, so this is not a new USB installer build or hardware acceptance test.
