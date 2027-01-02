"""
Testing utilities, limits checking, regression baselines, and Pytest plugin.
"""

from __future__ import annotations

from proctrace.testing.baseline import (
    BaselineData,
    BaselineEntry,
    Tolerance,
    compare_entry,
    is_compatible_environment,
    load_baseline,
    parse_tolerance,
    save_baseline,
)
from proctrace.testing.limits import Limits
from typing import Any

try:
    from proctrace.testing import pytest_plugin as _pytest_plugin

    _proctrace_key: Any = _pytest_plugin.PROCTRACE_KEY
    _proctrace_violations_key: Any = _pytest_plugin.PROCTRACE_VIOLATIONS_KEY
    ProctracePlugin = _pytest_plugin.ProctracePlugin
    proctrace_probe = _pytest_plugin.proctrace_probe
    pytest_addoption = _pytest_plugin.pytest_addoption
    pytest_configure = _pytest_plugin.pytest_configure
except ImportError:
    _proctrace_key = None
    _proctrace_violations_key = None
    ProctracePlugin = None
    proctrace_probe = None
    pytest_addoption = None
    pytest_configure = None

PROCTRACE_KEY = _proctrace_key
PROCTRACE_VIOLATIONS_KEY = _proctrace_violations_key

__all__ = [
    "BaselineData",
    "BaselineEntry",
    "Limits",
    "PROCTRACE_KEY",
    "PROCTRACE_VIOLATIONS_KEY",
    "ProctracePlugin",
    "Tolerance",
    "compare_entry",
    "is_compatible_environment",
    "load_baseline",
    "parse_tolerance",
    "proctrace_probe",
    "pytest_addoption",
    "pytest_configure",
    "save_baseline",
]
