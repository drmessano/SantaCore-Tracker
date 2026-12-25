#!/usr/bin/env python3
"""Advertise Santa's position from a MeshCore companion node.

--track world  flies the planned route in route.json, which stops in every
               country between 8 PM and sunrise local time (default)
--track night  flies a continuous route through places where it is dark and
               past 8 PM local
--track keps   follows the traditional Santa_Claus orbit

The node can be blank: every connect sets its radio, name, clock, location sharing
and 3-byte paths, turns off GPS, and auto-adds people (not repeaters, rooms or
sensors) as contacts so they can message him. Those settings stay on the node
afterward.

Each time he reaches a place, he names it on the #santa channel.

Between adverts he answers "Merry Christmas" in private messages and on #santa.
Each person gets three different replies, then a cool-off.

Requires: pip install meshcore sgp4 geonamescache numpy
"""

def _install_serial_boot_wait():
    import asyncio
    import os
    try:
        from meshcore.serial_cx import SerialConnection
    except ImportError:  # --dry-run works without meshcore
        return
    boot_wait = float(os.environ.get("BOOT_WAIT", "8"))
    original_connect = SerialConnection.connect

    async def connect(self, *args, **kwargs):
        # Leave DTR/RTS as the open set them.
        self.dtr = self.rts = None
        port = await original_connect(self, *args, **kwargs)
        print(f"Port open. Waiting {boot_wait:g}s for the node to boot...", flush=True)
        await asyncio.sleep(boot_wait)
        return port

    SerialConnection.connect = connect


_install_serial_boot_wait()


import argparse
import asyncio
import json
import math
import random
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from sgp4.api import WGS72, Satrec, jday
from sgp4.propagation import gstime

# Traditional Santa_Claus keps, published for 2007: over the North Pole at
# 2000Z on 24 December, then south over central Europe.
KEPS_EPOCH = datetime(2007, 12, 24, 20, 0, tzinfo=timezone.utc)
INCL, RAAN, ECC = 89.9500, 233.3808, 0.0012602
ARGP, MEAN_ANOM, REVS_PER_DAY = 180.0, 270.0, 15.0


def gmst_deg(t):
    jd, fr = jday(t.year, t.month, t.day, t.hour, t.minute, t.second)
    return math.degrees(gstime(jd + fr))


def santa_orbit(year):
    """Move the 2007 set to `year`. RAAN shifts with sidereal time so the
    ground track over Earth stays the same as the original."""
    epoch = KEPS_EPOCH.replace(year=year)
    raan = (RAAN + gmst_deg(epoch) - gmst_deg(KEPS_EPOCH)) % 360
    days = (epoch - datetime(1949, 12, 31, tzinfo=timezone.utc)) / timedelta(days=1)
    sat = Satrec()
    sat.sgp4init(WGS72, "i", 1, days, 0.0, 0.0, 0.0, ECC, math.radians(ARGP),
                 math.radians(INCL), math.radians(MEAN_ANOM),
                 REVS_PER_DAY * 2 * math.pi / 1440, math.radians(raan))
    return sat


def position(sat, t):
    """Return geodetic latitude and longitude in degrees."""
    jd, fr = jday(t.year, t.month, t.day, t.hour, t.minute, t.second)
    err, (x, y, z), _ = sat.sgp4(jd, fr)
    if err:
        raise RuntimeError(f"SGP4 error {err}")
    lon = (math.degrees(math.atan2(y, x) - gstime(jd + fr)) + 180) % 360 - 180
    e2, a, p = 0.00669437999, 6378.137, math.hypot(x, y)
    lat = math.atan2(z, p)
    for _ in range(5):
        n = a / math.sqrt(1 - e2 * math.sin(lat) ** 2)
        lat = math.atan2(z + e2 * n * math.sin(lat), p)
    return math.degrees(lat), lon


NORTH_POLE = (90.0, 0.0, "North Pole")  # polar night: dark all of December
# Small places the city database omits, at the two ends of the route.
EXTRA_CITIES = [
    ("Kiritimati", 1.87, -157.43, 7000, "KI", "Pacific/Kiritimati"),
    ("Nuku'alofa", -21.14, -175.20, 27000, "TO", "Pacific/Tongatapu"),
    ("Apia", -13.83, -171.77, 37000, "WS", "Pacific/Apia"),
    ("Pago Pago", -14.28, -170.70, 12000, "AS", "Pacific/Pago_Pago"),
]


