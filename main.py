"""Launcher in the project root: ``python main.py`` starts the GUI.

It delegates to :func:`p_mail_client.main.main` (the same entry point as
``python -m p_mail_client``), so config.json / cache / extensions are
looked up relative to the project root.
"""

from __future__ import annotations

from p_mail_client.main import main

if __name__ == "__main__":
    raise SystemExit(main())
