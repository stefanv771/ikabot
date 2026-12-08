#! /usr/bin/env python3
# -*- coding: utf-8 -*-


import hashlib
import html
import json
import math
import random
import re
import threading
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
        building = next((b for b in city["position"] if b.get("position") == position), None)
        if building is None:
            return None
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
                continue
            if not notified:
                sendToBot(
                    session,
                    f"{city.get('name', '')}: Upgrade cancelled to protect wine reserve.",
                )
                notified = True
            return None

        seconds = getMinimumWaitingTime(session) if wait_for_resources else 0
        if seconds > 0:
            wait(seconds + 5)
            city = getCity(session.get(city_url + str(city["id"])))
            continue
        return None


_REDUCER_BUILDINGS = {
    "carpentering": 0,
    "vineyard": 1,
    "architect": 2,
    "optician": 3,
    "fireworker": 4,
}

_DEFAULT_BUILDING_IDS = {
    "townHall": 1,
    "port": 2,
    "shipyard": 3,
    "warehouse": 4,
    "wall": 5,
    "tavern": 6,
    "museum": 7,
    "palace": 8,
    "palaceColony": 9,
    "embassy": 10,
    "branchOffice": 11,
    "safehouse": 12,
    "barracks": 13,
    "academy": 14,
    "workshop": 15,
    "temple": 16,
    "dump": 17,
    "carpentering": 18,
    "architect": 19,
    "optician": 20,
    "vineyard": 21,
    "fireworker": 22,
    "forester": 23,
    "stonemason": 24,
    "glassblowing": 25,
    "winegrower": 26,
    "alchemist": 27,
    "pirateFortress": 28,
    "blackMarket": 29,
    "marineChartArchive": 30,
    "dockyard": 31,
    "shrineOfOlympus": 32,
    "chronosForge": 33,
}


def _isEmptySlot(slot):
    building_type = str(slot.get("building", ""))
    return building_type == "empty" or building_type.startswith("buildingGround")


def _formatEndTime(timestamp):
    """Format a unix timestamp for task status messages."""
    return time.strftime("%H:%M:%S", time.localtime(timestamp))


def _parseConstructionTime(text):
    """Parse an Ikariam construction duration cell/string into seconds."""
    cells = re.findall(r'<td\b[^>]*\bclass="[^"]*\bcosts\b[^"]*"[^>]*>(.*?)</td>', text, re.DOTALL | re.IGNORECASE)
    target = cells[-1] if cells else text
    target = re.sub(r"<[^>]+>", " ", target)
    day = 86400
    multipliers = {
        "Y": 365 * day,
        "y": 365 * day,
        "A": 365 * day,
        "a": 365 * day,
        "M": 30 * day,
        "D": day,
        "d": day,
        "H": 3600,
        "h": 3600,
        "m": 60,
        "S": 1,
        "s": 1,
    }
    total = 0
    for amount, unit in re.findall(r"(\d+)\s*([YADdHhMmsS])", target):
        total += int(amount) * multipliers[unit]
    return total


def _extractPopupHtml(response):
    """Extract HTML fragments from an Ikariam AJAX JSON array or raw HTML string."""
    if not isinstance(response, str):
        return []
    stripped = response.lstrip()
    if stripped.startswith("["):
        try:
            data = json.loads(response, strict=False)
        except (ValueError, TypeError):
            return [response]
        fragments = []
        if isinstance(data, list):
            for item in data:
                if (
                    isinstance(item, list)
                    and len(item) >= 2
                    and isinstance(item[1], list)
                    and len(item[1]) >= 2
                    and isinstance(item[1][1], str)
                ):
                    fragments.append(item[1][1])
        return fragments
    return [response]


