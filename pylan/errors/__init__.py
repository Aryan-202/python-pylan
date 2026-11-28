"""Exception hierarchy for PyLan."""

from pylan.errors.base import PylanException


class ProtocolError(PylanException):
    """Base exception for protocol framing and serialization errors."""


class PayloadTooLargeError(ProtocolError, ValueError):
    """Raised when an incoming frame exceeds the maximum allowed size."""


class TransferError(PylanException):
    """Base exception for file transfer errors."""


class ChecksumMismatchError(TransferError, ValueError):
    """Raised when a received file fails integrity verification."""


__all__: list[str] = [
    "ChecksumMismatchError",
    "PayloadTooLargeError",
    "ProtocolError",
    "PylanException",
    "TransferError",
]