def distance_km(a, b):
    la, lb = math.radians(a[0]), math.radians(b[0])
    c = (math.sin(la) * math.sin(lb)
         + math.cos(la) * math.cos(lb) * math.cos(math.radians(a[1] - b[1])))
    return 6371 * math.acos(max(-1.0, min(1.0, c)))


def sun_elevation(lat, lon, t):
    """Solar elevation in degrees, good to a fraction of a degree."""
    d = (t - datetime(2000, 1, 1, 12, tzinfo=timezone.utc)) / timedelta(days=1)
    g = math.radians(357.529 + 0.98560028 * d)
    ecl = math.radians(280.459 + 0.98564736 * d
                       + 1.915 * math.sin(g) + 0.020 * math.sin(2 * g))
    obl = math.radians(23.439)
    dec = math.asin(math.sin(obl) * math.sin(ecl))
    ra = math.atan2(math.cos(obl) * math.sin(ecl), math.cos(ecl))
    ha = math.radians(gmst_deg(t) + lon) - ra
    la = math.radians(lat)
    return math.degrees(math.asin(math.sin(la) * math.sin(dec)
                                  + math.cos(la) * math.cos(dec) * math.cos(ha)))


def can_deliver(city, t, year, bedtime):
    """Christmas Eve, past bedtime on the local clock, and past civil dusk."""
    local = t.astimezone(city["tz"])
    return ((local.year, local.month, local.day) == (year, 12, 24)
            and local.hour >= bedtime
            and sun_elevation(city["lat"], city["lon"], t) < -6)


def load_cities():
    """Every town in the database, largest first."""
    import geonamescache
    data = geonamescache.GeonamesCache()
    states = {code: s["name"] for code, s in data.get_us_states().items()}
    rows = [(c["name"], c["latitude"], c["longitude"], c["population"],
             c["countrycode"], c["timezone"],
             states.get(c.get("admin1code")) if c["countrycode"] == "US" else None)
            for c in data.get_cities().values()]
    zones, cities = {}, []
    for name, lat, lon, pop, country, tz, state in rows + [c + (None,) for c in EXTRA_CITIES]:
        try:
            zone = zones.setdefault(tz, None) or ZoneInfo(tz)
        except Exception:
            continue  # time zone missing from this computer's database
        zones[tz] = zone
        cities.append(dict(name=name, lat=float(lat), lon=float(lon), pop=max(pop, 1000),
                           country=country, tz=zone, state=state))
    return sorted(cities, key=lambda c: (-c["pop"], c["name"], c["lat"]))


def choose_stops(towns, home_stop, spacing=150):
    """Big cities, plus the largest town in each country and time zone,
    thinned so stops are at least `spacing` km apart."""
    stops, seen = [home_stop] if home_stop else [], set()
    for c in towns:
        keys = {c["country"], str(c["tz"])}
        if c["pop"] < 100000 and keys <= seen:
            continue
        seen |= keys
        if all(distance_km((c["lat"], c["lon"]), (o["lat"], o["lon"])) > spacing
               for o in stops):
            stops.append(c)
    return stops


def unit(lat, lon):
    la, lo = np.radians(lat), np.radians(lon)
    return np.stack([np.cos(la) * np.cos(lo), np.cos(la) * np.sin(lo), np.sin(la)], -1)


def great_circle(a, b, n):
    """n evenly spaced points from a (exclusive) to b (inclusive)."""
    u, v = unit(*a[:2]), unit(*b[:2])
    w = math.acos(max(-1.0, min(1.0, float(u @ v))))
    pts = []
    for i in range(1, n + 1):
        f = i / n
        p = u if w < 1e-9 else (math.sin((1 - f) * w) * u + math.sin(f * w) * v) / math.sin(w)
        pts.append((math.degrees(math.asin(max(-1.0, min(1.0, p[2])))),
                    math.degrees(math.atan2(p[1], p[0]))))
    return pts


