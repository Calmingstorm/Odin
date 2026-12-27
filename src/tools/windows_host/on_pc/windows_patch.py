"""``apply_patch`` on a Windows PC, taken from Odin Desktop.

``transport.py`` sends this text with ``apply_patch.py`` itself, which stays the program Linux
and macOS hosts get. That module's file primitives are replaced here with Windows ones:
:class:`~.windows_dirfd.WindowsOs` as its ``os``, a Windows root and labels for its folder
registry, and a rename that never replaces. ``apply_plan`` then runs unchanged and the same
JSON envelope is printed. The names it is loaded under are Desktop's (``patch_call``).

The patch runs in a process of its own: a connection that ends halfway leaves it to finish.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

if sys.platform != "win32":
    raise ImportError("this program runs on the Windows PC, not in Odin")


def install(apply_patch):
    """``apply_patch``'s Windows primitives, only in this process (which exists for one patch)."""
    from . import windows_dirfd

    shim = windows_dirfd.WindowsOs()
    apply_patch.os = shim
    apply_patch._DirectoryRegistry.__init__ = windows_dirfd.directory_registry_init
    apply_patch._DirectoryRegistry.display = windows_dirfd.directory_registry_display
    apply_patch._artifact_paths = windows_dirfd.artifact_paths
    apply_patch._same_inode_as_fd = windows_dirfd.same_inode_as_fd
    return shim


def envelope(apply_patch, shim, root: str, plan_text: str) -> dict:
    """The Linux runner's envelope for one plan. Retained artifacts whose privacy isn't
    verified are named in the error, the text the tool shows, and in the failures, beside
    the rollback's own: never listed as the private recovery artifacts."""
    from . import windows_dirfd

    try:
        plan = json.loads(plan_text)
        changed = apply_patch.apply_plan(root, plan,
                                         rename_noreplace=windows_dirfd.rename_noreplace)
        return {"ok": True, "changed": changed}
    except apply_patch.PatchRollbackError as exc:
        unverified = [f"{label} ({reason})" for label, reason in shim.unverified]
        error = str(exc) + (
            "; retained without verified privacy: " + "; ".join(unverified) if unverified else "")
        return {"ok": False, "error": error, "rollback_failed": True,
                "rollback_failures": [*exc.failures, *unverified],
                "recovery_artifacts": exc.recovery_artifacts}
    except BaseException as exc:  # noqa: BLE001 - the Linux runner's envelope, every failure
        error = f"{type(exc).__name__}: {exc}"
        if shim.unverified:
            error += "; retained without verified privacy: " + "; ".join(
                f"{label} ({reason})" for label, reason in shim.unverified)
        return {"ok": False, "error": error, "rollback_failed": False}


def main(request: dict, again) -> None:
    from . import apart

    if request.get("apart"):
        from ...tools import apply_patch  # type: ignore[import-not-found]  # see patch_call

        result = envelope(apply_patch, install(apply_patch), request["root"], request["plan"])
        os.write(1, json.dumps(result, ensure_ascii=True, separators=(",", ":")).encode("ascii"))
        return
    os.write(1, b"\n" + request["marker"].encode("ascii") + b"\n")
    process = apart.start(*again({**request, "apart": True}),
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    output = process.stdout.read()
    code = process.wait()
    sys.stdout.buffer.write(output)
    sys.stdout.flush()
    sys.exit(code)
