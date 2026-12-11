#!/usr/bin/env python3
"""aar-parity.py — compare a candidate GeckoView AAR against the stock Mozilla AAR and print a pass/fail table.

Why (user 2026-12-11): the first parity check of a custom engine took a Codex session ~8 hours of one-off commands.
This script repeats the same comparisons in one run so every new engine build can be checked in minutes.

Usage:  python3 tools/aar-parity.py STOCK.aar CANDIDATE.aar [--abis arm64-v8a] [--json out.json]
Checks (each row = SAME / DIFF / MISSING):
  permissions  uses-permission entries in the AAR AndroidManifest.xml (missing = removed capability)
  java-api     public signatures of every class in classes.jar (javap -public); missing = removed public API
  omni-files   entries of assets/omni.ja (Gecko's JS/CSS/HTML/l10n bundle); missing = removed files
  locales      languages in omni.ja (localization/<loc>/ and chrome/<loc>/locale/)
  prefs        pref("name", value) defaults in omni.ja greprefs.js + defaults/pref/*.js (changed = DIFF, not a fail)
  native-libs  jni/<abi>/*.so per requested ABI (default arm64-v8a only, user 2026-12-11)
  native-exports  exported dynamic symbols per .so (pyelftools); missing = removed native entry point
  other-files  every other AAR entry (res/, assets/, ...)
Exit code 1 when anything is MISSING (a removed stock capability); prefs/hash differences alone exit 0.
Needs: python3, javap (JDK), pyelftools. Writes temp files under $TMPDIR only.
"""
import argparse, hashlib, io, json, os, re, subprocess, sys, tempfile, zipfile

try:
    from elftools.elf.elffile import ELFFile
except ImportError:  # native-exports row is skipped, not faked
    ELFFile = None


ABIS = {"arm64-v8a", "armeabi-v7a", "x86_64", "x86"}


class OmniJar:
    """omni.ja reader. Mozilla packages release omni.ja as an "optimized jar" (central directory first) that Python's
    zipfile rejects ("Bad magic number for central directory"); Info-ZIP unzip reads it (verified 2026-12-11 on the
    96a5d24 candidate: 2,336 entries, unzip -p exit 0). Entries for ABIs outside --abis are dropped (stock omni.ja
    carries per-ABI greprefs.js / defaults/pref/<abi>/ files)."""

    def __init__(self, data, tmp, tag, abis):
        self.zip, self.path = None, None
        try:
            self.zip = zipfile.ZipFile(io.BytesIO(data))
            names = self.zip.namelist()
        except zipfile.BadZipFile:
            self.path = os.path.join(tmp, tag + "-omni.ja")
            with open(self.path, "wb") as f:
                f.write(data)
            names = subprocess.run(["unzip", "-Z1", self.path], capture_output=True, text=True).stdout.splitlines()
        self.names = [n for n in names if not (set(n.split("/")) & (ABIS - abis))]

    def namelist(self):
        return self.names

    def read(self, n):
        if self.zip:
            return self.zip.read(n)
        return subprocess.run(["unzip", "-p", self.path, n], capture_output=True).stdout


def omni_zip(aar, tmp, tag, abis):
    names = [n for n in aar.namelist() if n.endswith("omni.ja")]
    return OmniJar(aar.read(names[0]), tmp, tag, abis) if names else None


def perms(aar):
    x = aar.read("AndroidManifest.xml").decode("utf-8", "replace")
    x = re.sub(r"<!--.*?-->", "", x, flags=re.S)   # 96a5d24 comments ACCESS_NETWORK_STATE out; a commented entry is removed
    return set(re.findall(r'uses-permission[^>]*android:name="([^"]+)"', x))


def locales(names):
    out = set()
    for n in names:
        m = re.match(r"^localization/([A-Za-z]{2,3}(?:-[A-Za-z0-9]+)*)/", n) or re.match(r"^chrome/([A-Za-z]{2,3}(?:-[A-Za-z0-9]+)*)/locale/", n)
        if m:
            out.add(m.group(1))
    return out