class NightRoute:
    """Beam search for the best route. A leg is legal only if its arrival
    passes can_deliver() and every in-flight point passes can_overfly()."""

    MAX_LEG = 10   # slots in one leg, enough to cross an ocean
    BEAM = 40      # partial routes kept per slot

    def __init__(self, slots, year, bedtime, speed, first_stop,
                 home=None, home_time=None):
        self.slots, self.year, self.bedtime = slots, year, bedtime
        self.step = speed * (slots[1] - slots[0]).total_seconds() / 3600
        towns = load_cities()
        self.town_vec = unit(np.array([c["lat"] for c in towns]),
                             np.array([c["lon"] for c in towns]))
        self.town_tz = [c["tz"] for c in towns]
        self.home_slot, stop = None, None
        if home:
            near = min(towns, key=lambda c: distance_km(home, (c["lat"], c["lon"])))
            target = datetime(year, 12, 24, home_time.hour, home_time.minute, tzinfo=near["tz"])
            stop = dict(near, lat=home[0], lon=home[1], name=near["name"])
            self.home_slot = min(range(len(slots)), key=lambda i: abs(slots[i] - target))
            if not can_deliver(stop, slots[self.home_slot], year, bedtime):
                raise SystemExit("--home-time is before bedtime, before dark, or outside the run")
        self.stops = choose_stops(towns, stop)
        vec = unit(np.array([c["lat"] for c in self.stops]),
                   np.array([c["lon"] for c in self.stops]))
        self.vec = vec
        km = 6371 * np.arccos(np.clip(vec @ vec.T, -1, 1))
        self.legs = np.maximum(1, np.ceil(km / self.step)).astype(int)
        self.open = np.array([[can_deliver(c, t, year, bedtime) for c in self.stops]
                              for t in slots])
        if self.home_slot is not None:
            self.open[:, 0] = False
            self.open[self.home_slot, 0] = True
        self.first = self.pick_first(first_stop)
        self.paths, self.zones = {}, {}

    def pick_first(self, name):
        """The named stop, or else wherever Christmas Eve bedtime comes first."""
        if name:
            names = [c["name"].lower() for c in self.stops]
            if name.lower() not in names:
                raise SystemExit(f"--first-stop {name!r} is not on the list of stops")
            return names.index(name.lower())
        if not self.open.any():
            raise SystemExit("Nowhere is past bedtime and dark in this run")
        eve = datetime(self.year, 12, 24)

        def order(i):
            column = self.open[:, i]
            opens = int(column.argmax()) if column.any() else len(self.slots)
            # A late --start opens many at once: take the furthest ahead of UTC.
            return opens, -self.stops[i]["tz"].utcoffset(eve)
        return min(range(len(self.stops)), key=order)

    def zone_at(self, p):
        """Zone of the nearest town within 1000 km, or None in mid-ocean.
        Islands just east of the date line (Hawaii, American Samoa) are a day
        behind their neighbors, so in open water they only count within 300 km."""
        dots = self.town_vec @ unit(*p)
        i = int(dots.argmax())
        eve = datetime(self.year, 12, 24)
        if abs(p[1]) > 160 and abs(p[0]) < 30:
            # Zones interleave here: use the latest one among all islands nearby.
            near = {str(self.town_tz[j]): self.town_tz[j]
                    for j in np.flatnonzero(dots > math.cos(500 / 6371))}
            near = [z for z in near.values() if z.utcoffset(eve) > timedelta(hours=-10)]
            if near:
                return min(near, key=lambda z: z.utcoffset(eve))
        zone = self.town_tz[i]
        behind = zone.utcoffset(eve) <= timedelta(hours=-10)
        reach = 300 if behind and abs(p[0]) < 30 else 1000
        return zone if dots[i] > math.cos(reach / 6371) else None

    def can_overfly(self, p, zone, t):
        if sun_elevation(p[0], p[1], t) >= -6:
            return False
        if zone is None or p[0] > 80:
            return True
        bed = datetime(self.year, 12, 24, self.bedtime, tzinfo=zone)
        return t >= bed

    def leg_ok(self, a, b, start):
        """Check the in-flight points of the leg leaving stop a at slot start."""
        if (a, b) not in self.paths:
            A, B = self.stops[a], self.stops[b]
            pts = great_circle((A["lat"], A["lon"]), (B["lat"], B["lon"]),
                               int(self.legs[a, b]))[:-1]
            self.paths[a, b] = [(p, self.zone_at(p)) for p in pts]
        return all(self.can_overfly(p, z, self.slots[start + i + 1])
                   for i, (p, z) in enumerate(self.paths[a, b]))

    def solve(self):
        n = len(self.slots)
        value = np.array([math.log10(c["pop"]) - 3.5 for c in self.stops])
        # A node is (score, stop, slot, parent, visited, countries)
        beams = [[] for _ in range(n)]
        # Parked at the North Pole until the first stop reaches bedtime.
        b = self.first
        ready = np.flatnonzero(self.open[:, b])
        if not len(ready):
            raise SystemExit(f"{self.stops[b]['name']} is never past bedtime and dark in this run")
        t0 = int(ready[0])
        beams[t0].append((value[b], b, t0, None, frozenset([b]),
                          {self.stops[b]["country"]: 1}))
        done = []
        for t in range(n):
            nodes, per_stop = [], {}
            for node in sorted(beams[t], key=lambda x: -x[0]):
                # Drop routes that have strayed too far to make the home stop.
                if (self.home_slot is not None and t < self.home_slot
                        and 1.4 * self.legs[node[1], 0] > self.home_slot - t + 1):
                    continue
                if per_stop.get(node[1], 0) < 2 and len(nodes) < self.BEAM:
                    per_stop[node[1]] = per_stop.get(node[1], 0) + 1
                    nodes.append(node)
            for node in nodes:
                score, a, _, parent, visited, countries = node
                if self.home_slot is None or t >= self.home_slot:
                    done.append(node)
                legs = self.legs[a]
                arrive = t + legs
                ok = (legs <= self.MAX_LEG) & (arrive < n)
                ok[ok] = self.open[arrive[ok], np.flatnonzero(ok)]
                if self.home_slot is not None and t < self.home_slot:
                    ok &= arrive <= self.home_slot
                    ok[1:] &= arrive[1:] != self.home_slot
                ok[list(visited)] = False
                cand = np.flatnonzero(ok)
                if len(cand):
                    # Reward per slot flown, less a penalty for doubling back.
                    gain = value[cand] - 0.12 * legs[cand]
                    if parent is not None and parent[1] != a:
                        here = self.vec[a]
                        came = here * (here @ self.vec[parent[1]]) - self.vec[parent[1]]
                        going = self.vec[cand] - np.outer(self.vec[cand] @ here, here)
                        cos = (going @ came) / (np.linalg.norm(going, axis=1)
                                                * np.linalg.norm(came) + 1e-12)
                        gain = gain - 0.8 * np.clip(-cos, 0, 1)
                    seen = np.array([countries.get(self.stops[b]["country"], 0) for b in cand])
                    gain = gain + 2.5 / (1 + seen) - 0.2 * np.minimum(seen, 12)
                    kept = 0
                    rank = -gain / np.sqrt(legs[cand])
                    if self.home_slot is not None:
                        rank[cand == 0] = -np.inf  # always consider the home stop
                    for k in np.argsort(rank):
                        b = int(cand[k])
                        if not self.leg_ok(a, b, t):
                            continue
                        c = dict(countries)
                        c[self.stops[b]["country"]] = c.get(self.stops[b]["country"], 0) + 1
                        beams[t + int(legs[b])].append(
                            (score + float(gain[k]), b, t + int(legs[b]), node,
                             visited | {b}, c))
                        kept += 1
                        if kept == 12:
                            break
                if t + 1 < n and (self.open[t + 1, a]) and t + 1 != self.home_slot:
                    beams[t + 1].append((score - 0.5, a, t + 1, node, visited, countries))
        if not done:
            raise SystemExit("No legal route. Widen the window or raise --speed.")

        def return_slots(node):
            c = self.stops[node[1]]
            return math.ceil(distance_km((c["lat"], c["lon"]), NORTH_POLE) / self.step)
        in_time = [x for x in done if x[2] + return_slots(x) < n]
        node = max(in_time or done, key=lambda x: x[0])
        chain = []
        while node:
            chain.append(node)
            node = node[3]
        return chain[::-1]

    def track(self):
        chain, n = self.solve(), len(self.slots)

        def label(b):
            c = self.stops[b]
            return ", ".join(filter(None, (c["name"], c["state"], c["country"])))
        out = [(90.0, 180.0, "North Pole")] * n
        prev = chain[0]
        first = self.stops[prev[1]]
        out[prev[2]] = (first["lat"], first["lon"], label(prev[1]))
        for node in chain[1:]:
            A, B = self.stops[prev[1]], self.stops[node[1]]
            legs = node[2] - prev[2]
            for i, p in enumerate(great_circle((A["lat"], A["lon"]), (B["lat"], B["lon"]), legs)):
                out[prev[2] + 1 + i] = (*p, f"en route to {label(node[1])}")
            out[node[2]] = (B["lat"], B["lon"], label(node[1]))
            prev = node
        last = self.stops[prev[1]]
        legs = math.ceil(distance_km((last["lat"], last["lon"]), NORTH_POLE) / self.step)
        for i, p in enumerate(great_circle((last["lat"], last["lon"]), NORTH_POLE, legs)[:-1]):
            if prev[2] + 1 + i < n:
                out[prev[2] + 1 + i] = (*p, "returning to North Pole")
        return [(t, *p) for t, p in zip(self.slots, out)]