def _getFreeSpeedupParams(response, city_id, position):
    """Return guarded Premium speedup params only when the popup confirms 0 Ambrosia cost."""
    for fragment in _extractPopupHtml(response):
        btn_match = re.search(
            r'<a\b([^>]*\bid=["\']js_buildingSpeedupActivateBtn["\'][^>]*)>(.*?)</a>',
            fragment,
            re.DOTALL | re.IGNORECASE,
        )
        if not btn_match:
            continue

        attrs, body = btn_match.group(1), btn_match.group(2)
        href_match = re.search(r'\bhref=["\']([^"\']+)["\']', attrs, re.IGNORECASE)
        if not href_match:
            return None

        spans = re.findall(
            r'<span\b[^>]*\bclass=["\'][^"\']*\bambrosiaIcon\b[^"\']*["\'][^>]*>',
            body,
            re.IGNORECASE,
        )
        if len(spans) != 1:
            return None

        cost_match = re.search(
            r'<span\b[^>]*\bclass=["\'][^"\']*\bambrosiaIcon\b[^"\']*["\'][^>]*>(.*?)</span>',
            body,
            re.DOTALL | re.IGNORECASE,
        )
        if not cost_match:
            return None
        cost_text = cost_match.group(1)
        if "<" in cost_text or cost_text.strip() != "0":
            return None

        href = html.unescape(href_match.group(1))
        parsed_qs = parse_qs(urlparse(href).query)
        if parsed_qs.get("action") != ["Premium"]:
            return None
        if parsed_qs.get("function") != ["buildingSpeedup"]:
            return None
        if parsed_qs.get("cityId") != [str(city_id)]:
            return None
        if parsed_qs.get("position") != [str(position)]:
            return None
        if not parsed_qs.get("level") or not parsed_qs["level"][0]:
            return None

        params = {key: values[0] for key, values in parsed_qs.items() if values}
        params.setdefault("backgroundView", "city")
        params.setdefault("currentCityId", str(city_id))
        params.setdefault("actionRequest", actionRequest)
        params["ajax"] = "1"
        return params
    return None


def tryFreeBuildingSpeedup(session, city_id, building):
    """Attempt the free (0 Ambrosia) building speedup after a random wait and re-check."""
    position = building["position"]
    check_params = {
        "view": "buildingSpeedup",
        "cityId": city_id,
        "position": position,
        "backgroundView": "city",
        "currentCityId": city_id,
        "actionRequest": actionRequest,
        "ajax": "1",
    }
    resp = session.post(params=check_params, noIndex=True)
    if _getFreeSpeedupParams(resp, city_id, position) is None:
        return False

    wait(random.randint(1, SPEEDUP_RANDOMWAIT))

    resp = session.post(params=check_params, noIndex=True)
    params = _getFreeSpeedupParams(resp, city_id, position)
    if params is None:
        return False

    session.post(params=params, noIndex=True)
    return True


def waitForConstruction(session, city_id, final_level, construction_queue):
    """Wait until the active construction in city_id completes, using free speedup if enabled."""
    speedup_tried = False
    while True:
        city = getCity(session.get(city_url + str(city_id)))
        building = next((b for b in city["position"] if "completed" in b), None)
        if building is None:
            return city

        now = int(time.time())
        remaining = max(0, int(building["completed"]) - now)
        total = remaining + sum(construction_queue)
        status = "{} ({} -> {} / {}) in {} , ends {} , all done {}".format(
            building.get("name", "Building"),
            building.get("level", "?"),
            int(building.get("level", 0)) + 1,
            final_level,
            city.get("cityName", city.get("name", "")),
            _formatEndTime(now + remaining),
            _formatEndTime(now + total),
        )
        session.setStatus(status)

        if CONSTRUCTION_FREE_SPEEDUP:
            if remaining > 300:
                wait_seconds = max(5, remaining - 300)
            elif remaining > 0 and not speedup_tried:
                speedup_tried = True
                if tryFreeBuildingSpeedup(session, city_id, building):
                    session.setStatus(status + " (free speedup)")
                wait_seconds = 5
            else:
                wait_seconds = 5
        else:
            wait_seconds = remaining + 10

        wait(wait_seconds)


@cache
def _getResourceTypeFromImg(img_url):
    """Map an Ikariam resource icon URL to its index (0..4) using its MD5 hash."""
    try:
        resp = normal_get(img_url)
        digest = hashlib.md5(resp.content).hexdigest()
        if digest in material_img_hash:
            return material_img_hash.index(digest)
    except Exception:
        pass
    lowered = img_url.lower()
    for idx, name in enumerate(materials_names_tec):
        if name in lowered:
            return idx
    if "crystal" in lowered:
        return 3
    return None


