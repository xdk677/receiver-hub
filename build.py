"""Build a configuration-free portable Windows package from an explicit allowlist."""
from pathlib import Path
import hashlib
import subprocess
import sys
import zipfile
import argparse

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / "build"
DIST = ROOT / "dist"
VERSION = "1.7.0"
APPS = {
    "ReceiverHub": ("launcher.py", True),
    "SerialLanBridge-Hub": ("bridge_entry.py", True),
    "RackAgent": ("agent.py", False),
    "ReceiverCLI": ("devices_cli.py", False),
}
RESOURCES = ("index.html", "dashboard.html", "profiles.html", "rack-plan.html", "site.example.json",
             "devices.example.json", "README.md", "CHANGELOG.md","WatchHub.ps1")


def build(name):
    script, windowed = APPS[name]
    target = BUILD / name
    target.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile",
               "--log-level", "WARN", "--noupx", "--name", name, "--specpath", str(target),
               "--workpath", str(target / "work"), "--distpath", str(target / "bin")]
    if windowed:
        assets = ROOT / "serial_lan_bridge" / "assets"
        command.extend(["--windowed", "--icon", str(assets / "app.ico"),
                        "--add-data", f"{assets};serial_lan_bridge/assets"])
    subprocess.run([*command, str(ROOT / script)], cwd=ROOT, check=True)


def package():
    DIST.mkdir(exist_ok=True)
    archive = DIST / f"ReceiverHub-v{VERSION}-windows-x64.zip"
    files = [BUILD/name/"bin"/(name+".exe") for name in APPS]
    files.extend(ROOT / name for name in RESOURCES)
    temp = archive.with_suffix(".tmp")
    with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as output:
        for path in files:
            output.write(path, "ReceiverHub/" + path.name)
    temp.replace(archive)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (DIST/"SHA256SUMS.txt").write_text(f"{digest}  {archive.name}\n", encoding="ascii")
    print(archive, digest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", choices=[*APPS,"package"])
    choice = parser.parse_args().only
    if choice is None:
        for app in APPS:
            build(app)
        package()
    elif choice == "package":
        package()
    else:
        build(choice)
