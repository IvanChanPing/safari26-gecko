#!/usr/bin/env python3
"""Purpose: bounded native-build stages with retained Actions checkpoints.

Invocation: .github/workflows/geckoview.yml; no local build invocation permitted.
Contract: native tools own compilation and incremental state; this module owns
deadlines, measurements, integrity metadata and phase receipts. Only successful
commands advance phases. Published checkpoints are never overwritten/deleted.
Verification: tests exercise metadata and chain invariants without building.
"""

import collections
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile

import fat


HG = "9fa68de01c402c443a7c85fd9b4d5f6ca3405a07"
GIT = "28eab01ab96ba4885f9f693a946bf027b7d15658"
TREE = "2495f811483ce8b540cf5bdda1f170dfc8b12530"
# taskcluster/kinds/toolchain/rust.yml at GIT: linux64-rust-android-1.95.
# Rust 1.95.0 uses LLVM 22, matching this revision's bootstrapped clang.
RUST_VERSION = "1.95.0"
# Purpose: restore all stock Android architectures without mixing native code.
# Invocation: workflow_dispatch ABI; contract: configure and Rust triples are
# paired, ARM64 alone uses its matching PGO profile. Verification: ABI unit cases.
ABI_TARGETS = {
    "arm64-v8a": ("aarch64-linux-android", "aarch64-linux-android"),
    # rust.configure prefers Thumb2 + NEON for Gecko's Android ARMv7 settings.
    "armeabi-v7a": ("arm-linux-androideabi", "thumbv7neon-linux-androideabi"),
    "x86_64": ("x86_64-linux-android", "x86_64-linux-android"),
}
ABI = os.environ.get("GV_ABI", "arm64-v8a")
if ABI not in ABI_TARGETS:
    raise ValueError("Unsupported GV_ABI: " + ABI)
KIND = os.environ.get("GV_KIND", "native")
if KIND not in ("native", "fat"):
    raise ValueError("Unsupported GV_KIND: " + KIND)
L10N_GIT = "4e2b4346c9a73901a291c3ed1b9b85172e7d0f17"
# A shared source-family identifier makes independently built AARs comparable;
# actual execution times remain in Actions receipts. Mozilla write_buildid reads
# this exact 14-digit environment value before its first Android build.
BUILD_DATE = "20261211162500"
ROOT = Path(os.environ.get("GV_ROOT", "/home/runner/gv"))
WORK = Path(os.environ.get("GITHUB_WORKSPACE", Path(__file__).resolve().parents[1]))
TEMP = Path(os.environ.get("RUNNER_TEMP", WORK / ".validation"))
REPORT = TEMP / "gv-report"
GIB = 1024**3
# Admission floors, not peak predictions: reject a reduced runner and reserve
# Mozilla's recommended 8 GB plus unit headroom as available physical memory.
MIN_TOTAL_RAM = 12 * GIB
MIN_AVAILABLE_RAM = 8 * GIB
# Mozilla's PGO profile for this exact revision (generate-profile-android-aarch64-shippable/opt, expires 2027-12-04).
RUNNER_ANDROID_VARS = ("ANDROID_HOME", "ANDROID_NDK", "ANDROID_NDK_HOME", "ANDROID_NDK_LATEST_HOME",
                       "ANDROID_NDK_ROOT", "ANDROID_SDK_ROOT")
PGO_URL = "https://firefox-ci-tc.services.mozilla.com/api/queue/v1/task/cnniTMCQStqQwraKgG5Ghw/artifacts/public/build/profdata.tar.xz"
PGO_SHA256 = "3b738c578201b3fcced8ef16f222b43b5d92dc5a80269d022ef47ba749c599ca"
SWAP_GIB = 16   # extra swap for the cross-language LTO link of libxul on a 16 GB runner
PUBLICATION = "geckoview:publishDebugPublicationToMavenRepository"


