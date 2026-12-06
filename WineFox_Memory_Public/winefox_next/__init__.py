"""Isolated owner-terminal integration; no changes to legacy entry points."""
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parent
# Vendored sources retain upstream imports and prompts unchanged.
for p in (ROOT/'vendor'/'active', ROOT/'vendor'/'archive'):
    sys.path.insert(0,str(p))
