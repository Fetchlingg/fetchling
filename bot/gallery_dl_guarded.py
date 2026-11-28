"""Run gallery-dl with the bot's network guard: no connections to private, loopback or link-local
addresses (redirects included), except the owner's proxy. Started by photos.py as its own process."""

from __future__ import annotations

import os
import sys

from .netguard import install_connect_guard


def main() -> None:
    install_connect_guard([os.environ.get("FETCHLING_PROXY") or None])
    from gallery_dl import main as gdl_main

    sys.argv[0] = "gallery-dl"
    sys.exit(gdl_main())


if __name__ == "__main__":
    main()