ROUTE_FILE = Path(__file__).with_name("route.json")


def place_label(stop):
    return ", ".join(filter(None, (stop["name"], stop.get("state"), stop["country"])))


def world_track(start, end, year, home=None):
    """Fly route.json, made by plan_route.py. Its times are in slots counted
    from 0000Z on 24 December, so it works for any year."""
    route = json.loads(ROUTE_FILE.read_text())
    stops, step = route["stops"], route["km_per_slot"]
    if home and min(distance_km(home, (c["lat"], c["lon"])) for c in stops) > 100:
        raise SystemExit("route.json has no stop near --home. Add one with "
                         "plan_route.py --home, or use --track night.")
    epoch = datetime(year, 12, 24, tzinfo=timezone.utc)
    at = {stops[0]["slot"]: (stops[0]["lat"], stops[0]["lon"], place_label(stops[0]))}
    for a, b in zip(stops, stops[1:]):
        A, B = (a["lat"], a["lon"]), (b["lat"], b["lon"])
        legs = max(1, math.ceil(distance_km(A, B) / step))
        # Wait at the last stop, then fly, arriving exactly on schedule.
        for i, p in enumerate(great_circle(A, B, legs)[:-1]):
            at[b["slot"] - legs + 1 + i] = (*p, f"en route to {place_label(b)}")
        at[b["slot"]] = (*B, place_label(b))
    last = stops[-1]
    A = (last["lat"], last["lon"])
    legs = math.ceil(distance_km(A, NORTH_POLE) / step)
    for i, p in enumerate(great_circle(A, NORTH_POLE, legs)[:-1]):
        at[last["slot"] + 1 + i] = (*p, "returning to North Pole")
    home_again = last["slot"] + legs

    track, here = [], (90.0, 180.0, "North Pole")
    for n in range(int((end - epoch) / timedelta(minutes=route["minutes"])) + 1):
        here = (90.0, 180.0, "North Pole") if n == home_again else at.get(n, here)
        t = epoch + timedelta(minutes=route["minutes"] * n)
        if t >= start:
            track.append((t, *here))
    return track


