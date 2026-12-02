"""Fixtures: the repo's world, its disruption kinds and the scenario's slip."""
import pytest

from fulfillment import model
from fulfillment.world import World
from helpers import WORLD, scenario_disruptions


@pytest.fixture(scope="session")
def world():
    return World(WORLD)


@pytest.fixture(scope="session")
def kinds(world):
    return model.kinds(world)


@pytest.fixture
def slip(world):
    return scenario_disruptions(world)
