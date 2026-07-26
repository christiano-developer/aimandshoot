"""aimandshoot — Structured episodic AI coding agent. An architect model plans, a builder model executes."""

try:
    from importlib.metadata import version, PackageNotFoundError
    try:
        __version__ = version("aimandshoot")
    except PackageNotFoundError:
        __version__ = "0.1.0"  # fallback for editable / dev installs
except ImportError:
    __version__ = "0.1.0"
