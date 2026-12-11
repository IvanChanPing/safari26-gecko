# Safari26 GeckoView baseline

Builds pinned Mozilla GeckoView 162.0 source with Safari26 patches for a selected
**arm64-v8a, armeabi-v7a or x86_64** ABI on the
free standard `ubuntu-24.04` runner in a **public** repository. It does not build
Safari26, Fenix or Focus. This measures a resource-constrained
native build; its configuration is not Mozilla's official release configuration.

Source: hg `9fa68de01c402c443a7c85fd9b4d5f6ca3405a07`, mapped by Mozilla Lando to
Git `28eab01ab96ba4885f9f693a946bf027b7d15658` in `mozilla-firefox/firefox`.
The mapping and exact checkout are checked before compilation.

## Dispatch

The publishing owner creates a **public** repository, adds these files to its
default branch and opens **Actions → GeckoView baseline → Run workflow**.
There is **only `workflow_dispatch`**; pushes never start a build. No secrets,
paid runner or organization are required. Repository Actions policies must allow
the official checkout/upload/download actions. Choose one ABI per dispatch;
concurrency is isolated per ABI and source commit. A corrected generation can
start while an earlier generation finishes and retains its checkpoints. Do not
duplicate an active attempt for the same ABI and commit.

Preflight requires 12 GiB total and 8 GiB available RAM, cleans unused runner
tools, prints `df` before/after, bootstraps the
pinned native Android build, configures arm64, checks toolchains and discovers
the GeckoView Maven publication task. It uploads its first checkpoint before
any long compilation. Twelve sequential jobs then continue the same tree.
Each compile job stops work at 270 minutes **from setup start**, reserving up to 85
minutes for packing and transfer; GitHub's 360-minute limit is the outer bound.
The workflow fails if its final slot still needs compilation.

## Outputs and recovery

`geckoview-<abi>-a<attempt>` contains the **whole Maven repository**, SHA256SUMS,
source/configuration provenance and the AAR. Use its POM/module metadata when
substituting it into Safari26; do not install the AAR as a bare file dependency.
The ordered patch set and its digest are recorded in provenance.

The parity branch restores stock capabilities removed by 0002. Patch 0003
retains privacy defaults through reversible EME, integrated-authentication and
location prefs while restoring explicit Java API operations. Patch 0004 restores
the upstream PDF viewer's document URL and bundled resource handling. Patch 0005
restores legacy OCSP/network helpers with a reversible Android network-ID policy.
Patch 0006 keeps chrome-resource anti-fingerprinting enabled by default while
`privacy.safari26.restrict-chrome-resources=false` restores upstream accessibility
checks, including branding and locale resources. Patch 0007 retains stock opt-in
defaults for privileged browser tooling and Rust login-storage migration while
keeping both implementations and user preference overrides. Native configure
clears the build-time signing requirement so GeckoView's existing signature
preference can control add-on installation.

Packaging uses Mozilla's `mach package-multi-locale` with all 98 Android locales
plus en-US, from unified localization revision
`4e2b4346c9a73901a291c3ed1b9b85172e7d0f17`. The checkout is retained and verified
before every compile slot. Publication preserves `MOZ_CHROME_MULTILOCALE` to
avoid regenerating an en-US-only omni. A shared `MOZ_BUILD_DATE` identifies this
source family; Actions records actual execution times. ARM64 retains its matching
PGO profile; other ABIs use cross-language LTO without that ARM64-specific profile.
Per-ABI publications still require cross-architecture comparison and a canonical
fat-AAR assembly before replacing the stock multi-architecture dependency.

Select dispatch kind **fat** after the three native runs complete, specifying
their run IDs and artifact producer attempts. This reuses the exact ARM64
preflight checkpoint and copies it into a distinct retained fat generation.
The original configuration/progress and native objdir remain preserved; only
`obj-fat` is used for the no-compile build. Maven metadata selects one concrete
snapshot per ABI even if a repository contains historical snapshots. Full input
checksums, common source/patch/l10n/build-ID family and per-ABI profile identities
must match. Mozilla's `fat_aar` tier performs the compatibility check and assembly;
its automatic stock-artifact download is replaced by three explicit local inputs.
The same thirteen-slot checkpoint chain retains fat inputs and generated work.

An optional Actions secret `SAFARI26_GOOGLE_SAFE_BROWSING_API_KEY` configures the
canonical `--with-google-safebrowsing-api-keyfile` resource during fat packaging.
Without it, the artifact remains unsuitable for switching because its default
Safe Browsing credential is a placeholder. The keyfile lives outside checkpoints;
the client key is included in the distributed AppConstants resource as Gecko
expects. Receipts record presence/hash, never the value. Final publication checks
all native input hashes, all 99 locales and the configured resource value.

