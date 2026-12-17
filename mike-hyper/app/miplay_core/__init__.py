"""miplay_core — MiPlay receive + local ALSA + Xiaomi speaker fanout kernel.

Standard library only for the audio path.  ``miservice`` is imported lazily
by :mod:`miplay_core.xiaomi` and is never required for the local/mock demo.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
