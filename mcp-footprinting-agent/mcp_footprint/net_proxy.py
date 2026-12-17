"""Host proxy for downloads.

An explicit ``https_proxy`` wins. Otherwise the shell snippet adopts the proxy
configured on the machine that actually runs the download. The controller's
proxy is not copied onto another host.
"""

from __future__ import annotations

from pathlib import Path

_SNIPPET = Path(__file__).resolve().parents[1] / "drivers" / "_lib" / "use_system_proxy.sh"


def system_proxy_shell() -> str:
    """Shell that exports http(s)_proxy on the host where it runs."""
    try:
        text = _SNIPPET.read_text(encoding="utf-8")
    except OSError:
        return ""
    if text and not text.endswith("\n"):
        text += "\n"
    return text
