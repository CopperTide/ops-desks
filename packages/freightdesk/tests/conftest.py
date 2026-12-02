"""Fixtures: the repo's freight-desk world."""
import pytest

from desk_helpers import WORLD
from freightdesk.world import World


@pytest.fixture(scope="session")
def world():
    return World(WORLD)
