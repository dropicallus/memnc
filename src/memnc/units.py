"""Byte units shared by capacity, VRAM probing and transport code.

One definition instead of a ``2**20`` literal in every module: a mismatch
between two of them turns a MiB into something else silently.
"""

from __future__ import annotations

MIB = 1024 * 1024
"""Bytes per mebibyte, the unit every VRAM and model-size field uses."""
