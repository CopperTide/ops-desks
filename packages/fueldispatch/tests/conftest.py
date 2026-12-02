"""Fixtures: the repo's fuel-dispatch world, and a straight-line stand-in for OSRM (unit tests need no Docker)."""
import math
from pathlib import Path

import pytest

from fueldispatch.world import World

WORLD = Path(__file__).resolve().parents[3] / "worlds" / "fuel-dispatch"


@pytest.fixture(scope="session")
def world():
    return World.from_dir(WORLD)


@pytest.fixture
def route(world):
    """Legs by straight-line distance x 1.3 at 45 mph (a test stand-in; runs use OSRM)."""
    places = world.places()

    def legs(ids):
        out = []
        for a, b in zip(ids, ids[1:]):
            pa, pb = places[a], places[b]
            miles = math.hypot((pa["lat"] - pb["lat"]) * 69, (pa["lon"] - pb["lon"]) * 56.6) * 1.3
            out.append({"meters": miles * 1609.344, "seconds": miles / 45 * 3600})
        return out
    return legs
