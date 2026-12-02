"""OSRM, the open-source routing engine, on the OpenStreetMap road network of central North Carolina (Geofabrik's
North Carolina extract, clipped and preprocessed once with `scripts/prepare-osrm.sh`). Its answers depend only on
the extract, so a run's routes are the same on every rewind and fork.

The parts start one `osrm-routed` container on demand and leave it running for the next run: image
`ghcr.io/project-osrm/osrm-backend:v5.27.1`, the graph from `~/.cache/ops-world/osrm/nc-piedmont/piedmont.osrm`, on
127.0.0.1:5055. A config `osrm: {url}` (or `dir`, `port`, `container`) points elsewhere.
"""
import fcntl
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

IMAGE = "ghcr.io/project-osrm/osrm-backend:v5.27.1"
DIR = "~/.cache/ops-world/osrm/nc-piedmont"
DATASET = "piedmont.osrm"
PORT = 5055
CONTAINER = "ops-world-osrm"
METERS_PER_MILE = 1609.344


class RoutingError(Exception):
    """OSRM could not answer (not running, no route, a bad place)."""


@dataclass(frozen=True)
class Osrm:
    url: str
    dir: str = DIR
    port: int = PORT
    container: str = CONTAINER
    image: str = IMAGE
    managed: bool = True

    @classmethod
    def of(cls, config: dict | None) -> "Osrm":
        c = (config or {}).get("osrm") or {}
        if c.get("url"):
            return cls(url=c["url"].rstrip("/"), managed=False)
        port = int(c.get("port") or PORT)
        return cls(url=f"http://127.0.0.1:{port}", dir=c.get("dir") or DIR, port=port,
                   container=c.get("container") or CONTAINER, image=c.get("image") or IMAGE)

    def fingerprint(self) -> dict:
        """What the routes depend on: the engine's image and the graph's build stamp."""
        stamp = Path(os.path.expanduser(self.dir)) / "graph.json"
        graph = json.loads(stamp.read_text()) if stamp.is_file() else {}
        return {"image": self.image, "graph": graph.get("source_sha256", "unknown"),
                "bbox": graph.get("bbox", "unknown")}

    # -- the server ---------------------------------------------------------------------------------------------

    def ready(self) -> bool:
        try:
            self._get("/nearest/v1/driving/-80.84,35.22?number=1", timeout=2)
            return True
        except RoutingError:
            return False

    def ensure(self, wait_s: float = 120) -> None:
        """Starts the container unless OSRM answers already; waits until it does."""
        if self.ready():
            return
        if not self.managed:
            raise RoutingError(f"OSRM at {self.url} does not answer")
        data = Path(os.path.expanduser(self.dir))
        if not (data / f"{DATASET}.partition").is_file():
            raise RoutingError(f"no OSRM graph in {data}: run scripts/prepare-osrm.sh first")
        lock = open(data / ".start.lock", "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not self.ready():
                subprocess.run(["docker", "rm", "-f", self.container], capture_output=True)
                subprocess.run(["docker", "run", "-d", "--rm", "--name", self.container,
                                "-p", f"127.0.0.1:{self.port}:5000", "-v", f"{data}:/data:ro", self.image,
                                "osrm-routed", "--algorithm", "mld", "--mmap", "1", f"/data/{DATASET}"],
                               check=True, capture_output=True)
            deadline = time.time() + wait_s
            while not self.ready():
                if time.time() > deadline:
                    raise RoutingError(f"OSRM did not answer within {wait_s:.0f} s")
                time.sleep(0.5)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()

    # -- queries ------------------------------------------------------------------------------------------------

    def _get(self, path: str, timeout: float = 30) -> dict:
        try:
            with urllib.request.urlopen(self.url + path, timeout=timeout) as r:
                body = json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read())
            except ValueError:
                raise RoutingError(f"OSRM answered HTTP {e.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise RoutingError(f"OSRM at {self.url} did not answer: {e}") from None
        if body.get("code") != "Ok":
            raise RoutingError(f"OSRM: {body.get('code')}: {body.get('message', '')}".strip())
        return body

    @staticmethod
    def _coords(points) -> str:
        return ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in points)

    def route(self, points) -> list:
        """Legs between consecutive `(lat, lon)` points: `[{meters, seconds}]`, by road, in order."""
        if len(points) < 2:
            return []
        body = self._get(f"/route/v1/driving/{self._coords(points)}?overview=false&steps=false")
        return [{"meters": leg["distance"], "seconds": leg["duration"]} for leg in body["routes"][0]["legs"]]

    def table(self, points) -> dict:
        """Durations (s) and distances (m) between every pair of `(lat, lon)` points."""
        body = self._get(f"/table/v1/driving/{self._coords(points)}?annotations=duration,distance")
        return {"seconds": body["durations"], "meters": body["distances"]}