def keps_track(slots, year):
    sat = santa_orbit(year)
    return [(t, *position(sat, t), "") for t in slots]


# MeshCore's published presets: MHz, kHz, spreading factor, coding rate.
RADIO = {
    "USA/Canada": (910.525, 62.5, 7, 5),
    "USA - Southern California": (927.875, 62.5, 7, 5),
    "Australia": (915.8, 250, 10, 5),
    "Australia (Narrow)": (916.575, 62.5, 7, 7),
    "New Zealand (Narrow)": (917.375, 62.5, 7, 5),
    "EU/UK (Narrow)": (869.618, 62.5, 8, 8),
}


async def connect(args):
    from meshcore import MeshCore
    if args.ble:
        mc = await MeshCore.create_ble(args.ble, pin=args.pin)
    elif args.tcp:
        host, port = args.tcp.rsplit(":", 1)
        mc = await MeshCore.create_tcp(host, int(port))
    else:
        mc = await MeshCore.create_serial(args.serial, 115200)
    if mc is None:
        raise ConnectionError("no response from node")
    return mc


def check(result, what):
    if result.is_error():
        raise RuntimeError(f"{what} failed: {result.payload}")


# Firmware flags: 1 = replace the oldest contact when full, 2 = companions.
AUTO_ADD = 1 | 2