def _getBuildingId(session, city, building):
    """Resolve Ikariam's numeric buildingId for a building in a city."""
    if building.get("buildingId") is not None:
        return str(building["buildingId"])
    btype = building.get("building", "")
    try:
        params = {
            "view": btype,
            "cityId": city["id"],
            "position": building["position"],
            "backgroundView": "city",
            "currentCityId": city["id"],
            "actionRequest": actionRequest,
            "ajax": "1",
        }
        raw = session.post(params=params, noIndex=True)
        match = re.search(r"buildingId=(\d+)", raw)
        if match:
            return match.group(1)
    except Exception:
        pass
    if btype in _DEFAULT_BUILDING_IDS:
        return str(_DEFAULT_BUILDING_IDS[btype])
    return None


def getChronosForgeReduction(session, city):
    """Return (chronos_level, fractional_time_reduction) for a city's Chronos' Forge."""
    forge = next((b for b in city.get("position", []) if b.get("building") == "chronosForge"), None)
    if forge is None:
        return 0, 0.0
    level = int(forge.get("level", 0))
    try:
        raw = session.post(
            params={
                "view": "chronosForge",
                "cityId": city["id"],
                "position": forge["position"],
                "backgroundView": "city",
                "currentCityId": city["id"],
                "actionRequest": actionRequest,
                "ajax": "1",
            },
            noIndex=True,
        )
        for fragment in _extractPopupHtml(raw):
            match = re.search(r"(\d+(?:[.,]\d+)?)\s*%", fragment)
            if match:
                pct = float(match.group(1).replace(",", "."))
                return level, max(0.0, min(0.95, pct / 100.0))
    except Exception:
        pass
    return level, 0.0


def _cityReducers(city):
    reducers = [0] * len(materials_names)
    for slot in city.get("position", []):
        btype = slot.get("building")
        if btype in _REDUCER_BUILDINGS:
            idx = _REDUCER_BUILDINGS[btype]
            reducers[idx] = max(reducers[idx], int(slot.get("level", 0)) + (1 if slot.get("isBusy") else 0))
    return reducers


def getResourcesNeeded(session, city, building, current_level, final_level, reducers=None, time_reduction=0.0):
    """Fetch upgrade costs and durations from buildingDetail and update levelsAvailable/reducers."""
    if reducers is None:
        reducers = _cityReducers(city)
    base_reducers = _cityReducers(city)

    if final_level <= current_level:
        building["levelsAvailable"] = 0
        building["constructionTime"] = 0
        building["constructionTimes"] = []
        return [0] * len(materials_names)

    building_id = _getBuildingId(session, city, building)
    if building_id is None:
        building["levelsAvailable"] = 0
        building["constructionTime"] = 0
        building["constructionTimes"] = []
        return [-1] * len(materials_names)

    detail_html = session.get(f"view=buildingDetail&buildingId={building_id}")
    fragments = _extractPopupHtml(detail_html)
    page = "\n".join(fragments) if fragments else detail_html

    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.DOTALL | re.IGNORECASE)
    costs = [0] * len(materials_names)
    times = []
    levels_found = 0

    for row in rows:
        lvl_match = re.search(r"<td[^>]*>\s*(\d+)\s*</td>", row, re.IGNORECASE)
        if not lvl_match:
            continue
        level = int(lvl_match.group(1))
        if level <= current_level or level > final_level:
            continue

        levels_found += 1
        cost_cells = re.findall(r'<td\b[^>]*\bclass="[^"]*\bcosts\b[^"]*"[^>]*>(.*?)</td>', row, re.DOTALL | re.IGNORECASE)
        for cell in cost_cells[:-1]:
            img_match = re.search(r'<img\b[^>]*\bsrc=["\']([^"\']+)["\']', cell, re.IGNORECASE)
            if not img_match:
                continue
            res_idx = _getResourceTypeFromImg(img_match.group(1))
            if res_idx is None:
                continue
            cleaned = re.sub(r"<[^>]+>", "", cell)
            digits = re.sub(r"[^\d]", "", cleaned)
            if not digits:
                continue
            amount = int(digits)
            if reducers[res_idx] > base_reducers[res_idx] and base_reducers[res_idx] < 100:
                factor = Decimal(100 - reducers[res_idx]) / Decimal(100 - base_reducers[res_idx])
                amount = max(0, int(math.ceil(Decimal(amount) * factor)))
            costs[res_idx] += amount

        duration = _parseConstructionTime(row)
        if time_reduction > 0:
            duration = max(1, round(duration * (1.0 - time_reduction)))
        times.append(duration)

    if levels_found == 0:
        building["levelsAvailable"] = 0
        building["constructionTime"] = 0
        building["constructionTimes"] = []
        return [-1] * len(materials_names)

    building["levelsAvailable"] = levels_found
    building["constructionTimes"] = times
    building["constructionTime"] = sum(times)
    if building.get("building") in _REDUCER_BUILDINGS:
        reducers[_REDUCER_BUILDINGS[building["building"]]] += levels_found
    return costs


