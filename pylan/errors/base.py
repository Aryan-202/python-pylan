"""Exception handling module for pylan"""

from typing import Any


class PylanException(Exception):
    """root exception for all pylan related failures."""

    def __init__(self, message: str, *args: Any, **kwargs: Any) -> None:
        super().__init__(message, *args)

        for key, value in kwargs.items():
            setattr(self, key, value)
