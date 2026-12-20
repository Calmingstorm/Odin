"""Keep low-level I/O fakes out of pytest, its workers and other threads."""

from types import SimpleNamespace


def patch_module(monkeypatch, owner, name, **overrides):
    """Replace only the import binding on owner, retaining constants and prior fakes.

    Even between the test body and fixture teardown pytest 9.2's fd capture
    calls os.fstat. Patching owner.os.fstat would intercept that call too.
    """
    local = SimpleNamespace(**vars(getattr(owner, name)))
    for key, value in overrides.items():
        monkeypatch.setattr(local, key, value)
    monkeypatch.setattr(owner, name, local)
