"""Atlas local-model discovery: hardware, catalogue, estimator, installer,
runtime manager, probes, benchmark, catalogue update.

The proxy process must never import this package. Submodules beyond
hardware/estimator are lazy (PEP 562) so importing the package stays
cheap and partial installs fail per-module with a clear error.
"""
from .estimator import compare_fit_params, estimate, rate_catalogue
from .hardware import detect_hardware, summarize

_LAZY = ("catalogue", "installer", "runtime_manager", "probes",
         "benchmark", "catalogue_update", "descriptor", "hf", "sources",
         "browser", "deployment", "progress")

__all__ = ["detect_hardware", "summarize", "estimate", "rate_catalogue",
           "compare_fit_params", *_LAZY]


def __getattr__(name):
    if name in _LAZY:
        import importlib
        return importlib.import_module(f".{name}", __name__)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(__all__)
