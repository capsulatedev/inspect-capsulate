"""Capsulate sandboxes for Inspect AI: `Task(sandbox="capsulate")` runs each sample in its own Capsulate capsule."""

from inspect_capsulate._version import __version__
from inspect_capsulate.sandbox import CapsulateSandboxConfig, CapsulateSandboxEnvironment

__all__ = ["CapsulateSandboxConfig", "CapsulateSandboxEnvironment", "__version__"]
