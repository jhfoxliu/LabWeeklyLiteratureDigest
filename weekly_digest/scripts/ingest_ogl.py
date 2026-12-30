"""Compatibility entry point for older installations."""
import importlib
import runpy
import sys

if __name__ == "__main__":
    runpy.run_module("ingest_lab_weekly_literature_digest", run_name="__main__")
else:
    sys.modules[__name__] = importlib.import_module("ingest_lab_weekly_literature_digest")