Checkpoints retain source (including shallow Git metadata), objdir, Mozilla
toolchains, Cargo/Rust state and Gradle caches at identical absolute paths.
They are tar/zstd archives split into 1 GiB files, grouped into at most four
8 GiB artifacts. Each producer also uploads hashes and a manifest. All parts
are checked before extraction. `actions/cache` is deliberately unused: its
default 10 GB allowance and eviction cannot preserve this tree reliably.
Checkpoints are immutable and kept **30 days**; output/metrics **90 days**,
subject to repository policy. There is no automatic checkpoint deletion.

Use **Re-run failed jobs**, not Re-run all jobs: the producer attempt is carried
explicitly in job outputs. The consumer restores that exact checkpoint.
If the final build slot exhausted its budget, all twelve slots were used; its
checkpoint remains available for an explicitly reviewed extension of the chain.
No missing/invalid snapshot silently falls back to a clean build.

## Measurements and capacity boundaries

Each job publishes JSON and bounded logs even on failure. JSON includes stage
wall times, sampled host RAM/swap/cgroup peaks, minimum disk free, objdir/tree
sizes, checkpoint part sizes and GitHub-reported upload sizes/digests. Sampling
is every five seconds; these are sampled peaks, not a proof of instantaneous
maxima. Compiler output is drained continuously into two rotating 8 MiB files;
only a 32 KiB tail per command enters Actions logs. Job summaries are bounded.

Cleanup capacity is **measured, not promised**. Preflight requires Mozilla's
30 GB free baseline and additional full-tree snapshot headroom. During work a
capacity guard stops if space approaches the current uncompressed tree size
plus 3 GiB; this preserves room to checkpoint. Disk exhaustion cannot be solved
by moving the same tree to another identical runner. Two compiler workers,
disabled debug symbols and a 2 GiB Gradle heap reduce memory pressure; a
single compiler/linker process can still exhaust 16 GB. Existing swap is
measured; each compile slot provisions 16 GiB swap outside the checkpoint tree.
Runner loss, manual cancellation, service failures, slow transfer, disk growth,
OOM and a single translation/link unit longer than the build window remain
failure modes. A previously completed checkpoint survives a later job failure.

GitHub documents free standard-runner use in public repositories, but its
current billing pages also list shared artifact allowances. A successful tiny
upload does not establish a large allowance. Preflight therefore uploads the
**actual full prepared tree** before compilation; any storage-policy rejection
stops there. No paid storage setting is changed. See the accompanying answer
for official quotes, sources and this boundary.

## Future patches

`patches/` intentionally exists and is **empty** in this attempt (Git does not
track empty directories, so create it after checkout; preflight does so).
Preflight rejects every file in it. Future attempts can add ordered numbered
patches after a separate review, with patch digests included in checkpoint
identity. Since 2026-12-10 the workflow applies `gecko-patches/*.patch` (in name order) right after the clean-source check; their digest is part of the checkpoint identity. 0001: Strongest's spoofed screen size includes the dynamic toolbar, so screen.height is never smaller than innerHeight. Optimisation (2026-12-10): like Mozilla's shippable builds, cross-language thin LTO + PGO using Mozilla's own profile for this revision (tools/ci.py PGO_URL/PGO_SHA256); each compile slot adds 16 GiB swap beside the tree for the LTO link. 0002 (2026-12-10): privacy hardening ported from Tor Browser/Mullvad Base Browser and IronFox (list and sources in the patch header). tools/ci.py clears the runner's ANDROID_* variables, which point at the SDK that cleanup deletes (run 48621717109 build01 re-unzipped the NDK on resume and failed).

## Local checks

Cross-language LTO and PGO remain enabled. Rust is pinned to **1.95.0**, the
`linux64-rust-android-1.95` toolchain (alias `linux64-rust-android`) in
[Mozilla's exact-revision toolchain definition](https://github.com/mozilla-firefox/firefox/blob/28eab01ab96ba4885f9f693a946bf027b7d15658/taskcluster/kinds/toolchain/rust.yml).
[Rust 1.95 release notes](https://github.com/rust-lang/rust/blob/1.95.0/RELEASES.md)
record the update to LLVM 22. Mozilla bootstrap otherwise installs floating
`stable`; run 48627493086 reached Rust 1.100.1/LLVM 23 and failed linking against
clang/LLVM 22. After bootstrap, both preflight and resumed jobs install the pin
with Android std and rustfmt, then select it through `RUSTUP_TOOLCHAIN`.
Before configure/compile, `rustc -vV` and the retained Mozilla
`state/clang/bin/clang --version` must report equal LLVM majors and the expected
Rust release. Missing tools or unparseable versions fail immediately; raw
versions are retained in `lto-toolchains.json` in the measurements artifact.
The guard runs version commands only, with a 30-second timeout per command.

`python3 -m pytest tests` runs the full local suite, including toolchain pinning
and early rejection of incompatible LLVM versions.

`PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v` checks the
checkpoint identity, hash rejection, source/configuration contract and chain.
It does not invoke mach, Gradle, a compiler or GitHub. All actual builds happen
only after the publishing owner dispatches the workflow.
