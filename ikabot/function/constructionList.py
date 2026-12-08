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
from functools import cache
from urllib.parse import parse_qs, urlparse

import requests

from ikabot.config import *
from ikabot.function.sendResources import RESOURCE_KEYS
from ikabot.helpers.activityCoordinator import activity
from ikabot.helpers.botComm import *
from ikabot.helpers.decorators import configurator, task
from ikabot.helpers.getJson import getCity
from ikabot.helpers.gui import *
from ikabot.helpers.pedirInfo import *
from ikabot.helpers.planRoutes import *
from ikabot.helpers.resources import getAvailableResources
from ikabot.helpers.signals import setInfoSignal
from ikabot.helpers.taskConfig import asBool, asInt, getCityById, requireOwnCity
from ikabot.helpers.varios import *
from ikabot.helpers.wineReserve import WINE_INDEX, WINE_RESERVE, WINE_RESERVE_HOURS, getWineReserve
from ikabot.web.session import normal_get

# Planning margin only; the live check remains authoritative after transports.
WINE_TRANSPORT_BUFFER_HOURS = 1

_REDUCER_BUILDINGS = {
    "carpentering": 0,
    "vineyard": 1,
    "architect": 2,
    "optician": 3,
    "fireworker": 4,
}


def getResourcesOverCapacity(city, resourcesNeeded):
    capacity = city.get("storageCapacity")
    if capacity is None:
        return []
    listed = city.get("resourcesListedForSale", [0] * len(materials_names))
    return [
        (materials_names[i], needed, max(0, capacity - listed[i]))
        for i, needed in enumerate(resourcesNeeded)
        if needed > max(0, capacity - listed[i])
    ]


def _constructionRequirements(session, city, costs, waiting_seconds=0):
    required = list(costs)
    if required[WINE_INDEX] > 0:
        required[WINE_INDEX] += getWineReserve(session, city, waiting_seconds)
    return required


def _waitForWineReserve(session, city, building, wait_for_resources):
    """
    Asigura ca avem resursele pentru constructie. Daca cladirea cere vin (ex: Palat),
    asteapta transporturile daca sunt pe drum, dar daca transporturile au sosit si avem
    vinul necesar pentru costul cladirii, permite upgrade-ul chiar daca taverna a consumat
    o parte din rezerva in timpul transportului.
    """
    notified = False
    while True:
        costs = getResourcesNeeded(session, city, dict(building), building["level"], building["level"] + 1)
        if any(cost < 0 for cost in costs):
            return None

        wine_cost = costs[WINE_INDEX]
        wine_available = city["availableResources"][WINE_INDEX]

        # Daca cladirea nu consuma vin, putem continua direct
        if wine_cost == 0:
            return city

        wine_reserve = getWineReserve(session, city, 0)
        full_required = wine_cost + wine_reserve

        # Cazul ideal: avem vin pentru constructie SI toata rezerva intacta
        if wine_available >= full_required:
            return city

        # Daca avem destul vin pentru costul cladirii
        if wine_available >= wine_cost:
            seconds = getMinimumWaitingTime(session) if wait_for_resources else 0
            # Daca inca mai vin nave pe drum, asteptam sa soseasca tot vinul
            if seconds > 0:
                wait(seconds + 5)
                city = getCity(session.get(city_url + str(city["id"])))
                building = city["position"][building["position"]]
                continue
            else:
                # Toate navele au sosit; chiar daca taverna a baut o parte din rezerva,
                # avem vinul pentru cladire -> CONSTRUIM!
                return city

        # Daca NU avem destul vin nici macar pentru costul de constructie:
        if not notified:
            sendToBot(
                session,
                f"{city.get('cityName', city.get('name', city['id']))}: construction paused. "
                f"Need {wine_cost:,} wine for {building['name']}, have {wine_available:,}.",
            )
            notified = True

        if not wait_for_resources:
            return None

        seconds = getMinimumWaitingTime(session)
        if seconds <= 0:
            sendToBot(
                session,
                f"{city.get('cityName', city.get('name', city['id']))}: no transport detected; "
                f"construction of {building['name']} stopped due to insufficient wine.",
            )
            return None

        wait(seconds + 5)
        city = getCity(session.get(city_url + str(city["id"])))
        building = city["position"][building["position"]]


