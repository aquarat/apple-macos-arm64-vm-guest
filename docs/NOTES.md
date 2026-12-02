# Technical notes: macOS guests under KVM on Apple Silicon

Reusable findings from running macOS 13.6 Ventura (22G120) and macOS 26.4
Tahoe (25E246) guests in QEMU's `vmapple` machine under KVM on Fedora Asahi
Remix 44, on M1 Max (t6001) and M1 Ultra (t6002) hosts. The earlier M2 Pro /
Fedora 42 bring-up is described in [LEGACY-BRINGUP.md](LEGACY-BRINGUP.md);
how to run the current setup is in the [README](../README.md).

## Host kernel

Stock Fedora Asahi `kernel-16k` (7.1.13) plus two patches, built with
`scripts/build-host-kernel.sh` (Fedora spec, patches supplied as
`SOURCES/linux-kernel-test.patch`, a private rpmbuild topdir, a distinct
`buildid` such as `.vmapple2`).

- **`patches/linux-7.1.13-vmapple-pac-vmkey.patch`**: Apple's PAuth
  virtualization state. Since 2026-11-10 it is this project's independent
  implementation, which replaces the rebase of steelbrain's 6.19 patch
  ([provenance](https://github.com/aquarat/apple-silicon-kernel-plus/blob/main/docs/kvm-pauth-provenance.md)):
  - **Per-vCPU state:** `APCTL`, `KERNKEYLO` and `KERNKEYHI` are per-vCPU
    sysregs. They are written and read through their EL12 aliases at vcpu
    load/put, and exposed to QEMU as the same one-register IDs as before.
  - **VM key:** each VM gets a random VM key (`APVMKEYLO/HI_EL2`, with
    `APSTS_EL12` = 1).
  - **Where it applies:** M1/M2 CPUs (by MIDR), under VHE on bare metal.
    A working host logs `PAuth virtualization (IMPDEF, Apple)` and
    `kvm [1]: Apple PAuth virtualization state enabled`.
  - **Testing:** this 7.1.13 variant is compile-checked. The same code was
    tested booted as the 7.2.11 kernel in apple-silicon-kernel-plus
    (`plus4`).
- **`patches/linux-7.1.13-kvm-nisv-ldst.patch`**: XNU's GIC redistributor
  setup uses a pre-indexed store (`str w9, [x8, #128]!`) whose stage-2 abort
  has no valid instruction syndrome (ESR `0x96000010`), which KVM normally
  cannot emulate. The patch resolves the faulting PC with `AT S1E1R` in
  `__get_fault_info()` (while the guest EL1 regime is live), then in
  `io_mem_abort()` reads and decodes single-register LDR/STR (unsigned offset,
  unscaled, pre/post-indexed; V=0), checks the address against FAR,
  synthesises an ISS and applies base writeback. Anything else falls through to
  the old path (`kvm_mmio_nisv` tracepoint). Switch: `kvm.emulate_nisv_ldst`
  (default Y). With it, no GDB hand-off is needed (`INJECT=0`), which also
  saves ~8 s per boot. A traced 10-boot Tahoe loop recorded no declined
  accesses.

Fedora specifics: `/etc/sysconfig/kernel` `UPDATEDEFAULT=yes` makes any newly
installed kernel the default; `scripts/fedora-test-kernel.sh` records and
restores the default and boots a test kernel once with `grub2-reboot`. Arm the
SoC watchdog first (`RuntimeWatchdogSec=30s` in a `system.conf.d` drop-in) so
a hung test kernel falls back to the default entry. KVM is built in
(`CONFIG_KVM=y`), so the patches need a full kernel build, not a module.
A future stock kernel update will become default and lack the patches unless
kernel updates are held.

## QEMU / Reims build

`scripts/build-qemu.sh [OUTDIR]` (default `build/qemu-fleet`) clones
aquarat/reims-vgpu at `REIMS_REF` (default `master`), initialises its
`vendor/qemu` submodule (aquarat/qemu-reims-vgpu at the commit Reims pins;
`QEMU_URL` overrides the source, e.g. a local repository with unpushed
commits) and builds `qemu-system-aarch64` with the Vulkan Reims backend. An
existing OUTDIR is updated in place. It writes `OUTDIR/BUILD-MANIFEST`: the
Reims and QEMU URLs and commits, the binary's SHA-256, and the build time.
`launch-kvm.sh` and `check-host.sh` use `build/qemu-fleet` when it exists;
`QEMU_BIN` selects another binary.

`MODE=oop scripts/build-qemu.sh [OUTDIR]` (default `build/qemu-oop`) builds
the out-of-process pair instead: QEMU on its own from aquarat/qemu-reims-vgpu
`QEMU_REF` (default `master`), which contains no Reims, Rust or Vulkan code,
and `reims-vgpu-backend` from aquarat/reims-vgpu `REIMS_REF`. It prints the
`QEMU_BIN` and `GPU_BACKEND_BIN` to launch with. With `GPU_BACKEND_BIN` set,
`launch-kvm.sh` starts the backend under a small supervisor, gives QEMU the
`apv-gpu-proxy` device and shared, fd-backed guest RAM, and logs how the
backend ended in `gpu-backend.log`. If the backend dies, QEMU stops the guest
and `vm-job.sh` fails the job with status 120 and the reason (`job failed:
GPU backend lost: ...`); a driver call that was in flight goes into the host's
driver quarantine (`$XDG_STATE_HOME/reims-vgpu`), so later jobs refuse that
call instead of crashing on it. `GPU_BACKEND_LOSS=reset` reboots the guest
onto a fresh backend instead (interactive use): the supervisor starts a new
backend, QEMU reconnects to it and resets the guest, and keeps its PID. QEMU
requests that reset as a subsystem reset (qemu-reims-vgpu a9a1faa97b), the
one kind `-no-reboot` does not turn into a shutdown, so a reboot the guest
asks for still ends the VM. `vm-job.sh` still fails a job whose backend was
lost, in either mode. The supervisor never outlives QEMU: once QEMU has gone
it restarts nothing, and a backend still running 5 s later (one QEMU never
reached, or a restarted one it never reconnected to) is stopped by PID.

`GPU_MAX_REFRESH_HZ` (default 60, 0 = uncapped) caps the paravirtual
display's refresh rate, in either mode; `GPU_FRAME_PACING=1` also paces guest
surfaces (the iOS simulator's screen) to it, a trade-off described in
[PERFORMANCE.md](PERFORMANCE.md).

In-process builds keep working only from Reims' `vendor/qemu` pin
(6740a49344, the last aquarat/qemu-reims-vgpu commit with the in-process
shims). Do not bump that submodule to qemu-reims-vgpu `master`: master is
out-of-process only.

What the QEMU fork adds on top of upstream QEMU and steelbrain's
`vmapple`/Reims branch (details in the sections below):

- KVM for `vmapple`, the PAuth HVC service, and the PAC HVC result in x0
  (macOS 26);
- BDIF disk sizes other than 64 GiB;
- headless polling of the Reims MMIO device, and `gfx-device=none`;
- the `avp,rtc` clock;
- `x-fix-overlapping-used` (on for `vmapple`): relocates a used ring that
  macOS 26 places inside the available ring;
- `virtio-balloon-pci` `macos-units` (and `macos-hold`) for Apple's balloon
  driver;
- virtio-sound answers to empty JACK_INFO/CHMAP_INFO queries;
- `max-instances` (default 2): a third `vmapple` guest on one host refuses
  to start;
- packed page views of memfd guest RAM on Linux and THP-aligned guest RAM,
  for Reims;
- the Reims device drain on a worker thread instead of QEMU's main loop
  ([PERFORMANCE.md](PERFORMANCE.md#how-the-bugs-were-found)).

`scripts/sync-upstream.sh merge|build|push` merges upstream QEMU and Reims
into both forks and bumps `vendor/qemu`.

Fedora packages: `ninja-build meson glib2-devel pixman-devel gtk3-devel
vulkan-loader-devel vulkan-headers libslirp-devel libfdt-devel
zlib-ng-compat-devel libepoxy-devel wayland-devel libxkbcommon-devel
gnutls-devel nettle-devel gdb socat qemu-img`, plus cargo/rustc.

- **No crypto backend = stall before launchd.** Without GnuTLS/nettle/gcrypt
  QEMU's AES device fails every keystore command (`cmd_data: Failed to create
  cipher object`, visible with `-d guest_errors -trace aes_*`) and the guest
  idles forever. The build scripts pass `--enable-gnutls`.
- **Used ring fix.** macOS' virtio driver sometimes programs a used ring
  address inside the available ring; without the fork's
  `x-fix-overlapping-used` (on for `vmapple`) about one macOS 26 boot in 12
  never configures its network and one in 20 has no audio device. See
  "AppleVirtIO split ring layout bug".
- **Renderer.** Stock Honeykrisp (Mesa's Asahi Vulkan driver) aborts QEMU:
  the iOS simulator's vertex shaders write 16-bit varyings and Mesa's AGX
  compiler asserts (`Packing assertion failed: st_vary … value.size ==
  AGX_SIZE_32`). `patches/mesa/0001-asahi-widen-16-bit-varyings-before-st_vary.patch`
  widens them to 32 bits (the fragment side already reads them as 32-bit).
  `patches/mesa/0002-asahi-narrow-16-bit-flat-fragment-inputs.patch` does
  the reverse for flat inputs: a 16-bit flat fragment input (a Skia vertex
  colour, `half4` with `[[flat]]`) read the 32-bit coefficient unconverted
  and the backend aborted QEMU ("Packing assertion failed … unaligned
  reg"). Apps that draw with Skia (Compose) reach it once Reims renders
  their pipelines with no fragment function, so a Reims build with those
  fixes needs a Mesa built with 0002 first.
  `scripts/build-mesa-honeykrisp.sh` builds the host's Mesa release with
  these patches into `~/opt/mesa-honeykrisp`, without touching the system Mesa;
  `scripts/host-gpu-setup.sh` runs it and prints the `VK_DRIVER_FILES` value.
  This is the renderer for GPU slots. llvmpipe
  (`/usr/share/vulkan/icd.d/lvp_icd.aarch64.json`, still the scripts' default
  `VK_DRIVER_FILES`) renders the desktop but cannot run the iOS simulator
  (see "Metal" below).
- **Pipeline cache.** Reims saves its Vulkan pipeline cache (one file per
  driver build, about 8 MB) and its driver quarantine list in `TMPDIR`. `/tmp`
  is a tmpfs wiped at boot, so `scripts/vm-run.sh` starts QEMU with
  `TMPDIR=~/.cache/reims-vgpu` (`REIMS_VGPU_TMPDIR` overrides it) and prunes
  the translation scratch directories of QEMUs that have exited. To clear a
  quarantine after a driver fix: `rm ~/.cache/reims-vgpu/reims-vgpu-driver-*`
  with no GPU guest running.
- **Headless polling.** The Reims MMIO shim only started its poll timer
  (`device_poll` + action delivery) when a host window opened. Headless
  (`-display none`), nothing polled the device and Tahoe could block in IOMFB
  swap waits. `qemu-reims-mmio-headless-poll.patch` always starts it.
- **Window suppression.** Reims always tries its host window and falls back to
  the QEMU console only if that fails; with a desktop session present a
  "headless" run opens a window. With `REIMS_VGPU_WINDOW=0` the launcher
  unsets `WAYLAND_DISPLAY`/`DISPLAY`.
- **VNC** needs `pc-bios/keymaps/en-us` built and
  `-L build/qemu-bundle/usr/local/share/qemu`.
- Recent Reims uses `*const i8` for Vulkan extension names, which is `u8` on
  aarch64 Linux: use `std::ffi::c_char`.
- Upstream QEMU removed `hw/arm/machines-qom.h` and the
  `*_machine_interfaces` lists; vmapple uses `.is_available = target_aarch64`.

## macOS 26 (Tahoe) bring-up

Three fixes on top of the Ventura configuration:

- **BDIF disk size.** `REG_NEXT_DEVICE` hard-coded 64 GiB (`0x8000000`
  sectors) for root and 32 MiB for AUX, so AVPBooter panics on a root disk of
  any other size (its backup-GPT read lands at 64 GiB − 512).
  `qemu-vmapple-bdif-disk-size.patch` reports `blk_getlength()/512`.
- **`boot_args` revision 3.** macOS 26 passes revision 3, version 2; the
  revision-2 offsets still describe a valid layout, so the GDB injector
  accepts revision 3 after a plausibility check (device tree inside guest RAM).
- **PAC HVC result in x0.** XNU 26 issues `hvc #0` with `x0=0xc1000000`
  (`SET_INITIAL_STATE`) and spins on `cbnz x0, .`. arm64 KVM ignores
  `run->hypercall.ret`; QEMU must write SMCCC success into x0 itself
  (`qemu-vmapple-pac-hvc-x0.patch`). Ventura never checked.

The GIC store sequence is identical to Ventura's, so the same injector
rewrite or the kernel emulation above applies.

Provisioning (on a macOS host with macosvm):

- With the restore image's default configuration VZ fails at once
  (`VZErrorDomain -9 … Failed to get current host key`): it selects a
  hardware-model descriptor with `DataRepresentationVersion 2`.
  `patches/macosvm-hwmodel-override.patch` adds `MACOSVM_HWMODEL_B64`; forcing
  Ventura's version-1 descriptor (`PlatformVersion 2, MinimumSupportedOS
  13.0.0`) restores 26.4 successfully.
- A fresh 26.4 guest's System and Data volumes are keystore-encrypted, so
  offline pre-seeding (`scripts/macos-preseed-guest.sh`) cannot write the Data
  volume; it still works for unencrypted guests.
- Account creation without a GUI: boot single-user
  (`XNU_BOOT_ARGS="-s -v serial=11 debug=0x14c"`, serial on a Unix socket
  driven by `scripts/serial-shell.py`), then `apfs_boot_util 1;
  apfs_boot_util 2`, `launchctl bootstrap system
  …/com.apple.opendirectoryd.plist`, `dscl .` / `dseditgroup` / `dscl .
  -passwd`, home and `~/.ssh/authorized_keys`, `/var/db/.AppleSetupDone`, a
  sudoers drop-in, and `com.openssh.sshd = false` in launchd's
  `disabled.plist`. (`dscl -f … localonly` fails with eDSUnknownNodeName.)
- AUX: the wrapped `aux.img` is 33,570,816 bytes; skipping 16 KiB leaves the
  32 MiB payload. Boots under VZ modify it, so regenerate the trimmed copy
  after every macOS-side boot.

Headless guest settings baked into images (layer 10): `pmset -a sleep 0
displaysleep 1 disksleep 0 standby 0 powernap 0` (display sleep after a
minute: with it off, WindowServer composites the invisible display forever),
Spotlight indexing off, screen saver off, NTP on. Automatic update checks
cannot be turned off from inside the image (see limits below).

## Metal

Current state: GPU slots run Reims on Honeykrisp (above) with guest RAM on
a shared memfd (`MEMFD=1`, the default with the GPU: Reims maps scattered
guest pages through it) and images with layer 65
([IMAGES.md](IMAGES.md#65-gpu-headless--v14)). The iOS simulator and UI tests
run there; results, the bugs fixed on the way and the open gaps are in
[PERFORMANCE.md](PERFORMANCE.md). `scripts/host-gpu-setup.sh` sets shmem THP
to `advise` (so that memory can use huge pages) and khugepaged's
`max_ptes_none` to 0 (so it does not refill balloon holes). The rest of this
section is the earlier bring-up on llvmpipe.

### Linear-texture alignment (device-info keys 13 and 40)

Reims answered the guest's device-info request with 256 for
`linearTextureAlignmentBytes` (key 13) and the minimum linear-texture
alignment (key 40). The guest's public API still reports 16
(`minimumLinearTextureAlignment(for:)` = 16 for BGRA8 and R8), but Metal's
validation holds every `makeTexture(descriptor:offset:bytesPerRow:)` on a
buffer to 256 and aborts the process:

```text
_mtlValidateStrideTextureParameters:1927: failed assertion `Texture Descriptor Validation
Linear texture: bytesPerRow (80) must be aligned to 256 bytes
```

So a client that follows the API, or lays rows out on Apple's 16, crashes.
Izzy Mansurov found this in
[issue 1](https://github.com/aquarat/apple-macos-arm64-vm-guest/issues/1):
in a desktop session, `iconservicesagent` (RenderBox) aborts this way in a
loop, and app icons never load. Not reproduced here, because the CI images
have no console user. Icons requested over SSH came back from a running
`iconservicesagent` with no crash, under both values.
Reims now serves 16 for both (aquarat/reims-vgpu `41b6255`). A/B on macOS
26.4, out of process, one Reims build apart (a probe that makes a 20x8 or
16x8 RGBA8 texture over a buffer and reads it back):

| row pitch | Reims with 256 | Reims with 16 |
|---|---|---|
| 256 (tight, and padded) | compute read correct | compute read correct |
| 80, 64 | process aborts (above) | compute read correct |

A separate, older gap: Reims refused any blit *from* a buffer-backed texture
(`blit_fail reason=view_desc_decode`), at every pitch and with either value,
so the destination kept its old bytes. No archived CI run had hit it. Since
aquarat/reims-vgpu `3db7ff26`, the blit rail reads such a texture as one
linear level over its buffer, at the guest's `bytesPerRow`. The same probe,
blitting instead of using a compute shader, before and after (macOS 26.4,
out of process):

| row pitch | before | after |
|---|---|---|
| 256 (tight, and padded), 80, 64 | every byte left unwritten, 4 `view_desc_decode` refusals | exact, no refusals |

### Upstream Reims on Honeykrisp (reported, not adopted)

The same issue reports a clean desktop over VNC (icons, wallpaper, no stale
rectangles) with steelbrain/reims-vgpu `1fe0acb6` and metal2vulkan
`219f0136` in process, this project's vmapple-on-KVM QEMU changes rebased
onto that Reims' QEMU pin (`1b41f5f5db`), and patches for Honeykrisp; they
are in [omvm](https://github.com/sapoepsilon/omvm)
(`docs/graphics.md`, `patches/graphics/`). Not adopted here yet:

- Our fork branched from upstream at `69a57dd6`; upstream has since split
  the device into new crates (`reims-vgpu-core`, `-vulkan`, `-c`, ...), and
  our metal2vulkan fork is about 860 commits behind. Our commits (the
  out-of-process backend and driver quarantine, the copy path, the
  refresh-rate cap) would have to be ported, not rebased.
- Upstream links Reims into QEMU. Out of process is what lets a driver crash
  end only the job, and what keeps QEMU free of the Apache-2.0 crates.
- It needs host changes: udmabuf's `list_limit` and `size_limit_mb` raised
  (Honeykrisp has no `VK_EXT_external_memory_host`, so guest RAM goes in as
  dma-bufs), and Mesa exposing `VK_EXT_fragment_shader_interlock`.
  metal2vulkan uses it for framebuffer fetch and asks for
  `fragmentShaderPixelInterlock` in particular. AGX orders fragments per
  sample: the reporter's patch exposes pixel interlock and fails 64
  `dEQP-VK.fragment_shader_interlock` cases (`pixel_*` at 4x MSAA).
  Exposing sample interlock instead passes them all, but upstream
  metal2vulkan would not use it.
- The reports are of a desktop session. The CI images here run with no
  console user, so the desktop's icons and wallpaper do not affect jobs.

#### Evaluated side by side (2026-11-10)

Upstream as the reporter builds it (steelbrain/reims-vgpu `1fe0acb6` plus
omvm's `reims-vgpu/0001`-`0003`, metal2vulkan `219f0136` plus
`metal2vulkan/0001`-`0004`, steelbrain/qemu-reims-vgpu `1b41f5f5db` plus
`qemu/0001`-`0007`, Mesa 26.1.8 with `patches/mesa/` and pixel interlock,
udmabuf `list_limit` 262144 and `size_limit_mb` 4096) against this
project's out-of-process pair (aquarat/reims-vgpu `41b62552`, QEMU
`c6d87a8406`, Mesa 26.1.8 with `patches/mesa/`), on the same M1 Max host and
macOS 26.4 image through `vm-job.sh`. The two codebases share no source file
any more: upstream replaced its tree with a library over metal2vulkan's new
runtime, so nothing can be cherry-picked; a change is ported as an idea.

- **Boot and Metal.** Both boot in 23 to 24 s. The buffer-backed texture
  probe above reads back exactly on both (upstream also blits them).
- **Login window** (host screenshot about two minutes after boot; the
  images here have no console user). Ours draws the date and the
  password line on a flat grey background: no wallpaper, clock, user
  picture, name or password field. Upstream draws all of them. (Its
  `screendump` capture comes out green and striped, a capture problem; the
  content is there.) What ours refuses there, from its failure log:
  - a full-screen 1920x1080 RGBA16Float draw whose fragment shader writes a
    storage texture (`draw_prepare_texture_access_unsupported`): the render
    engine binds guest textures as sampled images only;
  - draws sampling a two-plane (Y'CbCr) texture, object type 12
    (`unsupported_object_type`), which this fork decodes and executes
    nowhere;
  - compute reading 512x512 IOSurface textures in pixel format 0x21e
    (`compute_view_format`), a format this fork's table does not know.
- **Simulator unit tests** (`perf-bench4.sh`, 4 vCPU / 8 GB, arms
  interleaved, a kernel build running niced on the host for the first
  round): ours 177.9 and 169.6 s, upstream 152.1 and 147.6 s, about 13 %
  faster. This fork's in-process and out-of-process builds measured within
  about 3 % of each other in October, so the process boundary is not the
  difference. The likely one is the copy path: Honeykrisp has no
  host-pointer import, so this fork copies guest data in and out of Vulkan
  memory (memcpy is about two thirds of the drain's CPU), while upstream
  with omvm's patches imports guest pages as udmabuf dma-bufs.
- **Simulator UI test** (the SwiftUI probe of `uitest-load`, 8 vCPU /
  12 GB, one run each, quiet host): ours passed in 228 s (202 to 226 s in
  October), upstream in 190 s. The app under test draws the same on both
  (text, button, gradient). The simulator's home screen does not: ours shows
  the app names with no icons, an empty folder, an empty dock and a blurred
  wallpaper; upstream draws the icons, the folder, the dock's Safari and
  Messages and a wallpaper. Ours refused, among others, compute writes to
  `BGRA8Unorm_sRGB` textures (`linear_tex_fmt_storage`, 243 times: Vulkan
  has no sRGB storage images) and draws sampling two-plane textures
  (`unsupported_object_type`).

What is worth bringing into this fork, keeping Reims out of process, most
valuable first:

1. **Guest RAM as dma-bufs on Honeykrisp** (performance). The backend
   already holds guest RAM as a shared memfd; one `UDMABUF_CREATE` per
   imported RAMBlock chunk, imported with `VK_EXT_external_memory_dma_buf`,
   would fit the existing per-RAMBlock import and drop the copying rails.
   Done, opt-in: see "Guest RAM as dma-bufs" below. Stock udmabuf limits
   are enough.
2. **Storage textures in fragment shaders** (desktop correctness: the login
   window's full-screen pass). Larger work in the render engine.
3. **Two-plane Y'CbCr textures** sampled by draws and compute (the login
   window's clock and picture, video). Format 0x21e is one of them:
   upstream's source names 542 `MTLPixelFormatRGB8_444_2P`, a two-plane
   4:4:4 format over an IOSurface whose samples are the raw codes (red Cr,
   green Y, blue Cb, alpha 1), as are 540, 541 and the 10-bit 543 to 545.
   Larger work, smaller for the CPU-staged compute path alone.
4. **Compute writes to sRGB textures** (the simulator's home-screen icons):
   bind a UNORM view as the storage image and encode sRGB in the translated
   write. Medium; needs a metal2vulkan change.
5. **A scheduler floor on the drain thread** (upstream 4101ab59): ported as
   `REIMS_VGPU_DRAIN_UTIL_FLOOR`, off by default. With it the drain spent 20
   to 32 % less time per draw in every pair, but the unit tests took 164.8,
   183.6, 186.1 and 289.5 s with it against 166.3, 169.6, 177.9 and 185.9 s
   without (four interleaved runs each way): no gain beyond the spread on
   this benchmark. Worth measuring on a drain-bound workload.

#### Guest RAM as dma-bufs (2026-11-11)

Port 1 above, with Reims kept out of process. QEMU opens `/dev/udmabuf` and
passes the fd to `reims-vgpu-backend` over the existing socket
(`APV_PROXY_UDMABUF`, request 7), only when the backend sets feature bit
`APV_PROXY_FEAT_UDMABUF` in its HELLO reply. The payload carries udmabuf's
`size_limit_mb` and `list_limit`. The protocol version stays 1: an old backend
never sets the bit and an old QEMU never sends the request. The backend
makes udmabufs from the guest-RAM memfds it already holds, 64 MiB at a time
(the stock `size_limit_mb`), as GPU work first touches each chunk, and
imports them with `VK_EXT_external_memory_dma_buf`. It opens no device
node and gains no privilege: the fd only reaches memory it already maps.
The offer is off by default (`apv-gpu-proxy` `udmabuf=on`; `launch-kvm.sh`:
`GPU_UDMABUF=1`).

An object that crosses a chunk boundary is split there. One piece binds in
place; several are gathered by the GPU into one buffer, so nothing reads
past a chunk. A unit test forces the split, and a guest probe copying three
192 MiB buffers (blit and compute, 3 rounds) was exact.

QEMU logs one line for each way the rail stays off; each was run with the
pitch probe, 8 of 8 cases exact. The cases:

- `udmabuf=off`, the default.
- A balloon is present (pinned pages would go stale).
- `/dev/udmabuf` cannot be opened, or its limits cannot be read.
- The backend does not take it: an old backend, or `REIMS_VGPU_UDMABUF=off`.

In each case the backend copies guest RAM as before.

savevm and migrate on a running GPU guest are refused by the existing
apv-gpu-proxy migration blocker ("the GPU's state lives in its backend
process"), so nothing snapshots pinned, GPU-written RAM.

##### The UI-test hang, and its fix

The first build of the rail made the 12 GB SwiftUI UI test fail in 3 of 3
runs, and in 2 of 2 runs of a diagnostic build with some read paths off.
Each time the backend's drain sat in `vkWaitForFences` until the
guest's SSH session closed or QEMU's 30 s request timeout fired. It was not
a deadlock. The GPU was oversubscribed, by the backend's own writes into
guest pages:

- With the rail on, compute outputs and render targets are written into
  guest pages by the GPU instead of being read back and copied by the CPU.
- A guest surface with padded rows (every iPhone-sized simulator surface:
  1206 texels in a 4864-byte pitch) was planned as image-copy rectangles,
  up to three per 16 KiB page run: about 3 000 per frame.
- Honeykrisp runs each `VkBufferImageCopy` region as its own compute dispatch
  with its own image view. On the M1 Max one such frame cost 12.7 ms of GPU
  time and 4.1 ms of recording, against 0.23 ms for the same bytes as one
  region (a micro-benchmark of that copy alone).
- Per-run GPU time from the backend's timestamp spans: 48 to 76 s busy, 37
  to 60 s of it in compute submissions, with one-second windows carrying up
  to 4.6 s of queued GPU work. The copying rail: 13.6 s busy, 2.6 s compute,
  never saturated.

Passing runs of the diagnostic build that switched read paths off were
just as saturated. The writeback was not behind any of its switches, so
whether a run survived depended on where the backlog landed, not on which
paths were on.

reims-vgpu 0e4be59f detiles a padded frame once, at the guest's pitch, into
scratch memory and scatters only the texel bytes with the existing scatter
kernel: one dispatch per destination chunk, about 20 per frame.

##### Measured after the fix

On an M1 Max test host (Honeykrisp), stock limits 1024 / 64 MiB:

| run | copy rail (master) | dma-buf rail |
| --- | --- | --- |
| SwiftUI UI test, 8 vCPU / 12 GB | 213 s | 211, 178, 193 s, one failure, then 216 and 222 s |
| GPU busy per UI run | 13.8 s | 20.0, 20.2, 22.4 s, never saturated |
| unit tests, 4 vCPU / 8 GB, interleaved | 170.8, 173.4 s | 161.6, 155.8 s |
| drain busy in the unit tests | 131.1, 124.4 s | 107.6, 99.8 s |

The one failure among the six runs was the probe's own assertion: the
second tap did not register (`"Taps: 1"` is not equal to `"Taps: 2"`). An
out-of-process run on the copy rail failed the same way on 2026-10-18. That
run's GPU was not saturated (18.5 s busy).

The unit-test gain measured before the fix (136.8 and 137.6 s) was not
real. The saturated GPU throttled the simulator's compositor: it ran 16 000
to 17 000 compute dispatches per run, against about 80 000 with the copy
rail. With the fix it runs 57 000 to 63 000, at 716 to 736 µs each against
811 to 815 µs.

Pinned memory grows with what the guest's GPU work touches. It reached the
whole 12 GiB of guest RAM (192 chunks) in every 12 GB UI-test run and all
8 GiB in the unit tests. Killing the backend releases them:

- With the default `on-backend-loss=stop`, at the end of a 12 GB UI test,
  12 288 MiB in 192 udmabufs went to none within 0.5 s.
- With `reset`, on a guest started by `vm-run.sh` (not `vm-job.sh`, which
  discards a guest whose backend was lost), 512 MiB went to none within
  0.5 s. QEMU kept its PID and kept running, the launcher started a new
  backend, and QEMU reconnected, offered udmabufs again and reset the guest,
  which imported 576 MiB again within 30 s.
- `launch-kvm.sh` passes `-no-reboot`, which turned the reset that
  `on-backend-loss=reset` requested into a shutdown. The run above lifted it
  over QMP (`set-action` `reboot=reset`); since qemu-reims-vgpu a9a1faa97b
  the reset is a subsystem reset and needs nothing lifted.

Upstream with omvm's patches, for comparison (limits raised to 262144 /
4096): unit tests 133.6 and 135.9 s, UI test 175 s.

Rollout:

- Hosts: the fleet kernel has `CONFIG_UDMABUF=y`, and a udev rule makes
  `/dev/udmabuf` 0660 group `kvm`. The user QEMU runs as must be in group
  `kvm`, which is not implied by `/dev/kvm` being world-accessible. Check
  each runner host before enabling. Without access QEMU logs it and the
  backend copies.
- Limits: none to change. Stock `size_limit_mb` 64 and `list_limit` 1024
  suffice, because this rail makes one 64 MiB udmabuf per chunk. Upstream's
  per-object imports are what need 262144 / 4096, and this rail does not
  use them.
- Memory: budget the full guest RAM as pinned (unswappable) for each GPU
  slot. Keep the balloon off on GPU slots; QEMU refuses the offer with one.
- Enable per slot with `GPU_UDMABUF=1`, one GPU slot first.
- Kernel: needs the GEM shmem PRIME-import fix, which Asahi `asahi-wip`
  has from 2026-11-02 ("rust: drm: gem: shmem: implement gem_create_object
  for prime imports", plus `create_imported` in the Asahi driver). Kernels
  on the `asahi-wip` 7.3.1 base (`c2e6784b008c`) have it and work, for
  example [apple-silicon-kernel-plus](https://github.com/aquarat/apple-silicon-kernel-plus)
  7.3.1 `plus3` (`7.3.1-900.asahiwip.plus3`): on a runner host on that
  kernel (2026-11-17), a GPU job with `GPU_UDMABUF=1` passed the Metal
  check with nothing wrong and no `EALREADY`.
  Not on `asahi-wip` kernels from before 2026-11-02 (for example 7.2.11 at
  `e09c62843a8e`, which every kernel-plus 7.2.11 build uses). Their Rust GEM
  shmem layer creates imported dma-bufs as plain C shmem objects, not as
  driver objects. Closing an import's handle then leaves its GPU mapping in
  place, and Mesa reuses the address. The first test on a 7.2.11 runner host
  (2026-11-12) failed this way: the backend's second import of one chunk got
  `EALREADY` from `DRM_IOCTL_ASAHI_VM_BIND`. The 7.1.13 kernel the rail was
  first measured on did not fail.
- Since then a failed import costs nothing. Honeykrisp returned an error
  for a failed allocation, but `agx_bo_import` called `abort()` on a failed
  bind. `patches/mesa/0003` makes it return an error, and the backend copies
  that chunk instead. The backend also leaves guest RAM out of core dumps:
  a crash dumping the whole guest took 44 s, longer than QEMU's 30 s request
  timeout. Tested 2026-11-15 by failing every import bind in userspace (an
  `LD_PRELOAD` shim that never reached the kernel): no abort, the Metal check
  was exact, and a SIGABRT'd backend was gone in 1.3 s with a 16 MB core.

Not worth porting: KVM dirty-page tracking for re-copies (this fork already
has it, through the dirty table QEMU fills), the `vm.max_map_count` and
pinned-import work (x86-64 guests and other GPUs), the video devices, and
fixes for macOS, Intel and NVIDIA hosts.

The interlock patch on its own changes nothing for this project's Reims.
Our metal2vulkan only emits interlock for fragment imageblocks, our Reims
never enables the extension, and no archived run logged an imageblock or
interlock refusal.

The issue's third finding, steelbrain's macOS 27 virtio-blk vendor
capability (`d235e51310`, "transport encryption disabled") breaking logins
on existing images, does not apply here: neither aquarat/qemu-reims-vgpu
`master` nor the in-process pin carries that commit. The same commit also
lists the PCI capabilities in ascending address order. That commit and
omvm's notes say macOS 27 guests need the reordering: without it, their
virtio devices never start. Not tested here, since no image here runs
macOS 27. omvm's `qemu/0006` takes only the reordering, as an
`ascending-capabilities` switch.

aquarat/qemu-reims-vgpu now has the reordering on its own, for every
virtio PCI device: `x-ascending-capabilities`, default off, on for all
devices with `-global virtio-pci.x-ascending-capabilities=on` (launch-kvm:
`VIRTIO_ASCENDING_CAPS=1`). The vendor capability is not taken. With it on,
macOS 26.4 boots and runs as with it off (two runs on, one off: 24 to 34 s
to SSH, network, sound, both disks and data-protected files all fine).
macOS 27 itself is untested; it also needs the 27-era AVPBooter, and
omvm's notes say it needs the bdif backdoor-disk writes (`qemu/0005`).

Tahoe's paravirtual GPU does attach: IORegistry `gfx@20200000`
(`paravirtualizedgraphics,gpu`) with `AppleParavirtGPU`/`AppleParavirtDisplay`,
and `MTLCreateSystemDefaultDevice()` returns "Apple Paravirtual device". A
runtime-compiled compute kernel ran correctly through Reims on host llvmpipe.
`screendump` stays blank because no login session draws.

`gfx-device=none` (QEMU machine option; `GFX=none` in `launch-kvm.sh`) boots
Tahoe without a paravirtual GPU: no Metal device, the gfx node stays in the
device tree, boot time unchanged (~17 s). It remains the default for runner
slots whose jobs do not need Metal:

- With the GPU on llvmpipe, an idle headless guest's WindowServer used ~82 %
  of a core (software rendering, display sleep off); without a GPU, 0.4 %.
  Layer 65 now lets the display sleep after a minute, so WindowServer idles.
- Without a GPU, Xcode 26.4.1 builds iOS code (Swift package, `generic/platform=iOS`
  in 26 s, `generic/platform=iOS Simulator` in 8 s), an iOS 26.4.1 simulator
  boots (74 s) and `xcodebuild test` runs XCTest in it (83 s including boot).
- With the GPU on llvmpipe, booting an iOS simulator aborted QEMU on the
  host: llvmpipe's LLVM backend cannot compile a `v4f16 = bitcast` in a
  fragment shader ("Cannot select", `fs_variant_partial`). On the patched
  Honeykrisp the simulator runs.
- Without a GPU, WindowServer aborts about once a minute ("No suitable Metal
  devices present") and ReportCrash/spindump symbolication reads gigabytes
  into the file cache. Non-GPU runner slots run `GFX=none` because each guest
  lives for one job; do not keep `GFX=none` guests running for hours.

## The `avp,rtc` clock

Virtualization.framework guests use `AppleVirtualPlatformRTC`
(`IONameMatch avp,rtc`); QEMU's vmapple only had a PL031, so `timed` logged
"Could not find a matching appleVirtualPlatformService" and "Current RTC
offset is zero. RTC reset likely", and sometimes adopted the image's last
filesystem timestamp.

Reverse engineering (blacktop `ipsw` to extract the VirtualMac2,1
kernelcache and vma2 DeviceTree/iBoot over HTTP ranges, plus objdump):

- **Device tree** `arm-io` contains both `avp-rtc` (reg `0x20240000` + range
  `0x10000000` = **`0x30240000`**, interrupts `[51,0]` = SPI `0x13` with QEMU's
  +32 convention) and `pl031-rtc` (`0x20050000`).
- **iBoot** (iBootStage2 for vma2, base `0x70000000`): at `0x70019834` it reads
  `*(u32 *)0x30240040` and compares with **`0xf001`**. Equal: delete
  `pl031-rtc`; otherwise delete `avp-rtc`.
- **Driver register map:**
  - `0x00`: 64-bit monotonic µs (`getMonotonicTimeUsec`).
  - `getGMTTimeOfDay` = (µs + offset) / 10⁶, offset = NVRAM
    `com.apple.System.rtc-offset`, written by `setGMTTimeOfDay`.
  - `_initRTC`: sets bit 0 of `0x18`, writes `0x00ffffffffffffff` to `0x38`.
  - `_enableRTCInterrupts`: writes 6 to `0x20`.
  - Interrupt path: reads `0x30` (status), writes it back to `0x38` (W1C ack),
    forwards bit 2 / bit 1 to timed's plugin as message 1 / 0.
  - Only this driver registers `kern.monotoniclock_offset_usecs`.

The QEMU model (`hw/vmapple/avp-rtc.c` in the fork) returns host wall-clock µs
since the epoch at `0x00` (so time is correct even with no NVRAM offset),
implements control/enable/status/ack, returns `0xf001` at `0x40`, never raises
an interrupt, and is mapped at `0x30240000` on SPI `0x13` (machine property
`avp-rtc`, default on). With it the guest binds AppleVirtualPlatformRTC,
reports a small negative `kern.monotoniclock_offset_usecs`, and timed
initialises its AVP RTC plugin.

Images baked under the PL031-only QEMU carry no NVRAM RTC offset; re-bake them
once under the `avp,rtc` QEMU (the offset is stored in AUX; layer 45 in
[IMAGES.md](IMAGES.md)).

## Tahoe early-boot stall

Some Tahoe boots reach userspace (APFS, launchd "Early boot complete") but
never answer SSH. Measured per-boot failure rates, GDB-free, retries off:

| Configuration | Failures |
| --- | --- |
| PL031 only, various images | 9–15 % (6/40; 6/61 across mixed loops) |
| `avp,rtc`, image without RTC offset | 5/60 |
| `avp,rtc`, image re-baked with RTC offset (v7) | 5/110 (~4.5 %) |
| v7 on an M1 Ultra host | 0/30 |
| v11, 8 vCPU / 12 GiB, `GFX=none`, virtio-sound, QEMU 8cce779f63 | 17/203 (8.4 %) |
| same, QEMU with the used-ring fix (below) | 0/200 (a used ring relocated in 62 of them) |

The remaining stall (after the RTC fix) is the virtio ring layout bug in
the next section, on the network control queue: the first control command
never completes, the interface bring-up that issued it blocks (configd
stops after IPMonitor "network changed") and en0 is never configured. Fixed
in the QEMU fork; `vm-job.sh` keeps its retry as a safety net.

Earlier characterisation, all consistent with that:

- The guest transmits nothing on the NIC (no DHCP, no ARP reply; slirp keeps
  sending `who-has 10.0.2.15`); `en0` exists but IPConfiguration never runs.
  configd's last persisted line is IPMonitor "network changed"; launchd
  never starts daemons from `/Library/LaunchDaemons` (a debug daemon there
  never printed in a stalled boot).
- Before the RTC fix, failing boots showed launchd timestamps jumping back to
  the image's last shutdown time, then silence. With `avp,rtc` and an image
  carrying an RTC offset, the jump disappears but a second stall remains.
- In stalls every vCPU sits at the kernel's idle WFI, the vCPU timers are
  armed normally (`CNTV_CTL_EL0` = 1, `CVAL` just ahead of the counter), and
  the virtio-blk and network RX/TX queues are drained. The network control
  queue is not: QEMU has completed one request (used.idx 1), the guest's
  `used_event` is still 0, and a second request sits in the available ring
  (avail.idx 2) without a kick.
- Not the cause: vCPU count (4 or 8), legacy vs modern virtio-net, the GDB
  injector vs none, the in-KVM store emulation (the flake reproduces on a
  kernel without it), deleting the timed state plist at bake time (timed
  rewrites it at shutdown), `launchctl disable system/com.apple.timed` (does
  not survive a reboot), lost interrupts (forcing every virtio vector again
  does not recover the guest; the vGIC shows the SPI enabled, not pending,
  not active), host load.

Mitigation (still in place): `vm-job.sh` uses a 90 s boot timeout and
`BOOT_RETRIES=2`, each retry from a fresh clone; a failed boot is quit over
QMP immediately. Good boots reach SSH in 13–24 s.

Diagnostics: `scripts/debug/boot-reliability.sh` boots a golden N times and
records time to SSH, AppleVirtIOSound registration and, for failures, the
QEMU log and `scripts/debug/vqstate.py` (QEMU's and the guest's view of
every virtqueue, plus the MSI-X tables). `scripts/debug/bootdiag*-install.sh`
bake a LaunchDaemon into a debug golden that logs network/configd/clock state
to the serial console. **Avoid** QMP `x-query-virtio-status` and HMP
`info virtio-status` on these guests: the first crashed QEMU, the second hung
the monitor.

## AppleVirtIO split ring layout bug (macOS 26)

`AppleVirtIOQueue` allocates each split ring as one physically contiguous
`IOBufferMemoryDescriptor` with **byte** alignment (`withOptions(0x13, size,
1)`): descriptor table at the buffer start, available ring right after it,
and it reads the used ring at the legacy offset
`ALIGN_UP(avail + 6 + 2 * num, 4096)`. The used ring address it programs
into the device is computed differently: when the available ring straddles
a 4 KiB boundary, the driver programs that boundary, which lies inside the
available ring. QEMU then writes used entries (and `avail_event`) over the
tail of the available ring and the driver never sees a completion on that
queue. Example (sound control queue, failing boot):

| | desc | avail | used |
| --- | --- | --- | --- |
| programmed into the device | 0x7c495bf0 | 0x7c495ff0 | 0x7c496000 |
| where the driver reads (gva2gpa of its pointers) | 0x7c495bf0 | 0x7c495ff0 | 0x7c497000 |

64-entry rings (descriptors 0x400 + available ring 0x86 bytes) start at a
4 KiB page offset of 0xbf0 often enough to hit this: one or more of the
sound queues or the network control queue in roughly a third of boots
(62 of 200; per queue in 164 logged boots: network control 5, sound
control 13, sound event 9, TX 11, RX 12). 256-entry rings (block, network
RX/TX) are page aligned and never affected. What breaks depends on the
queue:

- network control queue: the boot stall above;
- sound control queue: `AppleVirtIOSound::start()` sends JACK_INFO and
  sleeps on its command gate without a timeout for the reply, so the device
  stays `!registered` and `afplay` fails with -66680 (the "one boot in
  eight" audio failure);
- sound TX/RX queues: the same for playback and capture buffers (a boot
  check does not exercise them; with the fix `afplay` worked in every boot,
  including those where the TX ring was relocated).

The QEMU fork fixes it in `virtio_queue_set_rings()`: a used ring that
overlaps the available ring is invalid, so with `x-fix-overlapping-used`
(a virtio device property, off by default, on for the `vmapple` machine
through its compat defaults) QEMU moves it to
`ALIGN_UP(avail + 6 + 2 * num, 4096)`. `-d guest_errors` logs each
relocation ("virtio-net: queue 2: used ring … overlaps the available ring");
the trace event is `virtio_queue_fixup_used`. No launcher change is needed.

How it was found (useful for other guest-driver hangs):

- `vqstate.py` showed the stuck queue: QEMU had completed and signalled the
  request, the guest's `used_event` never moved.
- A debug QEMU (not committed) logged MSI-X table writes and notifications,
  dumped the KVM vGIC state (`kvm_arm_gicv3_get`, VM stopped), and could
  re-raise every queue interrupt from QMP: the MSI was sent and taken, and
  re-sending it did nothing.
- The arm64 kernelcache is in the guest's Preboot volume
  (`…/System/Library/Caches/com.apple.kernelcaches/kernelcache`, IM4P with
  an LZFSE payload at offset 70; `lzfse -decode`). Its kernel keeps the
  exported symbol table (IOInterruptEventSource, IOCommandGate, …); kexts are
  fileset entries. The KASLR slide of a running guest is the idle-loop PC
  minus its unslid address (a WFI in `__TEXT_EXEC`, low 14 bits preserved).
- With the slide, QEMU's gdbstub (`GDB_PORT`, hardware breakpoints under
  KVM) on `IOInterruptEventSource::normalInterruptOccurred` showed the
  interrupt reaching the queue's event source; dumping the source's owner
  (the `AppleVirtIOQueue`) gave its ring pointers, and HMP `gva2gpa` on them
  showed the used ring mismatch.

## Memory balloon (macOS guests)

Guest RAM that macOS has touched stays resident on the host until QEMU exits
(a freshly booted 10 GiB Tahoe guest already holds ~6.5 GB). The balloon
gives it back while the guest runs: `BALLOON=1` (`launch-kvm.sh`) adds
`virtio-balloon-pci` with `macos-units=on` (needs the aquarat QEMU fork) and
`vm-job.sh` runs `scripts/balloon-governor.py` next to the job.

### AppleVirtIOBalloon protocol (macOS 26.4)

From the driver's disassembly, confirmed with QEMU traces
(`-trace virtio_balloon_macos_*`, `-msg timestamp=on`):

- Features taken: MUST_TELL_HOST, STATS_VQ, VERSION_1, INDIRECT_DESC,
  EVENT_IDX (never DEFLATE_ON_OOM, free-page hints or reporting). Queues:
  inflate 0, deflate 1, stats 2. A buffer is one array of u32 4 KiB PFNs,
  four consecutive ones per 16 KiB guest page.
- The driver counts surrendered memory itself (P, 4 KiB units) and never
  uses `actual` (it adds the used length / 4, which QEMU reports as 0). On a
  config interrupt and after every completed inflate or deflate buffer it
  runs `N = num_pages; if (N > P) inflate(P, N); if (N < P) deflate(P, N)`.
- Unit mix-up: `inflate` allocates N - P **16 KiB** pages and adds 4 (N - P)
  to P; `deflate` gives back P - N 16 KiB pages. Every request moves 4x.
- The second test reuses the N read before the inflate, so every inflate of
  d pages is immediately followed by a deflate of 3d pages, taken from the
  inflate buffers the device has already completed. It succeeds once that
  set holds 3d pages. This is the "spontaneous" deflate; it has nothing to do
  with memory pressure (the driver has no pressure hook). Trace with plain
  quarter-steps (`macos-hold=off`): after three 256 MiB steps every 65536-PFN
  inflate is followed 0.3-2 ms later by a 196608-PFN deflate, and the
  balloon saw-tooths between ~0.25 and 1.5 GiB without reaching a 6 GiB
  target.
- Each request is limited to (free descriptors) x 4096 of its units, but a
  16 KiB segment of the PFN array holds 1024 of them. With QEMU's 128-entry
  queues a deflate above 2 GiB fails to post and is retried forever (a 5 GiB
  deflate never arrived).
- P grows when a buffer is posted, before the device consumes it; a config
  read in between sees a stale count.
- Guest-side cost: one 16 KiB `IOBufferMemoryDescriptor` per page. Inflate
  allocates ~1.2 GiB/s; giving memory back is bounded by the driver freeing
  them (~1 GiB/s, deflate rounds wait for the previous round's frees).
  The driver also re-runs its handler on stats interrupts (config reads
  every 5 s with `guest-stats-polling-interval=5`). Before the changes below
  it never inflated without stats polling, so the launcher keeps polling on
  (the stats themselves are empty); 1 s instead of 5 s polling does not
  change deflate times.

### QEMU side (`macos-units=on`, fork branch with `macos-hold`)

- `actual` counts the PFNs received (4 KiB units); guest writes are ignored.
- Config reads first consume any posted buffers, so `actual` equals the
  driver's P whenever it compares.
- Inflate: present `actual + min(target - actual, macos-step) / 4`
  (`macos-step`, default 65536 = 256 MiB per round). With `macos-hold=on`
  (default) the device discards the pages at once (`fallocate` punch-hole on
  memfd RAM, `MADV_DONTNEED` on anonymous RAM; contiguous PFN runs in one
  call) but keeps the buffer instead of completing it, so the completed set
  stays empty and the stray 3x deflate always fails; one config interrupt per
  consumed buffer asks for the next round.
- Deflate: complete just enough held buffers (newest first), then present
  `actual - min(completed, 2 GiB) / 4` so the driver gives back exactly those;
  the overshoot (< one round) is inflated again. Nothing to do on the host
  (pages refault when touched).
- Inflate and deflate queues have 1024 entries.

Measured (10 GiB guest, GPU on, memfd RAM): targets 4096, 6144, 3072, 9216,
2048, 10240, 5120, 1536, 7168, 10240 MiB were each reached exactly (no
oscillation, no stray deflates); inflate 6 GiB in 5.2 s, 7 GiB in 7.4 s;
deflate 6 GiB in 4.6 s, 8 GiB in 6.2 s (QEMU's count; the guest finishes
freeing shortly after). Host memory follows: an idle guest squeezed to
1.5 GiB costs 1.7 GB.

Notes on measuring and memfd RAM:
- Punch-holes free memfd memory with shmem THP too: in a test memfd with
  32 MiB folios, punching every other 16 KiB page of 256 MiB released
  exactly 128 MiB (folios split; refaulted holes come back as 16 KiB pages).
  QEMU's memfd guest RAM gets no THP at all, though: its mapping starts
  16 KiB short of a 32 MiB boundary (guard page), `THPeligible: 0` even with
  `shmem_enabled=advise`.
- For memfd RAM, QEMU's `Rss` under-counts (pages stay in the memfd but are
  not mapped in QEMU's page tables); count the memfd's allocated blocks
  (`stat -L -c %b /proc/<pid>/fd/<memfd>`) plus `Pss_Anon`.

### Governor (`scripts/balloon-governor.py`)

One per guest, Python stdlib only, started by `vm-job.sh` after the guest
answers SSH and stopped before shutdown (log: `job-logs/<job>/balloon-governor.log`).

- Guest state: one long-lived `ssh ... exec vm_stat 1` (one line per second,
  no process per sample). `available` = free + speculative + purgeable + the
  file-backed share of the inactive queue. `vm_stat` repeats its header with
  a totals line, which is skipped. Pressure = compressions + swap-outs.
- Balloon size: QMP `query-balloon` on a monitor of its own
  (`<job>.balloon.qmp`, so `vm-run.sh qmp` is never blocked).
- Deflate at once on pressure (compressing/swapping above
  `BALLOON_COMPRESS_RATE`, available below half the margin, or available
  falling by >= 128 MiB a sample, fast enough to cross the margin within two
  samples): by the
  shortfall + 2x the last drop + 2x what was compressed, at least
  `BALLOON_DEFLATE_MIN`; then no inflating for `BALLOON_COOLDOWN`.
- Inflate gently on surplus (available above margin + hysteresis for 3
  quiet samples): half the surplus, at most `BALLOON_INFLATE_STEP` every
  `BALLOON_INFLATE_EVERY` seconds, never below `BALLOON_MIN_GUEST`.
- Re-sends a target the driver has not reached within 10 s (an inflate it
  cannot allocate is dropped); releases the balloon if `vm_stat` is silent
  for `BALLOON_BLIND` seconds.

Tunables (env): `BALLOON_MARGIN` (1536M), `BALLOON_HYSTERESIS` (512M),
`BALLOON_INTERVAL` (1), `BALLOON_MIN_GUEST` (2560M), `BALLOON_MAX`,
`BALLOON_INFLATE_STEP` (512M), `BALLOON_INFLATE_EVERY` (5),
`BALLOON_DEFLATE_MIN` (1G), `BALLOON_COOLDOWN` (60), `BALLOON_COMPRESS_RATE`
(64 pages/s), `BALLOON_BLIND` (30), `BALLOON_DRY_RUN`, `BALLOON_VERBOSE`;
`BALLOON_GOVERNOR=0` disables it in `vm-job.sh`.

### Measurements (10 GiB guest, 4 vCPUs, default tunables)

Host footprint = memfd blocks + `Pss_Anon` (GPU on) or QEMU `Rss`
(`GFX=none`), sampled every 2 s; the host was shared with other VMs, so wall
times vary by about +-15 % between identical runs.

| run | job phases (s) | total | footprint avg / peak |
|---|---|---|---|
| idle 15 min, no balloon | - | - | 8.78 / 10.09 GB |
| idle 15 min, governor | - | - | 4.84 / 6.67 GB |
| build+test+burst, no balloon (2 runs) | build 106, 85; test 154, 173 | 310, 321 s | 9.85, 9.72 / 10.5 GB |
| build+test+burst, governor (2 runs) | build 87, 83; test 108, 170 | 251, 314 s | 8.85, 9.05 / 10.5 GB |
| same, `GFX=none`, no balloon | build 83; test 93 | 221 s | 9.63 / 10.28 GB |
| same, `GFX=none`, governor | build 70; test 94 | 212 s | 8.83 / 10.23 GB |

- Idle: the governor settles in about a minute at ~4.3 GiB guest memory
  (avail ~2 GB). Without it the idle guest grows to 10 GB (a background task
  at ~5 min touches 3.5 GB that never comes back); with it the same event
  cost one 1 GiB deflate and was taken back a minute later.
- Job (xcodegen iOS framework of 150 generated Swift files built for the
  simulator, 40 hostless unit tests on an iPhone simulator, then 6 GiB of
  incompressible allocation): no slowdown measurable; the build and the
  simulator need nearly all 10 GiB, so the governor hands everything back in
  the first minute of the build and the job ends before the cooldown.
- Worst case, a 6 GiB incompressible burst into a squeezed guest (balloon
  5.75 GiB): written in 8.6 s instead of 1.1-2.3 s; the governor reacts on the
  first sample showing compression and the driver returns the 5.75 GiB in
  ~6 s (2 GiB rounds). A larger `BALLOON_MARGIN` buys headroom for bursts.
- Governor CPU: 0.13-0.32 s per job/15 min (0.02-0.06 % of a core) plus
  0.02-0.07 s for its SSH client; the guest side is one `vm_stat` process.
- Stats polling interval 1 s vs 5 s: no difference in deflate time (8 GiB:
  4.3-5.4 s vs 3.1-4.8 s).

Co-tenancy: a governed idle guest leaves ~4-5.5 GB more host memory to its
neighbours than an unballooned one, and a guest that has finished a burst gives the
memory back (memfd 10.0 -> 3.9 GB within two minutes, cooldown included)
instead of holding its high-water mark until QEMU exits. Two governed
guests side by side were not run here (one test VM at a time on a shared
host).

## Audio (macOS guests)

Without a sound device a Tahoe guest has no CoreAudio device at all
(`system_profiler SPAudioDataType` lists none), and playback fails rather
than hangs:

- macOS: `afplay` exits after 0.3 s with `AudioQueueStart failed (-66680)`
  ("Could not find default device"); `AVAudioEngine.start()` throws -10875
  (`IsFormatSampleRateAndChannelCountValid(outputHWFormat)`).
- iOS 26.4.1 simulator (hostless XCTest): `AVAudioSession` activates and
  reports a "Speaker" route at 48 kHz, but `AVAudioEngine`'s output format is
  0 ch / 0 Hz and `start()` throws -10851 at `kAUInitialize`;
  `AVAudioPlayer.play()` returns false, `currentTime` stays 0 and
  `audioPlayerDidFinishPlaying` never arrives (code that waits for it hangs
  until its own timeout); `AudioServicesPlaySystemSound` returns at once but
  its completion never fires ("Can't make UISound Renderer"). No CPU spin.

So a media app's playback tests need a device. Nobody listens, so QEMU's
`none` audiodev (discards output, paces it in real time) is enough;
`AUDIO=virtio|usb|none` in `launch-kvm.sh` adds one (default `virtio`).

### virtio-sound and AppleVirtIOSound

Tahoe (arm64) does ship a virtio sound driver: `AppleVirtIOSound` in
`AppleVirtIO.kext` (`IOVirtIOPrimaryMatch 0x00191af4`) plus the CoreAudio
plug-in `/System/Library/Audio/Plug-Ins/HAL/AppleVirtIOSound.driver`, which
loads on a registered `AppleVirtIOSound` and talks to it through
`AppleVirtIOSoundUserClient`. With stock QEMU `virtio-sound-pci` the driver
matches but stays `!registered`. From `AppleVirtIOSound::start`:

- The Apple vendor-data capability is optional.
  `readAndValidateAppleVendorSoundConfiguration` reads 5 bytes from the first
  Apple vendor capability; when bit 0 of byte 0 is set, byte 4 is published
  as `AVIOSoundDeviceRole`. Without the capability that property is just
  missing.
- It requires `streams > 0`, allocates jacks/streams/chmaps arrays, then
  always sends JACK_INFO, PCM_INFO and CHMAP_INFO (start 0, count = the
  config value, so 0 jacks and 0 chmaps by default) and gives up on any
  status but OK. QEMU answered JACK_INFO and CHMAP_INFO with NOT_SUPP even
  for zero items.

The fork answers an empty query with OK (commit "virtio-snd: answer empty
JACK_INFO and CHMAP_INFO queries"). With that the guest shows "Apple Virtual
Sound Device" (2 ch, 48 kHz, Built-in) as default output. With the default
`streams=2` it is also the default input, and CoreAudio starts the capture
stream together with every playback, so the launcher passes `streams=1`
(output only). A QEMU without the fix gives the same result as no device.

Even with that fix the device stayed `!registered` in some boots (8 of 186
that reached SSH in the measurement under "Tahoe early-boot stall", up to
one in eight in earlier runs; the next boot of the same disk was fine): the
sound control queue hit the ring layout bug described in "AppleVirtIO split
ring layout bug", so the JACK_INFO reply landed where the driver does not
look and `start()` waited for it forever. QEMU's `x-fix-overlapping-used`
(on for `vmapple`) fixes it: no boot without the device in 200, and `afplay`
of a system sound succeeded in all 200.

### usb-audio

`usb-audio` on the machine's own xHCI works with any QEMU: AppleUSBAudio and
`usbaudiod` bind and CoreAudio gets an output-only "Audio Output - Disabled"
(QEMU's alternate-setting string) at 48 kHz. Isochronous USB is expensive to
emulate, though (below).

### Behaviour with a device (simulator XCTest)

| | usb | virtio (`streams=1`) |
|---|---|---|
| `AVAudioEngine.start()` | 0.12 s | 0.01 s |
| 1 s tone, schedule to `.dataPlayedBack` | 1.28 s | 1.12 s |
| `AVAudioPlayer`, 1 s WAV, to `didFinishPlaying` | 1.07 s | 1.21 s |
| 20 s looped tone: rendered vs wall | 20.02 / 20.03 s | 20.01 / 20.04 s |

`AudioServicesPlaySystemSoundWithCompletion` returns in < 2 ms with either
device, but its completion arrived late (19-92 s) in these 6 GiB guests,
where the booted simulator was swapping. That was not investigated further.

Once a simulator has played anything, the guest keeps the output stream
running until the simulator shuts down: QEMU traces show one PCM_START at
the first test playback and the matching STOP at `simctl shutdown`, 7
minutes later (usb: the same, with short alternate-setting gaps). For CI
that means the playback cost below applies for the rest of the job, not
just while a test plays.

### Host cost

QEMU process CPU on the host, from `/proc/<pid>/task/*/stat`, as % of one
host core (6 GiB, 4 vCPUs, `GFX=none`, no simulator). "Playing" is a 30 s
`AVAudioEngine` tone from a macOS CLI with `audiomxd` stopped (see below).

| | idle | playing | main thread playing | main-thread wakeups/s playing |
|---|---|---|---|---|
| no device | 9-12 % | - | - | - |
| usb | 10-11 % | 36 % | 4.7 % | ~1250 |
| virtio, 2 streams | 9-14 % | 11.3 % | 1.4 % | ~245 |
| virtio, `streams=1` | 9 % | 9.8 % | 1.1 % | ~255 |

Idle cost does not change with a device. In the guest during playback, usb
costs kernel_task 13 % + `usbaudiod` 6 % + coreaudiod 2 % of a vCPU; virtio
costs coreaudiod 2-3 % and nothing visible in the kernel.

The `none` audiodev's timer (`timer-period`, default 10 ms) only runs while a
stream is active. `-trace audio_timer_*` shows `audio_timer_start` at
PCM_START (or when the USB alternate setting is selected) and
`audio_timer_stop` at the end, with no timer while idle, so no setting is
needed.

Recommendation: `AUDIO=virtio` (the launcher default, `streams=1`) on a QEMU
with the fork fix. It is the cheapest device that macOS accepts: +0.4-2 % of
a host core while streaming against +25 % for usb, with no idle cost. Use
`AUDIO=usb` only with a QEMU that cannot be updated, and `AUDIO=none` for
guests that never play audio.

### The audiomxd loop (no console user)

As soon as a macOS process starts playing (`afplay`, or `AVAudioEngine` from a
CLI), `audiomxd` (MediaExperience) tries to tell Bluetooth audio routing about
the session. Without a console user that fails ("UpdateAudioState failed to
start XPC: kUnexpectedErr (No user logged in)"); it reports "audioaccessoryd
died", re-syncs and fails again, in a tight loop. That is up to ~250,000 log
lines a minute, with `audiomxd` at ~85 %, `configd` at ~43 % (console-user lookups)
and `logd` at ~5-9 % of a vCPU. It continues after playback ends, until
`audiomxd` is killed; the respawned daemon stays quiet until the next
playback. Host QEMU CPU goes to 200-360 %. With no device it never happens,
because playback fails before a session starts.

Playback inside the iOS simulator does not trigger it: after the full XCTest
run (including 20 s of continuous playback) there was one such log line and
`audiomxd` was idle. Image layer 64 (`images/64-audiomxd-off.sh`, IMAGES.md)
turns the daemon off; the analysis follows.

**Mechanism** (26.4 dyld shared cache: MediaExperience,
AudioAccessoryServices, AudioSession; `/usr/libexec/audiomxd`). On macOS
`audiomxd` is the Smart Routing daemon (automatic switching of Bluetooth
headphones between devices):

1. `-[AVAudioSession(CatalystPrivate) initForMacOS]` calls
   `SessionCore::createSessionInServer` when the feature flag
   `BluetoothFeatures/SmartRoutingMacOS` is on (CoreAudio checks the same
   flag, `AMCP::Feature_Flags::allow_smart_routing_macos`), so macOS players
   get a session in `audiomxd` through `com.apple.audio.AudioSession`, a Mach
   service that launchd only publishes under the same flag.
2. When the session starts playing, `-[MXSessionManager
   requestForSharedOwnership:…]` → `-[MXAudioAccessoryServices
   requestForSharedRoute:…]` → `updateAppState:startIO:` →
   `-[BTAudioRoutingRequest updateAudioState:withState:]`. There is no opt-out:
   `+[BTAudioRoutingRequest isSupported]` returns YES unconditionally,
   `isEligibleForBTSmartRoutingConsideration` (default YES, settable only by
   the client) only decides "force hijack", and the only skip is a score of 0
   from a per-app allow list that comes from a MobileAsset or `/AppleInternal`.
3. `-[BTAudioRoutingRequest _ensureXPCStarted]`: in a daemon (`launchd` session
   type "System") it targets the console user's per-user
   `com.apple.BluetoothServices` agent, found with
   `SCDynamicStoreCopyConsoleUser` (the configd load). With no console user it
   calls `_handleServerDied` and returns "No user logged in", before any XPC.
4. `_handleServerDied` posts `AudioAccessorydDiedNotification`;
   `-[MXAudioAccessoryServices handleServerDeath]` invalidates the request,
   and `initializeAudioAccessoryConnection` makes a new one and sends the
   current state again ("UpdateAudioState … Stop apps {}"), which fails the
   same way. Nothing backs off, so the loop runs until the process dies.

`audiomxd`'s `main` exits at once ("audiomxd feature flag is disabled,
exiting") when `SmartRoutingMacOS` is off; on macOS it has no other job.

**Options measured** (8 GiB, 4 vCPUs, `GFX=none`, golden v11; one `afplay` of
a 5 s WAV plus a 5 s `AVAudioEngine` tone, then the guest watched; guest
figures are % of a vCPU averaged over the window, host figures % of one host
core for the QEMU process):

| | playback | `audiomxd` / `configd` / `logd` after playback | host QEMU after playback |
|---|---|---|---|
| stock | works | 80-83 / 41-42 / 4-5 %, 110,000-190,000 "No user logged in" lines/min | 362 % (idle before: 11 %) |
| `bluetoothd` frozen (SIGSTOP) | works | 83 / 42 / 5 % | - |
| `SmartRoutingMacOS` off | works | 0 / 0 / 0 %, but `audiomxd` relaunched every 5 s | - |
| `SmartRoutingMacOS` and `MoveMXRoutingToAudiomxdOnMac` off (layer 64) | works | 0 / 0 / 0.1 %, `audiomxd` never runs | 9-15 % (idle before: 9 %) |

- **Disabling Bluetooth** does nothing: the failure is the in-process
  console-user check, before any connection. `launchctl bootout
  system/com.apple.bluetoothd` is refused under SIP; `launchctl disable` of
  `com.apple.audiomxd` is accepted but dropped at the next boot (SIP-protected
  job, like XProtect's).
- **`SmartRoutingMacOS` alone** stops the loop, but `audiomxd` still publishes
  the routing services gated by `MediaExperience/MoveMXRoutingToAudiomxdOnMac`
  (`com.apple.airplay.agent.services`, `com.apple.coremedia.routingcontext.xpc`
  and others). `AirPlayXPCHelper` and `mediaremoted` each leave a message on
  one of them at boot (`lsmp -p 1`: msgcount 1 on those two ports; `lsmp -a`
  shows the senders), the daemon exits without receiving it, and launchd
  relaunches it every 5 s (`ThrottleInterval`) for as long as the guest runs:
  12 spawns a minute, ~36 ms each, plus a kernel "triggered unnest" log line
  per spawn. Turning that flag off too keeps routing in its pre-26 place; then
  nothing is queued and `audiomxd` is never started (0 runs in 20 minutes
  with playback and a simulator test, nor after a further reboot).
- **Auto-login** (a console session, `/etc/kcpassword` +
  `com.apple.loginwindow autoLoginUser`) would satisfy step 3, but was not
  tried: the guest account's password is set at step 05 from `GUEST_PASSWORD`
  and is not stored anywhere, and it would add a full GUI session
  (WindowServer, Dock, Finder; and without a GPU, WindowServer aborts every
  minute) to every guest.
- No preference turns the path off. The keys MediaExperience reads
  (`useStaticAllowList`, which loads per-app scores from `/AppleInternal`,
  `CanBeNowPlayingApps`, `assetsUpdateInterval`, `UsePerAppContextByDefault`
  and entitlement-enforcement switches) do not reach it, and
  AudioAccessoryServices has no gate for `BTAudioRoutingRequest`.
- Feature-flag overrides in `/Library/Preferences/FeatureFlags/Domain/<Domain>.plist`
  (`<Flag> = { Enabled = false }`) are honoured on a release build with SIP
  on. launchd evaluates `#IfFeatureFlagEnabled` in job plists at boot, so
  they take effect after a reboot.

With layer 64: `afplay` and `AVAudioEngine` play (rendered 4.981 s of 5 s,
same as stock); the iOS simulator XCTest (AVAudioEngine tone, AVAudioPlayer,
20 s sustained tone) passes as before (its `AudioServicesPlaySystemSound`
completion arrives late, as on stock images); the overrides survive guest
reboots. What is lost is Smart Routing itself and the routing services'
move into `audiomxd`, neither of which a guest without Bluetooth or a user
session uses. Without the layer, a job that plays audio on the macOS side
should `sudo killall audiomxd` afterwards.

In some boots `AppleVirtIOSound` stayed `!registered` (no output device;
`afplay` failed with -66680) while the next boot of the same disk was fine.
That was the ring layout bug in the sound control queue; with the fork's
`x-fix-overlapping-used` it no longer happens (see "virtio-sound and
AppleVirtIOSound" above).

## Disk cache

Guest disks are throwaway clones or promoted only after a clean shutdown, so
`launch-kvm.sh` defaults to `cache=unsafe` (`DISK_CACHE`). Measured in the
guest: 1 GiB write+fsync 194 → 325 MiB/s; small fsync'd files unchanged
(macOS `fsync` is not `F_FULLFSYNC`).

## Guest images and limits

The full build recipe for the images (restore, account, every layer) is in
[IMAGES.md](IMAGES.md); this section records the limits found on the way.

- Command Line Tools install over slirp with `softwareupdate`, no Apple ID
  (Xcode 14.3 CLT on Ventura in ~3 min; Xcode 26.6 CLT on Tahoe in ~3 min).
- Full Xcode needs a user-supplied `.xip`. `xip --expand` in the guest is very
  slow: latency-bound at ~180 file operations/s and <1 % CPU, with Spotlight
  and XProtect scanning alongside; its unpack directory is TCC-protected.
  `xcodebuild -downloadPlatform iOS` fails with "Unable to connect to
  simulator" until CoreSimulatorService has started (~30 s on first use).
  The iOS 26.4.1 runtime is an 8.46 GB MobileAsset from `updates.cdn-apple.com`;
  slirp delivers the host's full speed on wired Ethernet (~25 MB/s, about
  6 min) but ran at ~330 KiB/s on a Wi-Fi host, so bake it on a wired host.
- Spotlight indexing is off on the Data volume, but `mds` stays resident
  (~10 CPU-s per idle 10 min). XProtect's launchd jobs are SIP-protected:
  `launchctl disable` does not persist and `bootout` is refused ("Operation
  not permitted while System Integrity Protection is engaged"). Its everyday
  cost is small (~2 CPU-s per idle 10 min); occasional remediator scans are
  heavier. Disabling it needs SIP off (recoveryOS).
- Software update checks cannot be turned off from inside a 26.4 image:
  `softwareupdate --schedule off` is a no-op and
  `/Library/Preferences/com.apple.SoftwareUpdate` keys are ignored. That needs
  a configuration profile (MDM) or SIP changes. softwareupdated,
  mobileassetd and asset downloads start every boot.
- **No in-place macOS update** (tried 2026-12, 26.4 → 26.6.x): `softwareupdate
  -i` (with `--user`/`--stdinpass`) asks for authorization and never gets it:
  it waits in `SUOSUAuthenticationManager` while `coreauthd`, which it needs,
  hangs at start-up in these guests. The way to a newer macOS is a fresh
  restore image (step 00) and the whole layer chain again; see IMAGES.md,
  "Second chain". Xcode 27 needs macOS 26.6, which is what forced it.
- A second NIC on a tap needs a network service in the guest
  (`networksetup -createnetworkservice LAN en1; -setdhcp LAN`) baked into the
  image; with a stable MAC per slot it keeps the same DHCP lease. The default
  route stays on the user-mode NIC (management path).

## Ephemeral CI runners

Both orchestrators run N slots; each slot loops: register a one-job runner,
boot a fresh clone with `vm-job.sh`, run the runner, discard the guest.
Credentials travel over SSH stdin, never on a command line. Both trap
INT/TERM and signal their process group, so stopping them shuts every guest
down. `vm-job.sh` runs the job SSH session in the background with `<&0` and
`wait`, because bash defers traps until a foreground command returns.

- **GitHub Actions** (`gha-ephemeral-runner.sh`): `POST
  /{repos/O/R|orgs/O}/actions/runners/generate-jitconfig`; the image contains
  `actions-runner` (osx-arm64).
- **Forgejo Actions** (`forgejo-ephemeral-runner.sh`): forgejo-runner has no
  macOS release, so cross-compile it (`GOOS=darwin GOARCH=arm64
  CGO_ENABLED=0 go build -trimpath …`). Node (darwin-arm64) in the image is
  needed for JavaScript actions such as `actions/checkout` in host mode.
  - API mode (Forgejo ≥ 15): `POST /api/v1/{admin|orgs/O|repos/O/R|user}/actions/runners`
    with `{name, description, ephemeral: true}` returns `{id, uuid, token}`;
    the guest runs `forgejo-runner one-job --wait --url … --uuid …
    --token-url file://…`. Leftover registrations are deleted afterwards.
  - Registration-token mode: the guest runs `forgejo-runner register
    --ephemeral` with the instance/org/repo registration token, then
    `one-job --wait`. It prints the resulting `.runner` (base64) on stdout,
    and the slot keeps it in `RUNNER_STATE_DIR` (default
    `~/.local/state/vmapple-runner`, mode 700) until the runner fetches a
    job. A guest that idles out hands it to the next guest, which writes it
    back to `~/.runner` instead of registering. This mode cannot delete a
    registration, and before this every idle timeout left an offline
    ephemeral runner in Forgejo: Forgejo deletes an ephemeral runner only
    once a task assigned to it is done (at the task's end, or by the
    `cleanup_actions` cron), never an unused one. Forgejo's
    `cron.cleanup_offline_runners` is no substitute: it deletes every
    offline runner in scope, persistent ones included. A credential is
    dropped when its guest saw a job start, when the runner exits with
    anything but the idle stop (for example a rejected credential at
    `Declare`), or when the labels or URL change.
- **On demand** (`ON_DEMAND=1`, `forgejo-demand.py`): before each guest the
  slot asks `GET /api/v1/{scope}/actions/runners/jobs` (Forgejo lists the
  scope's waiting and running jobs; `null` when there are none) and keeps
  the waiting ones. Under a lock shared by the slots, each slot's state
  (idle, or guest, with its job-started file) is in
  `RUNNER_STATE_DIR/demand-slot-<n>.json`. Guests not yet running a job cover
  one waiting job each (the runner takes whichever job Forgejo hands it); the
  remaining jobs go, most constrained first, to the idle slot with the
  fewest labels that can take them (job `runs_on` ⊆ slot label names, as
  Forgejo matches). A slot boots only when it is given a job. If the list
  cannot be fetched no guest boots. `IDLE_TIMEOUT` still ends a guest whose
  job was cancelled or went elsewhere.
- **Idle and job limits** (`vm-job.sh` `JOB_START_PATTERN`,
  `IDLE_TIMEOUT`, `STOP_COMMAND`): the slot runs the runner's output
  through `vm-job.sh`, which takes the runner's
  `single task poller successfully fetched one task` line as the start of
  the job. Until then `IDLE_TIMEOUT` (900 s) applies; from then on the job
  limit. Either is enforced by running `pkill -TERM -f 'forgejo-runner
  one-job'` in the guest: SIGTERM cancels the job context, so the runner
  reports a cancelled job with its log (or ends an idle wait), and the
  session is killed `STOP_GRACE` (60 s) later if it has not ended. Exit
  status 123 marks an idle stop, 124 a job stopped at its limit. A job is
  limited to `JOB_TIMEOUT` (1800 s) unless it sets `timeout-minutes`: the
  guest runs the runner at log level debug (job logs stay at info) and an
  awk filter on its stderr drops every debug line except act's
  `Job.TimeoutMinutes: <v>` (at debug level the runner also copies each
  job's output to its stdout, which is discarded through a process
  substitution: with a pipe, zsh's MULTIOS would still feed the redirected
  stdout into it),
  which it turns into `vm-job: job-timeout=<s>` for `vm-job.sh`: a number
  is honoured (×60 plus `JOB_TIMEOUT_GRACE`, 300 s, because act cancels the
  job itself at that point and the runner must still report it), an
  expression (which act evaluates itself) gets `JOB_MAX_TIMEOUT`
  (10800 s), the instance's default task limit. forgejo-runner has no
  setting for a default job timeout: `runner.timeout` is a hard cap that a
  job's `timeout-minutes` cannot raise. Until 2026-10 `JOB_TIMEOUT`
  (10800 s) counted from boot, idle wait included: about half of all guests
  ended idle at 3 h, and a job picked up late in a guest's life got only
  what was left.
  - A Forgejo on the VM host itself is reachable from guests at
    `http://10.0.2.2:<port>` (slirp); set its `ROOT_URL` accordingly.
- **Slots and labels**: `VM_SLOTS` slots per host (at most two, the licence
  limit; `vm-run.sh start` waits for a free macOS instance). Forgejo labels
  default to `macos-26-arm64:host,macos:host` (`RUNNER_LABELS`); GitHub to
  `macOS,ARM64,vmapple`.
- **GPU slots** (Forgejo orchestrator): the slot numbers in `GPU_SLOTS` boot
  with `GFX=reims` from `GPU_GOLDEN` (an image with layer 65), optionally
  with their own `GPU_QEMU_BIN` and `GPU_VK_DRIVER_FILES`, and add
  `GPU_LABELS` (default `macos-26-arm64-gpu:host`). The other slots keep the
  profile's settings, typically `GFX=none`.
- **Simulator readiness**: before registering (or starting `one-job`), the
  guest waits until `xcrun simctl list devices available` lists devices.
  The first `xcodebuild` after boot otherwise failed with "Unable to find a
  device matching the provided destination specifier" in about 1 job in 6.
- **DNS**: after a network outage mDNSResponder can cache a negative answer
  for the forge for up to an hour. A guest-side watchdog checks every 30 s
  and flushes the cache when the system resolver has no address but a
  direct query does (log: `/tmp/dns-watchdog.log` in the guest).
- **Logs**: each job's serial console, launcher, Reims failure log
  (`reims-fail.log`, capped at 64 MiB; the draw log is off unless
  `REIMS_VGPU_DRAW_LOG_PATH` is set), balloon governor log and `env.txt` are
  moved to `artifacts/job-logs/<job>/` when the guest is discarded.
- `vm-job.sh` and the orchestrators use `set -uo pipefail` without `-e` on
  purpose: they must capture a failing job's status and still shut the guest
  down and clean up.
- A service restart or host reboot keeps the slot's unused registration
  (registration-token mode) in `RUNNER_STATE_DIR` for the next guest; in
  API mode the orchestrator deletes leftover registrations. A credential
  only leaks when it is dropped while still unused (a transient error at
  `Declare`, changed labels); an admin can remove such runners.
- systemd units (`systemd/`): run the script via `/usr/bin/bash`, because
  Fedora's SELinux refuses to exec `user_home_t` scripts from a service
  (203/EXEC). `vm-job.sh` ignores further INT/TERM once cleanup starts, so a
  stop (every process gets SIGTERM, then the orchestrator signals its group
  again) still discards each guest and clone. `runner-service.sh` removes
  orphaned run directories at start. `LogFilterPatterns` drops one-job's
  2-second poll lines.

## Linux restore experiment (unfinished)

AVPBooter's virtual DFU device can be bridged to Linux `vhci-hcd` over USB/IP
(`scripts/vmapple-usbip.py`) and identified by libirecovery as
`VirtualMac2,1`; real DFU transfers and a complete iBSS upload were reached,
but the path never produced a bootable guest. Provision on macOS instead.
