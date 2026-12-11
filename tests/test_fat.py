"""Purpose: exercise canonical fat-input admission without native tools/network.
Invocation: unittest discovery. Contract: fixtures on the data volume, including
real ZIP/metadata/checksum bytes. Verification: wrong family/ABI/integrity rejects,
snapshot selection and native byte preservation. No Android build is invoked.
"""
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
import zipfile

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "tools"))
import fat


class FatInputTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=PROJECT.parent)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.family = {"git": "pinned", "tree": "exact", "patches_sha256": "patches"}
        self.ci = SimpleNamespace(
            ROOT=self.base / "gv", TEMP=self.base / "temp", PGO_SHA256="arm64-profile",
            native_family=lambda: self.family,
            digest=lambda p: hashlib.sha256(Path(p).read_bytes()).hexdigest(),
            save=lambda p, d: Path(p).write_text(json.dumps(d)))
        self.ci.TEMP.mkdir()
        for abi in fat.ABIS:
            self.make_input(abi)

    def checksums(self, folder):
        files = sorted(p for p in folder.rglob("*") if p.is_file() and p.name != "SHA256SUMS")
        (folder / "SHA256SUMS").write_text("".join(
            f"{self.ci.digest(p)}  {p.relative_to(folder).as_posix()}\n" for p in files))

    def make_input(self, abi):
        folder = self.ci.TEMP / ("fat-" + abi)
        repo = folder / "maven/org/mozilla/geckoview/geckoview-default-omni/162-SNAPSHOT"
        repo.mkdir(parents=True)
        (repo / "maven-metadata.xml").write_text("""<metadata><versioning><snapshotVersions>
<snapshotVersion><extension>aar</extension><value>162-new-2</value></snapshotVersion>
</snapshotVersions></versioning></metadata>""")
        for version in ("162-old-1", "162-new-2"):
            with zipfile.ZipFile(repo / ("geckoview-default-omni-" + version + ".aar"), "w") as archive:
                archive.writestr(f"jni/{abi}/libxul.so", (abi + version).encode())
                archive.writestr(f"jni/{abi}/libmozglue.so", ("glue" + abi).encode())
        (repo / "selected.module").write_text('{"formatVersion":"1.1"}')
        provenance = dict(self.family, root=str(self.ci.ROOT), abi=abi,
                          pgo_sha256="arm64-profile" if abi == "arm64-v8a" else None)
        (folder / "provenance.json").write_text(json.dumps(provenance))
        self.checksums(folder)

    def test_selects_metadata_generation_and_retains_native_bytes(self):
        admitted = fat.validate(self.ci)
        self.ci.ROOT.mkdir()
        with mock.patch.object(fat, "inputs", return_value={"source": "fixed"}):
            fat.retain(self.ci, admitted)
        for abi, entry in admitted.items():
            with zipfile.ZipFile(self.ci.ROOT / "fat-inputs" / abi / "target.maven.zip") as archive:
                aars = [n for n in archive.namelist() if n.endswith(".aar")]
                self.assertEqual(len(aars), 1)
                self.assertTrue(aars[0].endswith("162-new-2.aar"))
                self.assertEqual(archive.read(aars[0]), entry["aar"].read_bytes())
                self.assertTrue(any(n.endswith("selected.module") for n in archive.namelist()))

    def test_rejects_mixed_family_even_with_valid_checksums(self):
        folder = self.ci.TEMP / "fat-x86_64"
        p = folder / "provenance.json"
        d = json.loads(p.read_text()); d["git"] = "different"; p.write_text(json.dumps(d))
        self.checksums(folder)
        with self.assertRaisesRegex(ValueError, "source family mismatch"):
            fat.validate(self.ci)

    def test_rejects_wrong_abi_even_with_valid_checksums(self):
        folder = self.ci.TEMP / "fat-armeabi-v7a"
        p = fat.selected_aar(folder / "maven")
        with zipfile.ZipFile(p, "w") as archive:
            archive.writestr("jni/arm64-v8a/libxul.so", b"wrong ABI")
        self.checksums(folder)
        with self.assertRaisesRegex(ValueError, "missing/mixed ABI"):
            fat.validate(self.ci)

    def test_rejects_torn_or_incomplete_receipts(self):
        folder = self.ci.TEMP / "fat-arm64-v8a"
        p = folder / "provenance.json"
        p.write_text(p.read_text() + " ")
        with self.assertRaisesRegex(ValueError, "receipt mismatch"):
            fat.validate(self.ci)
        self.checksums(folder)
        (folder / "SHA256SUMS").write_text("")
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            fat.validate(self.ci)

    def test_final_output_rejects_dropped_or_changed_native_library(self):
        admitted = fat.validate(self.ci)
        self.ci.ROOT.mkdir()
        with mock.patch.object(fat, "inputs", return_value={"source": "fixed"}):
            fat.retain(self.ci, admitted)
        def assembled(change=False, drop=False):
            data = io.BytesIO()
            with zipfile.ZipFile(data, "w") as target:
                for abi, entry in admitted.items():
                    with zipfile.ZipFile(entry["aar"]) as source:
                        for name in source.namelist():
                            if drop and name == "jni/x86_64/libmozglue.so":
                                continue
                            value = source.read(name)
                            target.writestr(name, b"changed" if change and name == "jni/arm64-v8a/libxul.so" else value)
            return data
        with zipfile.ZipFile(assembled()) as archive:
            fat.verify_output(self.ci, archive)
        for data in (assembled(change=True), assembled(drop=True)):
            with zipfile.ZipFile(data) as archive, self.assertRaisesRegex(ValueError, "changed/dropped"):
                fat.verify_output(self.ci, archive)

    def test_run_inputs_reject_missing_or_unsafe_identifiers(self):
        values = {f"GV_FAT_{name}_RUN": str(i + 100) for i, name in enumerate(fat.ABIS.values())}
        values.update({f"GV_FAT_{name}_ATTEMPT": "1" for name in fat.ABIS.values()})
        with mock.patch.dict(os.environ, values):
            self.assertEqual(len(fat.inputs()), 3)
            os.environ["GV_FAT_ARMV7_RUN"] = "../other"
            with self.assertRaisesRegex(ValueError, "Invalid native run"):
                fat.inputs()
