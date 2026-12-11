#!/usr/bin/env python3
"""Purpose: apply selected non-native changes to the complete stock ARM64 engine.

Invocation: python3 tools/stock-overlay.py STOCK.aar OUTPUT.aar --caret-css CSS.
Contract: retain stock classes, permissions, metadata, locales, PDF and all ARM64
native bytes. Only the two named omni entries and documented default preferences
may change; other ABI libraries are excluded from this ARM64-only candidate.
Inputs and output hashes and every changed entry are written beside the output.
An existing output is never overwritten. Verification: complete decompressed-entry
comparison plus tools/aar-parity.py; runtime acceptance belongs to the CI app job.
"""
import argparse
import copy
import hashlib
import io
import json
from pathlib import Path
import zipfile


def sha(data):
    return hashlib.sha256(data).hexdigest()


def overlay(stock, output, css):
    """Purpose: repack using stock ZIP metadata and a bounded explicit change set.
    Invocation: CLI below. Contract: fail on unknown resource layout, duplicate
    entries, invalid ZIPs or a changed stock capability. Defaults are ordinary
    prefs and remain overrideable through Feature Flags. Preserve the input.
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
    }
    expected_omni = {}
    with zipfile.ZipFile(stock) as source:
        assert source.testzip() is None
        assert len(source.namelist()) == len(set(source.namelist()))
        with zipfile.ZipFile(io.BytesIO(source.read("assets/omni.ja"))) as original:
            assert original.testzip() is None
            assert len(original.namelist()) == len(set(original.namelist()))
            assert defaults not in original.namelist()
            assert original.read(runtime).decode().count(source_text) == 1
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
                    target.writestr(copy.copy(info), new_omni.getvalue() if info.filename == "assets/omni.ja"
                                    else source.read(info))
        with zipfile.ZipFile(output) as target:
            assert target.testzip() is None
            assert set(target.namelist()) == set(source.namelist()) - set(dropped)
            assert all(target.read(n) == source.read(n) for n in target.namelist()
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
    args = parser.parse_args()
    overlay(args.stock, args.output, args.caret_css.read_bytes())
