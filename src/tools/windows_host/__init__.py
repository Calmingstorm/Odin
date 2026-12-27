"""Windows PCs as remote hosts.

Nothing here runs for a Linux, macOS or local host: every route in begins with ``runs_windows``.
The programs in ``on_pc`` are not modules of Odin. They are text it sends to the PC, whose own
Python runs them, so nothing is installed there.
"""

from __future__ import annotations

from ..ssh import is_local_address


def runs_windows(host: object) -> bool:
    """Whether a host is a Windows PC reached over SSH: a target, or a resolved (address, user,
    os). Odin's own computer never is one, whatever its entry says."""
    if isinstance(host, tuple):
        address, host_os = host[0], host[2]
    else:
        address, host_os = getattr(host, "address", ""), getattr(host, "os", "")
    return host_os == "windows" and not is_local_address(address)
