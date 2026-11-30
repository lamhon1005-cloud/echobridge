"""Coordinate the two local inference stages on the same machine."""
from contextlib import nullcontext
from threading import Lock

_serial = Lock()


def inference_slot(parallel: bool):
    return nullcontext() if parallel else _serial

