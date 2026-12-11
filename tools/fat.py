"""Purpose: validate inputs to Mozilla's canonical fat_aar action, not merge engines.

Invocation: tools/ci.py fat mode. Contract: read exact immutable publications,
select snapshots via Maven metadata, preserve metadata/native bytes, and reject
mixed source families. Existing CI driver owns phases, deadlines and checkpoints.
Verification: fixture tests and actual CI library/locale receipts; no local build.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile


ABIS = {"arm64-v8a": "ARM64", "armeabi-v7a": "ARMV7", "x86_64": "X86"}


def inputs():
    """Purpose: bind immutable workflow run/attempt inputs into checkpoint identity.
    Invocation: initialize/restore. Contract: positive decimal IDs only; no shell
    interpolation. Verification: malformed/missing input rejection tests.
    """
    values = {}
    for abi, name in ABIS.items():
        run = os.environ.get(f"GV_FAT_{name}_RUN", "")
        attempt = os.environ.get(f"GV_FAT_{name}_ATTEMPT", "1")
        if not re.fullmatch(r"[1-9][0-9]*", run) or not re.fullmatch(r"[1-9][0-9]*", attempt):
            raise ValueError("Invalid native run/attempt for " + abi)
        values[abi] = {"run": run, "attempt": attempt}
    return values


def selected_aar(repo):
    """Purpose: select the same concrete snapshot Maven/Gradle resolves.
    Invocation: native input admission. Contract: exactly one version-level
    metadata file and one unclassified AAR selector; historical AARs are excluded
    from the canonical fat input ZIP. Verification: two-generation fixture test.
    """
    metadata = list(Path(repo).glob("org/mozilla/geckoview/geckoview-default-omni/*/maven-metadata.xml"))
    if len(metadata) != 1:
        raise ValueError("Expected one native GeckoView snapshot metadata file")
    doc = ET.parse(metadata[0]).getroot()
    versions = [n.findtext("value") for n in doc.findall("./versioning/snapshotVersions/snapshotVersion")
                if n.findtext("extension") == "aar" and n.find("classifier") is None]
    if len(versions) != 1 or not versions[0] or "/" in versions[0] or ".." in versions[0]:
        raise ValueError("Ambiguous or unsafe AAR snapshot selector")
    aar = metadata[0].parent / ("geckoview-default-omni-" + versions[0] + ".aar")
    if not aar.is_file():
        raise FileNotFoundError(aar)
    return aar


def validate(ci):
    """Purpose: admit three same-family native publications before seed restore.
    Invocation: fat preflight. Contract: exact source/patch/config/l10n/build ID,
    appropriate PGO identity, one ABI per selected AAR and successful ZIP CRCs.
    Verification: mixed-family/wrong-ABI fixture tests and CI provenance receipts.
    """
    family = ci.native_family()
    admitted = {}
    for abi in ABIS:
        folder = ci.TEMP / ("fat-" + abi)
        # Native collect_output writes this receipt over the complete Maven repo
        # and provenance. Reject unsafe receipt paths before reading any file.
        covered = set()
        for line in (folder / "SHA256SUMS").read_text().splitlines():
            expected_hash, name = line.split("  ", 1)
            relative = Path(name)
            if not re.fullmatch(r"[0-9a-f]{64}", expected_hash) or relative.is_absolute() or ".." in relative.parts:
                raise ValueError("Invalid native SHA256SUMS path/hash")
            if ci.digest(folder / relative) != expected_hash:
                raise ValueError("Native publication receipt mismatch: " + name)
            if name in covered:
                raise ValueError("Duplicate native checksum receipt path")
            covered.add(name)
        actual_files = {p.relative_to(folder).as_posix() for p in folder.rglob("*")
                        if p.is_file() and p.name != "SHA256SUMS"}
        if not covered or covered != actual_files:
            raise ValueError("Incomplete native publication checksum receipt")
        provenance = json.loads((folder / "provenance.json").read_text())
        if any(provenance.get(k) != v for k, v in family.items()):
            raise ValueError("Native source family mismatch: " + abi)
        if provenance.get("root") != str(ci.ROOT) or provenance.get("abi") != abi or provenance.get("pgo_sha256") != (
                ci.PGO_SHA256 if abi == "arm64-v8a" else None):
            raise ValueError("Native ABI/profile mismatch: " + abi)
        repo = folder / "maven"
        aar = selected_aar(repo)
        with zipfile.ZipFile(aar) as archive:
            if archive.testzip() is not None:
                raise ValueError("Corrupt native AAR")
            libs = [n for n in archive.namelist() if n.startswith("jni/") and n.endswith(".so")]
            if f"jni/{abi}/libxul.so" not in libs or any(not n.startswith(f"jni/{abi}/") for n in libs):
                raise ValueError("Native input has missing/mixed ABI: " + abi)
            hashes = {n: hashlib.sha256(archive.read(n)).hexdigest() for n in libs}
        admitted[abi] = {"repo": repo, "aar": aar, "identity": provenance,
                         "aar_sha256": ci.digest(aar), "native_sha256": hashes}
    return admitted


def retain(ci, admitted):
    """Purpose: retain canonical Maven ZIP inputs beside the copied native seed.
    Invocation: once after seed restore. Contract: preserve all Maven metadata,
    include only the selected AAR generation, never change native bytes. The
    existing full-root snapshot retains these inputs on every handoff/failure.
    Verification: read back every ZIP and hash the selected AAR again.
    """
    records = {"runs": inputs(), "artifacts": {}}
    for abi, entry in admitted.items():
        target = ci.ROOT / "fat-inputs" / abi / "target.maven.zip"
        target.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(target, "w", zipfile.ZIP_STORED) as archive:
            for path in sorted(entry["repo"].rglob("*")):
                if path.is_file() and (path.suffix != ".aar" or path == entry["aar"]):
                    archive.write(path, "maven/" + path.relative_to(entry["repo"]).as_posix())
        with zipfile.ZipFile(target) as archive:
            aars = [n for n in archive.namelist() if n.endswith(".aar")]
            if archive.testzip() is not None or len(aars) != 1 or hashlib.sha256(
                    archive.read(aars[0])).hexdigest() != entry["aar_sha256"]:
                raise ValueError("Canonical Maven ZIP readback mismatch")
        records["artifacts"][abi] = {k: entry[k] for k in ("identity", "aar_sha256", "native_sha256")}
        records["artifacts"][abi]["maven_zip_sha256"] = ci.digest(target)
    ci.save(ci.ROOT / "fat-inputs.json", records)


def verify_output(ci, archive):
    """Purpose: prove final assembly preserved every admitted native library.
    Invocation: collect_output before publication receipt. Contract: exact native
    path/hash set; canonical fat_aar owns Java/resource compatibility separately.
    Verification: dropped/changed library fixture tests and CI output receipt.
    """
    record = json.loads((ci.ROOT / "fat-inputs.json").read_text())
    expected = {name: value for entry in record["artifacts"].values()
                for name, value in entry["native_sha256"].items()}
    actual = {name: hashlib.sha256(archive.read(name)).hexdigest() for name in archive.namelist()
              if name.startswith("jni/") and name.endswith(".so")}
    if expected != actual:
        raise ValueError("Final fat AAR changed/dropped a native input")