async def prepare(mc, args):
    """Configure the node, blank or not, then read it back to confirm."""
    # Radio first. A blank node may be on another region's frequency.
    freq, bw, sf, cr = RADIO[args.country]
    # The library truncates to whole kHz, so nudge past float error.
    check(await mc.commands.set_radio(freq + 1e-4, bw, sf, cr), "set_radio")
    # The node refuses to move its clock backward, so an error here is harmless.
    await mc.commands.set_time(int(datetime.now(timezone.utc).timestamp()))
    # A live GPS fix would overwrite Santa's coordinates. No GPS: harmless error.
    await mc.commands.set_custom_var("gps", "0")
    check(await mc.commands.set_name(args.name), "set_name")
    check(await mc.commands.set_advert_loc_policy(1), "set_advert_loc_policy")
    check(await mc.commands.set_path_hash_mode(2), "set 3-byte paths")  # 0, 1, 2 = 1, 2, 3 bytes
    # Auto-add only the types flagged below, not everything.
    check(await mc.commands.set_manual_add_contacts(True), "limit auto-add")
    check(await mc.commands.set_autoadd_config(AUTO_ADD, 0), "auto-add people")

    result = await mc.commands.send_appstart()
    check(result, "read back settings")
    got = dict(result.payload)
    got["path_hash_mode"] = await mc.commands.get_path_hash_mode()
    result = await mc.commands.get_autoadd_config()
    check(result, "read back auto-add")
    got["auto_add_types"] = result.payload.get("config")
    result = await mc.commands.get_custom_vars()
    check(result, "read back GPS")
    got["gps"] = result.payload.get("gps", "0")  # absent on boards without GPS
    want = {"name": args.name, "radio_freq": freq, "radio_bw": bw, "radio_sf": sf,
            "radio_cr": cr, "adv_loc_policy": 1, "path_hash_mode": 2,
            "manual_add_contacts": True, "auto_add_types": AUTO_ADD, "gps": "0"}
    wrong = {k: got.get(k) for k, v in want.items() if got.get(k) != v}
    if wrong:
        raise RuntimeError(f"node did not keep these settings: {wrong}")
    print(f"Node configured: {args.name}, {args.country}, {freq} MHz, BW {bw:g}, "
          f"SF{sf}, CR{cr}, {got['tx_power']} dBm, 3-byte paths, GPS off, "
          "auto-add people only", flush=True)
    args.channel_idx = await join_channel(mc, args.channel) if args.channel else None


EMOJI = ("🎅", "🎄", "🎁", "🦌", "🛷", "⭐", "🍪", "❄️")


def announcement(place, count):
    """What he says on the channel. The emojis change with each one."""
    if place == "North Pole":
        where = "at the North Pole"
    else:
        import geonamescache
        town, _, code = place.rpartition(", ")
        country = geonamescache.GeonamesCache().get_countries().get(code)
        where = f"in {town}, {country['name'] if country else code}"
    first, last = EMOJI[count % len(EMOJI)], EMOJI[(count + 1) % len(EMOJI)]
    return f"{first} I'm here {where}! {last}"


async def join_channel(mc, name):
    """Return the slot holding `name`, filling an empty one if need be. Other
    channels are never overwritten. A # name carries its own key."""
    free = None
    for idx in range(40):
        result = await mc.commands.get_channel(idx)
        if result.is_error():
            break  # past the last slot
        held = result.payload["channel_name"]
        if held == name:
            return idx
        if not held and idx and free is None:  # slot 0 is for Public
            free = idx
    if free is None:
        print(f"No empty channel slot: not posting to {name}", flush=True)
        return None
    check(await mc.commands.set_channel(free, name), "set_channel")
    return free


def schedule(track, now):
    """Every advert is a flood. Parked before the first stop: one right away,
    then one an hour. From the first stop on: one for each new position."""
    first = next(i for i, p in enumerate(track) if p[3] != "North Pole")
    plan, t = [], now
    while first > 0 and t < track[first][0]:
        plan.append((t, 90.0, 180.0, "North Pole"))
        t += timedelta(hours=1)
    last = None
    for t, lat, lon, place in track[first:]:
        if (lat, lon) != last:
            plan.append((t, lat, lon, place))
            last = (lat, lon)
    return plan


GREETING = re.compile(r"\bmerry\s+christmas\b", re.IGNORECASE)
REPLIES = (
    "Ho Ho Ho!! Merry Christmas to you, {}!",
    "And Merry Christmas to you again, {}! It was so kind of you to come back and say hello!",
    "Ok, {}, I have a lot of boys and girls to visit this year, "
    "so I better get back to it. Merry Christmas!!",
)
visits = {}  # sender: (replies sent, time of the last one)
seen = {}    # sender: messages already handled, so app resends don't count