def sendResourcesMenu(session, destination_city_id, missing):
    """Interactively select origin cities for each missing resource.

    Returns
    -------
    (origins, proceed) : tuple[dict[int, list[dict]], bool]
    """
    dest_city = getCity(session.get(city_url + str(destination_city_id)))
    over_capacity = getResourcesOverCapacity(dest_city, missing)
    if over_capacity:
        print("\nWarning: destination storage capacity exceeded for:")
        for res_name, needed, room in over_capacity:
            print(
                "- {}: needs {}, free room {}".format(
                    res_name, addThousandSeparator(needed), addThousandSeparator(room)
                )
            )
        print("Continue anyway? [y/N]")
        if read(values=["y", "Y", "n", "N", ""]).lower() != "y":
            return {}, False

    own_ids, _ = getIdsOfCities(session)
    candidate_ids = [cid for cid in own_ids if str(cid) != str(destination_city_id)]
    if not candidate_ids:
        print("No other cities available to send resources from.")
        enter()
        return {}, False

    candidate_cities = [getCity(session.get(city_url + str(cid))) for cid in candidate_ids]
    origins = {}

    try:
        for res_idx, amount_missing in enumerate(missing):
            if amount_missing <= 0:
                continue

            selected = []
            remaining = amount_missing
            while remaining > 0:
                banner()
                print(
                    "Select origin city for {} (still needed: {}):".format(
                        materials_names[res_idx], addThousandSeparator(remaining)
                    )
                )
                print("(0) {}".format("Done with this resource" if selected else "Cancel"))

                available_options = []
                for orig in candidate_cities:
                    if orig in selected:
                        continue
                    avail = orig["availableResources"][res_idx]
                    if res_idx == WINE_INDEX:
                        avail = max(0, avail - getWineReserve(session, orig))
                    if avail <= 0:
                        continue
                    available_options.append((orig, avail))

                if not available_options:
                    if not selected:
                        print("No city has enough {} available.".format(materials_names[res_idx].lower()))
                        enter()
                        return {}, False
                    break

                for idx, (orig, avail) in enumerate(available_options, start=1):
                    print(
                        "({}) {} ({} available)".format(
                            idx,
                            orig.get("cityName", orig.get("name", orig["id"])),
                            addThousandSeparator(avail),
                        )
                    )

                choice = read(min=0, max=len(available_options))
                if choice == 0:
                    if not selected:
                        return {}, False
                    break

                chosen_city, chosen_avail = available_options[choice - 1]
                selected.append(chosen_city)
                remaining -= chosen_avail

            if not selected:
                return {}, False
            origins[res_idx] = selected
    except KeyboardInterrupt:
        return {}, False

    return origins, bool(origins)


