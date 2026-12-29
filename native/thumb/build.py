"""Compila blackthumb.dll: la vista previa de los PDF en el Explorador de Windows.

Uso:
    python native/thumb/build.py               # en Windows (Visual Studio) o en Linux con mingw-w64
    python native/thumb/build.py --test        # además deja thumbtest.exe, el programa de prueba

Solo existe para Windows: en Linux se compila cruzado, para el instalador que se genera con Wine.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
OUTPUT = ROOT / "blackpdf" / "native"

MINGW_TOOLCHAIN = """\
set(CMAKE_SYSTEM_NAME Windows)
set(CMAKE_SYSTEM_PROCESSOR x86_64)
set(CMAKE_C_COMPILER x86_64-w64-mingw32-gcc)
set(CMAKE_RC_COMPILER x86_64-w64-mingw32-windres)
set(CMAKE_FIND_ROOT_PATH /usr/x86_64-w64-mingw32)
set(CMAKE_FIND_ROOT_PATH_MODE_PROGRAM NEVER)
set(CMAKE_FIND_ROOT_PATH_MODE_LIBRARY ONLY)
set(CMAKE_FIND_ROOT_PATH_MODE_INCLUDE ONLY)
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--test", action="store_true", help="copiar también thumbtest.exe")
    parser.add_argument("--build-dir", type=Path, help="carpeta de compilación")
    parser.add_argument("--output", type=Path, default=OUTPUT, help="carpeta de destino")
    args = parser.parse_args()

    if shutil.which("cmake") is None:
        print("Hace falta CMake 3.24 o posterior.", file=sys.stderr)
        return 1

    build = args.build_dir or ROOT / "build" / "native-thumb-windows"
    build.mkdir(parents=True, exist_ok=True)
    configure = ["cmake", "-S", str(HERE), "-B", str(build), "-DCMAKE_BUILD_TYPE=Release"]
    if sys.platform != "win32":
        toolchain = build / "mingw-w64.cmake"
        toolchain.write_text(MINGW_TOOLCHAIN, encoding="utf-8")
        configure.append(f"-DCMAKE_TOOLCHAIN_FILE={toolchain}")
    subprocess.run(configure, check=True)
    subprocess.run(["cmake", "--build", str(build), "--config", "Release", "--parallel"], check=True)

    args.output.mkdir(parents=True, exist_ok=True)
    for name in ("blackthumb.dll", "thumbtest.exe") if args.test else ("blackthumb.dll",):
        built = list(build.rglob(name))
        if not built:
            print(f"No se encontró {name} compilado.", file=sys.stderr)
            return 1
        destination = args.output / name
        shutil.copy2(built[0], destination)
        print(f"Vista previa para Windows: {destination}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
