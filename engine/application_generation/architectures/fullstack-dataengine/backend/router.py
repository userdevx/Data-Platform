"""Minimal REST router: METHOD + path pattern with {params}."""

from __future__ import annotations

import re
from typing import Any, Callable

Handler = Callable[..., tuple[int, Any]]


class Router:
    def __init__(self) -> None:
        self.routes: list[tuple[str, re.Pattern[str], Handler, bool]] = []

    def add(self, method: str, pattern: str, handler: Handler, auth: bool = True) -> None:
        regex = "^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern) + "$"
        self.routes.append((method.upper(), re.compile(regex), handler, auth))

    def match(self, method: str, path: str):
        for route_method, regex, handler, auth in self.routes:
            found = regex.match(path)
            if found and route_method == method.upper():
                return handler, found.groupdict(), auth
        return None