def next_reply(who, text, msg, args):
    """Which reply this sender gets next (0 to 2), or None to stay quiet."""
    if msg["txt_type"] != 0 or not GREETING.search(text):
        return None
    message = (msg["sender_timestamp"], text)
    if message in seen.setdefault(who, set()):
        return None
    seen[who].add(message)
    count, last = visits.get(who, (0, 0))
    if count and time.monotonic() - last >= args.cool_off * 60:
        count = 0  # quiet long enough: start over
    return count if count < len(REPLIES) else None  # None: cooling off


async def answer_private(mc, args, msg):
    """Reply privately. The message carries only a key, so look up the name."""
    prefix = msg["pubkey_prefix"]
    count = next_reply(prefix, msg["text"], msg, args)
    if count is None:
        return
    result = await mc.commands.get_contacts()
    check(result, "read contacts")
    contact = next((c for key, c in result.payload.items() if key.startswith(prefix)), None)
    if contact is None:
        return
    # Let repeaters finish relaying the greeting before talking over it.
    await asyncio.sleep(random.uniform(2, 5))
    sender = contact["adv_name"]
    acked = await mc.commands.send_msg_with_retry(
        contact, REPLIES[count].format(sender), max_attempts=2)
    visits[prefix] = (count + 1, time.monotonic())
    print(f"{datetime.now():%a %H:%M} reply {count + 1} to {sender}"
          f"{'' if acked else ' (no delivery receipt)'}", flush=True)


async def answer_channel(mc, args, msg):
    """Reply on Santa's own channel only. Text there arrives as 'sender: message'."""
    sender, sep, text = msg["text"].partition(": ")
    if msg["channel_idx"] != args.channel_idx or not sep or sender == args.name:
        return
    who = ("channel", sender)
    count = next_reply(who, text, msg, args)
    if count is None:
        return
    await asyncio.sleep(random.uniform(2, 5))
    check(await mc.commands.send_chan_msg(
        args.channel_idx, REPLIES[count].format(sender)), "channel reply")
    visits[who] = (count + 1, time.monotonic())
    print(f"{datetime.now():%a %H:%M} reply {count + 1} to {sender} in {args.channel}",
          flush=True)


async def drop(mc):
    if mc is not None:
        try:
            await mc.disconnect()
        except Exception:
            pass


async def listen(mc, args, until):
    """Answer greetings until the next advert is due. Returns the connection,
    or None if it is down, in which case the advert code reconnects."""
    from meshcore import EventType
    while True:
        left = (until - datetime.now(timezone.utc)).total_seconds()
        if left <= 0:
            return mc
        try:
            if mc is None:
                if left < 60:
                    await asyncio.sleep(left)
                    return None
                mc = await connect(args)
                await prepare(mc, args)
            event = await mc.commands.get_msg(timeout=5)
            if event.type == EventType.CONTACT_MSG_RECV:
                await answer_private(mc, args, event.payload)
            elif event.type == EventType.CHANNEL_MSG_RECV:
                await answer_channel(mc, args, event.payload)
            elif event.type == EventType.ERROR:
                raise RuntimeError(f"node stopped responding: {event.payload}")
            elif event.type == EventType.NO_MORE_MSGS:
                await asyncio.sleep(min(2, left))
        except Exception as e:
            print(f"{datetime.now():%a %H:%M} listening: {e}", flush=True)
            await drop(mc)
            mc = None
            await asyncio.sleep(min(10, left))


async def run(args, plan):
    mc = await connect(args)
    print(f"Connected to {mc.self_info.get('name')!r}.", flush=True)
    try:
        await prepare(mc, args)
        if args.setup_only:
            check(await mc.commands.set_coords(90.0, 180.0), "set_coords")
            print("Setup only: nothing transmitted.")
            return
        print(f"{len(plan)} adverts scheduled.", flush=True)
        posted, count = None, 0
        for slot, lat, lon, place in plan:
            wait = (slot - datetime.now(timezone.utc)).total_seconds()
            if wait < -60:
                continue  # started late: skip missed slots
            mc = await listen(mc, args, slot)
            for attempt in range(3):
                try:
                    if mc is None:
                        mc = await connect(args)
                        await prepare(mc, args)
                    check(await mc.commands.set_coords(lat, lon), "set_coords")
                    check(await mc.commands.send_advert(flood=True), "send_advert")
                    print(f"{slot.astimezone():%a %H:%M} {lat:7.2f} {lon:8.2f} "
                          f"{place}", flush=True)
                    break
                except Exception as e:
                    print(f"{slot.astimezone():%a %H:%M} attempt {attempt + 1}: {e}", flush=True)
                    await drop(mc)
                    mc = None
                    await asyncio.sleep(10)
            # Name each place he reaches, not the points in between.
            arrived = place and not place.startswith(("en route", "returning"))
            if mc is not None and args.channel_idx is not None and arrived and place != posted:
                try:
                    await asyncio.sleep(5)  # let the advert clear the air first
                    text = announcement(place, count)
                    check(await mc.commands.send_chan_msg(args.channel_idx, text),
                          "send_chan_msg")
                    posted, count = place, count + 1
                    print(f"{slot.astimezone():%a %H:%M} posted to {args.channel}: {text}",
                          flush=True)
                except Exception as e:
                    print(f"{slot.astimezone():%a %H:%M} not posted: {e}", flush=True)
    finally:
        if mc is not None:
            await mc.disconnect()


