"""County reconciler HTTP entry point.

    python -m coursepay.subsidy.county_server 8090 data/county.db data/coursepay.db
    # or:
    PORT=8090 SUBSIDY_DB=data/county.db COURSEPAY_DB=data/coursepay.db \\
        python -m coursepay.subsidy.county_server
"""

from __future__ import annotations

import os
import sys

from .county import CountyService
from .http import county_server


def main(argv):
    port = int(argv[1]) if len(argv) > 1 else int(os.environ.get("PORT", "8090"))
    db_path = (argv[2] if len(argv) > 2
               else os.environ.get("SUBSIDY_DB", "data/subsidy_county.db"))
    coursepay_db = (argv[3] if len(argv) > 3
                    else os.environ.get("COURSEPAY_DB", "data/coursepay.db"))
    host = os.environ.get("HOST", "127.0.0.1")
    service = CountyService(db_path, coursepay_db)
    httpd = county_server(host, port, service)
    print(f"county listening on http://{host}:{port} db={os.path.abspath(db_path)} "
          f"coursepay={os.path.abspath(coursepay_db)}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    main(sys.argv)
