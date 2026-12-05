#!/opt/data/profiles/fin/.t212venv/bin/python
"""LLM selector fixture: fails to execute (exit 149, shell "Permission denied").

Reproduces the exact failure the 12/01 08:56 LIVE pipeline hit: the selector
command is a non-executable file, so /bin/sh reports

    /bin/sh: 1: /opt/.../failing-selector.py: Permission denied

and the runner classifies the selector as failed with empty candidates.
"""
import sys

sys.exit(149)
"""