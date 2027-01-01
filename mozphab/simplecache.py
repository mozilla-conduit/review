# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.
from __future__ import annotations

from typing import Any


class SimpleCache:
    """Simple key/value store with all lowercase keys."""

    def __init__(self) -> None:
        self._cache = {}

    def __contains__(self, key: str) -> bool:
        return key.lower() in self._cache

    def get(self, key: str) -> Any:
        return self._cache.get(key.lower())

    def set(self, key: str, value: Any) -> None:
        self._cache[key.lower()] = value

    def delete(self, key: str) -> None:
        if key in self:
            del self._cache[key.lower()]

    def reset(self) -> None:
        self._cache = {}
