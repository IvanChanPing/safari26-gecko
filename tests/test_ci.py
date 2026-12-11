"""Purpose: exercise recovery and deadline contracts without native builds.
Invocation: unittest discovery. Contract: fixtures on the data volume only;
no mach/Gradle/compiler/network/host cleanup. Verification: recorded test output.
"""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import yaml


PROJECT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("ci", PROJECT / "tools/ci.py")
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


class CheckpointTests(unittest.TestCase):
    def test_bootstrap_pins_rust_before_version_gate(self):
        with tempfile.TemporaryDirectory(dir=PROJECT.parent) as tmp:
            root = Path(tmp)
            java = root / "state/jdk/test/bin/java"
            java.parent.mkdir(parents=True)
            java.touch()
            calls = []
            with mock.patch.object(ci, "ROOT", root), \
                    mock.patch.object(ci.Path, "home", return_value=root / "home"), \
                    mock.patch.dict(os.environ), \
                    mock.patch.object(ci, "checked", side_effect=lambda *a: calls.append(a)), \
                    mock.patch.object(ci, "verify_lto_toolchains",
                                      side_effect=lambda: calls.append(("gate", os.environ["RUSTUP_TOOLCHAIN"]))):
                ci.bootstrap()
            self.assertEqual([a[0] for a in calls], ["bootstrap", "rust-pin", "gate", "java"])
            self.assertEqual(calls[1][1], [str(root / "cargo/bin/rustup"), "toolchain", "install",
                                         "1.95.0", "--profile", "minimal", "--component", "rustfmt",
                                         "--target", "aarch64-linux-android", "--no-self-update"])
            self.assertEqual(calls[2][1], "1.95.0")

    def test_lto_toolchain_gate(self):
        cases = [
            ("1.95.0", "22.1.2", "clang version 22.1.8", None),
            ("1.95.0", "23.1.5", "clang version 22.1.8", "LLVM mismatch"),
            ("1.95.0", "21.1.0", "clang version 22.1.8", "LLVM mismatch"),
            ("1.100.1", "22.1.8", "clang version 22.1.8", "Expected Rust"),
            ("1.95.0", "invalid", "clang version 22.1.8", "Cannot parse"),
            ("1.95.0", "22.1.8", "unknown compiler", "Cannot parse"),
        ]
        with tempfile.TemporaryDirectory(dir=PROJECT.parent) as tmp:
            root = Path(tmp)
            for release, llvm, clang, error in cases:
                with self.subTest(release=release, llvm=llvm, clang=clang):
                    rust = f"rustc {release}\nrelease: {release}\nLLVM version: {llvm}\n"
                    with mock.patch.object(ci, "ROOT", root), mock.patch.object(ci, "REPORT", root), \
                            mock.patch.object(ci.subprocess, "run", side_effect=[
                                subprocess.CompletedProcess([], 0, rust),
                                subprocess.CompletedProcess([], 0, clang)]) as run:
                        if error:
                            with self.assertRaisesRegex(RuntimeError, error):
                                ci.verify_lto_toolchains()
                        else:
                            ci.verify_lto_toolchains()
                        self.assertEqual(run.call_args_list, [
                            mock.call([str(root / "cargo/bin/rustc"), "-vV"], cwd=root / "src",
                                      text=True, capture_output=True, timeout=30, check=True),
                            mock.call([str(root / "state/clang/bin/clang"), "--version"], cwd=root / "src",
                                      text=True, capture_output=True, timeout=30, check=True)])
                    self.assertEqual(json.loads((root / "lto-toolchains.json").read_text()),
                                     {"rust": rust, "clang": clang})

    def test_lto_gate_propagates_missing_failed_and_timed_out_tools(self):
        for error in (FileNotFoundError("rustc"), subprocess.CalledProcessError(1, "rustc"),
                      subprocess.TimeoutExpired("rustc", 30)):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(ci.subprocess, "run", side_effect=error):
                with self.assertRaises(type(error)):
                    ci.verify_lto_toolchains()

    def test_environment_clears_runner_android_paths(self):
        # Run 48621717109: a stale runner ANDROID_NDK_HOME made mozboot re-unzip the NDK on resume.
        stale = {name: "/usr/local/lib/android/gone" for name in ci.RUNNER_ANDROID_VARS}
        with mock.patch.dict(os.environ, stale):
            ci.environment()
            self.assertFalse([name for name in ci.RUNNER_ANDROID_VARS if name in os.environ])
            self.assertTrue(os.environ["MOZBUILD_STATE_PATH"].endswith("state"))

    def test_hash_identity_and_missing_part_rejection(self):
        with tempfile.TemporaryDirectory(dir=PROJECT.parent) as tmp:
            root = Path(tmp)
            part = root / "tree.tar.zst.000"
            part.write_bytes(b"retained native output")
            manifest = {"identity": {"pin": "exact"}, "parts": [
                {"name": part.name, "bytes": part.stat().st_size, "sha256": ci.digest(part)}]}
            ci.save(root / "manifest.json", manifest)
            self.assertEqual(ci.verify_manifest(root, {"pin": "exact"}), manifest)
            with self.assertRaises(ValueError):
                ci.verify_manifest(root, {"pin": "other"})
            part.write_bytes(b"corrupt")
            with self.assertRaises(ValueError):
                ci.verify_manifest(root, {"pin": "exact"})
            part.unlink()
            with self.assertRaises(FileNotFoundError):
                ci.verify_manifest(root, {"pin": "exact"})

    def test_native_tar_roundtrip_preserves_hidden_files_and_mtime(self):
        with tempfile.TemporaryDirectory(dir=PROJECT.parent) as tmp:
            root = Path(tmp)
            source = root / "source"
            restored = root / "restored"
            (source / ".state").mkdir(parents=True)
            restored.mkdir()
            obj = source / ".state/object.o"
            obj.write_bytes(b"retained object fixture")
            os.utime(obj, ns=(1234567890123456789, 1234567890123456789))
            (source / "linked").symlink_to(".state/object.o")
            subprocess.run(["bash", "-euo", "pipefail", "-c",
                            'tar --format=pax -C "$1" -cf - . | zstd -T1 -3 -c | zstd -d -c | tar -xf - -C "$2"',
                            "test", str(source), str(restored)], check=True, capture_output=True)
            self.assertEqual(obj.read_bytes(), (restored / ".state/object.o").read_bytes())
            self.assertEqual(obj.stat().st_mtime_ns, (restored / ".state/object.o").stat().st_mtime_ns)
            self.assertTrue((restored / "linked").is_symlink())

    def test_budget_stops_process_group_and_records_resumable_reason(self):
        with tempfile.TemporaryDirectory(dir=PROJECT.parent) as tmp:
            root = Path(tmp)
            with mock.patch.object(ci, "REPORT", root / "report"), mock.patch.object(ci, "ROOT", root):
                rc, reason = ci.run("deadline", ["python3", "-c", "import signal; signal.pause()"], 0)
                self.assertEqual(reason, "budget")
                self.assertNotEqual(rc, 0)
                saved = json.loads((root / "report/metrics.json").read_text())
                self.assertEqual(saved["stages"][0]["stop_reason"], "budget")

    def test_real_snapshot_restore_uses_exact_manifest(self):
        with tempfile.TemporaryDirectory(dir=PROJECT.parent) as tmp:
            parent = Path(tmp)
            root = parent / "gv"
            (root / "obj/.incremental").mkdir(parents=True)
            (root / "obj/.incremental/object.o").write_bytes(b"expensive fixture")
            os.utime(root / "obj/.incremental/object.o", ns=(1234567890123456789, 1234567890123456789))
            ident = {"pin": "exact"}
            ci.save(root / "progress.json", {"identity": ident, "phase": 0, "status": "running"})
            env = {"GV_ROOT": str(root), "RUNNER_TEMP": str(parent),
                   "GV_STAGE": "1", "GITHUB_RUN_ATTEMPT": "2",
                   "GV_PREVIOUS": "1", "GV_PRODUCER": "2"}
            with mock.patch.object(ci, "ROOT", root), mock.patch.object(ci, "TEMP", parent), \
                    mock.patch.object(ci, "REPORT", parent / "report"), \
                    mock.patch.object(ci, "identity", return_value=ident), \
                    mock.patch.object(ci, "output"), mock.patch.dict(os.environ, env):
                ci.snapshot()
                bundle = parent / "gv-checkpoint"
                restore = parent / "gv-restore"
                restore.mkdir()
                for path in (bundle / "meta").iterdir():
                    ci.shutil.copyfile(path, restore / path.name)
                for path in (bundle / "g0").iterdir():
                    ci.shutil.copyfile(path, restore / path.name)
                root.rename(parent / "retained-original")
                ci.restore()
                obj = root / "obj/.incremental/object.o"
                self.assertEqual(obj.read_bytes(), b"expensive fixture")
                self.assertEqual(obj.stat().st_mtime_ns, 1234567890123456789)
                self.assertFalse(restore.exists())
                self.assertTrue((bundle / "g0/tree.tar.zst.000").exists())

    def test_budget_preserves_phase_for_next_slot(self):
        with tempfile.TemporaryDirectory(dir=PROJECT.parent) as tmp:
            root = Path(tmp)
            locales = root / "src/mobile/android/locales/all-locales"
            locales.parent.mkdir(parents=True)
            locales.write_text("fr\nde\n")
            ident = {"pin": "exact"}
            ci.save(root / "progress.json", {"identity": ident, "phase": 0, "status": "running"})
            ci.save(root / "job.json", {"start_epoch": ci.time.time()})
            with mock.patch.object(ci, "ROOT", root), mock.patch.object(ci, "REPORT", root), \
                    mock.patch.object(ci, "identity", return_value=ident), \
                    mock.patch.object(ci, "environment"), mock.patch.object(ci, "bootstrap"), \
                    mock.patch.object(ci, "verify_source"), mock.patch.object(ci, "output"), \
                    mock.patch.object(ci, "run", return_value=(-2, "budget")):
                ci.continue_build()
            saved = json.loads((root / "progress.json").read_text())
            self.assertEqual(saved["phase"], 0)
            self.assertEqual(saved["status"], "running")

    def test_maven_output_requires_arm64_and_preserves_metadata(self):
        with tempfile.TemporaryDirectory(dir=PROJECT.parent) as tmp:
            root = Path(tmp)
            repo = root / "obj/gradle/maven/org/mozilla/geckoview/test/1"
            repo.mkdir(parents=True)
            (repo / "test.pom").write_text("<project/>")
            (repo / "test.module").write_text('{"formatVersion":"1.1"}')
            (root / "mozconfig").write_text("fixture")
            aar = repo / "test.aar"
            with ci.zipfile.ZipFile(aar, "w") as archive:
                archive.writestr("jni/arm64-v8a/libxul.so", b"fixture ELF")
            with mock.patch.object(ci, "ROOT", root), mock.patch.object(ci, "identity", return_value={"pin": "exact"}):
                ci.collect_output()
                self.assertEqual((root / "output/maven/org/mozilla/geckoview/test/1/test.module").read_text(), '{"formatVersion":"1.1"}')
                self.assertIn("test.aar", (root / "output/SHA256SUMS").read_text())
                with ci.zipfile.ZipFile(aar, "a") as archive:
                    archive.writestr("jni/x86_64/libxul.so", b"wrong ABI")
                with self.assertRaises(ValueError):
                    ci.collect_output()

    def test_failure_does_not_advance_phase(self):
        with tempfile.TemporaryDirectory(dir=PROJECT.parent) as tmp:
            root = Path(tmp)
            locales = root / "src/mobile/android/locales/all-locales"
            locales.parent.mkdir(parents=True)
            locales.write_text("fr\nde\n")
            ident = {"pin": "exact"}
            ci.save(root / "progress.json", {"identity": ident, "phase": 0, "status": "running"})
            ci.save(root / "job.json", {"start_epoch": ci.time.time()})
            with mock.patch.object(ci, "ROOT", root), mock.patch.object(ci, "REPORT", root), \
                    mock.patch.object(ci, "identity", return_value=ident), \
                    mock.patch.object(ci, "environment"), mock.patch.object(ci, "bootstrap"), \
                    mock.patch.object(ci, "verify_source"), mock.patch.object(ci, "output"), \
                    mock.patch.object(ci, "run", return_value=(2, None)):
                ci.continue_build()
            saved = json.loads((root / "progress.json").read_text())
            self.assertEqual(saved["phase"], 0)
            self.assertEqual(saved["status"], "failed")

    def test_workflow_chain_and_manual_trigger(self):
        # BaseLoader preserves the GitHub key 'on' rather than YAML 1.1 bools.
        doc = yaml.load((PROJECT / ".github/workflows/geckoview.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(set(doc["on"]), {"workflow_dispatch"})
        self.assertEqual(len(doc["jobs"]), 13)
        previous = "preflight"
        for number in range(1, 13):
            job = doc["jobs"][f"build{number:02d}"]
            self.assertEqual(job["needs"], previous)
            self.assertEqual(job["if"], f"needs.{previous}.outputs.status == 'running'")
            self.assertLess(int(job["timeout-minutes"]), 360)
            call = job["env"]
            self.assertEqual(call["GV_PREVIOUS"], str(number - 1))
            self.assertEqual(call["GV_PRODUCER"], "${{ needs." + previous + ".outputs.attempt }}")
            previous = f"build{number:02d}"
        steps = doc["jobs"]["preflight"]["steps"]
        self.assertEqual(doc["jobs"]["build12"]["steps"], steps)
        upload = [s for s in steps if s.get("uses") == "actions/upload-artifact@v4"]
        self.assertEqual(len(upload), 7)
        self.assertTrue(all("overwrite" not in s["with"] for s in upload))

    def test_selected_abi_controls_native_and_rust_targets(self):
        # Purpose: reject accidental ARM64-only output after broadening dispatch.
        # Invocation: local unit suite; contract: no compiler or network runs.
        # Verification: each architecture's environment and Rust provisioning args.
        # External contract: pinned rust.configure prefers thumbv7neon when
        # arm_target.thumb2 and NEON are enabled, as configure's E0463 confirmed.
        expected = {
            "arm64-v8a": ("aarch64-linux-android", "aarch64-linux-android"),
            "armeabi-v7a": ("arm-linux-androideabi", "thumbv7neon-linux-androideabi"),
            "x86_64": ("x86_64-linux-android", "x86_64-linux-android"),
        }
        self.assertEqual(ci.ABI_TARGETS, expected)
        for abi, targets in expected.items():
            with self.subTest(abi=abi), tempfile.TemporaryDirectory(dir=PROJECT.parent) as tmp:
                root = Path(tmp)
                java = root / "state/jdk/test/bin/java"
                java.parent.mkdir(parents=True)
                java.touch()
                with mock.patch.object(ci, "ABI", abi), mock.patch.object(ci, "ROOT", root), \
                        mock.patch.object(ci.Path, "home", return_value=root / "home"), \
                        mock.patch.dict(os.environ), mock.patch.object(ci, "checked") as run, \
                        mock.patch.object(ci, "verify_lto_toolchains"):
                    ci.environment()
                    self.assertEqual(os.environ["GV_TARGET"], targets[0])
                    self.assertEqual(os.environ["GV_USE_PGO"], "1" if abi == "arm64-v8a" else "0")
                    self.assertEqual(os.environ["MOZ_BUILD_DATE"], ci.BUILD_DATE)
                    ci.bootstrap()
                    self.assertIn(targets[1], run.call_args_list[1].args[1])

    def test_multilocale_phase_preserves_locales_for_publication(self):
        # Purpose: prevent Gradle publication from regenerating an en-US-only omni.
        # Invocation: local unit suite. Contract: exercise real phase orchestration
        # with mocked native commands; verify the canonical package arguments/env.
        with tempfile.TemporaryDirectory(dir=PROJECT.parent) as tmp:
            root = Path(tmp)
            locales = root / "src/mobile/android/locales/all-locales"
            locales.parent.mkdir(parents=True)
            locales.write_text("fr\nde\n")
            ci.save(root / "progress.json", {"identity": {}, "phase": 1, "status": "running"})
            ci.save(root / "job.json", {"start_epoch": ci.time.time()})
            calls = []
            def execute(name, args, *unused, **kwargs):
                calls.append((name, args, os.environ.get("MOZ_CHROME_MULTILOCALE"),
                              os.environ.get("MOZ_AUTOMATION")))
                return 0, None
            with mock.patch.object(ci, "ROOT", root), mock.patch.object(ci, "REPORT", root), \
                    mock.patch.object(ci, "identity", return_value={}), mock.patch.dict(os.environ), \
                    mock.patch.object(ci, "environment"), mock.patch.object(ci, "bootstrap"), \
                    mock.patch.object(ci, "verify_source"), mock.patch.object(ci, "add_swap"), \
                    mock.patch.object(ci, "collect_output"), mock.patch.object(ci, "output"), \
                    mock.patch.object(ci, "run", side_effect=execute):
                ci.continue_build()
            self.assertEqual(calls[0], ("package", ["./mach", "package-multi-locale", "--locales",
                                                    "en-US", "fr", "de"], "de fr", "1"))
            self.assertEqual(calls[1][0], "publish")
            self.assertEqual(calls[1][2:], ("de fr", "1"))


if __name__ == "__main__":
    unittest.main()