def sendResourcesNeeded(session, destination_city_id, origins, missing, useFreighters=False, useRounding=True):
    """Dispatch missing resources from selected origin cities to destination_city_id."""
    destination_city = getCity(session.get(city_url + str(destination_city_id)))
    island_id = destination_city["islandId"]
    ship_capacity, freighter_capacity = getShipCapacity(session)
    unit_capacity = freighter_capacity if useFreighters else ship_capacity

    to_send_by_origin = {}
    origin_city_cache = {}
    raw_free_space = destination_city.get("freeSpaceForResources")
    free_space = list(raw_free_space) if raw_free_space is not None else None

    for res_idx, needed in enumerate(missing):
        if needed <= 0:
            continue
        origin_list = origins.get(res_idx) or origins.get(str(res_idx)) or []
        remaining = int(needed)

        for orig in origin_list:
            if remaining <= 0:
                break
            orig_id = str(orig["id"] if isinstance(orig, dict) else orig)
            if orig_id not in origin_city_cache:
                origin_city_cache[orig_id] = getCity(session.get(city_url + orig_id))
                to_send_by_origin[orig_id] = [0] * len(materials_names)

            origin_city = origin_city_cache[orig_id]
            already_planned = to_send_by_origin[orig_id][res_idx]
            avail = max(0, int(origin_city["availableResources"][res_idx]) - already_planned)
            if res_idx == WINE_INDEX:
                avail = max(0, avail - getWineReserve(session, origin_city))

            room = max(0, int(free_space[res_idx])) if free_space is not None and res_idx < len(free_space) else avail
            max_possible = min(avail, room)
            if max_possible <= 0:
                continue

            amount = min(remaining, max_possible)
            if useRounding and unit_capacity > 0 and amount < max_possible:
                rounded = int(math.ceil(amount / unit_capacity)) * unit_capacity
                amount = min(max_possible, rounded)

            to_send_by_origin[orig_id][res_idx] += amount
            if free_space is not None and res_idx < len(free_space):
                free_space[res_idx] = max(0, free_space[res_idx] - amount)
            remaining -= amount

    routes = [
        (origin_city_cache[orig_id], destination_city, island_id, *amounts)
        for orig_id, amounts in to_send_by_origin.items()
        if sum(amounts) > 0
    ]
    if routes:
        executeRoutes(session, routes, useFreighters=useFreighters)


def expandBuilding(session, city_id, building, wait_resources=True, construction_queue=None):
    """Expand a single building up to building['upgradeTo']."""
    queue = list(construction_queue or [])
    position = building["position"]
    target_level = int(building["upgradeTo"])

    while True:
        city = waitForConstruction(session, city_id, target_level, queue)
        slot = next((b for b in city["position"] if b.get("position") == position), None)
        if slot is None:
            return
        current_level = int(slot.get("level", 0))
        if current_level >= target_level or slot.get("isMaxLevel"):
            return

        while True:
            city = getCity(session.get(city_url + str(city_id)))
            slot = next((b for b in city["position"] if b.get("position") == position), None)
            if slot is None:
                return
            current_level = int(slot.get("level", 0))
            if current_level >= target_level or slot.get("isMaxLevel"):
                return
            if any("completed" in b for b in city["position"]):
                city = waitForConstruction(session, city_id, target_level, queue)
                slot = next((b for b in city["position"] if b.get("position") == position), None)
                if slot is None:
                    return
                current_level = int(slot.get("level", 0))
                if current_level >= target_level or slot.get("isMaxLevel"):
                    return

            costs = getResourcesNeeded(session, city, dict(slot), current_level, current_level + 1)
            if any(c < 0 for c in costs):
                sendToBot(session, f"{city.get('name', city_id)}: Cannot expand {slot.get('name', 'building')} further.")
                return

            required = _constructionRequirements(session, city, costs)
            if all(have >= need for have, need in zip(city["availableResources"], required)):
                break

            seconds = getMinimumWaitingTime(session) if wait_resources else 0
            if seconds <= 0:
                sendToBot(
                    session,
                    f"{city.get('name', city_id)}: Construction of {slot.get('name', 'building')} stopped (insufficient resources).",
                )
                return
            session.setStatus(f"Waiting for resources in {city.get('name', city_id)}")
            wait(seconds + 5)

        city = _waitForWineReserve(session, city, slot, wait_resources)
        if city is None:
            return
        slot = next((b for b in city["position"] if b.get("position") == position), None)
        if slot is None:
            return

        with activity(session):
            session.post(
                params={
                    "action": "CityScreen",
                    "function": "upgradeBuilding",
                    "cityId": city_id,
                    "position": position,
                    "level": slot["level"],
                    "backgroundView": "city",
                    "currentCityId": city_id,
                    "templateView": slot["building"],
                    "actionRequest": actionRequest,
                    "ajax": "1",
                },
                noIndex=True,
            )

        if queue:
            queue.pop(0)
        waitForConstruction(session, city_id, target_level, queue)


