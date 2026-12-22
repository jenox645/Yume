"""The server's online translation client, for the CLI.

server/_online.py decides where the key may go and how a service is asked. It is loaded from
its file, so those rules are written once; the CLI does not put server/ on the import path.
"""

from __future__ import annotations

import functools
import importlib.util
from types import ModuleType

from yume.constants import SERVER_DIR


@functools.lru_cache(maxsize=1)
def client() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_yume_online", SERVER_DIR / "_online.py")
    if spec is None or spec.loader is None:
        raise ImportError("server/_online.py is missing — re-extract Yume")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
