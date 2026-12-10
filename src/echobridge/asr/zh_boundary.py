"""Chinese dictionary word boundaries from the Windows system ICU library."""
import ctypes
from functools import lru_cache


@lru_cache(maxsize=1)
def _system_icu():
    try:
        lib = ctypes.CDLL("icu.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
        lib.ubrk_open.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p,
                                  ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)]
        lib.ubrk_open.restype = ctypes.c_void_p
        lib.ubrk_next.argtypes = [ctypes.c_void_p]
        lib.ubrk_next.restype = ctypes.c_int32
        lib.ubrk_close.argtypes = [ctypes.c_void_p]
        lib.ubrk_close.restype = None
        return lib
    except (OSError, AttributeError):
        return None


def word_boundaries(text: str) -> set[int] | None:
    """Return Python indices. ICU positions count UTF-16 units, including surrogate pairs."""
    lib = _system_icu()
    if lib is None:
        return None
    data = text.encode("utf-16-le")
    status = ctypes.c_int32()
    iterator = lib.ubrk_open(1, b"zh", data, len(data) // 2, ctypes.byref(status))
    if not iterator:
        return None
    try:
        if status.value > 0:
            return None
        offsets = {}
        units = 0
        for index, char in enumerate(text, 1):
            units += 2 if ord(char) > 0xffff else 1
            offsets[units] = index
        boundaries = set()
        while (pos := lib.ubrk_next(iterator)) != -1:
            boundaries.add(offsets[pos])
        return boundaries
    finally:
        lib.ubrk_close(iterator)
