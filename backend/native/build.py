"""Build the actual C++17 shared library used by the Python service."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys


def build() -> Path:
    directory = Path(__file__).resolve().parent
    if sys.platform == "win32":
        raise RuntimeError("Use the Linux Docker build or a C++17-compatible macOS/Linux environment")
    compiler = os.environ.get("CXX") or shutil.which("clang++") or shutil.which("g++")
    if not compiler:
        raise RuntimeError("C++17 compiler not found; install clang++ or g++")
    suffix = ".dylib" if sys.platform == "darwin" else ".so"
    output = directory / ("libprocure_search" + suffix)
    temporary = output.with_suffix(output.suffix + ".building")
    command = [compiler, "-std=c++17", "-O3", "-fPIC", "-Wall", "-Wextra", "-Werror",
               "-dynamiclib" if sys.platform == "darwin" else "-shared",
               str(directory / "search.cpp"), "-o", str(temporary)]
    subprocess.run(command, check=True, timeout=120)
    temporary.replace(output)
    return output


if __name__ == "__main__":
    print(build())