PREF_RE = re.compile(r'^\s*(?:pref|sticky_pref|lockPref)\(\s*"([^"]+)"\s*,\s*(.+?)\s*\)\s*;', re.M)


def prefs(omni):
    out = {}
    if omni is None:
        return out
    for n in omni.namelist():
        if n.split("/")[-1] == "greprefs.js" or (n.startswith("defaults/pref/") and n.endswith(".js")):
            for k, v in PREF_RE.findall(omni.read(n).decode("utf-8", "replace")):
                out[k] = v
    return out


def java_api(aar, tmp, tag):
    if "classes.jar" not in aar.namelist():
        return {}
    jar = os.path.join(tmp, tag + "-classes.jar")
    with open(jar, "wb") as f:
        f.write(aar.read("classes.jar"))
    with zipfile.ZipFile(jar) as j:
        classes = [n[:-6].replace("/", ".") for n in j.namelist() if n.endswith(".class") and n != "module-info.class"]
    api, cur = {}, None
    for i in range(0, len(classes), 200):  # javap in batches, public members only
        r = subprocess.run(["javap", "-public", "-cp", jar] + classes[i:i + 200], capture_output=True, text=True)
        for line in r.stdout.splitlines():
            if line.startswith("Compiled from"):
                continue
            if re.match(r"^(public |protected |final |abstract |interface |class |enum )", line) and line.rstrip().endswith("{"):
                cur = line.strip(" {")
                api.setdefault(cur, set())
            elif cur and line.strip() not in ("}", ""):
                api[cur].add(line.strip())
    return api


def demangle(names):
    """Rust/C++ export names -> one comparable form. Stock 162 uses Rust v0 mangling (_RNvCs<crate-hash>_...) and a
    from-source build can use legacy (_ZN...17h<hash>E) for the SAME function (96a5d24: 1,304 'missing' + 1,311 'added'
    were these pairs), so names go through c++filt and the legacy ::h<16 hex> hash suffix is dropped."""
    names = sorted(names)
    try:
        out = subprocess.run(["c++filt"], input="\n".join(names), capture_output=True, text=True).stdout.splitlines()
    except FileNotFoundError:
        out = names
    if len(out) != len(names):
        out = names
    # v0 demangles with crate disambiguators ("encoding_rs[b061401c9bb08809]::...") that legacy names lack: drop both
    # and v0 writes inherent impls as "<encoding_rs::Decoder>::f" where legacy writes "encoding_rs::Decoder::f"
    norm = lambda d: re.sub(r"^<([^<> ]+)>::", r"\1::", re.sub(r"\[[0-9a-f]{8,16}\]", "", re.sub(r"::h[0-9a-f]{16}$", "", d)))
    return {n: norm(d) for n, d in zip(names, out)}


