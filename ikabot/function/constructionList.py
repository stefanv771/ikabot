#! /usr/bin/env python3
# -*- coding: utf-8 -*-


import hashlib
import html
import json
import math
import random
import re
import time
import traceback
from decimal import *
from urllib.parse import parse_qs, urlparse

import requests
from functools import cache

from ikabot.config import *
from ikabot.helpers.botComm import *
from ikabot.helpers.getJson import getCity
from ikabot.helpers.gui import *
from ikabot.helpers.pedirInfo import *
from ikabot.helpers.planRoutes import *
from ikabot.helpers.resources import getAvailableResources
from ikabot.helpers.signals import setInfoSignal
from ikabot.helpers.varios import *
from ikabot.web.session import normal_get
from ikabot.helpers.decorators import configurator, task
from ikabot.helpers.activityCoordinator import activity
from ikabot.helpers.wineReserve import getWineReserve, WINE_INDEX
from ikabot.helpers.taskConfig import asBool, asInt, getCityById, requireOwnCity
from ikabot.function.sendResources import RESOURCE_KEYS

# Extra planning margin for wine consumption while transports and earlier upgrades are pending.
WINE_TRANSPORT_BUFFER_HOURS = 1



def getResourcesOverCapacity(city, incoming_resources, available_resources=None):
    """Return resources whose incoming amount exceeds the destination's free storage."""
    capacity = city.get("storageCapacity")
    if capacity is None:
        return []

    listed = city.get("resourcesListedForSale", [0] * len(materials_names))
    available = available_resources if available_resources is not None else city.get("availableResources", [0] * len(materials_names))
    free_space = city.get("freeSpaceForResources") if available_resources is None else None
    over_capacity = []

    for i, needed in enumerate(incoming_resources):
        if needed <= 0:
            continue
        if free_space is not None and i < len(free_space):
            room = max(0, free_space[i])
        else:
            listed_amount = listed[i] if i < len(listed) else 0
            current_amount = available[i] if i < len(available) else 0
            room = max(0, capacity - current_amount - listed_amount)
        if needed > room:
            over_capacity.append((materials_names[i], needed, room))
    return over_capacity


def _constructionRequirements(session, city, costs, waiting_seconds=0):
    """Construction costs plus the wine reserve needed until the planned upgrade."""
    required = list(costs)
    if required[WINE_INDEX] > 0:
        required[WINE_INDEX] += getWineReserve(session, city, waiting_seconds)
    return required


def _waitForWineReserve(session, city, building, wait_for_resources):
    """Wait for enough wine for the upgrade; protect the reserve while transports are pending."""
    notified = False
    position = building["position"]
    while True:
        building = city["position"][position]
        costs = getResourcesNeeded(session, city, dict(building), building["level"], building["level"] + 1)
        if any(cost < 0 for cost in costs):
            return None

        wine_cost = costs[WINE_INDEX]
        wine_available = city["availableResources"][WINE_INDEX]
        if wine_cost == 0:
            return city

        wine_reserve = getWineReserve(session, city, 0)
        if wine_available >= wine_cost + wine_reserve:
            return city

        if wine_available >= wine_cost:
            seconds = getMinimumWaitingTime(session) if wait_for_resources else 0
            if seconds > 0:
                wait(seconds + 5)
                city = getCity(session.get(city_url + str(city["id"])))