def plan_construction(session, city, buildings, time_reduction=0.0):
    """Compute upgrade costs, durations, and remaining missing resources for a build queue."""
    reducers = _cityReducers(city)
    available = list(city.get("availableResources", [0] * len(materials_names)))
    plans = []

    for item in buildings:
        pos = item["position"]
        slot = next((b for b in city["position"] if b.get("position") == pos), None)
        if slot is None:
            raise ValueError(f"Position {pos} not found in {city.get('name', city.get('id', ''))}")

        b = dict(slot)
        current = int(b.get("level", 0)) + (1 if b.get("isBusy") else 0)
        requested = int(item["upgradeTo"])
        costs = getResourcesNeeded(session, city, b, current, requested, reducers, time_reduction=time_reduction)
        levels = int(b.get("levelsAvailable", max(0, requested - current)))
        b["upgradeTo"] = current + levels
        times = list(b.get("constructionTimes", []))

        missing = [max(0, cost - have) for cost, have in zip(costs, available)]
        available = [max(0, have - cost) for cost, have in zip(costs, available)]

        plans.append(
            {
                "building": b,
                "requested": requested,
                "costs": costs,
                "missing": missing,
                "times": times,
                "transport": item.get("transport"),
            }
        )

    return plans


def _normalize_resource_key(key):
    text = str(key).strip().lower()
    if text in RESOURCE_KEYS:
        return text
    if text.isdigit():
        idx = int(text)
        if 0 <= idx < len(RESOURCE_KEYS):
            return RESOURCE_KEYS[idx]
    raise ValueError(f"unknown resource '{key}'")


def _normalize_transport(session, city_id, transport):
    example = '{"origins": {"wood": [222]}, "useFreighters": False, "useRounding": True}'
    if not isinstance(transport, dict):
        raise ValueError(f"transport must be an object like {example}")
    raw_origins = transport.get("origins")
    if not isinstance(raw_origins, dict) or not raw_origins:
        raise ValueError(f"transport must be an object like {example}")

    normalized_origins = {}
    for res_key, raw_cities in raw_origins.items():
        res_name = _normalize_resource_key(res_key)
        if not isinstance(raw_cities, (list, tuple)) or not raw_cities:
            raise ValueError(f"transport must be an object like {example}")
        checked_ids = []
        for raw_cid in raw_cities:
            orig_id = requireOwnCity(session, raw_cid, f"transport.origins.{res_name}")
            if orig_id == city_id:
                raise ValueError("the city cannot send to itself")
            if orig_id not in checked_ids:
                checked_ids.append(orig_id)
        if res_name in normalized_origins:
            for orig_id in checked_ids:
                if orig_id not in normalized_origins[res_name]:
                    normalized_origins[res_name].append(orig_id)
        else:
            normalized_origins[res_name] = checked_ids

    return {
        "origins": normalized_origins,
        "useFreighters": asBool(transport.get("useFreighters", False), "useFreighters"),
        "useRounding": asBool(transport.get("useRounding", True), "useRounding"),
    }


def _transport_from_shipments(shipments):
    """Convert legacy menu shipments list to normalized transport dict."""
    origins = {}
    use_freighters = False
    use_rounding = True
    for shipment in shipments:
        if not isinstance(shipment, dict):
            continue
        use_freighters = use_freighters or bool(shipment.get("useFreighters", False))
        if "useRounding" in shipment:
            use_rounding = bool(shipment.get("useRounding", True))
        raw_origins = shipment.get("origins") or {}
        if not isinstance(raw_origins, dict):
            continue
        for res_key, cities in raw_origins.items():
            res_name = _normalize_resource_key(res_key)
            city_ids = origins.setdefault(res_name, [])
            for c in cities or []:
                cid = str(c["id"] if isinstance(c, dict) else c)
                if cid not in city_ids:
                    city_ids.append(cid)
    if not origins:
        return None
    return {
        "origins": origins,
        "useFreighters": use_freighters,
        "useRounding": use_rounding,
    }


