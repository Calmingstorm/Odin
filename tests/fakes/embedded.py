"""Isolate imports and builtins for in-process embedded-script fixtures."""

import builtins
from importlib import import_module
from types import SimpleNamespace

from tests.fakes.stdlib import patch_module


def embedded_globals(monkeypatch, *, open_file, **module_overrides):
    modules = SimpleNamespace()
    for name, overrides in module_overrides.items():
        setattr(modules, name, import_module(name))
        patch_module(monkeypatch, modules, name, **overrides)

    def import_local(name, globals=None, locals=None, fromlist=(), level=0):
        if level == 0 and name in module_overrides:
            return getattr(modules, name)
        return builtins.__import__(name, globals, locals, fromlist, level)

    return {"__builtins__": dict(vars(builtins), __import__=import_local, open=open_file)}
