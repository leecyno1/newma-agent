"""Build a local Mac app with an existing, trusted Electron distribution."""
import argparse
import hashlib
import json
import os
import plistlib
import re
import shutil
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = ["app/agents.py", "app/workspace.py", "app/server.py", "app/bundles.py", "app/linked.py",
         "desktop/preload.cjs",
         "app/ui/index.html", "app/ui/style.css", "app/ui/app.js", "desktop/main.cjs", "LICENSE"]


def icon():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    def pixel(x, y):
        if max(abs(x), abs(y)) > .93 or max(abs(x) - .53, 0)**2 + max(abs(y) - .53, 0)**2 > .4**2:
            return b"\0\0\0\0"
        if abs(y) < .48 and abs(x) < .46 and (abs(x) > .23 or abs(y - 1.34*x) < .21):
            return bytes((195, 239, 171, 255))
        return bytes((18, 62, 52, 255))

    layers = bytearray()
    for kind, size in [(b"icp4", 16), (b"icp5", 32), (b"ic07", 128), (b"ic08", 256), (b"ic09", 512)]:
        rows = [b"\0" + b"".join(pixel((2*x+1)/size-1, (2*y+1)/size-1) for x in range(size))
                for y in range(size)]
        png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
        png += chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b"")
        layers.extend(kind + struct.pack(">I", len(png)+8) + png)
    return b"icns" + struct.pack(">I", len(layers)+8) + layers


def build(dist, destination):
    if (dist / "version").read_text().strip().lstrip("v") != "39.8.5":
        raise SystemExit("Expected Electron 39.8.5")
    version = re.search(r'^VERSION = "([\d.]+)"', (ROOT / "app/server.py").read_text(), re.M)[1]
    if destination.suffix != ".app" or os.path.lexists(destination):
        raise SystemExit("Choose an unused .app path")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as stage:
        bundle = Path(stage) / "Newma.app"
        subprocess.run(["/usr/bin/ditto", dist / "Electron.app", bundle], check=True)
        contents = bundle / "Contents"
        resources = contents / "Resources"
        (resources / "default_app.asar").unlink()
        (resources / "electron.icns").write_bytes(icon())
        for name in ["LICENSE", "LICENSES.chromium.html"]:
            shutil.copyfile(dist / name, resources / ("Electron-" + name))
        app = resources / "app"
        hashes = {}
        for filename in FILES:
            src = ROOT / filename
            if src.is_symlink() or src.resolve() != src or not src.is_file():
                raise SystemExit("Invalid build input")
            target = app / ("main.cjs" if filename == "desktop/main.cjs" else filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
            hashes[filename] = hashlib.sha256(target.read_bytes()).hexdigest()
        (app / "build.json").write_text(json.dumps(hashes, indent=2))
        (app / "package.json").write_text(json.dumps(dict(name="newma-agent", productName="Newma",
                                                        version=version, main="main.cjs")))
        (contents / "MacOS/Electron").rename(contents / "MacOS/Newma")
        info = contents / "Info.plist"
        props = plistlib.loads(info.read_bytes())
        props.pop("ElectronAsarIntegrity", None)
        props.update(CFBundleIdentifier="uk.newma.agent", CFBundleDisplayName="Newma", CFBundleName="Newma",
                     CFBundleExecutable="Newma", CFBundleVersion=version, CFBundleShortVersionString=version)
        info.write_bytes(plistlib.dumps(props))
        subprocess.run(["/usr/bin/codesign", "--force", "--deep", "--sign", "-", bundle], check=True)
        subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", bundle], check=True)
        if os.path.lexists(destination):
            raise SystemExit("Destination now in use")
        bundle.rename(destination)
        print(version, hashlib.sha256((destination / "Contents/Resources/app/build.json").read_bytes()).hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("electron_dist", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    build(args.electron_dist.absolute(), args.output.absolute())
