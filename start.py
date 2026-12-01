"""Start Catalogger and open it in the browser.

    python start.py                  # settings from config.toml
    python start.py --host localhost # any backend/server.py option overrides the config
    python start.py --no-browser

On start-up it prints the address(es) other PCs can use, e.g. http://10.50.0.60:8600
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
os.environ.setdefault("PYTHONIOENCODING", "utf-8")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(ROOT / "backend"))

import server  # noqa: E402

if __name__ == "__main__":
    server.main(launcher=True)
