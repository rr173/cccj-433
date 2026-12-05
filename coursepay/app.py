"""Entry point: python -m coursepay.app <port> <db-path>"""

from __future__ import annotations

import os
import sys

from .db import Database
from .http import make_server
from .service import Service
from .clearing import ClearingService


def main(argv):
    port = int(argv[1]) if len(argv) > 1 else int(os.environ.get("PORT", "8080"))
    db_path = argv[2] if len(argv) > 2 else os.environ.get("COURSEPAY_DB", "data/coursepay.db")
    host = os.environ.get("HOST", "127.0.0.1")
    db = Database(db_path)
    service = Service(db)
    service.clearing = ClearingService(db)
    httpd = make_server(host, port, service)
    print(f"listening on http://{host}:{port} db={os.path.abspath(db_path)}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main(sys.argv)
