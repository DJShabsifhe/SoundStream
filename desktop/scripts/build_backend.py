#!/usr/bin/env python3
"""Build the SoundStream Python backend with PyInstaller.

The resulting onedir bundle is placed in desktop/backend-dist/soundstream-backend/.
electron-builder copies that folder into the Electron app's resources/backend/.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

DESKTOP_DIR = Path(__file__).resolve().parents[1]
ROOT_DIR = DESKTOP_DIR.parent
VENV_DIR = DESKTOP_DIR / ".build-venv"
DIST_DIR = DESKTOP_DIR / "backend-dist"
WORK_DIR = DESKTOP_DIR / ".pyinstaller-build"
SPEC_DIR = DESKTOP_DIR / ".pyinstaller-spec"


def venv_python(venv_dir: Path) -> Path:
    if sys.platform == "win32":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def clean_env() -> dict:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run(cmd, cwd=None):
    print("+", " ".join(str(c) for c in cmd))
    subprocess.run(cmd, cwd=cwd, env=clean_env(), check=True)


def main():
    py = venv_python(VENV_DIR)
    if not py.exists():
        print(f"[1/4] Creating build venv: {VENV_DIR}")
        run([sys.executable, "-m", "venv", str(VENV_DIR)])
    else:
        print(f"[1/4] Using existing build venv: {VENV_DIR}")

    print("[2/4] Installing desktop backend dependencies...")
    run([str(py), "-m", "pip", "install", "--upgrade", "pip"])
    run([str(py), "-m", "pip", "install", "-r", str(DESKTOP_DIR / "requirements-desktop.txt")])

    print("[3/4] Building backend executable with PyInstaller...")
    if DIST_DIR.exists():
        shutil.rmtree(DIST_DIR)
    if WORK_DIR.exists():
        shutil.rmtree(WORK_DIR)
    if SPEC_DIR.exists():
        shutil.rmtree(SPEC_DIR)

    add_data = f"{ROOT_DIR / 'static'}{os.pathsep}static"
    args = [
        str(py), "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--name", "soundstream-backend",
        "--distpath", str(DIST_DIR),
        "--workpath", str(WORK_DIR),
        "--specpath", str(SPEC_DIR),
        "--paths", str(ROOT_DIR),
        "--add-data", add_data,
        "--hidden-import", "engineio.async_drivers.threading",
        "--collect-all", "flask_socketio",
        "--collect-all", "socketio",
        "--collect-all", "engineio",
        "--collect-all", "soundcard",
        str(ROOT_DIR / "web_sender.py"),
    ]
    run(args, cwd=ROOT_DIR)

    print("[4/4] Checking output...")
    exe_name = "soundstream-backend.exe" if sys.platform == "win32" else "soundstream-backend"
    exe_path = DIST_DIR / "soundstream-backend" / exe_name
    if not exe_path.exists():
        raise SystemExit(f"Backend executable not found: {exe_path}")
    print(f"Backend built: {exe_path}")


if __name__ == "__main__":
    main()
