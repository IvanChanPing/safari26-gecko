# Safari26 GeckoView baseline

Builds selected native changes against Mozilla GeckoView 162.0 source for **arm64-v8a only** on the
free standard `ubuntu-24.04` runner in a **public** repository. It does not build
Safari26, Fenix, Focus or an x86 engine. This measures a resource-constrained
native build; its configuration is not Mozilla's official release configuration.

The stock-first candidate starts with Mozilla's complete `162.0.20261204170453`
AAR. `Stock ARM64 overlay` repacks only caret CSS, extension-reported branding and
ordinary connection defaults, retains stock Java/PDF/locales/permissions and ARM64
native bytes, and publishes a distinct Maven coordinate with the stock dependency
graph. Every candidate runs `tools/aar-parity.py STOCK.aar CANDIDATE.aar`.
No shipping Safari26 APK or app main branch is changed by these workflows.

For native integration, manually dispatch `Stock ARM64 overlay` with the completed
`native_run` and its exact `native_artifact` name. The tool accepts only the current
selected-source identity and a complete checksum inventory, selects the unclassified
snapshot through Maven metadata, and replaces exactly the ARM64 library set.
Stock Java/resources remain the baseline. The two compiled privacy mirrors get
matching reversible defaults. No native donor or missing artifact falls back to
stock silently. The resulting integrated AAR must pass the same parity check and
the app's separate ARM64 A/B workflow before a switch can be considered.

Native donor boolean compilation flags are compared with stock before resource
replacement. Only official-build/branding identity differences are accepted;
reporting support and Android's optional add-on-signing policy match stock.
Collection/upload default off through ordinary reversible preferences, while the
native diagnostic code remains available. API-key strings are excluded from this
compatibility receipt. A stock JS file cannot conceal a compiled-out capability.

Source: hg `9fa68de01c402c443a7c85fd9b4d5f6ca3405a07`, mapped by Mozilla Lando to
Git `28eab01ab96ba4885f9f693a946bf027b7d15658` in `mozilla-firefox/firefox`.
The mapping and exact checkout are checked before compilation.

## Dispatch

The publishing owner creates a **public** repository, adds these files to its
default branch and opens **Actions → GeckoView baseline → Run workflow**.
There is **only `workflow_dispatch`**; pushes never start a build. No secrets,
paid runner or organization are required. Repository Actions policies must allow
the official checkout/upload/download actions. Do not start a second attempt.

Preflight requires 12 GiB total and 8 GiB available RAM, cleans unused runner
tools, prints `df` before/after, bootstraps the
pinned native Android build, configures arm64, checks toolchains and discovers
the GeckoView Maven publication task. It uploads its first checkpoint before
any long compilation. Twelve sequential jobs then continue the same tree.
Each compile job stops work at 270 minutes **from setup start**, reserving up to 85
minutes for packing and transfer; GitHub's 360-minute limit is the outer bound.
The workflow fails if its final slot still needs compilation.

## Outputs and recovery

`geckoview-arm64-a<attempt>` contains the **whole Maven repository**, SHA256SUMS,
source/configuration provenance and the AAR. Use its POM/module metadata when
substituting it into Safari26; do not install the AAR as a bare file dependency.
This baseline does not provide the later Safari fingerprinting patches.

Checkpoints retain source (including shallow Git metadata), objdir, Mozilla
toolchains, Cargo/Rust state and Gradle caches at identical absolute paths.
They are tar/zstd archives split into 1 GiB files, grouped into at most four
8 GiB artifacts. Each producer also uploads hashes and a manifest. All parts
are checked before extraction. Checkpoints use retained artifacts, not cache:
cache allowance and eviction cannot preserve this tree reliably. Separately,
Mozilla's sccache action supplies pinned sccache0.16.0 and GitHub Actions backend
credentials for C++ and Rust compiler results. `SCCACHE_GHA_VERSION` is stable
across source edits; compiler/source/options hashes control reuse. Cache misses
or eviction do not remove checkpoints. The action reports actual hit/miss stats;
no timing or hit-rate improvement is asserted before remote evidence.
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

The original `gecko-patches/0002` remains as evidence and is not applied. The
driver selects unchanged screen correction `gecko-patches/0001`, then ordered
`native-patches/*.patch`. These retain canvas/WebGL, regional-locale, Alt-Svc and
external-protocol privacy changes, with reversible chrome-resource restrictions.
No Java, manifest, DRM, auth, PDF, OCSP or network-monitoring removal is selected.
The selected patch digest is part of checkpoint identity. Cross-language LTO,
Mozilla's exact-revision PGO profile and16 GiB swap per compile slot remain.
Fingerprint packages B–E require their own completed implementation and acceptance;
their presence is not claimed by the current selected-native patch set.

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
