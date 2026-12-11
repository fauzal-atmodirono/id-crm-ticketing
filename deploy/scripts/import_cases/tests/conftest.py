"""Put the importer and the seeder it reuses on sys.path (neither directory is
a package; the seeder's modules import each other as flat top-level names).
Async tests run via ../pytest.ini (asyncio_mode = auto)."""

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in (_HERE.parent, _HERE.parent.parent / "seed_demo_data"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
