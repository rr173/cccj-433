"""Transit service entry point.

    python -m coursepay.transit.server 8095 data/transit.db
    # or:
    PORT=8095 TRANSIT_DB=data/transit.db python -m coursepay.transit.server
"""

from __future__ import annotations

import os
import sys

from .db import TransitDB
from .http import make_server
from .service import TransitService


def main(argv):
    port = int(argv[1]) if len(argv) > 1 else int(os.environ.get("PORT", "8095"))
    db_path = (argv[2] if len(argv) > 2
               else os.environ.get("TRANSIT_DB", "data/transit.db"))
    host = os.environ.get("HOST", "127.0.0.1")
    service = TransitService(TransitDB(db_path))
    httpd = make_server(host, port, service)
    print(f"transit listening on http://{host}:{port} db={os.path.abspath(db_path)}",
          flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main(sys.argv)
