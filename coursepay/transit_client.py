"""Thin JSON HTTP client for the county transit service (交通端).

The itinerary service talks to the transit process only through this client.
Two failure shapes are distinguished because they drive different recovery:

* :class:`TransitDown` — connection error, timeout or 5xx: the outcome of the
  call is *unknown* (the transit side may already have committed), so the
  caller must keep the operation in its processing state and retry with the
  same op_id;
* :class:`TransitErrorResponse` — a definitive 4xx business answer (for
  example ``NO_SEAT``): the operation can be finalised as failed.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request


class TransitDown(Exception):
    """The transit side did not give a definitive answer."""


class TransitErrorResponse(Exception):
    """The transit side answered with a definitive error status."""

    def __init__(self, status, payload):
        self.status = status
        self.payload = payload if isinstance(payload, dict) else {"error": payload}
        self.code = self.payload.get("code", "")
        super().__init__(f"transit answered {status}: "
                         f"{self.payload.get('error', self.payload)}")


class TransitClient:
    def __init__(self, base_url, timeout=10):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base_url + path, data=data, method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read())
            except Exception:
                payload = {"error": f"HTTP {e.code}"}
            if e.code >= 500:
                raise TransitDown(f"transit returned {e.code}") from None
            raise TransitErrorResponse(e.code, payload) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise TransitDown(f"transit unreachable: {e}") from None

    # ----------------------------------------------------------- read side
    def get_routes(self, date):
        """All routes serving one day, with their stops."""
        return self._request("GET", f"/routes?date={date}")["routes"]

    def get_bookings(self, date):
        """All currently active (booked) bookings on that day's routes."""
        return self._request("GET", f"/bookings?date={date}&status=booked")["bookings"]

    # ---------------------------------------------------------- write side
    def group_book(self, payload):
        """Atomically book a whole itinerary group, optionally superseding an
        older group.  ``payload`` carries the idempotent ``op_id``."""
        return self._request("POST", "/group-bookings", payload)

    def cancel_group(self, group, body):
        """Cancel every active booking of one group (idempotent by op_id)."""
        return self._request("POST", f"/group-bookings/{group}/cancel", body)