def main():
    now = datetime.now()
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    link = p.add_mutually_exclusive_group()
    link.add_argument("--serial", help="e.g. /dev/cu.usbmodem101 or /dev/ttyACM0")
    link.add_argument("--ble", help="BLE address or name")
    link.add_argument("--tcp", help="host:port")
    p.add_argument("--pin", help="BLE pairing PIN")
    p.add_argument("--name", default="Santa_Claus")
    p.add_argument("--country", choices=RADIO, default="USA/Canada",
                   help="radio preset (default USA/Canada)")
    p.add_argument("--channel", default="#santa",
                   help="channel for arrivals and replies (default #santa, '' for none)")
    p.add_argument("--cool-off", type=float, default=60, metavar="MINUTES",
                   help="silence after the third reply to someone (default 60)")
    p.add_argument("--setup-only", action="store_true",
                   help="configure the node and exit without transmitting")
    p.add_argument("--start", type=datetime.fromisoformat,
                   default=datetime(now.year, 12, 24, tzinfo=timezone.utc),
                   help="local time (default 0000Z on 24 December)")
    p.add_argument("--end", type=datetime.fromisoformat,
                   help="local time, inclusive (default 1400Z on 25 December, "
                        "or 1100Z for the night and keps tracks)")
    p.add_argument("--minutes", type=float, default=5)
    p.add_argument("--track", choices=("world", "night", "keps"), default="world",
                   help="which route to fly (default world). --minutes, --bedtime, --speed, "
                        "--first-stop and --home-time apply to the night track")
    p.add_argument("--bedtime", type=int, default=20, metavar="HOUR",
                   help="earliest local hour for a visit, 0-23 (default 20)")
    p.add_argument("--speed", type=float, default=8000, help="sleigh speed in km/h")
    p.add_argument("--first-stop", metavar="CITY",
                   help="override the first stop (default: first to reach bedtime)")
    p.add_argument("--home", metavar="LAT,LON", help="guarantee a stop here")
    p.add_argument("--home-time", default="22:00", help="local time of that stop")
    p.add_argument("--dry-run", action="store_true", help="print the track only")
    args = p.parse_args()
    if len(args.name.encode()) > 23:
        p.error("name exceeds 23 bytes, the limit when an advert carries a location")

    year = args.start.year
    start = args.start.astimezone(timezone.utc)
    if args.end is None:
        hour = 14 if args.track == "world" else 11
        args.end = datetime(year, 12, 25, hour, tzinfo=timezone.utc)
    end = args.end.astimezone(timezone.utc)
    home = tuple(float(v) for v in args.home.split(",")) if args.home else None
    slots, t = [], start
    while t <= end:
        slots.append(t)
        t += timedelta(minutes=args.minutes)

    if args.track == "world":
        track = world_track(start, end, year, home)
    elif args.track == "keps":
        track = keps_track(slots, year)
    else:
        track = NightRoute(slots, year, args.bedtime, args.speed,
                           args.first_stop, home,
                           datetime.strptime(args.home_time, "%H:%M")).track()

    plan = schedule(track, datetime.now(timezone.utc))
    if args.dry_run:
        for s, lat, lon, place in plan:
            print(f"{s.astimezone():%a %H:%M} {lat:7.2f} {lon:8.2f} {place}")
    elif not (args.serial or args.ble or args.tcp):
        p.error("give --serial, --ble or --tcp (or --dry-run)")
    else:
        try:
            asyncio.run(run(args, plan))
        except KeyboardInterrupt:
            print("Stopped.")


if __name__ == "__main__":
    main()
