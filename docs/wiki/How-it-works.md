[Manual home](README.md)

# How it works

This page explains the implementation for contributors. For installation steps,
use [Build the USB image](Build-the-USB-image.md) and
[Install and first boot](Install-and-first-boot.md).

## What the project changes

The starting point is Valve's recovery image. The builder makes a separate copy,
adds NVIDIA support and project tools, and adjusts the recovery installer.
SteamOS, Steam, Gamescope and the A/B partition layout remain their upstream
components. This project does not provide a separate Linux distribution or its
own replacement OS updater.

The original image-building and self-healing approach comes from
[28allday/steamos-nvidia-installer](https://github.com/28allday/steamos-nvidia-installer).
This project extends it with desktop tools, validation, device handling and tests.

## Building the USB image

`steamos-nvidia-installer.sh` coordinates the build. It mounts the image through
loop devices, reads the exact SteamOS kernel version and resolves a driver package
version. The selected package URLs are pinned in `driver.conf` so a later OS
repair does not silently select a different NVIDIA release.

The builder uses an isolated build root to compile NVIDIA's open kernel modules
against that kernel. It copies the required userspace libraries into the image,
checks them with the target's loaders and generates the boot files. The 32-bit
checks are for 32-bit games and their runtime dependencies on a 64-bit OS.
`--trim-cuda` removes optional compute components while retaining the CUDA driver
API, NVENC and NVDEC libraries used by streaming. It does not switch the OS to
another architecture. Both initial builds and OS repair copy only explicitly
listed package files, excluding directory entries that could pull in build tools.
Package caches speed up repeated builds, but cached output still has to match
the selected inputs.

The build adds installation shortcuts and records image provenance. The source
image is retained. A successful shell syntax check is not proof that an image
boots or a game renders correctly; those are separate tests.

## Installation and USB disks

`scripts/install-target.py` discovers candidate disks and excludes the running
installer's disk. It distinguishes external USB targets from internal disks and
checks the selected target before handing work to the recovery installer.
Fresh installation erases the selected disk. Reinstallation preserving home
expects an existing compatible SteamOS layout.

`scripts/patch-repair.py` adjusts the recovery script. The narrow installer
permission helper allows only the installation operation that requires it;
ordinary installed-system administration still uses the user's password.
External USB installation uses the same OS layout. Moving that installation
between unrelated PCs is a separate compatibility question.

## The A/B slots

SteamOS maintains two system partition sets, A and B. Each has rootfs, EFI and
var partitions. The shared home partition holds user data, including games and
saves. The boot configuration selects which set will run next.

| Term | Meaning |
|---|---|
| Active slot | The system currently running |
| Inactive slot | The other system set, available for preparation |
| Selected slot | The set requested for the next boot; it can differ from active |
| Shared home | User data shared across boots of either set |

A and B are interchangeable. Code uses SteamOS partset links such as `self` and
`other`, rather than assuming that B is always the update target. Device checks
must resolve to different block devices before writing.

An update replaces the inactive system. It does not create an unlimited history
of snapshots. A later OS update or driver change can overwrite the previous
system. Switching slots does not revert shared home data, saves or every user
setting. Valve's migration also handles settings between the system sets.

## Updates installed by Steam

The hook supports the inspected `steamos-bootconf` activation formats and the
SteamOS 3.9 Preview `holo-bootconf` format, retaining Valve's activation mode.
Repair runs before activation, with the inactive slot marked invalid and its
retry counters cleared. Unknown formats are rejected rather than patched by
approximate matching. Channel selection is separate: normal builds keep the
original channel; `--experimental-beta` and `--experimental-preview` explicitly
select their respective channels.

In the inspected Preview handler, Valve tries its supported finalizer names
before activating the slot. Its shutdown service subsequently catches up
changes in `/etc` and `/var` and completes configuration migration. The NVIDIA
hook preserves that sequence and repairs `/usr` before activation. Preview's
`steamos-update` alias points to `holo-update`; the installer saves a regular
copy of that native executable before installing its wrapper.


Valve downloads and stages the new OS. The shared RAUC completion hook invokes
`repatch.sh`, generated by the builder, before the update can be accepted.
The repair builds the pinned NVIDIA driver for the new kernel, installs its
libraries and restores project integrations in the new root.

Validation includes kernel/module compatibility, project file checksums,
userspace library dependencies and available space. A completion marker records
an accepted result. Failures keep the staged system disabled instead of treating
a downloaded OS as ready merely because the download finished.

Before the final free-space check, the repair helper can reclaim unused Btrfs
metadata allocation in the inactive slot. It runs only below the 256 MiB reserve,
with at most four filtered passes of one metadata block group each. It preserves
files and redundancy profiles, synchronizes the filesystem and measures space
after each pass, including partial failures. An unrecovered shortage still stops
slot activation. See the [Btrfs balance documentation](https://btrfs.readthedocs.io/en/latest/btrfs-balance.html).

The hook uses a separate mount namespace with one-way (`slave`) propagation.
Systemd automounts, including EFI and ESP, remain visible inside it. Mount changes
made by the hook do not propagate back to the host. Temporary `noatime` settings
protect Valve's migration from writes to a frozen filesystem. These settings are not a permanent change to the user's
filesystem mount policy. The `steamos-update` wrapper and shared hook cooperate
so supported update entry points receive the same repair step.

## Changing the NVIDIA driver

The desktop driver manager separates selection from preparation:

1. `driver-manager.py` presents available releases and GPU compatibility hints.
2. `driver-change.py` resolves the selection, checks OS/update state and records
   a private transaction request.
3. `driver-stage.sh` copies the current system into a temporary Btrfs image,
   gives it a new filesystem identity and validates the intended target.
4. The inactive boot entry is disabled before its root filesystem is overwritten.
5. Valve's migration and the repair hook prepare and validate the selected driver.
6. Only success permits selection of the prepared slot for restart.

A compatibility hint is not a completed test on every GPU. The manager uses
NVIDIA's open kernel driver path; GTX 10-series and older architectures are
outside that path. The tool does not convert the install to a legacy proprietary
kernel driver.

## Updating installer tools from releases

**SteamOS NVIDIA Installer Update** applies project integration files without a
new USB installation. It is included only when the builder receives a release
source configuration. Public builds are intended to use GitHub releases with a
production signing key. A source must be configured explicitly; an unavailable
server does not cause a switch to another source.

The source configuration contains an API URL, download origin, channel policy
and public verification key. The private signing key is not included. The release
packer creates a bundle, a manifest and an Ed25519 signature. The manifest names
the integration version, tested SteamOS versions and SHA-256 file hashes.
From updater 0.1.6, the oldest listed SteamOS version is the minimum accepted;
unlisted versions at or above it pass the version check with a warning. Older
updaters require an exact version match. Preparation runs driver and addon checks,
but those checks do not establish full runtime compatibility with an untested OS.

The updater verifies the signature, archive checksum and file hashes, rejects
unexpected paths and links, and limits download size. It accepts a fixed list of
project files rather than arbitrary filesystem replacements. Confirmation pins
the manifest digest so a changed release must be checked again.

That list belongs to the tool already installed, not to the release, so a release
can only place files the installed version already knows how to place. From 0.1.8
a system whose installed version predates a list entry installs the rest, names the
new file in the output of the update check as one it will not install, and stamps
the new version while leaving that file unchanged or absent. Versions before
0.1.8 refuse such a release outright. When the running tool does not know a new
file name, two installations can be needed: the first delivers the tool that
knows it, and, after a restart, the second places the file. The second installation
does not require a higher release number.

From 0.2.1, `offer()` returns `repair` when the installed and offered versions
match but `payload_state()` finds missing files, symlinks or non-regular files,
or unreadable files or checksum differences in the Gamescope or performance-overlay
groups. The desktop window lists those files and offers to apply the same signed
release again. Other recognized payload files are checked for presence and regular-file
type, not byte equality. A newer release is offered as an ordinary update. Both paths use
the existing signed A/B transaction; they do not rewrite the active system.

Integration updates share the driver's transaction lock, staging mechanism and
rollback record. They retain the selected NVIDIA driver and verify it rather
than rebuilding it unnecessarily. New helpers and policies are applied to the
inactive root. The old image build metadata is preserved; a separate
`integration-version.json` records the current tools version.

### Repository transition in 0.2.2

The 0.2.2 transition uses the existing signed archive contract. After the
installed updater writes the new payload to the prepared root, it sources that
root's `pc-support.sh`. Its `pc_install_installer_update` hook calls the new
updater's `migrate-source` command before addon hashes are recorded.

Migration changes only `release_api`, from the old repository to
`60plus/SteamOS_Nvidia_Installer`, and only when the complete configuration equals
the previous official source, including all five fields and no extra fields.
Formatting and key order do not affect the comparison. The verification key and
custom configurations are preserved. The destination root is resolved before
checking paths, so a build workspace reached through a symlink is supported while
symlinks inside the prepared root are refused. The configuration is validated,
written atomically, and read back before `pc_write_addon_manifest` records it.

An installed update already verifies the inactive device before this hook runs.
The image builder uses the same hook for a mounted recovery image. The running
system's configuration is not rewritten by the update transaction; reboot selects
the prepared slot and its new source. Automated tests cover these paths.

A subsequent hardware test covered installation of the published 0.2.2 release.
The user reported using the desktop update window, and the update log recorded
a matching installation command. After reboot, all 21 installed payload files
matched the signed release manifest, the new source was active and the
verification key was unchanged. The previous slot retained 0.2.1 and its old
source configuration; standard rollback had passed an earlier test.

The running system's old configuration and the updater's source-selection code
indicate that this installation downloaded from the old repository. The download
URL was not logged, so that origin is an inference rather than a recorded URL.
The new repository was confirmed as the source used for update checks after
reboot. These results cover one system and do not establish compatibility with
other hardware or SteamOS releases.

This mechanism cannot deliver every possible change to image building or disk
layout. Such changes may still need a new installer. See
[Installer updates](Installer-Updates.md) for the user workflow.

## Recovery and interrupted work

Preparation marks the target invalid before writing. The current system is
retained, so interrupted preparation can be retried from the working slot.
The desktop rollback action verifies that the saved transaction still describes
both systems before selecting the previous slot. It refuses stale rollback after
another operation has replaced the relevant files or OS version.

This is validated manual recovery, not a promise of automatic rollback after any
failed boot. Power loss at different stages, firmware behavior and hardware
failures need separate coverage. Keep recovery media available.

## Display and Bluetooth helpers

- `hdr-defaults.py` initializes new Steam display profiles with HDR off before
  Steam starts. It preserves existing choices; it is not a permanent HDR ban.
- `safe-graphics.py` provides an optional recovery mode requesting conservative
  output settings. It does not replace the graphics driver or guarantee a fix for
  every compositor artifact.
- `bluetooth-resume.py` attempts reconnection for relevant Bluetooth audio after
  resume. Reconnection support is different from waking the PC with a controller.
- Controller support uses the stock stack by default. Optional xpadneo is built
  and checked separately when enabled. Its Bluetooth profile and module changes
  can affect how Steam sees a controller, so it is not required for all pads.

## Performance overlay

An image built with all components in the [build guide](Build-the-USB-image.md#complete-build) includes the corrected MangoApp. Custom builds add it
with `--mangoapp-dir`. It is built from a pinned MangoHud revision with
an upstream fix that refreshes NVIDIA sensor settings on each sampling cycle.
A second patch hides unsupported NVIDIA voltage and junction temperature fields.
It does not fabricate sensor values or change the NVIDIA driver.
Steam overlay levels 3 and 4 also show the active renderer model, its dedicated
VRAM capacity when available, and the CPU model reported by Linux. Smaller
overlay levels keep their original layout. Hardware names are detected at
startup; they are not taken from the computer used to build the image.

`tools/build-mangoapp.sh` builds the executable in a disposable SteamOS build
root. The artifact contains the binary, a checksum and source metadata, and the
MangoHud license. `--mangoapp-dir` includes these files in an image or a signed
integration package. A build without that option keeps the stock overlay.

Installation checks the artifact checksum and resolves its runtime libraries in
the target root before creating a systemd user service override. The override
starts the corrected binary from `/usr/lib/steamos-nvidia`; the distribution's
binary is preserved. The OS repair hook copies the artifact to the next slot and
checks it again. An incompatible artifact fails preparation instead of silently
installing an unusable overlay.

## Capture-color correction

An image built with all components in the [build guide](Build-the-USB-image.md#complete-build)
includes a separately maintained Gamescope build, based on version 3.17.1 in installer
0.2.9. The capture-color and sampled-texture fixes entered our pinned upstream source
with 0.2.7. In 0.2.9, upstream commit `4d55a3a08b0d13bf34ed3d21b1498db2611611e1`
also replaces our advertised-mode filter. Three formerly carried patches are now
provided upstream.

Four patch files remain: Wayland scanner build compatibility, the revert of shared-output
allocation associated with NVIDIA Big Picture corruption, NVIDIA alpha composition,
and GBM scanout. The GBM change for 3.17.1 only adapts the patch to the new Meson context.
The system Gamescope WSI layer remains in use.

The 3.17.1 build passed tests on the project's RTX 5060 PC with SteamOS 3.9.8 Stable
and NVIDIA 620.73.04: both Steam menus, notifications, HDR, VRR, resolution changes,
Remote Play in both directions, sleep and operation after restart. The installed
binary and integration files were verified again after restart. These results apply
to the tested PC; screenshot formats and other hardware require separate acceptance.
Custom builders supply the artifact with `--gamescope-dir`.

**The Gamescope pin is temporary and reviewed manually.** With each SteamOS
update, we check what Valve has fixed in upstream Gamescope. When we adopt
upstream code that contains a correction, we remove the corresponding patch
from this project's patch set. We move the pin to a newer Gamescope only after
testing shows it is an improvement for supported NVIDIA systems. These are
manual maintenance decisions, not automatic changes made by the updater. Once
the Gamescope shipped by SteamOS works without our corrections, we will retire
the separate build and use Valve's compositor.

The upstream capture correction checks whether the Vulkan device supports the 10-bit RGB
format required for capture. When that format is unavailable, it uses the
supported BGR layout and decodes screenshot channels in the matching order.
The shared capture pool also requests sampled-image usage: the RGB-to-NV12
shader reads these textures. Missing that usage can produce black video even
when the local game renders normally.
This correction targets swapped red and blue in PipeWire capture, including Remote
Play, and AVIF screenshots. It does not change the monitor mode, HDR defaults,
kernel, or NVIDIA driver, and is not a fix for HDMI HDR failures. The same build
also carries this project's own fix for corrupted Game Mode menus on NVIDIA,
described below.

`tools/build-gamescope.sh` builds from a pinned source revision in a disposable
stable build root. The output contains a staged installation tree, source and
patch metadata, checksums and license notices. It does not replace Gamescope on
the running system. The image builder accepts it through `--gamescope-dir`.

The binary lives under `/usr/lib/steamos-nvidia/gamescope/bin`, leaving the
package-managed binary intact. A user service drop-in selects it through PATH only
when the artifact itself accepts the flag list the session recipe passes, which is
checked by running it inside the target root with `--help` last, the display
variables removed and a bounded timeout. The expected session script is still required. Neither the
installed Gamescope package nor the SteamOS release takes part in that decision. Naming a SteamOS point release here
was a mistake that cost a working feature: stable moved from 3.8.16 to 3.8.28 on
22 September 2026, the rule stopped matching, and outgoing Remote Play went back to
a black picture on an ordinary system update. Comparing the installed Gamescope
package was the next mistake: it would have stood this artifact aside on SteamOS
3.9.2, where the same build was measured running Game Mode correctly beside Valve's
gamescope 3.16.30-2. Neither the release nor the package version is a condition now,
so a Gamescope bump no longer returns the system to Valve's build on its own. The installer verifies its source revision, hash and target library
resolution.
A recovery image keeps the stock binary. The A/B repair hook carries the artifact
into the updated slot and reevaluates compatibility before activation. An artifact that no
longer accepts the session's flags returns to stock Gamescope automatically; a newer
Gamescope package in the updated slot does not by itself cause that.

Installer Update preserves an already installed artifact, reevaluates this policy,
and since 0.1.9 can also deliver the Gamescope artifact itself. The binary, its
provenance file and its license form one group that is installed in full or not at
all, written to the paths the existing installer check already reads, so the same
verification of binary against provenance runs whether the artifact arrived with an
image or with a release. Delivery is not the same as activation: an artifact built
from a source commit the installer does not recognize is refused, and the selection
rule above is then applied exactly as it is after a fresh installation, so a system
where the delivered build does not accept the session's flags keeps Valve's build. Diagnostics
include the selected status and session environment. The shipped-file checksum
manifest covers the capture binary, provenance and licenses. Generated status
and the service selection drop-in are excluded because they change
when an OS update activates this project's build or returns to stock. Physical capture tests are
still required before treating the correction as verified on a particular GPU.

## Game Mode menu corruption on NVIDIA

The Gamescope build described under Capture-color correction fixes this fault. On a build without
that change, Gamescope can hand the game and Steam's interface to separate hardware planes and let
the display driver blend them there instead of composing the frame itself. On NVIDIA that blend is
wrong, and the result is displaced fragments of the interface, black rectangles and colored bands
over much of the screen. It showed in the Game Mode menus, and at a lower output resolution it
could also appear in the Steam interface with no game running. Composing the same frame is
correct, which is why turning the performance overlay on, turning HDR on, or moving the image
scale away from one to one used to clear it. Each of those forced composition for its own reason,
and none of them is needed any more.

`patches/gamescope/0003-nvidia-alpha-composition.patch` is this project's own
change, not a backport. The finding and the change were reported upstream, on the
Gamescope issue that describes this symptom,
[gamescope#1964](https://github.com/ValveSoftware/gamescope/issues/1964).
When more than one layer is present and a layer other than
the base layer is not fully opaque or asks for alpha blending, it refuses the plane
route before a request is built, so no atomic request is rolled back by a policy
choice, and composes the frame instead. The decision is taken once, from the
display device that was actually opened and never from the render GPU, and only
when the kernel reports that device as `nvidia-drm`, so a machine whose screen
hangs off an AMD or Intel output is untouched. It is on by default, and the chosen
policy is written to the Gamescope log at startup.

Setting `GAMESCOPE_NVIDIA_COMPOSITE_ALPHA=0` in the Gamescope session environment
switches off this one reason to compose a frame, for comparison during a test; `1`
asks for it explicitly. Every other reason Gamescope already had to compose still
applies either way, and the variable cannot turn the policy on for a display that
is not NVIDIA. There is no reason to set it in normal use.

The fix travels in the Gamescope artifact, so it reaches a system either with a new
image or with a signed release that carries that artifact, provided the installed
tools are already 0.1.9 or later. An installation on older tools has to reach 0.1.9
first, and receives the artifact with the release after that. See
[Updating from an older installer](Installer-Updates.md#updating-from-an-older-installer)
for the order. It was published in 0.2.0.

## Changing the output to 4K on NVIDIA

On an NVIDIA card, a running Game Mode session could corrupt the whole picture when the output was
raised to 3840x2160, or when HDR was switched on at that resolution: the right layout repeated lower
down at an offset and mixed with static. The image Gamescope composed was correct; reading it out to
the display was not. Valve's packaged Gamescope 3.16.23.6-1 showed the same resolution-change fault
on the same machine.

`patches/gamescope/0005-nvidia-gbm-scanout-experiment.patch` lets Gamescope allocate the images it
hands to an NVIDIA display through GBM and compose every frame into them. With it, raising the
resolution to 3840x2160 and switching HDR at that resolution, which had broken the picture, stayed
correct, and so did VRR changes, on the machine measured, an RTX 5060 driving a 4K monitor over
DisplayPort at 60 Hz. The same monitor over HDMI was also checked, with HDR and resolution changes
correct; VRR is not offered on that connection. A television on HDMI has not been measured with it.

The path is switched on by `GAMESCOPE_NVIDIA_GBM_SCANOUT=1`, which the installer writes into the same
session override that selects this project's Gamescope, so it exists only where that build runs and
is removed with the selection. Setting it to `0` in the Gamescope session environment switches the
path off for comparison during a test; there is no reason to set it in normal use. The GBM
dependency is optional in Gamescope's own build, so a build without the GBM headers would compile and
pass every test while lacking the fix; this project's build refuses to produce such a binary.

It travels in the Gamescope artifact like the fixes above, and was published in 0.2.4.

## Code map and contributing

| Component | Main source |
|---|---|
| Image build and generated OS repair hook | `steamos-nvidia-installer.sh` |
| Shared install, integrity and library checks | `lib/pc-support.sh` |
| Disk selection and recovery script adaptation | `scripts/install-target.py`, `scripts/patch-repair.py` |
| Driver selection, staging and rollback | `scripts/driver-manager.py`, `scripts/driver-change.py`, `scripts/driver-stage.sh` |
| Signed integration updates | `scripts/installer-update.py`, `scripts/installer-update-ui.py` |
| Release package creation | `tools/build-installer-release.py` |
| Read-only support report | `scripts/steamos-nvidia-diagnostics` |
| Patches applied to upstream components | `patches/gamescope/`, `patches/mangohud/`, `patches/nvidia-vaapi-driver/` |
| Optional component builders | `tools/build-mangoapp.sh`, `tools/build-gamescope.sh`, `tools/build-remote-play.sh`, `tools/build-nvenc.sh` |
| Complete image build wrapper | `tools/build-complete.sh` |
| Helper and transaction tests | `tests/` |

For a contribution, describe the failing behavior and how to reproduce it, link
the relevant issue, identify the affected entry point and explain the validation.
Keep changes to display policy, driver selection and disk operations separately
reviewable. Report VM and physical hardware results separately. Do not remove
upstream authorship or licensing when reorganizing code.

## Remote Play receiving and color formats

Receiving a stream from another PC uses Steam's decoder and renderer. This is
separate from Gamescope's PipeWire capture path used when sending a stream.
Fixing capture does not automatically fix playback in the other direction.

The NVIDIA VAAPI decoder exports decoded frames for Vulkan to import. The exported
memory layout and plane descriptors must agree with the format selected by Steam.
NV12 stores interleaved U/V chroma; NV21 reverses that order. The correction changes
the exported NV12 chroma-plane DRM descriptor from RG88 to GR88 so its byte order
matches the data. A wrong descriptor can corrupt video colors while the receiver's menu remains correct.
The receiver artifact included by the complete build in the [build guide](Build-the-USB-image.md#complete-build) corrects the NV12 chroma descriptor and exports a
single memory object, which Steam's Vulkan importer requires. Build it with
`tools/build-remote-play.sh` and include it with `--remote-play-dir`.

A second correction in the same artifact ends a hang at the end of a session. A
decoded surface can stay marked as still resolving after the thread that would
clear the mark has gone, and the wait for it had no time limit, so the next export
or sync call on that surface never returned. The receiver's main thread then sat
waiting at no CPU, ignored an ordinary stop request, and Gamescope held its last
black frame on screen for as long as the window existed, which reads as the machine
hanging after leaving a game. The patch releases every surface an ending resolve
thread abandons, so a normal teardown wakes all waiters at once, and bounds the
remaining waits against one shared deadline, logging which surface it gave up on.
The trade is one possibly stale frame in place of a process that cannot be closed.
It was reported upstream.

The artifact lives under `/usr/lib/steamos-nvidia/remote-play`. Steam's user service
loads a small environment helper with matching 32-bit and 64-bit libraries. The
64-bit helper checks the executable name and applies the decoder settings only
to `streaming_client`; it does not alter Steam's installed files. Existing preload
entries are preserved. Other applications keep their decoder and display settings.
The receiver uses SDR because its X11 display detection can select HDR10 even when
Game Mode HDR output is off. This does not disable HDR for local games.

The repair hook copies and verifies the artifact in the updated A/B slot and
recreates the service configuration. This artifact is not in the list a release may carry, so Installer Update does not distribute this
optional binary artifact.

Steam runs under two different user services, and the policy is applied to both:
`steam-launcher.service` in Game Mode, and an instance of `app-steam@.service` when
Steam starts from the desktop. The desktop instance name is chosen at launch, so a
user override has to be placed on the template. To disable the receiver policy for
diagnosis, set `STEAMOS_NVIDIA_REMOTE_PLAY=0` in a user override for **both**
launchers, then restart Steam in the mode you are testing:

```bash
for unit in steam-launcher.service app-steam@.service; do
  mkdir -p ~/.config/systemd/user/$unit.d
  printf '[Service]\nEnvironment=STEAMOS_NVIDIA_REMOTE_PLAY=0\n' > ~/.config/systemd/user/$unit.d/90-disable-remote-play.conf
done
systemctl --user daemon-reload
```

Remove both files and reload again to restore the policy. Before 0.1.7 only the Game
Mode launcher carried the policy, so an override on that unit alone was enough; it no
longer is. Hardware testing is required after installing a new image.

## NVENC encoding from a 32-bit Steam host

RTX 50 hardware can encode video, but NVIDIA's 32-bit CUDA interface cannot use
these GPUs. The NVENC bridge included by the complete build in the [build guide](Build-the-USB-image.md#complete-build) provides a VAAPI encoder to the 32-bit Steam
host. Frames pass through shared memory to a 64-bit helper, which runs CUDA and
NVENC, then returns H.264 or HEVC bitstreams. Steam therefore reports VAAPI HEVC
or VAAPI H264 even though encoding is performed by NVIDIA hardware.

The artifact is stored in `/usr/lib/steamos-nvidia/nvenc`. Its 32-bit driver is
installed at `/usr/lib32/dri/nvidia_drv_video.so`. The user service
`steamos-nvidia-nvenc.service` starts with either Steam launcher,
`steam-launcher.service` in Game Mode or an instance of `app-steam@.service` from the
desktop, and uses a socket inside the user's runtime directory. The desktop drop-in
also removes `LIBVA_DRIVER_NAME` from Steam's environment, because the desktop session
inherits Valve's AMD default from `/etc/profile.d/libva.sh` and Game Mode never sets
it at all. Without that, Steam on the desktop looked for an AMD driver and encoded in
software. No network listener or root daemon is added.
Steam can fall back to software encoding if the optional service is unavailable.

The 64-bit receiver keeps its separate decoder and NV12 color correction. The
encoding bridge does not change receiver HDR policy or add HDR streaming support.
The repair hook copies the private artifact into the new A/B slot, verifies its
hashes and loader dependencies, then recreates the driver, service and Steam drop-in.
The addon manifest covers those files. This artifact is not in the list a release may carry, so Installer Update does not distribute
this optional binary artifact to systems built without it.

Device testing on RTX 5060 confirmed HEVC SDR encoding, reconnect and automatic
helper startup after reboot. A fresh installation followed by the 3.8.14 to 3.8.16
OS update preserved the packaged bridge and service. Encoding also worked after
deep suspend/resume. Other GPUs and later OS updates require their own validation.


## Windows build helper

`tools/build-on-windows.ps1` connects to an existing Linux build VM over SSH and
runs the same image builder. It quotes paths and options for the remote shell,
uses the normal interactive SSH/sudo authentication and propagates failures.
It does not create a VM, distribute a recovery image or replace package checks.

Before the build, `tools/check-build-host.sh` checks tools, local filesystem type
and space. Its temporary loop-backed Btrfs image and OverlayFS write test run in
a private mount namespace. Cleanup removes only its own temporary probe after
unmounting and detaching; failed cleanup retains the directory for inspection.
See [Build on Windows](Build-on-Windows.md) for setup and validation limits.


## Complete image build

`tools/build-complete.sh` opens the original recovery image with a read-only
loop device. It mounts rootfs-A read-only with log replay disabled, then uses a
separate writable OverlayFS layer for build dependencies and compilation. The
original image is not the build root's writable filesystem. The builder records
the recovery release it found and warns when it is outside the validated list in
`config/build-baselines.json`. It refuses a build root whose package repositories
belong to another SteamOS line, because artifacts compiled there would target
libraries the produced image does not ship.

The five component builders run in order. Once all succeed, the wrapper
stops background processes rooted in that build environment, unmounts it and
discards its compilation layer, then invokes the
normal installer with every artifact and updater source. A failure prevents later
stages from running. The output checksum is only generated after the installer
returns successfully. See [Complete build](Build-the-USB-image.md#complete-build)
for defaults, space requirements and the current validation scope.

## Native Steam GPU compositing

Since 0.3.2, the installer has used Steam's original notification, Main Menu and Quick Access
windows. A scoped GLX shim and an EGL helper copy the window pixmaps on the GPU.
The implementation is based on the community
[steam-nvtfp project](https://github.com/alessandrorebosio/steam-nvtfp). Version 0.3.5 uses v0.1.0 at
`7d6e438a994cd4da7b22187ff50582f0e5303367`. This is not an official Valve fix.

Only the main Steam WebHelper process loads the shim. It restores the prior
preload environment before spawning children, and the hooks also check the
original process identity. The GPU helper runs separately. CPU image readback
is disabled in the shipped configuration.

### Startup and Steam updates

In 0.3.5, the Game Mode launcher checks the shipped GPU binaries and
copies the helper, library and Bash startup file into
`~/.local/share/steamos-nvidia/gpu`. The home directory is visible inside
Steam Runtime even when the host's `/usr` is replaced. On upgrade, only an
exact match for a known project wrapper is restored to the original Valve
script. The integration leaves an unknown script alone and starts Steam
without the workaround.

The launcher passes `BASH_ENV` to the Game Mode launch tree. Before enabling
the library, the startup file checks the session token, the script's identity
and contents, and the browser arguments. Game processes can inherit the path.
A non-interactive Bash script with a nonzero Steam game or app ID clears
the selector and session variables for its children. If the user already
provides a Bash startup file, the launcher preserves it and skips the fix.

Since 0.3.4 the Game Mode launcher has used both `-cef-force-gpu` and
`-cef-disable-xcomposite-workaround`. When the main WebHelper binds the same
GLX context and window on a second X connection but presents on the original
connection, the shim restores the binding to the window's connection after
that frame. This lets the buffer follow the window when its size changes.

After two failed launches with the same configuration, Steam starts without
the GPU workaround. A different browser build or integration can retry.
See the [startup recovery instructions](../issue-34-hardening.md#steam-startup-fallback).

A user service monitors the current browser. Startup recovery invalidates
the launch token before retrying a browser that loaded the GPU library.
Steam can check its own files without a service rewriting them afterwards.
An ordinary Steam download or upgrade can still run in either mode.

This removes the dependency on Steam's JavaScript bundle hashes and CSS class
names. It does not guarantee compatibility with every future change to Steam,
NVIDIA or the window-system interfaces. The ordinary Desktop Mode launcher is
left alone; this integration activates the GPU path through Game Mode.

The service records cumulative GPU copies, CPU copies and GPU-copy failures in
`~/.local/state/steamos-nvidia/native-compositor/status.json`. These counters
are diagnostics, not an FPS or CPU-utilization benchmark. Problems are reported
there and in the service log; they do not switch to the retired embedded renderer.

### Migration and themes

Upgrade removes the old notification/menu worker and theme bridge. At Steam
startup, a small migration helper reverses only exact known edits from earlier
releases. It verifies the reconstructed full asset against the original hash
and leaves unknown or independently modified assets unchanged. This helper
cannot apply the old embedded renderer.

CSS Loader targets the original Steam windows again. Theme files, options and
plugin configuration are not rewritten, and no CDP theme bridge is needed.
Themes must still support the selected Steam client's CSS classes. Float 1.2.0
was checked on Stable 1794536281 and Beta 1796769581; that does not establish
compatibility with every theme.

The normal repatch process preserves the compositor payload and recreates its
units in the updated system slot. Signed desktop packages carry it in the
existing support-script member, retaining the archive contract used by older
updaters. Image builds compile the same source as a separate component.

On an RTX 5060, I checked the menus and controller notifications on Steam
Stable and Beta. On Stable, I also updated from 0.3.4 and rebooted the PC.
Steam completed full checksum checks on the way to Desktop Mode and back.
The original WebHelper script remained unchanged. Gamescope remains at 3.17.1.

### Corrected package validation

The first 0.3.2 package incorrectly used a host `/usr` path for the WebHelper
launcher. Steam Runtime could not access it, even though the helper existed on
the installed system. The corrected package uses the shared home runtime above.
I tested its desktop installation from 0.3.1, full reboots on Stable and Beta,
and the return to Stable and 0.3.1. The regression test also starts the wrapper
inside an isolated root without the host helper path.