def digest(path):
    """Purpose: streamed file identity; Invocation: snapshot/output and tests.
    Contract: hash full bytes, with bounded memory. Verification: integrity tests.
    """
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def save(path, data):
    """Purpose: atomic local receipt; Invocation: all stage metadata writers.
    Contract: fsync data and directory before return; remote upload is the durable
    cross-runner receipt. Verification: test writes/readbacks, not power-loss tests.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    candidate = path.with_suffix(path.suffix + ".tmp")
    with candidate.open("w") as stream:
        json.dump(data, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    candidate.replace(path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def load_metrics():
    path = REPORT / "metrics.json"
    return json.loads(path.read_text()) if path.exists() else {"stages": [], "uploads": []}


def size(path):
    """Purpose: actual apparent bytes, including hidden files and hardlinks once.
    Invocation: admission/checkpoint/metrics. Contract: GNU du, no estimates.
    Verification: real snapshot fixture and runner measurements.
    """
    if not Path(path).exists():
        return 0
    return int(subprocess.check_output(["du", "-sb", str(path)], text=True).split()[0])


def sample():
    """Purpose: host and cgroup resource observation, sampled every five seconds.
    Invocation: measured command loop. Contract: host usage includes other runner
    processes; missing cgroup files are explicitly absent. Verification: Linux reads.
    """
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        mem[key] = int(value.strip().split()[0]) * 1024
    result = {
        "disk_free_bytes": shutil.disk_usage(ROOT.parent).free,
        "disk_used_bytes": shutil.disk_usage(ROOT.parent).used,
        "disk_total_bytes": shutil.disk_usage(ROOT.parent).total,
        "host_ram_total_bytes": mem["MemTotal"],
        "host_ram_available_bytes": mem["MemAvailable"],
        "host_ram_used_bytes": mem["MemTotal"] - mem["MemAvailable"],
        "swap_used_bytes": mem["SwapTotal"] - mem["SwapFree"],
    }
    for name in ("memory.current", "memory.peak", "memory.swap.current"):
        path = Path("/sys/fs/cgroup") / name
        if path.exists():
            value = path.read_text().strip()
            if value.isdigit():
                result["cgroup_" + name.replace(".", "_")] = int(value)
    return result


def run(name, args, seconds, cwd=None, guard=False):
    """Purpose: execute one canonical stage with measurement and an internal stop.
    Invocation: prepare/continue/checkpoint/restore. Contract: drain all output;
    retain two rotating 8 MiB logs plus a 32 KiB tail; on budget/capacity signal
    the whole process group INT, then TERM/KILL if necessary. Only an observed
    deadline is resumable; ordinary errors stay errors. Verification: local
    lifecycle tests use Python subprocesses, never a build or compiler.
    """
    REPORT.mkdir(parents=True, exist_ok=True)
    begin = time.time()
    metrics = load_metrics()
    row = {"name": name, "start_epoch": begin, "command": args, "samples": 0}
    metrics["stages"].append(row)
    save(REPORT / "metrics.json", metrics)
    proc = subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)
    tail = collections.deque(maxlen=8)
    log_bytes = [0]

    def drain():
        index, count = 0, 0
        stream = (REPORT / f"{name}.{index}.log").open("wb")
        try:
            while chunk := proc.stdout.read(4096):
                tail.append(chunk)
                log_bytes[0] += len(chunk)
                if count + len(chunk) > 8 * 1024**2:
                    stream.close()
                    index = 1 - index
                    stream = (REPORT / f"{name}.{index}.log").open("wb")
                    count = 0
                stream.write(chunk)
                stream.flush()
                count += len(chunk)
        finally:
            stream.close()
            proc.stdout.close()

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    stopped = None
    stopped_at = None
    next_capacity = 0
    while True:
        now = time.time()
        values = sample()
        row["samples"] += 1
        row["minimum_disk_free_bytes"] = min(row.get("minimum_disk_free_bytes", values["disk_free_bytes"]), values["disk_free_bytes"])
        for key, value in values.items():
            if key != "disk_free_bytes":
                row["peak_" + key] = max(row.get("peak_" + key, 0), value)
        if guard and now >= next_capacity:
            row["tree_bytes_at_capacity_check"] = size(ROOT)
            next_capacity = now + 60
            if values["disk_free_bytes"] < row["tree_bytes_at_capacity_check"] + 3 * GIB:
                stopped = "capacity"
        if not stopped and now - begin >= seconds:
            stopped = "budget"
        if stopped and stopped_at is None:
            stopped_at = now
            os.killpg(proc.pid, signal.SIGINT)
        elif stopped_at and now - stopped_at > 180:
            os.killpg(proc.pid, signal.SIGKILL)
        elif stopped_at and now - stopped_at > 120:
            os.killpg(proc.pid, signal.SIGTERM)
        row["elapsed_seconds"] = now - begin
        save(REPORT / "metrics.json", metrics)
        try:
            rc = proc.wait(timeout=5)
            break
        except subprocess.TimeoutExpired:
            # Sampling interval, not an idle wait: each pass records live resources.
            continue
    reader.join(timeout=10)
    if reader.is_alive():
        raise RuntimeError("Output pipe remains open after child exit")
    row.update(exit_code=rc, stop_reason=stopped, elapsed_seconds=time.time() - begin,
               total_log_bytes=log_bytes[0])
    save(REPORT / "metrics.json", metrics)
    print(f"{name}: exit={rc}, stop={stopped}, seconds={row['elapsed_seconds']:.1f}", flush=True)
    print(b"".join(tail).decode(errors="replace"), flush=True)
    return rc, stopped


def checked(name, args, seconds, cwd=None):
    rc, stop = run(name, args, seconds, cwd)
    if rc or stop:
        raise RuntimeError(f"{name} failed: exit={rc}, stop={stop}")


def output(**values):
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
        for key, value in values.items():
            stream.write(f"{key}={value}\n")


def native_family():
    """Purpose: compare immutable native inputs across ABI-specific CI drivers.
    Invocation: native/fat admission. Contract: same source, config, localization,
    patches and build identifier; per-ABI profile validated separately.
    Verification: mixed-family fixtures reject before native seed restore.
    """
    return {"hg": HG, "git": GIT, "tree": TREE, "l10n_git": L10N_GIT,
            "build_date": BUILD_DATE, "mozconfig_sha256": digest(WORK / "mozconfig"),
            "patches_sha256": hashlib.sha256(b"".join(p.read_bytes() for p in patch_files())).hexdigest()}


def configuration_file():
    """Purpose: select the reviewed configuration owner for this checkpoint kind.
    Invocation: identity/prepare/verify. Contract: native config remains separate
    from no-compile fat config. Verification: mode identity fixture checks.
    """
    return WORK / ("mozconfig-fat-aar" if KIND == "fat" else "mozconfig")


def identity():
    """Purpose: bind retained work to one ABI/source/configuration generation.
    Invocation: checkpoint, resume and publication. Contract: include localization
    revision, common build ID and ABI-specific profile identity; never reuse an
    incompatible checkpoint. Verification: manifest and per-ABI unit cases.
    """
    value = {"schema": 1, "hg": HG, "git": GIT, "tree": TREE,
            "abi": ABI, "root": str(ROOT), "l10n_git": L10N_GIT,
            "build_date": BUILD_DATE,
            "mozconfig_sha256": digest(configuration_file()),
            "driver_sha256": digest(Path(__file__)),
            "workflow_sha256": digest(WORK / ".github/workflows/geckoview.yml"),
            "patches_sha256": hashlib.sha256(b"".join(p.read_bytes() for p in patch_files())).hexdigest(),
            "pgo_sha256": PGO_SHA256 if ABI == "arm64-v8a" else None}
    if KIND == "fat":
        value.update(kind="fat", abi="fat", pgo_sha256=None, native_inputs=fat.inputs(),
                     fat_driver_sha256=digest(WORK / "tools/fat.py"),
                     safe_browsing_key_configured=bool(os.environ.get("SAFARI26_SAFE_BROWSING_KEY", "").strip()),
                     safe_browsing_key_sha256=hashlib.sha256(
                         os.environ.get("SAFARI26_SAFE_BROWSING_KEY", "").strip().encode()).hexdigest())
    return value


def patch_files():
    """Safari26 engine patches (gecko-patches/*.patch, applied in name order after the clean-source check)."""
    return sorted((WORK / "gecko-patches").glob("*.patch"))


def verify_manifest(folder, expected=None):
    """Purpose: reject mixed, truncated or foreign checkpoint generations.
    Invocation: restore and tests. Contract: exact identity, contiguous parts,
    lengths and full SHA-256; no best-effort or cache-miss rebuild fallback.
    Verification: corruption, missing-part and identity-mismatch tests.
    """
    folder = Path(folder)
    manifest = json.loads((folder / "manifest.json").read_text())
    if manifest["identity"] != (expected or identity()):
        raise ValueError("Checkpoint input identity mismatch")
    parts = manifest["parts"]
    if not parts or len(parts) > 32:
        raise ValueError("Invalid checkpoint volume count")
    for index, item in enumerate(parts):
        if item["name"] != f"tree.tar.zst.{index:03d}":
            raise ValueError("Non-contiguous checkpoint volumes")
        path = folder / item["name"]
        if path.stat().st_size != item["bytes"] or digest(path) != item["sha256"]:
            raise ValueError("Checkpoint volume digest/length mismatch")
    return manifest


def initialize():
    """Purpose: capture job clock and cleanup delta before any long task.
    Invocation: first native workflow step. Contract: GitHub public Ubuntu VM only;
    deletion targets are unused preinstalled SDKs, never restored build state;
    require 12 GiB total and 8 GiB currently available physical RAM.
    Verification: before/after df plus byte counts in remote metrics.
    """
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("REPOSITORY_PRIVATE") != "false":
        raise RuntimeError("Only a standard GitHub runner in a public repo is admitted")
    if str(ROOT) != "/home/runner/gv":
        raise RuntimeError("Stable checkpoint path contract changed")
    REPORT.mkdir(parents=True, exist_ok=True)
    save(REPORT / "job.json", {"start_epoch": time.time(), "attempt": os.environ["GITHUB_RUN_ATTEMPT"],
                              "stage": os.environ["GV_STAGE"], "identity": identity()})
    before = shutil.disk_usage(ROOT.parent).free
    checked("cleanup", ["bash", "-euc", "df -B1; sudo rm -rf /usr/local/lib/android /usr/share/dotnet /usr/local/.ghcup /usr/share/swift /opt/hostedtoolcache/CodeQL; df -B1"], 600)
    metrics = load_metrics()
    after = shutil.disk_usage(ROOT.parent).free
    metrics.update(disk_before_cleanup_bytes=before, disk_after_cleanup_bytes=after,
                   cleanup_freed_bytes=after - before, initial_resources=sample())
    save(REPORT / "metrics.json", metrics)
    if after < 45 * GIB:
        raise RuntimeError("Cleanup left less than 45 GiB: source/toolchain/checkpoint admission failed")
    resources = metrics["initial_resources"]
    if resources["host_ram_total_bytes"] < MIN_TOTAL_RAM or resources["host_ram_available_bytes"] < MIN_AVAILABLE_RAM:
        raise RuntimeError("Runner fails physical RAM admission (12 GiB total, 8 GiB available)")


def environment():
    """Purpose: direct supported tool state paths into the retained tree.
    Invocation: before mach in each stage. Contract: HOME unchanged; bootstrap's
    ~/.gradle JDK registry is copied to GRADLE_USER_HOME after bootstrap. Native
    tools own their cache formats. ABI selects configure/Rust targets and only
    ARM64 enables its PGO profile. A common build ID spans the source family.
    Verification: ABI environment unit cases and remote configure receipts.
    """
    os.environ.update(MOZBUILD_STATE_PATH=str(ROOT / "state"),
                      MOZCONFIG=str(ROOT / "mozconfig"),
                      CARGO_HOME=str(ROOT / "cargo"), RUSTUP_HOME=str(ROOT / "rustup"),
                      GRADLE_USER_HOME=str(ROOT / "gradle"), XDG_CACHE_HOME=str(ROOT / "cache"),
                      CARGO_BUILD_JOBS="2", MACH_TELEMETRY_NO_SUBMIT="1",
                      MACH_NO_TERMINAL_FOOTER="1")
    os.environ.update(GV_TARGET=ABI_TARGETS[ABI][0],
                      GV_USE_PGO="1" if ABI == "arm64-v8a" else "0",
                      MOZ_BUILD_DATE=BUILD_DATE)
    if KIND == "fat":
        # Purpose: canonical Makefile fat_aar tier consumes explicit local ZIPs;
        # never permit its default Taskcluster lookup of unrelated stock engines.
        os.environ["MOZ_ANDROID_FAT_AAR_ARCHITECTURES"] = ",".join(fat.ABIS)
        for arch in fat.ABIS:
            name = "MOZ_ANDROID_FAT_AAR_" + arch.upper().replace("-", "_")
            os.environ[name] = str(ROOT / "fat-inputs" / arch / "target.maven.zip")
        # Supported Gecko keyfile configuration, outside the retained tree. The
        # client key is intentionally compiled into the distributed resource;
        # only its presence/hash enters this driver's receipts, never its value.
        key = os.environ.get("SAFARI26_SAFE_BROWSING_KEY", "").strip()
        if key:
            path = TEMP / "safari26-sb-key.data"
            fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as stream:
                stream.write(key)
            os.environ["SAFARI26_SB_KEYFILE"] = str(path)
    # Run 48552396767: mozboot ensure_rust_modern found the runner's preinstalled ~/.cargo/bin/rustup on PATH, which
    # read the empty RUSTUP_HOME above ("no default is configured") and failed on `component add rustfmt`. Hide it so
    # mozboot takes its own install_rust route into the retained CARGO_HOME/RUSTUP_HOME.
    # Run 48621717109 build01: the runner image presets these to its own SDK/NDK under /usr/local/lib/android, which
    # initialize() deletes. mozboot android.py uses ANDROID_NDK_HOME as NDK_PATH, found it missing on every bootstrap and
    # re-unzipped the NDK over the restored state/android-ndk-r30 (unzip "replace ...?" prompt -> EOF -> exit 1).
    # Cleared so mozboot, configure and Gradle all use the retained state/ toolchain.
    for name in RUNNER_ANDROID_VARS:
        os.environ.pop(name, None)
    runner_cargo = str(Path.home() / ".cargo/bin")
    os.environ["RUSTUP_INIT_SKIP_PATH_CHECK"] = "yes"
    os.environ["PATH"] = str(ROOT / "cargo/bin") + ":" + ":".join(
        d for d in os.environ["PATH"].split(":") if d.rstrip("/") != runner_cargo)


def bootstrap():
    """Purpose: provision the pinned native Android toolchain on each fresh VM.
    Invocation: prepare/continue before configure or compile. Contract: reuse
    retained tool downloads; refresh system prerequisites through Mozilla; select
    its JDK and preserve its registry in the retained Gradle home. After Mozilla
    installs rustup with floating stable, install/select its exact Android Rust
    release with the selected ABI's standard library and reject cross-LTO LLVM
    mismatches before configure or compilation.
    Verification: mocked provisioning/order tests and remote version receipts;
    pinned source read; real configure/Gradle discovery is a remote admission gate.
    """
    checked("bootstrap", ["./mach", "--no-interactive", "bootstrap",
                           "--application-choice=GeckoView/Firefox for Android", "--no-agentic-tools"],
            2400, ROOT / "src")
    checked("rust-pin", [str(ROOT / "cargo/bin/rustup"), "toolchain", "install",
                         RUST_VERSION, "--profile", "minimal", "--component", "rustfmt",
                         "--target", ABI_TARGETS[ABI][1], "--no-self-update"],
            600, ROOT / "src")
    os.environ["RUSTUP_TOOLCHAIN"] = RUST_VERSION
    verify_lto_toolchains()
    jdks = list((ROOT / "state/jdk").glob("*/bin/java"))
    if len(jdks) != 1:
        raise RuntimeError("Bootstrap did not provide exactly one retained JDK")
    os.environ["JAVA_HOME"] = str(jdks[0].parent.parent)
    os.environ["PATH"] = str(jdks[0].parent) + ":" + os.environ["PATH"]
    props = Path.home() / ".gradle/gradle.properties"
    original = props.read_text() if props.exists() else ""
    destination = ROOT / "gradle/gradle.properties"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(original + "\norg.gradle.jvmargs=-Xmx2g -Dfile.encoding=UTF-8\norg.gradle.workers.max=2\norg.gradle.daemon=false\n")
    checked("java", [str(jdks[0]), "-version"], 30)


def verify_lto_toolchains():
    """Purpose: reject incompatible Rust bitcode before an expensive cross-LTO link.
    Invocation: bootstrap(), in preflight and every resumed compile slot.
    Contract: inspect retained rustup proxy and Mozilla clang, never system clang;
    commands have 30-second limits. Save raw versions in uploaded measurements;
    missing tools, malformed output, wrong Rust release or unequal LLVM majors
    stop the job. No downgrade of LTO/PGO and no checkpoint deletion.
    Verification: matching, mismatching, malformed and command-failure unit tests.
    """
    versions = {}
    for name, args in (("rust", [str(ROOT / "cargo/bin/rustc"), "-vV"]),
                       ("clang", [str(ROOT / "state/clang/bin/clang"), "--version"])):
        result = subprocess.run(args, cwd=ROOT / "src", text=True,
                                capture_output=True, timeout=30, check=True)
        versions[name] = result.stdout
        print(result.stdout, flush=True)
    save(REPORT / "lto-toolchains.json", versions)
    rust = re.search(r"^LLVM version: (\d+)\.", versions["rust"], re.MULTILINE)
    clang = re.search(r"\bclang version (\d+)\.", versions["clang"])
    release = re.search(r"^release: (\S+)$", versions["rust"], re.MULTILINE)
    if not rust or not clang or not release:
        raise RuntimeError("Cannot parse Rust/clang versions for cross-language LTO")
    if release[1] != RUST_VERSION:
        raise RuntimeError(f"Expected Rust {RUST_VERSION}, found {release[1]}")
    if int(rust[1]) != int(clang[1]):
        raise RuntimeError(f"Cross-language LTO LLVM mismatch: Rust LLVM {rust[1]} != clang LLVM {clang[1]}")


def verify_source():
    """Purpose: enforce unchanged pinned engine inputs before expensive work.
    Invocation: after bootstrap in preflight/continuation. Contract: exact HEAD,
    tree, external mozconfig digest and clean pinned localization checkout;
    fail on unexpected source diff. Fat mode also rehashes retained Maven inputs
    and verifies their selected immutable run/attempt IDs. Verification:
    authoritative Lando/Git metadata read; runner commands assert live state.
    """
    # Clean tree before patching; afterwards the tree must differ from HEAD by exactly the recorded patch diff.
    diff = subprocess.check_output(["git", "-C", str(ROOT / "src"), "diff", "HEAD"])
    marker = ROOT / "patched-diff.sha256"
    expected = marker.read_text().strip() if marker.exists() else hashlib.sha256(b"").hexdigest()
    if hashlib.sha256(diff).hexdigest() != expected:
        raise ValueError("Source tree differs from the pinned commit plus the recorded patches")
    head = subprocess.check_output(["git", "-C", str(ROOT / "src"), "rev-parse", "HEAD"], text=True).strip()
    tree = subprocess.check_output(["git", "-C", str(ROOT / "src"), "rev-parse", "HEAD^{tree}"], text=True).strip()
    if (head, tree) != (GIT, TREE) or digest(ROOT / "mozconfig") != digest(configuration_file()):
        raise ValueError("Source/configuration identity changed")
    l10n_head = subprocess.check_output(
        ["git", "-C", str(ROOT / "l10n"), "rev-parse", "HEAD"], text=True).strip()
    l10n_dirty = subprocess.check_output(
        ["git", "-C", str(ROOT / "l10n"), "status", "--porcelain"], text=True)
    if l10n_head != L10N_GIT or l10n_dirty:
        raise ValueError("Localization checkout differs from the pinned revision")
    if KIND == "fat":
        receipt = json.loads((ROOT / "fat-inputs.json").read_text())
        if receipt["runs"] != fat.inputs():
            raise ValueError("Fat input run/attempt identity changed")
        for arch, entry in receipt["artifacts"].items():
            if digest(ROOT / "fat-inputs" / arch / "target.maven.zip") != entry["maven_zip_sha256"]:
                raise ValueError("Retained fat Maven input changed: " + arch)


def prepare():
    """Purpose: short full feasibility gate before native compilation.
    Invocation: preflight job only. Contract: verify official hg/Git mapping,
    shallow-fetch exact commit, bootstrap non-artifact Android, configure and
    pin the unified localization checkout and apply the Safari26 engine patches
    (gecko-patches/). Only ARM64 fetches its architecture-specific PGO. The publication task is
    not listed here: `mach gradle` needs obj/buildid.h from a full build (run
    48593177422), so the publish phase itself reports a missing task.
    Fat mode delegates to the canonical no-compile preparation owner below.
    Verification: remote checkpoint publication gates every compile job.
    """
    if KIND == "fat":
        return prepare_fat()
    with urllib.request.urlopen(f"https://lando.services.mozilla.com/api/hg2git/firefox/{HG}", timeout=60) as response:
        mapping = json.load(response)
    if mapping != {"git_hash": GIT, "hg_hash": HG}:
        raise ValueError("Mozilla hg/Git mapping mismatch")
    ROOT.mkdir(parents=True, exist_ok=False)
    save(ROOT / "source-map.json", mapping)
    shutil.copyfile(WORK / "mozconfig", ROOT / "mozconfig")
    checked("source", ["bash", "-euc", 'git init "$GV_ROOT/src"; git -C "$GV_ROOT/src" remote add origin https://github.com/mozilla-firefox/firefox.git; git -C "$GV_ROOT/src" fetch --depth=1 origin ' + GIT + '; git -C "$GV_ROOT/src" checkout --detach FETCH_HEAD'], 1800)
    environment()
    # Purpose: retain the unified localization source with the same checkpoint
    # ownership as native objects. No floating pull or stock-omni transplant.
    checked("l10n-source", ["bash", "-euc",
            'git init "$GV_ROOT/l10n"; git -C "$GV_ROOT/l10n" remote add origin https://github.com/mozilla-l10n/firefox-l10n.git; '
            'git -C "$GV_ROOT/l10n" fetch --depth=1 origin ' + L10N_GIT +
            '; git -C "$GV_ROOT/l10n" checkout --detach FETCH_HEAD'], 1800)
    bootstrap()
    verify_source()
    if ABI == "arm64-v8a":
        pgo = ROOT / "pgo"
        pgo.mkdir(exist_ok=True)
        checked("pgo-fetch", ["curl", "-fsSL", "--retry", "3", "-o", str(pgo / "profdata.tar.xz"), PGO_URL], 600)
        if digest(pgo / "profdata.tar.xz") != PGO_SHA256:
            raise ValueError("Mozilla PGO profile digest mismatch")
        checked("pgo-extract", ["tar", "-xJf", str(pgo / "profdata.tar.xz"), "-C", str(pgo)], 600)
        for name in ("merged.profdata", "en-US.log"):
            if not (pgo / name).is_file():
                raise RuntimeError("PGO profile archive lacks " + name)
    for patch in patch_files():
        checked("patch-" + patch.stem, ["git", "-C", str(ROOT / "src"), "apply", "-p1", str(patch)], 60)
    (ROOT / "patched-diff.sha256").write_text(hashlib.sha256(subprocess.check_output(["git", "-C", str(ROOT / "src"), "diff", "HEAD"])).hexdigest())
    verify_source()
    checked("configure", ["./mach", "configure"], 1200, ROOT / "src")
    free = shutil.disk_usage(ROOT).free
    apparent = size(ROOT)
    if free < max(30 * GIB, apparent + 12 * GIB):
        raise RuntimeError("Prepared tree leaves insufficient compile and full-checkpoint headroom")
    if sample()["host_ram_available_bytes"] < MIN_AVAILABLE_RAM:
        raise RuntimeError("Toolchain preparation left less than 8 GiB available physical RAM")
    save(ROOT / "progress.json", {"identity": identity(), "phase": 0, "status": "running"})


def prepare_fat():
    """Purpose: fork the immutable native preflight seed into canonical fat work.
    Invocation: fat-mode preflight after three publications and seed download.
    Contract: validate native families first, restore exact ARM64 seed identity,
    preserve original progress/config/objdir, then bind all further work to a new
    explicit identity and obj-fat. No native compile or remote checkpoint edit.
    Verification: input/restore unit cases; configure/fat compatibility run in CI.
    """
    admitted = fat.validate(sys.modules[__name__])
    os.environ.update(GV_PREVIOUS="0", GV_PRODUCER=fat.inputs()["arm64-v8a"]["attempt"])
    restore(expected=admitted["arm64-v8a"]["identity"])
    shutil.copyfile(ROOT / "progress.json", ROOT / "native-seed-progress.json")
    shutil.copyfile(ROOT / "mozconfig", ROOT / "mozconfig.native")
    shutil.copyfile(configuration_file(), ROOT / "mozconfig")
    progress = {"identity": identity(), "phase": 0, "status": "running", "prepared": False}
    save(ROOT / "progress.json", progress)
    try:
        fat.retain(sys.modules[__name__], admitted)
        environment()
        bootstrap()
        verify_source()
        checked("configure-fat", ["./mach", "configure"], 1200, ROOT / "src")
        progress["prepared"] = True
        save(ROOT / "progress.json", progress)
    except BaseException:
        progress.update(status="failed", failure={"phase": "prepare-fat"})
        save(ROOT / "progress.json", progress)
        raise


def add_swap():
    """Purpose: room for the cross-LTO libxul link. Invocation: start of each compile slot (fresh VM).
    Contract: swap file beside, never inside, the checkpointed tree; failure is logged, not fatal.
    Verification: memory samples in metrics.json (swap_used_bytes)."""
    swap = ROOT.parent / "gv-swap"
    script = (f"set -e; [ -f {swap} ] || sudo fallocate -l {SWAP_GIB}G {swap}; sudo chmod 600 {swap}; "
              f"sudo mkswap {swap} >/dev/null; sudo swapon {swap}; swapon --show")
    run("swap", ["bash", "-c", script], 300)


def continue_build():
    """Purpose: resume the earliest unfinished canonical build/package/publication.
    Invocation: each compile slot. Contract: absolute 270-minute job deadline;
    only command success advances a phase; capacity/errors stop the chain after
    checkpoint. Package all Android locales via Mozilla's command and preserve
    them during publication; automation prevents floating localization pulls.
    No clean, clobber or state deletion. Verification: phase and locale tests.
    """
    environment()
    bootstrap()
    verify_source()
    if KIND == "native":
        add_swap()
    progress = json.loads((ROOT / "progress.json").read_text())
    if progress["identity"] != identity():
        raise ValueError("Restored progress identity mismatch")
    if not progress.get("prepared", True):
        raise ValueError("Fat preparation did not complete; refusing to build")
    start = json.loads((REPORT / "job.json").read_text())["start_epoch"]
    locales = (ROOT / "src/mobile/android/locales/all-locales").read_text().split()
    phases = [("build", ["./mach", "build"]),
              ("package", ["./mach", "package-multi-locale", "--locales", "en-US", *locales]),
              ("publish", ["./mach", "gradle", PUBLICATION])]
    for index, (name, args) in enumerate(phases):
        if progress["phase"] > index:
            continue
        remaining = start + 270 * 60 - time.time()
        if remaining <= 60:
            break
        if index >= 1:
            # Canonical package_l10n/ensure_l10n_central contract: automation
            # consumes the verified checkout; publication must not strip locales.
            os.environ.update(MOZ_AUTOMATION="1", MOZ_CHROME_MULTILOCALE=" ".join(sorted(locales)),
                              GRADLE_INVOKED_WITHIN_MACH_BUILD="1")
        rc, stop = run(name, args, remaining, ROOT / "src", guard=True)
        if stop == "budget":
            break
        if stop or rc:
            progress.update(status="failed", failure={"phase": name, "exit": rc, "stop": stop})
            break
        progress["phase"] = index + 1
        save(ROOT / "progress.json", progress)
    if progress["phase"] == len(phases):
        collect_output()
        progress["status"] = "completed"
    save(ROOT / "progress.json", progress)
    output(status=progress["status"])


def collect_output():
    """Purpose: retain the canonical complete Maven module and validate its ABI.
    Invocation: only after successful publication. Contract: require AAR/POM,
    valid zip, omni/all Android locales and libxul for the selected ABI set;
    fat mode requires exact native input hashes. Retain metadata unchanged.
    Verification: real archive inspection runs on GitHub, not claimed locally.
    """
    repo = ROOT / ("obj-fat/gradle/maven" if KIND == "fat" else "obj/gradle/maven")
    aars = list(repo.rglob("*.aar"))
    if not aars or not list(repo.rglob("*.pom")):
        raise RuntimeError("No complete Maven publication")
    for aar in aars:
        with zipfile.ZipFile(aar) as archive:
            if archive.testzip() is not None:
                raise ValueError("Corrupt AAR")
            libs = [n for n in archive.namelist() if n.startswith("jni/") and n.endswith(".so")]
            expected_abis = set(fat.ABIS) if KIND == "fat" else {ABI}
            if any(f"jni/{arch}/libxul.so" not in libs for arch in expected_abis):
                raise ValueError("AAR lacks required native libxul ABI")
            if any(n.split("/")[1] not in expected_abis for n in libs):
                raise ValueError("AAR contains an unexpected ABI")
            if KIND == "fat":
                fat.verify_output(sys.modules[__name__], archive)
            # Info-ZIP supports Gecko's optimized omni container; retain the raw
            # bytes and assert the actual 99-locale manifest before publication.
            if "assets/omni.ja" not in archive.namelist():
                raise ValueError("Published engine lacks omni resources")
            else:
                omni = REPORT / "published-omni.ja"
                omni.parent.mkdir(parents=True, exist_ok=True)
                omni.write_bytes(archive.read("assets/omni.ja"))
                locale = subprocess.run(["unzip", "-p", str(omni), "res/multilocale.txt"],
                                        capture_output=True, timeout=60)
                expected = set((ROOT / "src/mobile/android/locales/all-locales").read_text().split()) | {"en-US"}
                if locale.returncode not in (0, 2) or set(locale.stdout.decode().strip().split(",")) != expected:
                    raise ValueError("Published engine locale manifest mismatch")
                if KIND == "fat" and os.environ.get("SAFARI26_SAFE_BROWSING_KEY", "").strip():
                    constants = subprocess.run(["unzip", "-p", str(omni), "modules/AppConstants.sys.mjs"],
                                               capture_output=True, timeout=60)
                    match = re.search(rb'MOZ_GOOGLE_SAFEBROWSING_API_KEY:\s*"([^"]*)"', constants.stdout)
                    if constants.returncode not in (0, 2) or not match or match[1].decode() != os.environ["SAFARI26_SAFE_BROWSING_KEY"].strip():
                        raise ValueError("Published Safe Browsing resource configuration mismatch")
    target = ROOT / "output"
    target.mkdir(exist_ok=True)
    shutil.copytree(repo, target / "maven", dirs_exist_ok=True)
    save(target / "provenance.json", identity())
    if KIND == "fat":
        shutil.copyfile(ROOT / "fat-inputs.json", target / "fat-inputs.json")
    shutil.copyfile(ROOT / "mozconfig", target / "mozconfig")
    files = sorted(p for p in target.rglob("*") if p.is_file() and p.name != "SHA256SUMS")
    (target / "SHA256SUMS").write_text("".join(f"{digest(p)}  {p.relative_to(target)}\n" for p in files))


def snapshot():
    """Purpose: checkpoint complete stopped tree, with bounded native compression.
    Invocation: after preparation or compile, including a failed compile.
    Contract: archive outside tree, preserve hidden files/mtimes/symlinks; no
    deletion of retained generations; max 32 x 1 GiB, four upload groups. Hashes
    precede publication; next job validates them. Verification: roundtrip test.
    """
    if not (ROOT / "progress.json").exists():
        output(groups=0)
        return
    bundle = TEMP / "gv-checkpoint"
    bundle.mkdir(exist_ok=False)
    logical = size(ROOT)
    if shutil.disk_usage(bundle).free < logical + GIB:
        raise RuntimeError("Insufficient space for worst-case full-tree checkpoint")
    script = 'set -euo pipefail; tar --format=pax --sparse -C "$GV_ROOT/.." -cf - gv | zstd -T2 -3 -c | split -b 1G -d -a 3 - "$RUNNER_TEMP/gv-checkpoint/tree.tar.zst."'
    checked("snapshot", ["bash", "-c", script], 1800)
    parts = sorted(bundle.glob("tree.tar.zst.*"))
    if not 1 <= len(parts) <= 32:
        raise RuntimeError("Checkpoint exceeds four 8 GiB upload groups")
    metadata = {"identity": identity(), "stage": os.environ["GV_STAGE"],
                "producer_attempt": os.environ["GITHUB_RUN_ATTEMPT"],
                "tree_bytes": logical, "objdir_bytes": size(ROOT / ("obj-fat" if KIND == "fat" else "obj")),
                "parts": [{"name": p.name, "bytes": p.stat().st_size, "sha256": digest(p)} for p in parts]}
    meta = bundle / "meta"
    save(meta / "manifest.json", metadata)
    (meta / "SHA256SUMS").write_text("".join(f"{p['sha256']}  {p['name']}\n" for p in metadata["parts"]))
    for index, part in enumerate(parts):
        group = bundle / f"g{index // 8}"
        group.mkdir(exist_ok=True)
        part.rename(group / part.name)
    metrics = load_metrics()
    metrics["checkpoint"] = metadata
    metrics["logical_artifact_bytes"] = sum(p["bytes"] for p in metadata["parts"])
    save(REPORT / "metrics.json", metrics)
    output(groups=(len(parts) + 7) // 8)


def restore(expected=None):
    """Purpose: validated same-attempt handoff at stable absolute paths.
    Invocation: compile jobs after native artifact download. Contract: verify
    every part and producer identity before extraction; do not replace an existing
    tree. An explicitly supplied native seed identity admits only that immutable
    generation before fat preparation; ordinary handoffs use current identity.
    Use the existing lexical parent (the new root does not exist yet).
    Reject extraction errors, retain downloaded evidence. Verification: tests.
    """
    folder = TEMP / "gv-restore"
    selected_identity = expected or identity()
    manifest = verify_manifest(folder, selected_identity)
    if str(manifest["stage"]) != os.environ["GV_PREVIOUS"] or str(manifest["producer_attempt"]) != os.environ["GV_PRODUCER"]:
        raise ValueError("Wrong checkpoint producer")
    if ROOT.exists():
        raise RuntimeError("Refusing to overwrite an existing retained tree")
    required = manifest["tree_bytes"] + size(folder) + 3 * GIB
    if shutil.disk_usage(ROOT.parent).free < required:
        raise RuntimeError("Runner lacks restore plus next-snapshot headroom")
    checked("restore", ["bash", "-euo", "pipefail", "-c", 'cat "$RUNNER_TEMP"/gv-restore/tree.tar.zst.* | zstd -d -c | tar --same-permissions --no-same-owner -xf - -C "$1"', "restore", str(ROOT.parent)], 1800)
    # This job's private downloaded copy is disposable after integrity/extraction;
    # the immutable remote producer artifact remains retained for recovery.
    if json.loads((ROOT / "progress.json").read_text())["identity"] != selected_identity:
        raise ValueError("Restored receipt differs from selected input")
    shutil.rmtree(folder)


def receipt(label, artifact_id, artifact_digest):
    """Purpose: record native action upload result and actual GitHub ZIP size.
    Invocation: after successful checkpoint/output uploads. Contract: bounded
    REST reads, no polling, no external token beyond GITHUB_TOKEN; errors remain
    visible. Verification: remote API response recorded in metrics and summary.
    """
    if not artifact_id:
        return
    url = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/actions/artifacts/{artifact_id}"
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"], "Accept": "application/vnd.github+json"})
    # Run 48616170517: GET artifacts/{id} returned 404 1.3 s after upload-artifact finalized it (200 minutes later),
    # so a just-finalized artifact can be briefly invisible. Retry a 404 a few times; record any final error.
    data, error = None, None
    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                data = json.load(response)
            break
        except urllib.error.HTTPError as exc:
            error = f"HTTP {exc.code}"
            if exc.code != 404:
                break
            time.sleep(3 * (attempt + 1))
    metrics = load_metrics()
    if data is None:
        metrics["uploads"].append({"label": label, "id": artifact_id, "digest": artifact_digest, "error": error})
        save(REPORT / "metrics.json", metrics)
        return
    metrics["uploads"].append({"label": label, "id": artifact_id, "digest": artifact_digest,
                               "stored_bytes": data["size_in_bytes"], "expired": data["expired"]})
    save(REPORT / "metrics.json", metrics)


def native_timings():
    """Purpose: put native download/upload/checkout stage durations into JSON.
    Invocation: after artifact receipts, before summary. Contract: one bounded
    request for this run attempt (13 jobs fit one 100-item page); select exact
    job name. Record unfinished/absent data explicitly, never invent a duration.
    Verification: real upstream attempt/step timestamp response read this session.
    """
    base = f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    url = f"{base}/attempts/{os.environ['GITHUB_RUN_ATTEMPT']}/jobs?per_page=100"
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"], "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        data = json.load(response)
    jobs = [job for job in data["jobs"] if job["name"] == os.environ["GITHUB_JOB"]]
    metrics = load_metrics()
    metrics["native_steps"] = []
    metrics["native_steps_status"] = "observed" if len(jobs) == 1 else "current job absent from API response"
    if len(jobs) == 1:
        for step in jobs[0]["steps"]:
            start, end = step["started_at"], step["completed_at"]
            elapsed = None
            if start and end and step["status"] == "completed":
                elapsed = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
            metrics["native_steps"].append({"name": step["name"], "status": step["status"],
                                            "started_at": start, "completed_at": end,
                                            "elapsed_seconds": elapsed})
    save(REPORT / "metrics.json", metrics)


def report():
    """Purpose: final per-job accounting and small machine-readable summary.
    Invocation: always-run native workflow step. Contract: measure each retained
    tool/cache directory and objdir; bound summary to 128 KiB; the final metrics
    artifact's own upload occurs afterward. Verification: local report fixture.
    """
    metrics = load_metrics()
    metrics.update(final_tree_bytes=size(ROOT), final_objdir_bytes=size(ROOT / ("obj-fat" if KIND == "fat" else "obj")),
                   final_resources=sample(),
                   retained_state_bytes={name: size(ROOT / name) for name in
                                         ("state", "cargo", "rustup", "gradle", "cache")})
    if (REPORT / "job.json").exists():
        job = json.loads((REPORT / "job.json").read_text())
        metrics["job_wall_seconds"] = time.time() - job["start_epoch"]
        metrics["job"] = job
    save(REPORT / "metrics.json", metrics)
    text = json.dumps(metrics, indent=2, sort_keys=True)
    if len(text.encode()) > 128 * 1024:
        raise RuntimeError("Measurement summary exceeds its 128 KiB budget")
    print(text)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as stream:
        stream.write("### GeckoView measurements\n\n```json\n" + text + "\n```\n")


if __name__ == "__main__":
    commands = {"init": initialize, "prepare": prepare, "continue": continue_build,
                "snapshot": snapshot, "restore": restore, "receipt": receipt, "report": report}
    commands[sys.argv[1]](*sys.argv[2:])
