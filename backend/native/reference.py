"""Optional historical baseline for offline migration checks only."""
from __future__ import annotations

import ctypes
from functools import lru_cache
import os
from pathlib import Path
import sys

from app.normalization import normalize_item

_NATIVE_DIR = Path(__file__).resolve().parent
_ERRORS = {1: "invalid argument", 2: "invalid UTF-8", 3: "input limit exceeded", 4: "internal native error"}


@lru_cache(maxsize=1)
def _library() -> tuple[ctypes.CDLL | None, str | None]:
    suffix = ".dylib" if sys.platform == "darwin" else ".so"
    path = Path(os.environ.get("PROCURE_NATIVE_LIBRARY", str(_NATIVE_DIR / ("libprocure_search" + suffix))))
    try:
        lib = ctypes.CDLL(str(path))
        lib.procure_search_abi_version.argtypes = []
        lib.procure_search_abi_version.restype = ctypes.c_int
        if lib.procure_search_abi_version() != 1:
            raise RuntimeError("unsupported native ABI version")
        lib.procure_fuzzy_similarity.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p,
                                                ctypes.c_size_t, ctypes.POINTER(ctypes.c_double)]
        lib.procure_fuzzy_similarity.restype = ctypes.c_int
        return lib, None
    except (OSError, AttributeError, RuntimeError) as exc:
        # Do not disclose filesystem paths through the public health endpoint.
        return None, type(exc).__name__


def engine_status() -> dict[str, object]:
    library, error = _library()
    return {"engine": "cpp17-ctypes" if library else "unavailable",
            "native_available": library is not None, "abi_version": 1 if library else None,
            "algorithm": "unicode-osa-token-trigram-v1", "load_error": error}


def fuzzy_similarity(query: str, text: str) -> float:
    qbytes, tbytes = normalize_item(query).encode("utf-8"), normalize_item(text).encode("utf-8")
    library, error = _library()
    if not library:
        raise RuntimeError(f"Reference engine unavailable ({error}); run backend/native/build.py")
    result = ctypes.c_double()
    status = library.procure_fuzzy_similarity(qbytes, len(qbytes), tbytes, len(tbytes), ctypes.byref(result))
    if status:
        raise ValueError(f"Native fuzzy search failed: {_ERRORS.get(status, 'unknown error')}")
    return result.value
