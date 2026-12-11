#!/usr/bin/env python3
"""Purpose: publish the stock overlay with Mozilla's complete dependency metadata.
Invocation: stock-overlay.yml: AAR POM MODULE MAVEN_ROOT VERSION.
Contract: change module identity/AAR hashes and add its relocated capability;
keep stock dependency variants, capabilities and SCM pin. Refuse existing outputs.
Verification: compare every dependency list and read back all published files.
"""
import copy
import hashlib
import json
from pathlib import Path
import shutil
import sys
import xml.etree.ElementTree as ET


def publish(aar, pom, module, root, version):
    """Purpose: preserve the real stock Maven graph for an isolated test coordinate.
    Invocation: CLI below after overlay byte verification.
    Contract: no snapshot selection or transitive replacement; exact files and
    checksums belong to one immutable CI output. Stock coordinates stay unchanged.
    Verification: output component, dependencies, byte hashes and XML readback.
    """
    artifact = "geckoview-default-omni"
    target = root / "org/mozilla/geckoview" / artifact / version
    target.mkdir(parents=True, exist_ok=False)
    name = artifact + "-" + version
    data = aar.read_bytes()
    hashes = {a: hashlib.new(a, data).hexdigest() for a in ("sha512", "sha256", "sha1", "md5")}
    original = json.loads(module.read_text())
    model = copy.deepcopy(original)
    assert model["component"]["group"] == "org.mozilla.geckoview"
    assert model["component"]["module"] == "geckoview"
    assert model["component"]["version"] == "162.0.20261204170453"
    model["component"].update(module=artifact, version=version)
    for variant in model["variants"]:
        assert len(variant["files"]) == 1 and variant["files"][0]["url"].endswith(".aar")
        variant["files"][0].update(name=name + ".aar", url=name + ".aar", size=len(data), **hashes)
        # Purpose: make the relocated module selectable by its own coordinate.
        # Invocation: Gradle variant selection, before dependencies are resolved.
        # Contract: explicit capabilities suppress the implicit default; preserve
        # stock conflict detection and add this coordinate alongside it.
        # Verification: each written variant must declare the relocated capability.
        variant.setdefault("capabilities", []).append({"group": "org.mozilla.geckoview",
                                                       "name": artifact, "version": version})
    ns = {"m": "http://maven.apache.org/POM/4.0.0"}
    tree = ET.parse(pom)
    assert tree.find("m:artifactId", ns).text == "geckoview"
    assert tree.find("m:version", ns).text == "162.0.20261204170453"
    tree.find("m:artifactId", ns).text = artifact
    tree.find("m:version", ns).text = version
    # Keep Gradle's metadata marker and all original formatting/dependency bytes.
    pom_text = pom.read_text().replace("<artifactId>geckoview</artifactId>",
                                     "<artifactId>" + artifact + "</artifactId>", 1)
    pom_text = pom_text.replace("<version>162.0.20261204170453</version>",
                                "<version>" + version + "</version>", 1)
    (target / (name + ".pom")).write_text(pom_text)
    (target / (name + ".module")).write_text(json.dumps(model, indent=2) + "\n")
    shutil.copyfile(aar, target / (name + ".aar"))
    assert ET.tostring(ET.parse(target / (name + ".pom")).getroot()) == ET.tostring(tree.getroot())
    assert [v.get("dependencies") for v in model["variants"]] == [v.get("dependencies") for v in original["variants"]]
    written = json.loads((target / (name + ".module")).read_text())
    assert written == model
    assert all({"group": "org.mozilla.geckoview", "name": artifact, "version": version}
               in v["capabilities"] for v in written["variants"])
    for file in list(target.iterdir()):
        for algorithm in hashes:
            side = Path(str(file) + "." + algorithm)
            side.write_text(hashlib.new(algorithm, file.read_bytes()).hexdigest())
            assert side.read_text() == hashlib.new(algorithm, file.read_bytes()).hexdigest()
    assert (target / (name + ".aar")).read_bytes() == data
    coordinate = "org.mozilla.geckoview:" + artifact + ":" + version
    (root / "coordinate.txt").write_text(coordinate + "\n")
    print(coordinate)


if __name__ == "__main__":
    publish(*(Path(a) for a in sys.argv[1:5]), sys.argv[5])
