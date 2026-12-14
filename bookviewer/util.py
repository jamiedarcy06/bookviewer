"""Small generic helpers shared across matching.py and props.py."""
from __future__ import annotations

from typing import Generic, Hashable, TypeVar

T = TypeVar("T", bound=Hashable)


class UnionFind(Generic[T]):
    def __init__(self) -> None:
        self._parent: dict[T, T] = {}

    def find(self, x: T) -> T:
        self._parent.setdefault(x, x)
        while self._parent[x] != x:
            self._parent[x] = self._parent[self._parent[x]]
            x = self._parent[x]
        return x

    def union(self, x: T, y: T) -> None:
        root_x, root_y = self.find(x), self.find(y)
        if root_x != root_y:
            self._parent[root_x] = root_y
