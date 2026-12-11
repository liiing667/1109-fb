"""Defines the base constance backend."""

from abc import ABC
from abc import abstractmethod
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class StoredValue:
    """
    A backend read result that preserves presence separately from the value.

    ``get()`` remains compatible with the historical contract and returns
    ``None`` for both a missing key and a stored ``None``.  State-aware callers
    use ``exists`` so an explicitly stored empty value (including ``""`` and
    ``None``) is never confused with an unset configuration key.
    """

    exists: bool
    value: Any = None

    @classmethod
    def absent(cls) -> "StoredValue":
        return cls(exists=False)

    @classmethod
    def present(cls, value: Any) -> "StoredValue":
        return cls(exists=True, value=value)


class Backend(ABC):
    @abstractmethod
    def get(self, key):
        """
        Get the key from the backend store and return the value.
        Return None if not found.
        """
        ...

    @abstractmethod
    async def aget(self, key):
        """
        Get the key from the backend store and return the value.
        Return None if not found.
        """
        ...

    @abstractmethod
    def mget(self, keys):
        """
        Get the keys from the backend store and return a dict mapping
        each found key to its value. Return an empty dict if no keys
        are provided or none are found.
        """
        ...

    @abstractmethod
    async def amget(self, keys):
        """
        Get the keys from the backend store and return a dict mapping
        each found key to its value. Return an empty dict if no keys
        are provided or none are found.
        """
        ...

    def get_state(self, key):
        """Return presence and decoded value for one key.

        The default implementation uses the batch read path, allowing custom
        backends to remain compatible without implementing a separate API.
        """
        values = self.mget([key])
        if key in values:
            return StoredValue.present(values[key])
        return StoredValue.absent()

    async def aget_state(self, key):
        """Async counterpart of :meth:`get_state`."""
        values = await self.amget([key])
        if key in values:
            return StoredValue.present(values[key])
        return StoredValue.absent()

    @abstractmethod
    def set(self, key, value):
        """Add the value to the backend store given the key."""
        ...

    @abstractmethod
    async def aset(self, key, value):
        """Add the value to the backend store given the key."""
        ...