def native(aar, abis):
    libs = {}
    for n in aar.namelist():
        m = re.match(r"^jni/([^/]+)/([^/]+\.so)$", n)
        if m and m.group(1) in abis:
            data = aar.read(n)
            exports = None
            if ELFFile is not None:
                elf = ELFFile(io.BytesIO(data))
                sec = elf.get_section_by_name(".dynsym")
                exports = {s.name for s in sec.iter_symbols()
                           if s.name and s["st_shndx"] != "SHN_UNDEF" and s["st_info"]["bind"] in ("STB_GLOBAL", "STB_WEAK")} if sec else set()
            libs[f"{m.group(1)}/{m.group(2)}"] = (hashlib.sha256(data).hexdigest()[:12], exports)
    return libs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("stock"); ap.add_argument("candidate")
    ap.add_argument("--abis", default="arm64-v8a", help="comma list of ABIs to compare (default arm64-v8a)")
    ap.add_argument("--json")
    a = ap.parse_args()
    abis = set(a.abis.split(","))
    rows, details, missing_any = [], {}, False
    with zipfile.ZipFile(a.stock) as s, zipfile.ZipFile(a.candidate) as c, tempfile.TemporaryDirectory() as tmp:
        def row(name, old, new, show_added=True):
            nonlocal missing_any
            miss, add = sorted(old - new), sorted(new - old)
            status = "MISSING" if miss else ("DIFF" if add else "SAME")
            missing_any |= bool(miss)
            rows.append((name, len(old), len(new), status, len(miss), len(add)))
            details[name] = {"missing": miss[:400], "added": add[:400] if show_added else len(add)}

        row("permissions", perms(s), perms(c))
        so, co = omni_zip(s, tmp, "stock", abis), omni_zip(c, tmp, "cand", abis)
        sn, cn = set(so.namelist()) if so else set(), set(co.namelist()) if co else set()
        row("omni-files", sn, cn)
        row("locales", locales(sn), locales(cn))
        sp, cp = prefs(so), prefs(co)
        changed = sorted(k for k in sp.keys() & cp.keys() if sp[k] != cp[k])
        rows.append(("prefs", len(sp), len(cp), "DIFF" if changed or sp.keys() != cp.keys() else "SAME",
                     len(sp.keys() - cp.keys()), len(cp.keys() - sp.keys())))
        details["prefs"] = {"removed": sorted(sp.keys() - cp.keys())[:400], "added": sorted(cp.keys() - sp.keys())[:400],
                            "changed": {k: [sp[k], cp[k]] for k in changed[:400]}}
        sa, ca = java_api(s, tmp, "stock"), java_api(c, tmp, "cand")
        row("java-api", {f"{k} :: {m}" for k, v in sa.items() for m in v} | set(sa), {f"{k} :: {m}" for k, v in ca.items() for m in v} | set(ca))
        sl, cl = native(s, abis), native(c, abis)
        row("native-libs", set(sl), set(cl))
        if ELFFile is None:
            rows.append(("native-exports", 0, 0, "SKIPPED (no pyelftools)", 0, 0))
        else:
            dm = demangle({sym for d in (sl, cl) for _, ex in d.values() for sym in ex})
            se = {f"{lib}:{dm[sym]}" for lib, (_, ex) in sl.items() for sym in ex}
            ce = {f"{lib}:{dm[sym]}" for lib, (_, ex) in cl.items() for sym in ex}
            row("native-exports", se, ce)
        details["native-hashes"] = {lib: [sl.get(lib, ("-",))[0], cl.get(lib, ("-",))[0]] for lib in sorted(set(sl) | set(cl))}
        other = lambda z: {n for n in z.namelist() if not n.startswith("jni/") and n not in ("classes.jar",) and not n.endswith("omni.ja")
                           and not (set(n.split("/")) & (ABIS - abis))}
        row("other-files", other(s), other(c))

    print(f"# AAR parity: {os.path.basename(a.stock)} (stock) vs {os.path.basename(a.candidate)} (candidate), ABIs {sorted(abis)}\n")
    print("| check | stock | candidate | result | missing | added |\n|---|---|---|---|---|---|")
    for r in rows:
        print("| " + " | ".join(str(x) for x in r) + " |")
    for name, d in details.items():
        miss = d.get("missing") or d.get("removed")
        if miss:
            print(f"\n## {name}: missing in candidate (first {min(len(miss), 40)})\n" + "\n".join(f"- {m}" for m in miss[:40]))
    if a.json:
        with open(a.json, "w") as f:
            json.dump({"rows": rows, "details": details}, f, indent=1, default=list)
    print("\nVERDICT:", "FAIL — candidate is missing stock capabilities (see lists above)" if missing_any else "PASS — nothing from stock is missing")
    sys.exit(1 if missing_any else 0)


if __name__ == "__main__":
    main()
