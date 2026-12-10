"""Bound the bytes pdfminer may inflate while reading one untrusted PDF.

pdfminer decodes stream filters with unbounded calls (``zlib.decompress`` and friends), so a small
upload can expand into gigabytes (a "decompression bomb"). The 5 MB upload cap only limits the
compressed size. This module replaces the decoders pdfminer looks up in ``pdfminer.pdftypes`` with
versions that charge every decoded byte against a per-document budget and raise ``FileRejected``
before the limit is exceeded. Call ``pdf_decode_budget()`` around every pdfminer/pdfplumber use.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from io import BytesIO
import zlib

from pdfminer import lzw, pdftypes

from sourcing.inbound_files import FileRejected

MAX_DECODED_BYTES = 64 * 1024**2
# Run-length decoding expands at most 128x; check that bound before allocating anything.
_RUNLENGTH_MAX_RATIO = 128
_LIMIT_CODE = "PDF_DECOMPRESSION_LIMIT"

_budget: ContextVar[list[int] | None] = ContextVar("pdf_decode_budget", default=None)


@contextmanager
def pdf_decode_budget(limit: int = MAX_DECODED_BYTES):
    token = _budget.set([limit])
    try:
        yield
    finally:
        _budget.reset(token)


def _remaining() -> list[int]:
    budget = _budget.get()
    # Outside an explicit budget each call still gets its own cap, so no path is ever unbounded.
    return budget if budget is not None else [MAX_DECODED_BYTES]


def _charge(size: int) -> None:
    remaining = _remaining()
    if size > remaining[0]:
        raise FileRejected(_LIMIT_CODE)
    remaining[0] -= size


class _BoundedDecompressor:
    def __init__(self):
        self._inner = zlib.decompressobj()

    def decompress(self, data, max_length=0):
        allowance = _remaining()[0]
        out = self._inner.decompress(data, allowance + 1)
        _charge(len(out))
        return out

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _BoundedZlib:
    """Drop-in for the ``zlib`` names pdfminer.pdftypes uses (decompress, decompressobj, error)."""

    error = zlib.error

    @staticmethod
    def decompress(data, *args, **kwargs):
        inflater = zlib.decompressobj()
        allowance = _remaining()[0]
        out = inflater.decompress(data, allowance + 1)
        _charge(len(out))
        if not inflater.eof:
            # Same outcome as zlib.decompress on a truncated stream; pdfminer then tries its
            # corrupted-data fallback, which is bounded by decompressobj above.
            raise zlib.error("Error -5 while decompressing data: incomplete or truncated stream")
        return out

    @staticmethod
    def decompressobj(*args, **kwargs):
        return _BoundedDecompressor()

    def __getattr__(self, name):
        return getattr(zlib, name)


def _lzwdecode(data: bytes) -> bytes:
    chunks = []
    for chunk in lzw.LZWDecoder(BytesIO(data)).run():
        _charge(len(chunk))
        chunks.append(chunk)
    return b"".join(chunks)


def _make_rldecode(original):
    def _rldecode(data: bytes) -> bytes:
        if len(data) * _RUNLENGTH_MAX_RATIO > _remaining()[0]:
            raise FileRejected(_LIMIT_CODE)
        out = original(data)
        _charge(len(out))
        return out
    return _rldecode


def _reject_fax(*args, **kwargs):
    # CCITT fax images carry no text layer; their decoded size is set by attacker-chosen parameters.
    raise FileRejected("PDF_UNSUPPORTED_FILTER")


def _install() -> None:
    if getattr(pdftypes, "_cargoai_bounded", False):
        return
    pdftypes.zlib = _BoundedZlib()
    pdftypes.lzwdecode = _lzwdecode
    pdftypes.rldecode = _make_rldecode(pdftypes.rldecode)
    pdftypes.ccittfaxdecode = _reject_fax
    pdftypes._cargoai_bounded = True


_install()
