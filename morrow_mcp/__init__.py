"""MCP server wrapping the Morrow job-apply engine."""
import os
import sys
from pathlib import Path

MORROW_ROOT = Path(os.environ.get("MORROW_ROOT", "~/tools/morrow")).expanduser()

if str(MORROW_ROOT) not in sys.path:
    sys.path.insert(0, str(MORROW_ROOT))
