#!/usr/bin/env python3
"""Purpose: apply reviewed overlays and optionally the validated ARM64 native build.

Invocation: python3 tools/stock-overlay.py STOCK.aar OUTPUT.aar --caret-css CSS.
Contract: retain stock classes, permissions, metadata, locales and PDF. Native
bytes remain stock unless --native-root selects the exact validated ARM64 build.
Only those libraries, two omni entries and documented defaults may change;
other ABI libraries are excluded from this ARM64-only candidate.
Inputs and output hashes and every changed entry are written beside the output.
An existing output is never overwritten. Verification: complete decompressed-entry
comparison plus tools/aar-parity.py; runtime acceptance belongs to the CI app job.
"""
import argparse
import copy
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile

import ci


def sha(data):
    return hashlib.sha256(data).hexdigest()


def compiled_flags(data):
    """Purpose: expose compiled capability differences before stock resource overlay.
    Invocation: native donor and stock AppConstants reads below.
    Contract: parse boolean defines only; keys, credentials and branding strings
    never enter this receipt. Do not mask a disabled native feature with stock JS.
    Verification: real stock/original-candidate flags parsed; positive native
    acceptance waits for the selected-source CI publication.
    """
    text = re.sub(r"(?m)^[ \t]*//[^\n]*", "", data.decode())
    flags = {name: value == "true" for name, value in
             re.findall(r"\b([A-Z][A-Z_0-9]*)\s*:\s*(true|false)\s*[,}]", text)}
    assert {"MOZ_TELEMETRY_REPORTING", "MOZ_REQUIRE_SIGNING"} <= flags.keys()
    return flags


def native_inputs(root):
    """Purpose: accept only the selected ARM64 source build as a native donor.
    Invocation: --native-root after CI publishes its complete Maven artifact.
    Contract: exact upstream/patch/configuration/driver identity, all publication
    checksums, one metadata-selected unclassified AAR and ARM64 libraries only.
    Historical snapshots are never picked by directory order. This does not
    assert runtime JNI compatibility; the resulting AAR and app must pass CI.
    Verification: foreign provenance rejection checked; positive native donor
    acceptance waits for the selected source build's CI publication.
    """
    provenance = json.loads((root / "provenance.json").read_text())
    assert provenance == ci.identity(), "Native source/configuration identity mismatch"
    recorded = set()
    for line in (root / "SHA256SUMS").read_text().splitlines():
        expected, name = line.split("  ", 1)
        assert name not in recorded
        recorded.add(name)
        path = (root / name).resolve()
        assert path.is_relative_to(root.resolve()) and path.is_file(), name
        assert ci.digest(path) == expected, name
    assert recorded == {p.relative_to(root).as_posix() for p in root.rglob("*")
                        if p.is_file() and p != root / "SHA256SUMS"}
    selected = []
    for metadata in (root / "maven").rglob("maven-metadata.xml"):
        model = ET.parse(metadata).getroot()
        if model.findtext("groupId") != "org.mozilla.geckoview":
            continue
        for item in model.findall("./versioning/snapshotVersions/snapshotVersion"):
            if item.findtext("extension") == "aar" and item.find("classifier") is None:
                name = model.findtext("artifactId") + "-" + item.findtext("value") + ".aar"
                assert Path(name).name == name
                selected.append(metadata.parent / name)
    assert len(selected) == 1, selected
    assert selected[0].relative_to(root).as_posix() in recorded
    with zipfile.ZipFile(selected[0]) as archive:
        assert archive.testzip() is None
        libraries = {n: archive.read(n) for n in archive.namelist()
                     if n.startswith("jni/") and n.endswith(".so")}
        # Reuse the established optimized-omni reader, including Info-ZIP handling.
        spec = importlib.util.spec_from_file_location("aar_parity", Path(__file__).with_name("aar-parity.py"))
        parity = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(parity)
        with tempfile.TemporaryDirectory() as tmp:
            omni = parity.omni_zip(archive, tmp, "native", {"arm64-v8a"})
            flags = compiled_flags(omni.read("modules/AppConstants.sys.mjs"))
    assert libraries and all(n.startswith("jni/arm64-v8a/") for n in libraries)
    return libraries, {"identity": provenance, "aar_sha256": ci.digest(selected[0]),
                       "aar_name": selected[0].name, "compile_flags": flags}