def _resolve_building_slot(city, position_or_name):
    if isinstance(position_or_name, int) and not isinstance(position_or_name, bool):
        pos = position_or_name
        slot = next((b for b in city["position"] if b.get("position") == pos and not _isEmptySlot(b)), None)
        if slot is None:
            raise ValueError(f"{position_or_name} is not a building of {city['name']}")
        return slot

    text = str(position_or_name).strip()
    if re.fullmatch(r"-?\d+", text):
        pos = int(text)
        slot = next((b for b in city["position"] if b.get("position") == pos and not _isEmptySlot(b)), None)
        if slot is None:
            raise ValueError(f"{position_or_name} is not a building of {city['name']}")
        return slot

    lowered = text.lower()
    slot = next(
        (
            b
            for b in city["position"]
            if not _isEmptySlot(b)
            and lowered in (str(b.get("building", "")).lower(), str(b.get("name", "")).lower())
        ),
        None,
    )
    if slot is None:
        raise ValueError(f"'{position_or_name}' is not a building of {city['name']}")
    return slot


def prepare_constructionList(session, city_id=None, buildings=None, transport=None, expand=True, **kwargs):
    """Validate and normalize a constructionList task configuration."""
    city_id = requireOwnCity(session, city_id, "city_id")
    city = getCityById(session, city_id)

    if "expand_overall" in kwargs and expand is True:
        expand = kwargs["expand_overall"]
    expand = asBool(expand, "expand")

    if transport is None and kwargs.get("shipments"):
        transport = _transport_from_shipments(kwargs["shipments"])

    non_empty = [b for b in city["position"] if not _isEmptySlot(b)]
    buildings_listing = ", ".join(
        f"{b['position']} = {b.get('name', b['building'])} ({b['building']}, level {b.get('level', 0)})"
        for b in non_empty
    )
    if not isinstance(buildings, (list, tuple)) or len(buildings) == 0:
        raise ValueError(
            f'buildings must be a list like [{{"position": 0, "upgradeTo": 12}}]. '
            f"Buildings of {city['name']}: {buildings_listing}"
        )

    normalized_buildings = []
    seen_positions = set()
    for idx, entry in enumerate(buildings):
        if not isinstance(entry, dict):
            raise ValueError(f"buildings[{idx}] must be an object with 'position' and 'upgradeTo'")
        if "position" not in entry:
            raise ValueError(f"buildings[{idx}].position is needed")
        slot = _resolve_building_slot(city, entry["position"])
        pos = int(slot["position"])
        if pos in seen_positions:
            raise ValueError(f"{slot.get('name', pos)} is already in the list")
        seen_positions.add(pos)

        current = int(slot.get("level", 0)) + (1 if slot.get("isBusy") else 0)
        upgrade_to = asInt(entry.get("upgradeTo"), f"buildings[{idx}].upgradeTo", minimum=1)
        if upgrade_to <= current:
            raise ValueError(f"{slot.get('name', pos)} is already at level {current}")

        item = {"position": pos, "upgradeTo": upgrade_to}
        if entry.get("transport") is not None:
            item["transport"] = _normalize_transport(session, city_id, entry["transport"])
        normalized_buildings.append(item)

    normalized_transport = _normalize_transport(session, city_id, transport) if transport is not None else None

    plans = plan_construction(session, city, normalized_buildings)
    for plan in plans:
        max_level = int(plan["building"]["upgradeTo"])
        if plan["requested"] > max_level:
            raise ValueError(
                f"{plan['building'].get('name', 'Building')} can only be expanded up to level {max_level}"
            )

    config = {
        "city_id": city_id,
        "expand": expand,
        "buildings": normalized_buildings,
    }
    config["transport"] = normalized_transport
    return config


