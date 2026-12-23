"""Every rate-limited route takes ``response: Response``.

The limiter has headers on, and slowapi writes them into that parameter; without it the
handler's work is done (a photo saved) and the request still ends in a 500.
"""
import importlib
import inspect

from starlette.responses import Response

import app.main  # noqa: F401  (registers every route with the limiter)
from app.core.limiter import limiter


def test_rate_limited_routes_take_a_response():
    limited = list(limiter._route_limits)
    assert limited, "no rate-limited routes found: the check reads the wrong registry"
    missing = []
    for name in limited:
        module, _, function = name.rpartition(".")
        endpoint = getattr(importlib.import_module(module), function)
        if not any(p.annotation is Response for p in inspect.signature(endpoint).parameters.values()):
            missing.append(name)
    assert not missing, f"rate-limited without `response: Response`: {missing}"
