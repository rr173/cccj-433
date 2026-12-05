"""School workstation HTTP entry point.

    python -m coursepay.subsidy.school_server 8091 data/nodes A
    # or:
    PORT=8091 NODE_DIR=data/nodes SCHOOL_ID=A \\
        python -m coursepay.subsidy.school_server

One process serves one school.  Each project gets its own sqlite file under
NODE_DIR, so the same directory may be shared read/write by separate
processes for different schools without sharing any ledger.
"""

from __future__ import annotations

import os
import sys

from .http import school_server
from .school import SchoolNode


def main(argv):
    port = int(argv[1]) if len(argv) > 1 else int(os.environ.get("PORT", "8091"))
    node_dir = (argv[2] if len(argv) > 2
                else os.environ.get("NODE_DIR", "data/subsidy_nodes"))
    school = (argv[3] if len(argv) > 3 else os.environ.get("SCHOOL_ID", ""))
    if not school:
        raise SystemExit("school id is required: pass it as the third argument "
                         "or set SCHOOL_ID")
    host = os.environ.get("HOST", "127.0.0.1")
    node = SchoolNode(node_dir, school)
    httpd = school_server(host, port, node)
    print(f"school {school} listening on http://{host}:{port} "
          f"node_dir={os.path.abspath(node_dir)}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    main(sys.argv)
