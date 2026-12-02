"""Fixtures: the repo's collections-desk world."""
import pytest
from ar_helpers import WORLD
from collectionsdesk.world import World


@pytest.fixture(scope="session")
def world():
    return World.from_dir(WORLD)