def _parseConstructionTime(row):
    cells = re.findall(r'<td class="costs">(.*?)</td>', row, re.DOTALL | re.IGNORECASE)
    if not cells:
        return None

    cell = cells[-1]
    match = re.search(r'data-(?:seconds|duration|time)=["\'](\d+)', cell)
    if match:
        return int(match.group(1))

    values = re.findall(r'title=["\']([^"\']+)', cell)
    values.append(re.sub(r"<[^>]+>", " ", html.unescape(cell)))
    day = 86400
    units = {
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
    for value in values:
        parts = re.findall(r"(\d+)\s*([YADdHhMmsS])", value)
        if parts:
            return sum(int(amount) * units[unit] for amount, unit in parts)
    return None


def _formatEndTime(timestamp):
    return time.strftime("%H:%M:%S", time.localtime(timestamp))


def _formatRemainingTime(seconds):
    seconds = max(0, int(seconds))
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    values = ((days, "D"), (hours, "H"), (minutes, "M"), (seconds, "S"))
    return " ".join("{}{}".format(value, unit) for value, unit in values if value) or "0S"


def _findHtml(value, element_id):
    if isinstance(value, str):
        return value if element_id in value and "ambrosiaIcon" in value else None
    if isinstance(value, list):
        for item in value:
            result = _findHtml(item, element_id)
            if result is not None:
                return result
    if isinstance(value, dict):
        for item in value.values():
            result = _findHtml(item, element_id)
            if result is not None:
                return result
    return None


def _getFreeSpeedupParams(response, city_id, position):
    try:
        popup = _findHtml(json.loads(response, strict=False), "js_buildingSpeedupActivateBtn")
    except (TypeError, ValueError):
        popup = response if isinstance(response, str) else None
    if popup is None:
        return None

    buttons = re.findall(
        r'<a\b(?=[^>]*\bid=["\']js_buildingSpeedupActivateBtn["\'])[^>]*>.*?</a>',
        popup,
        re.DOTALL,
    )
    if len(buttons) != 1:
        return None
    button = buttons[0]

    span_pattern = r'<span\b(?=[^>]*\bclass=["\'][^"\']*\bambrosiaIcon\b[^"\']*["\'])[^>]*>'
    ambrosia_spans = re.findall(span_pattern, button)
    costs = re.findall(span_pattern + r'\s*(\d+)\s*</span>', button)
    if len(ambrosia_spans) != 1 or len(costs) != 1 or costs[0] != "0":
        return None

    href = re.search(r'href=["\']([^"\']+)', button)
    if href is None:
        return None

    query = parse_qs(urlparse(html.unescape(href.group(1))).query)
    required = {
        "action": "Premium",
        "function": "buildingSpeedup",
        "cityId": str(city_id),
        "position": str(position),
    }
    if any(query.get(key) != [value] for key, value in required.items()):
        return None
    if query.get("currentCityId", [str(city_id)]) != [str(city_id)]:
        return None
    if len(query.get("level", [])) != 1 or not query["level"][0].isdigit():
        return None

    return {
        **required,
        "level": query["level"][0],
        "backgroundView": "city",
        "currentCityId": str(city_id),
        "actionRequest": actionRequest,
        "ajax": "1",
    }


def tryFreeBuildingSpeedup(session, city_id, building):
    popup_params = {
        "view": "buildingSpeedup",
        "cityId": city_id,
        "position": building["position"],
        "backgroundView": "city",
        "currentCityId": city_id,
        "actionRequest": actionRequest,
        "ajax": "1",
    }
    response = session.post(params=popup_params)
    speedup_params = _getFreeSpeedupParams(response, city_id, building["position"])
    if speedup_params is None:
        return False

    wait(random.randint(1, SPEEDUP_RANDOMWAIT))
    response = session.post(params=popup_params)
    speedup_params = _getFreeSpeedupParams(response, city_id, building["position"])
    if speedup_params is None:
        return False

    session.post(params=speedup_params)
    return True


def waitForConstruction(session, city_id, final_lvl, construction_queue=None):
    speedup_tried = False
    while True:
        html_city = session.get(city_url + str(city_id))
        city = getCity(html_city)

        construction_buildings = [
            building for building in city["position"] if "completed" in building
        ]
        if len(construction_buildings) == 0:
            return city

        construction_building = construction_buildings[0]
        construction_time = construction_building["completed"]

        current_time = int(time.time())
        final_time = int(construction_time)
        current_remaining = max(0, final_time - current_time)
        total_remaining = current_remaining + sum(construction_queue or [])
        status = "{}: {} -> level {} / {} , ends {} , all done {}".format(
            city.get("cityName", city.get("name", city_id)),
            construction_building["name"],
            int(construction_building["level"]) + 1,
            final_lvl,
            _formatEndTime(current_time + current_remaining),
            _formatEndTime(current_time + total_remaining),
        )
        session.setStatus(status)

        if CONSTRUCTION_FREE_SPEEDUP:
            if current_remaining > 300:
                wait_seconds = max(5, current_remaining - 300)
            elif current_remaining > 0 and not speedup_tried:
                speedup_tried = True
                if tryFreeBuildingSpeedup(session, city_id, construction_building):
                    session.setStatus(status + " , free speedup sent")
                    msg = "{}: Finished {} for 0 Ambrosia".format(
                        city.get("cityName", city.get("name", city_id)),
                        construction_building["name"],
                    )
                    sendToBotDebug(session, msg, debugON_constructionList)
                else:
                    session.setStatus(status + " , waiting for zero-cost speedup")
                wait_seconds = 5
            else:
                wait_seconds = 5
        else:
            wait_seconds = current_remaining + 10

        msg = "{}: I wait {:d} seconds so that {} gets to the level {:d}".format(
            city.get("cityName", city.get("name", city_id)),
            current_remaining,
            construction_building["name"],
            int(construction_building["level"]) + 1,
        )
        sendToBotDebug(session, msg, debugON_constructionList)
        wait(wait_seconds)


def expandBuilding(session, cityId, building, waitForResources, construction_queue=None):
    current_level = building["level"]
    if building.get("isBusy"):
        current_level += 1
    levels_to_upgrade = building["upgradeTo"] - current_level
    position = building["position"]
    upgradeTo = building["upgradeTo"]
    time.sleep(random.randint(5, 15))

    for lv in range(levels_to_upgrade):
        city = waitForConstruction(session, cityId, upgradeTo, construction_queue)
        building = city["position"][position]

        if building["canUpgrade"] is False and waitForResources is True:
            while building["canUpgrade"] is False:
                time.sleep(60)
                seconds = getMinimumWaitingTime(session)
                html_city = session.get(city_url + str(cityId))
                city = getCity(html_city)
                building = city["position"][position]
                if seconds == 0:
                    break
                wait(seconds + 5)

        if building["canUpgrade"] is False:
            msg = "City:{}\n".format(city["cityName"])
            msg += "Building:{}\n".format(building["name"])
            msg += "The building could not be completed due to lack of resources.\n"
            msg += "Missed {:d} levels".format(levels_to_upgrade - lv)
            sendToBot(session, msg)
            return

        city = _waitForWineReserve(session, city, building, waitForResources)
        if city is None:
            return
        expected_level = city["position"][position]["level"]
        if expected_level >= upgradeTo:
            sendToBot(session, f"{city['cityName']}: target level already reached; no additional upgrade sent.")
            return

        with activity(session):
            city = getCity(session.get(city_url + str(cityId)))
            building = city["position"][position]
            if building["isBusy"] or building["level"] != expected_level:
                sendToBot(session, f"{city['cityName']}: construction changed while waiting; please requeue the upgrade.")
                return

            city = _waitForWineReserve(session, city, building, False)
            if city is None:
                return

            building = city["position"][position]
            if not building["canUpgrade"]:
                sendToBot(session, f"{city['cityName']}: construction stopped; resources changed before upgrade.")
                return

            url = "action=UpgradeExistingBuilding&actionRequest={}&cityId={}&position={:d}&level={}&activeTab=tabSendTransporter&backgroundView=city&currentCityId={}&templateView={}&ajax=1".format(
                actionRequest,
                cityId,
                position,
                building["level"],
                cityId,
                building["building"],
            )
            resp = session.post(url)
            html_city = session.get(city_url + str(cityId))
            city = getCity(html_city)
            building = city["position"][position]

        if building["isBusy"] is False:
            msg = "{}: The building {} was not extended".format(
                city["cityName"], building["name"]
            )
            sendToBot(session, msg)
            sendToBot(session, resp)
            return
        if construction_queue:
            construction_queue.pop(0)

        msg = "{}: The building {} is being extended to level {:d}.".format(
            city["cityName"], building["name"], building["level"] + 1
        )
        sendToBotDebug(session, msg, debugON_constructionList)

    city = waitForConstruction(session, cityId, upgradeTo, construction_queue)
    building = city["position"][position]
    msg = "{}: The building {} finished extending to level: {:d}.".format(
        city["cityName"], building["name"], building["level"]
    )
    sendToBotDebug(session, msg, debugON_constructionList)


def getCostsReducers(city):
    reducers_per_material = [0] * len(materials_names)
    assert len(reducers_per_material) == 5

    for building in city["position"]:
        if building["name"] == "empty":
            continue
        lv = building["level"]
        if building["building"] == "carpentering":
            reducers_per_material[0] = lv
        elif building["building"] == "vineyard":
            reducers_per_material[1] = lv
        elif building["building"] == "architect":
            reducers_per_material[2] = lv
        elif building["building"] == "optician":
            reducers_per_material[3] = lv
        elif building["building"] == "fireworker":
            reducers_per_material[4] = lv
    return reducers_per_material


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
        match = re.search(r"(\d+(?:[.,]\d+)?)\s*%", str(raw))
        if match:
            pct = float(match.group(1).replace(",", "."))
            return level, max(0.0, min(0.95, pct / 100.0))
    except Exception:
        pass
    return level, 0.0


def getResourcesNeeded(session, city, building, current_level, final_level, simulated_reducers=None, time_reduction=0.0):
    building_detail_url = "view=buildingDetail&buildingId=0&helpId=1&backgroundView=city&currentCityId={}&templateView=ikipedia&actionRequest={}&ajax=1".format(
        city["id"], actionRequest
    )
    building_detail_response = session.post(building_detail_url)
    building_detail = json.loads(building_detail_response, strict=False)
    building_html = building_detail[1][1][1]

    regex_building_detail = (
        r'<div class="(?:selected)? button_building '
        + re.escape(building["building"])
        + r'"\s*onmouseover="\$\(this\)\.addClass\(\'hover\'\);" onmouseout="\$\(this\)\.removeClass\(\'hover\'\);"\s*onclick="ajaxHandlerCall\(\'\?(.*?)\'\);'
    )
    match = re.search(regex_building_detail, building_html)
    building_costs_url = match.group(1)
    building_costs_url += "backgroundView=city&currentCityId={}&templateView=buildingDetail&actionRequest={}&ajax=1".format(
        city["id"], actionRequest
    )
    building_costs_response = session.post(building_costs_url)
    building_costs = json.loads(building_costs_response, strict=False)
    html_costs = building_costs[1][1][1]

    sessionData = session.getSessionData()
    if "reduccion_inv_max" in sessionData:
        costs_reduction = 14
    else:
        url = "view=noViewChange&researchType=economy&backgroundView=city&currentCityId={}&templateView=researchAdvisor&actionRequest={}&ajax=1".format(
            city["id"], actionRequest
        )
        rta = session.post(url)
        rta = json.loads(rta, strict=False)
        studies = rta[2][1]["new_js_params"]
        studies = json.loads(studies, strict=False)
        studies = studies["currResearchType"]

        costs_reduction = 0
        for study in studies:
            if studies[study]["liClass"] != "explored":
                continue
            link = studies[study]["aHref"]
            if "2020" in link:
                costs_reduction += 2
            elif "2060" in link:
                costs_reduction += 4
            elif "2100" in link:
                costs_reduction += 8

        if costs_reduction == 14:
            sessionData["reduccion_inv_max"] = True
            session.setSessionData(sessionData)

    costs_reduction /= 100
    costs_reduction = 1 - costs_reduction

    if simulated_reducers is None:
        costs_reductions = getCostsReducers(city)
    else:
        costs_reductions = simulated_reducers

    resources_types = re.findall(
        r'<th class="costs"><img src="(.*?)\.png"/></th>', html_costs
    )[:-1]

    matches = re.findall(
        r'<td class="level">\d+</td>(?:\s+<td class="costs">.*?</td>)+', html_costs
    )

    final_costs = [0] * len(materials_names)
    construction_time = 0
    construction_times = []
    levels_to_upgrade = 0
    for match in matches:
        lv = re.search(r'"level">(\d+)</td>', match).group(1)
        lv = int(lv)

        if lv <= current_level:
            continue
        if lv > final_level:
            break

        levels_to_upgrade += 1
        level_time = _parseConstructionTime(match)
        if level_time is not None:
            if time_reduction > 0:
                level_time = max(1, round(level_time * (1.0 - time_reduction)))
            construction_time += level_time
            construction_times.append(level_time)

        costs = re.findall(r'<td class="costs"><div.*>([\d,\.\s\xa0]*)</div></div></td>', match)
        costs = [value.replace('\xa0', '').replace(' ', '') for value in costs]

        for i in range(len(costs)):
            img_url = resources_types[i] + ".png"
            if not img_url.startswith("http"):
                img_url = "https:" + img_url
            resource_type = checkhash(img_url)

            resource_index = 0
            for j in range(len(materials_names_tec)):
                name = materials_names_tec[j]
                if resource_type == name:
                    resource_index = j
                    break

            cost = costs[i]
            cost = cost.replace(",", "").replace(".", "")
            cost = 0 if cost == "" else int(cost)

            investigation_multiplier = Decimal(str(costs_reduction))
            building_reduction = Decimal(costs_reductions[resource_index]) / Decimal(100)
            final_multiplier = investigation_multiplier - building_reduction
            real_cost = Decimal(cost) * (final_multiplier / investigation_multiplier)
            final_costs[resource_index] += math.ceil(real_cost)

        if building["building"] == "carpentering":
            costs_reductions[0] = min(50, costs_reductions[0] + 1)
        elif building["building"] == "vineyard":
            costs_reductions[1] = min(50, costs_reductions[1] + 1)
        elif building["building"] == "architect":
            costs_reductions[2] = min(50, costs_reductions[2] + 1)
        elif building["building"] == "optician":
            costs_reductions[3] = min(50, costs_reductions[3] + 1)
        elif building["building"] == "fireworker":
            costs_reductions[4] = min(50, costs_reductions[4] + 1)

    building["levelsAvailable"] = levels_to_upgrade
    building["constructionTime"] = construction_time
    building["constructionTimes"] = construction_times
    return final_costs


def _round_up_resources(amount):
    if amount < 1000:
        return math.ceil(amount / 100) * 100
    elif amount < 10000:
        return math.ceil(amount / 500) * 500
    else:
        return math.ceil(amount / 1000) * 1000


def sendResourcesNeeded(session, destination_city_id, city_origins, missing_resources, useFreighters=False, useRounding=False):
    info = "\nTransport resources to upload building\n"

    try:
        html_city = session.get(city_url + str(destination_city_id))
        cityD = getCity(html_city)

        combined = {}
        refreshed_origins = {}
        room = list(cityD.get("freeSpaceForResources", [max(0, cityD.get("storageCapacity", 0) - amount) for amount in cityD["availableResources"]]))

        for i in range(len(materials_names)):
            missing = missing_resources[i]
            if missing <= 0:
                continue

            target = _round_up_resources(missing) if useRounding else missing
            if target > room[i]:
                sendToBot(session, f"{cityD['cityName']}: insufficient free storage for {materials_names[i]} shipment ({target:,} requested, {room[i]:,} free). Shipment capped.")
                target = max(0, room[i])
            remaining = target

            for cityOrigin in city_origins.get(i) or city_origins.get(str(i)) or []:
                if remaining == 0:
                    break

                origin_id = cityOrigin["id"] if isinstance(cityOrigin, dict) else cityOrigin
                if origin_id not in refreshed_origins:
                    refreshed_origins[origin_id] = getCity(session.get(city_url + str(origin_id)))
                cityOrigin = refreshed_origins[origin_id]
                available = cityOrigin["availableResources"][i]

                # Protectia se aplica strict pentru vin!
                if i == WINE_INDEX:
                    available = max(0, available - getWineReserve(session, cityOrigin))

                send = min(available, remaining)
                if send <= 0:
                    continue
                remaining -= send

                city_id = cityOrigin["id"]
                if city_id not in combined:
                    combined[city_id] = (cityOrigin, [0] * len(materials_names))
                combined[city_id][1][i] += send
                cityOrigin["availableResources"][i] -= send

            if remaining > 0:
                if i == WINE_INDEX:
                    sendToBot(session, f"{cityD['cityName']}: {remaining:,} wine could not be supplied without dipping into protected wine reserve.")
                else:
                    sendToBot(session, f"{cityD['cityName']}: {remaining:,} {materials_names[i]} could not be supplied (insufficient available stock in origin cities).")

        routes = []
        for city_id, (cityOrigin, toSend) in combined.items():
            route = (cityOrigin, cityD, cityD["islandId"], *toSend)
            routes.append(route)

        if routes:
            executeRoutes(session, routes, useFreighters)
    except Exception:
        msg = "Error in:\n{}\nCause:\n{}".format(info, traceback.format_exc())
        sendToBot(session, msg)


def chooseResourceProviders(session, cities_ids, cities, city_id, resource, missing):
    send_resources_flag = True
    expand_flag = True

    banner()
    print("From what cities obtain {}?".format(materials_names[resource].lower()))

    tradegood_initials = [material_name[0] for material_name in materials_names]
    maxName = max(
        (len(cities[city]["name"]) for city in cities if cities[city]["id"] != city_id),
        default=0,
    )

    origin_cities = []
    total_available = 0
    for cityId in cities_ids:
        if cityId == city_id:
            continue

        html_city = session.get(city_url + cityId)
        city = getCity(html_city)

        available = city["availableResources"][resource]
        # Protectie aplicata doar la vin
        if resource == WINE_INDEX:
            available = max(0, available - getWineReserve(session, city))
        if available == 0:
            continue

        tradegood_initial = tradegood_initials[int(cities[cityId]["tradegood"])]
        pad = " " * (maxName - len(cities[cityId]["name"]))
        is_producer = (int(cities[cityId]["tradegood"]) == int(resource))
        msg = "{}{} ({}): {} [{}]:".format(
            pad,
            cities[cityId]["name"],
            tradegood_initial,
            addThousandSeparator(available),
            ("y/N", "Y/n")[is_producer == True],
        )
        choice = read(msg=msg, values=["Y", "y", "N", "n", ""], default=("N", "Y")[is_producer == True])
        if choice.lower() == "n":
            continue

        total_available += available
        origin_cities.append(city)
        if total_available >= missing:
            return origin_cities, send_resources_flag, expand_flag

    print("\nThere are not enough resources.")

    if len(origin_cities) > 0:
        print("\nSend the resources anyway? [Y/n]")
        choice = read(values=["y", "Y", "n", "N", ""])
        if choice.lower() == "n":
            send_resources_flag = False

    print("\nTry to expand the building anyway? [y/N]")
    choice = read(values=["y", "Y", "n", "N", ""])
    if choice.lower() == "n" or choice == "":
        expand_flag = False

    return origin_cities, send_resources_flag, expand_flag


def sendResourcesMenu(session, city_id, missing):
    cities_ids, cities = getIdsOfCities(session)
    origins = {}

    send_resources_flag = True
    expand_flag = True

    for resource in range(len(missing)):
        if missing[resource] <= 0:
            continue

        origin_cities, current_send_resources, current_expand = chooseResourceProviders(
            session, cities_ids, cities, city_id, resource, missing[resource]
        )
        send_resources_flag = current_send_resources
        expand_flag = current_expand
        if send_resources_flag is False and expand_flag:
            print("\nThe building will be expanded if possible.")
            enter()
            return None, expand_flag
        elif send_resources_flag is False:
            return None, expand_flag
        origins[resource] = origin_cities

    if expand_flag:
        print("\nThe resources will be sent and the building will be expanded if possible.")
    else:
        print("\nThe resources will be sent.")

    enter()

    return origins, expand_flag


def getBuildingsToExpand(session, cityId):
    html_city = session.get(city_url + cityId)
    city = getCity(html_city)

    banner()
    print("Which buildings do you want to expand? Separate numbers with commas (7, 1, 3, 5, ...)\n")
    print("(0)\t\texit")
    buildings = [
        building for building in city["position"] if building["name"] != "empty"
    ]
    for i in range(len(buildings)):
        building = buildings[i]
        level = building["level"]

        if building["isMaxLevel"] is True:
            color = bcolors.BLACK
        elif building["canUpgrade"] is True:
            color = bcolors.GREEN
        else:
            color = bcolors.RED
        if level < 10:
            level = " " + str(level)
        else:
            level = str(level)
        if building["isBusy"]:
            level = level + "+"
        print("({:d})\tlv:{}\t{}{}{}".format(i + 1, level, color, building["name"], bcolors.ENDC))

    selected_building_ids = read().split(",")
    selected_building_ids = [
        int(id.strip())
        for id in selected_building_ids
        if id.strip().isdigit()
    ]

    if len(selected_building_ids) == 0 or 0 in selected_building_ids:
        return None

    selected_buildings = []
    for building_id in selected_building_ids:
        if building_id < 1 or building_id > len(buildings):
            continue
        building = buildings[building_id - 1]
        current_level = int(building["level"])
        if building["isBusy"]:
            current_level += 1

        banner()
        print("building:{}".format(building["name"]))
        print("current level:{}".format(current_level))

        final_level = read(min=current_level, msg="increase to level:")
        building["upgradeTo"] = final_level
        selected_buildings.append(building)

    return selected_buildings


@cache
def checkhash(url):
    m = hashlib.md5()
    r = requests.get(url)
    for data in r.iter_content(8192):
        m.update(data)
    digest = m.hexdigest()
    for idx, material_hash in enumerate(material_img_hash):
        if digest == material_hash:
            return materials_names_tec[idx]
    return None


def _isEmptySlot(slot):
    building_type = str(slot.get("building", ""))
    return slot.get("name") == "empty" or building_type == "empty" or building_type.startswith("buildingGround")


def _cityReducersWithBusy(city):
    reducers = getCostsReducers(city)
    for slot in city.get("position", []):
        btype = slot.get("building")
        if btype in _REDUCER_BUILDINGS and slot.get("isBusy"):
            idx = _REDUCER_BUILDINGS[btype]
            reducers[idx] = min(50, reducers[idx] + 1)
    return reducers


def plan_construction(session, city, buildings, time_reduction=0.0):
    """Compute upgrade costs, durations, and remaining missing resources for a build queue."""
    reducers = _cityReducersWithBusy(city)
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

    return {
        "city_id": city_id,
        "expand": expand,
        "buildings": normalized_buildings,
        "transport": normalized_transport,
    }


@task("constructionList", prepare=prepare_constructionList)
def do_it(session, city_id, buildings, transport=None, expand=True, **kwargs):
    # Path 1: launched from the interactive menu with precomputed shipments & building dicts
    if "shipments" in kwargs:
        city_name = kwargs.get("city_name", str(city_id))
        shipments = kwargs["shipments"]
        expand_overall = kwargs.get("expand_overall", expand)
        wait_resources = kwargs.get("wait_resources", True)
        construction_queue = kwargs.get("construction_queue", [])
        total_time = kwargs.get("total_time", 0)

        session.setStatus(
            "{}: queued {} upgrades | total {}".format(
                city_name, len(construction_queue), _formatRemainingTime(total_time)
            )
        )
        info = "\nUpgrade building\n"
        building_log_name = buildings[0]["name"] if len(buildings) == 1 else "Multiple buildings"
        info = info + "City: {}\nBuilding: {}".format(city_name, building_log_name)
        setInfoSignal(session, info)

        threads = []
        for shipment in shipments:
            t = threading.Thread(
                target=sendResourcesNeeded,
                args=(
                    session,
                    city_id,
                    shipment["origins"],
                    shipment["missing"],
                    shipment["useFreighters"],
                    shipment["useRounding"],
                ),
            )
            t.start()
            threads.append(t)

        try:
            if expand_overall:
                for building in buildings:
                    expandBuilding(
                        session, city_id, building, wait_resources, construction_queue
                    )
            else:
                for t in threads:
                    t.join()
        except Exception:
            msg = "Error in:\n{}\nCause:\n{}".format(info, traceback.format_exc())
            sendToBot(session, msg)
        return

    # Path 2: launched via CLI / IPC / relaunch config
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

    wait_resources = bool(expand)
    construction_queue = [t for plan in plans for t in plan["times"]]
    for plan in plans:
        expandBuilding(session, city_id, plan["building"], wait_resources, construction_queue)

    for t in threads:
        t.join()

    sendToBot(session, f"{city.get('name', city_id)}: Construction list completed.")


@configurator
def constructionList(session, event, stdin_fd, predetermined_input):
    banner()
    wait_resources = False
    print("In which city do you want to expand buildings?")
    city = chooseCity(session)
    cityId = city["id"]
    buildings = getBuildingsToExpand(session, cityId)
    if buildings is None or len(buildings) == 0:
        return None

    simulated_resources = list(city["availableResources"])
    simulated_reducers = getCostsReducers(city)

    for b in city["position"]:
        if b["name"] != "empty" and b.get("isBusy", False):
            if b["building"] == "carpentering":
                simulated_reducers[0] = min(50, simulated_reducers[0] + 1)
            elif b["building"] == "vineyard":
                simulated_reducers[1] = min(50, simulated_reducers[1] + 1)
            elif b["building"] == "architect":
                simulated_reducers[2] = min(50, simulated_reducers[2] + 1)
            elif b["building"] == "optician":
                simulated_reducers[3] = min(50, simulated_reducers[3] + 1)
            elif b["building"] == "fireworker":
                simulated_reducers[4] = min(50, simulated_reducers[4] + 1)

    confirmed_buildings = []
    shipments = []
    expand_overall = True

    for building in buildings:
        current_level = building["level"]
        if building["isBusy"]:
            current_level += 1
        final_level = building["upgradeTo"]

        current_reducers = list(simulated_reducers)

        resourcesNeeded = getResourcesNeeded(
            session, city, building, current_level, final_level, current_reducers
        )

        levels_available = building.get("levelsAvailable", final_level - current_level)
        if levels_available < final_level - current_level:
            print(
                "This building only allows you to expand {:d} more levels".format(
                    levels_available
                )
            )
            msg = "Expand {:d} levels? [Y/n]:".format(levels_available)
            rta = read(msg=msg, values=["Y", "y", "N", "n", ""])
            if rta.lower() == "n":
                resourcesNeeded = [-2, -2, -2, -2, -2]

        if -2 in resourcesNeeded:
            print(f"\nSkipping {building['name']}.\n")
            continue

        if -1 in resourcesNeeded:
            return None

        waiting_seconds = max(0, city.get("endUpgradeTime", 0) - time.time())
        waiting_seconds += sum(b.get("constructionTime", 0) for b in confirmed_buildings)
        waiting_seconds += WINE_TRANSPORT_BUFFER_HOURS * 3600

        # Doar vinul primeste rezerva
        required = _constructionRequirements(session, city, resourcesNeeded, waiting_seconds)
        over_capacity = getResourcesOverCapacity(city, required)
        if over_capacity:
            print("[WARNING] Insufficient storage for the planned resources, including wine reserve:")
            for name, needed, capacity in over_capacity:
                print(f"  - {name}: needed {needed:,}, capacity {capacity:,}. Upgrade storage or shorten the construction list.")

        if resourcesNeeded[WINE_INDEX] > 0:
            print(f"Wine protected (reserve plus waiting margin): {required[WINE_INDEX] - resourcesNeeded[WINE_INDEX]:,}")

        missing = [0] * len(materials_names)
        for i in range(len(materials_names)):
            if simulated_resources[i] < required[i]:
                missing[i] = required[i] - simulated_resources[i]

        if sum(missing) > 0:
            print("\nMaterials needed for {} (lv {:d} -> {:d}):".format(building["name"], current_level, final_level))
            for i, name in enumerate(materials_names):
                amount = resourcesNeeded[i]
                if amount == 0:
                    continue
                print("- {}: {}".format(name, addThousandSeparator(max(0, amount))))
            print("")

            print("Missing:")
            for i in range(len(materials_names)):
                if missing[i] <= 0:
                    continue
                name = materials_names[i].lower()
                print("{} of {}".format(addThousandSeparator(missing[i]), name))
            print("")

            print("Automatically transport resources? [Y/n]")
            rta = read(values=["y", "Y", "n", "N", ""])
            if rta.lower() == "n":
                print("Proceed anyway? [Y/n]")
                rta = read(values=["y", "Y", "n", "N", ""])
                if rta.lower() == "n":
                    print(f"\nSkipping {building['name']} due to user cancellation.\n")
                    continue
            else:
                print("What type of ships do you want to use? (Default: Trade ships)")
                print("(1) Trade ships")
                print("(2) Freighters")
                shiptype = read(min=1, max=2, digit=True, empty=True)
                if shiptype == '':
                    shiptype = 1
                if shiptype == 1:
                    useFreighters = False
                elif shiptype == 2:
                    useFreighters = True
                print("Round up transport amounts? [Y/n]")
                print("(amounts will be rounded up but capped at what each city can provide)")
                rta_round = read(values=["y", "Y", "n", "N", ""])
                useRounding = rta_round.lower() != "n"
                wait_resources = True
                origins, current_expand = sendResourcesMenu(session, cityId, missing)

                if not current_expand:
                    expand_overall = False

                if origins:
                    shipments.append({
                        "origins": origins,
                        "missing": missing,
                        "useFreighters": useFreighters,
                        "useRounding": useRounding
                    })
        else:
            print("\nMaterials needed for {} (lv {:d} -> {:d}):".format(building["name"], current_level, final_level))
            for i, name in enumerate(materials_names):
                amount = resourcesNeeded[i]
                if amount == 0:
                    continue
                print("- {}: {}".format(name, addThousandSeparator(max(0, amount))))
            print("")

            print("You have enough materials")
            print("Proceed? [Y/n]")
            rta = read(values=["y", "Y", "n", "N", ""])
            if rta.lower() == "n":
                print(f"\nSkipping {building['name']} due to user cancellation.\n")
                continue

        confirmed_buildings.append(building)
        simulated_reducers = current_reducers

        for i in range(len(materials_names)):
            if simulated_resources[i] < resourcesNeeded[i]:
                simulated_resources[i] = 0
            else:
                simulated_resources[i] -= resourcesNeeded[i]

    buildings = confirmed_buildings

    total_time = sum(building["constructionTime"] for building in buildings)
    active_time = int(city.get("endUpgradeTime", 0)) - int(time.time())
    total_time += max(0, active_time)
    construction_queue = [
        duration
        for building in buildings
        for duration in building["constructionTimes"]
    ]
    if buildings:
        print("\nTotal construction time: {}".format(daysHoursMinutes(total_time)))

    if (not buildings or len(buildings) == 0) and len(shipments) == 0:
        return None

    return {
        "session": session,
        "city_id": cityId,
        "city_name": city["cityName"],
        "buildings": buildings,
        "shipments": shipments,
        "expand_overall": expand_overall,
        "wait_resources": wait_resources,
        "construction_queue": construction_queue,
        "total_time": total_time,
    }