@task("constructionList", prepare=prepare_constructionList)
def do_it(session, city_id, buildings, transport=None, expand=True, **kwargs):
    """Run the construction queue and any missing-resource shipments."""
    if "expand_overall" in kwargs and expand is True:
        expand = kwargs["expand_overall"]
    if transport is None and kwargs.get("shipments"):
        transport = _transport_from_shipments(kwargs["shipments"])
    wait_resources = bool(kwargs.get("wait_resources", expand))

    city = getCityById(session, city_id)
    setInfoSignal(session, f"Construction list in {city.get('name', city_id)}")

    _, time_reduction = getChronosForgeReduction(session, city)
    plans = plan_construction(session, city, buildings, time_reduction=time_reduction)

    threads = []
    for plan in plans:
        missing = plan["missing"]
        if not any(missing):
            continue
        tr = plan.get("transport") or transport
        if not tr or not tr.get("origins"):
            continue

        origins_for_missing = {}
        for res_idx, amount in enumerate(missing):
            if amount <= 0:
                continue
            res_name = RESOURCE_KEYS[res_idx]
            city_ids = tr["origins"].get(res_name) or tr["origins"].get(res_idx) or tr["origins"].get(str(res_idx))
            if city_ids:
                origins_for_missing[res_idx] = [
                    cid if isinstance(cid, dict) else getCityById(session, cid)
                    for cid in city_ids
                ]

        if origins_for_missing:
            t = threading.Thread(
                target=sendResourcesNeeded,
                args=(
                    session,
                    city_id,
                    origins_for_missing,
                    missing,
                    bool(tr.get("useFreighters", False)),
                    bool(tr.get("useRounding", True)),
                ),
            )
            t.start()
            threads.append(t)

    construction_queue = [t for plan in plans for t in plan["times"]]
    for plan in plans:
        expandBuilding(session, city_id, plan["building"], wait_resources, construction_queue)

    for t in threads:
        t.join()

    sendToBot(session, f"{city.get('name', city_id)}: Construction list completed.")


@configurator
def constructionList(session, event, stdin_fd, predetermined_input):
    """Interactive menu for queueing multiple building upgrades in a city."""
    try:
        banner()
        print("Select the city where to expand buildings:")
        city = chooseCity(session)

        non_empty = [b for b in city["position"] if not _isEmptySlot(b)]
        if not non_empty:
            print("No buildings found in this city.")
            enter()
            return None

        selected = []
        selected_positions = set()
        while True:
            banner()
            print("Buildings in {}:".format(city.get("cityName", city.get("name", city["id"]))))
            print("(0) {}".format("Continue" if selected else "Exit"))
            available = [b for b in non_empty if b["position"] not in selected_positions]
            for idx, b in enumerate(available, start=1):
                lvl = int(b.get("level", 0))
                busy_str = " (+1)" if b.get("isBusy") else ""
                print("({}) {} (lvl {}{})".format(idx, b.get("name", b["building"]), lvl, busy_str))

            if selected:
                print("\nQueued:")
                for item in selected:
                    print("- {} -> level {}".format(item["name"], item["upgradeTo"]))

            choice = read(min=0, max=len(available))
            if choice == 0:
                break
            b = available[choice - 1]
            current = int(b.get("level", 0)) + (1 if b.get("isBusy") else 0)
            target = read(msg="Upgrade {} from {} to level: ".format(b.get("name", b["building"]), current), min=current + 1)
            selected.append({"position": b["position"], "upgradeTo": target, "name": b.get("name", b["building"])})
            selected_positions.add(b["position"])

        if not selected:
            return None

        buildings_cfg = [{"position": item["position"], "upgradeTo": item["upgradeTo"]} for item in selected]
        plans = plan_construction(session, city, buildings_cfg)

        total_missing = [0] * len(materials_names)
        for plan in plans:
            for i, val in enumerate(plan["missing"]):
                total_missing[i] += val

        transport_cfg = None
        if any(total_missing):
            banner()
            print("Missing resources:")
            for i, val in enumerate(total_missing):
                if val > 0:
                    print("- {}: {}".format(materials_names[i], addThousandSeparator(val)))
            print("\nAutomatically transport missing resources? [Y/n]")
            if read(values=["y", "Y", "n", "N", ""]).lower() != "n":
                print("Ship type: (1) Trade ships (2) Freighters")
                ship_type = read(min=1, max=2, digit=True, default=1)
                origins, proceed = sendResourcesMenu(session, city["id"], total_missing)
                if proceed and origins:
                    transport_cfg = {
                        "origins": {
                            RESOURCE_KEYS[idx]: [str(c["id"]) for c in cs]
                            for idx, cs in origins.items()
                        },
                        "useFreighters": ship_type == 2,
                        "useRounding": True,
                    }

        return {
            "session": session,
            "city_id": str(city["id"]),
            "buildings": buildings_cfg,
            "transport": transport_cfg,
            "expand": True,
        }
    except KeyboardInterrupt:
        return None
