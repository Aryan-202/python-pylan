"""Unit tests for the PyLan exception hierarchy."""

import unittest

from pylan.errors import (
    ChecksumMismatchError,
    PayloadTooLargeError,
    ProtocolError,
    PylanException,
    TransferError,
)


class TestErrorHierarchy(unittest.TestCase):
    """Verify all custom PyLan exceptions inherit from PylanException."""

    def test_exception_inheritance(self) -> None:
        """All exported domain exceptions derive from PylanException."""
        self.assertTrue(issubclass(ProtocolError, PylanException))
        self.assertTrue(issubclass(PayloadTooLargeError, ProtocolError))
        self.assertTrue(issubclass(PayloadTooLargeError, ValueError))
        self.assertTrue(issubclass(TransferError, PylanException))
        self.assertTrue(issubclass(ChecksumMismatchError, TransferError))
        self.assertTrue(issubclass(ChecksumMismatchError, ValueError))

    def test_exception_attributes(self) -> None:
        """Keyword metadata passed to PylanException subclasses persists."""
        err = PayloadTooLargeError("too big", payload_length=999)
        self.assertEqual(str(err), "too big")
        self.assertEqual(err.payload_length, 999)