def overlay(stock, output, css, native_root=None):
    """Purpose: repack using stock ZIP metadata and a bounded explicit change set.
    Invocation: CLI below. Contract: fail on unknown resource layout, duplicate
    entries, invalid ZIPs or an unapproved changed member. With --native-root,
    replace exactly the stock ARM64 library set with the validated native donor.
    Defaults remain overrideable through Feature Flags. Preserve all inputs.
    Verification: read back every output member before returning a receipt.
    """
    if output.exists():
        raise FileExistsError(output)
    input_hash = sha(stock.read_bytes())
    caret = "chrome/toolkit/res/accessiblecaret.css"
    runtime = "chrome/toolkit/content/extensions/parent/ext-runtime.js"
    defaults = "defaults/pref/safari26-overlay.js"
    source_text = ('const { name, vendor, version, appBuildID } = Services.appinfo;\n'
                   '          const info = { name, vendor, version, buildID: appBuildID };')
    target_text = ('const { version, appBuildID } = Services.appinfo;\n'
                   '          const info = { name: "Firefox", vendor: "Mozilla", version, buildID: appBuildID };')
    # Purpose: privacy defaults without removing connection APIs or DRM support.
    # Invocation: Gecko preference initialization; explicit user values win.
    # Contract: these are existing stock prefs; this is not a new native mirror.
    # Verification: output prefs and stock capability inventory compared below.
    prefs = {
        "network.http.speculative-parallel-limit": 0,
        "network.prefetch-next": False,
        "network.dns.disablePrefetch": True,
        "network.dns.disablePrefetchFromHTTPS": True,
        "network.early-hints.preconnect.max_connections": 0,
        "toolkit.telemetry.enabled": False,
        "datareporting.healthreport.uploadEnabled": False,
        "datareporting.policy.dataSubmissionEnabled": False,
    }
    replacements, native_receipt = native_inputs(native_root) if native_root else ({}, None)
    if native_root:
        prefs.update({"webgl.safari26.block-readpixels": False,
                      "privacy.safari26.restrict-chrome-resources": True})
    expected_omni = {}
    with zipfile.ZipFile(stock) as source:
        assert source.testzip() is None
        assert len(source.namelist()) == len(set(source.namelist()))
        stock_libraries = {n for n in source.namelist()
                           if n.startswith("jni/arm64-v8a/") and n.endswith(".so")}
        assert not replacements or set(replacements) == stock_libraries
        with zipfile.ZipFile(io.BytesIO(source.read("assets/omni.ja"))) as original:
            assert original.testzip() is None
            assert len(original.namelist()) == len(set(original.namelist()))
            assert defaults not in original.namelist()
            assert original.read(runtime).decode().count(source_text) == 1
            if native_receipt:
                stock_flags = compiled_flags(original.read("modules/AppConstants.sys.mjs"))
                donor_flags = native_receipt["compile_flags"]
                assert stock_flags.keys() == donor_flags.keys()
                differences = {k: [stock_flags[k], donor_flags[k]] for k in stock_flags
                               if stock_flags[k] != donor_flags[k]}
                assert differences.keys() <= {"MOZILLA_OFFICIAL", "MOZ_OFFICIAL_BRANDING"}, differences
                native_receipt["compile_flag_differences"] = differences
            assert b"safari26-ios-handles" in css
            assert b"safari26-ios-handles" not in original.read(caret)
            new_omni = io.BytesIO()
            with zipfile.ZipFile(new_omni, "w") as target:
                for info in original.infolist():
                    data = original.read(info)
                    if info.filename == caret:
                        data += css
                    elif info.filename == runtime:
                        data = data.decode().replace(source_text, target_text).encode()
                    expected_omni[info.filename] = sha(data)
                    # writestr mutates offsets/CRC; retain the source index for verification.
                    target.writestr(copy.copy(info), data)
                data = ("// Safari26 optional privacy defaults; user values override.\n" +
                        "".join('pref(' + json.dumps(k) + ', ' + json.dumps(v) + ');\n'
                                for k, v in prefs.items())).encode()
                expected_omni[defaults] = sha(data)
                target.writestr(defaults, data)
        dropped = [n for n in source.namelist()
                   if n.startswith("jni/") and not n.startswith("jni/arm64-v8a/")]
        with zipfile.ZipFile(output, "x") as target:
            for info in source.infolist():
                if info.filename not in dropped:
                    data = (new_omni.getvalue() if info.filename == "assets/omni.ja"
                            else replacements[info.filename] if info.filename in replacements
                            else source.read(info))
                    target.writestr(copy.copy(info), data)
        with zipfile.ZipFile(output) as target:
            assert target.testzip() is None
            assert set(target.namelist()) == set(source.namelist()) - set(dropped)
            assert all(target.read(n) == (replacements[n] if n in replacements else source.read(n))
                       for n in target.namelist()
                       if n != "assets/omni.ja")
            native = {n: sha(target.read(n)) for n in target.namelist()
                      if n.startswith("jni/") and n.endswith(".so")}
            with zipfile.ZipFile(io.BytesIO(target.read("assets/omni.ja"))) as result:
                assert result.testzip() is None
                assert {n: sha(result.read(n)) for n in result.namelist()} == expected_omni
    receipt = {"stock_sha256": input_hash, "candidate_sha256": sha(output.read_bytes()),
               "abi": "arm64-v8a", "changed_omni_entries": [caret, runtime, defaults],
               "omni_entries": len(expected_omni), "prefs": prefs,
               "native_sha256": native, "excluded_other_abi_entries": dropped,
               "native_build": native_receipt,
               "caret_css_sha256": sha(css)}
    evidence = output.with_suffix(".overlay.json")
    with evidence.open("x") as stream:
        json.dump(receipt, stream, indent=2)
        stream.write("\n")
    assert json.loads(evidence.read_text()) == receipt
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stock", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--caret-css", type=Path, required=True)
    parser.add_argument("--native-root", type=Path,
                        help="Validated complete ARM64 native publication; omit for stock native bytes")
    args = parser.parse_args()
    overlay(args.stock, args.output, args.caret_css.read_bytes(), args.native_root)
