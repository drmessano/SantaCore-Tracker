#!/usr/bin/env python3
"""Plan the route that santa_mesh.py flies with --track world.

Every country that allows Christmas gets a stop between 8 PM and sunrise on its
own clock, then the spare time goes to more cities in the bigger ones. He starts on Christmas
Island, works east to west, and is back at the North Pole by 1400Z.

This takes a while, so the result is saved in route.json. You only need to run
it to change the route.

  plan_route.py                     plan from scratch
  plan_route.py --resume            keep improving the route in route.json
  plan_route.py --check --year 2027 confirm route.json is legal in that year

Requires: pip install ortools numpy geonamescache sgp4
"""
import argparse
import collections
import json
import math
from datetime import datetime, timedelta, timezone

import numpy as np

from santa_mesh import (NORTH_POLE, ROUTE_FILE, distance_km, great_circle,
                        load_cities, place_label, sun_elevation, unit)

MINUTES = 5
BEDTIME = 20
SUNRISE = -0.833      # sun's center, allowing for refraction and its radius
DUSK = -6
EXTRA_SPACING = 350   # km between extra cities
FIRST_STOP = ("Kiritimati", "KI")

# The 193 UN members, the two observer states, Taiwan and Kosovo.
COUNTRIES = """
AF AL DZ AD AO AG AR AM AU AT AZ BS BH BD BB BY BE BZ BJ BT BO BA BW BR BN BG BF
BI CV KH CM CA CF TD CL CN CO KM CG CD CR CI HR CU CY CZ DK DJ DM DO EC EG SV GQ
ER EE SZ ET FJ FI FR GA GM GE DE GH GR GD GT GN GW GY HT HN HU IS IN ID IR IQ IE
IL IT JM JP JO KZ KE KI KP KR KW KG LA LV LB LS LR LY LI LT LU MG MW MY MV ML MT
MH MR MU MX FM MD MC MN ME MA MZ MM NA NR NP NL NZ NI NE NG MK NO OM PK PW PA PG
PY PE PH PL PT QA RO RU RW KN LC VC WS SM ST SA SN RS SC SL SG SK SI SB SO ZA SS
ES LK SD SR SE CH SY TJ TZ TH TL TG TO TT TN TR TM TV UG UA AE GB US UY UZ VU VE
VN YE ZM ZW VA PS TW XK
""".split()

# Places that ban Christmas outright, for everyone. He makes no stop there but
# may fly over. Partial bans are not listed: Brunei bans public celebrations but
# not private ones, and Tajikistan's ban covers schools.
NO_CHRISTMAS = {
    "KP": "celebrating is punishable by prison",
    "SO": "banned by the religious affairs ministry in 2015, reported still in force",
}
NO_CHRISTMAS_CITIES = set()  # (name, country) pairs. None found as of December 2026
COUNTRIES = [c for c in COUNTRIES if c not in NO_CHRISTMAS]

# How many more cities a big country may get, if there is time.
EXTRAS = dict(US=26, CA=10, RU=10, CN=10, BR=9, IN=8, AU=7, MX=5, ID=5, AR=4, KZ=3,
              CD=3, PK=3, NG=3, JP=3, ZA=3, IR=3, DZ=2, SA=2, CO=2, PE=2, TR=2, DE=2,
              FR=2, GB=2, ES=2, IT=2, PH=2, EG=2, ET=2, NZ=2, VN=2, CL=2, UA=2)
MUST_PASS = 1_000_000  # cost of missing a country
SKIP_CITY = 400        # cost of missing an extra city
LATE = 3               # visits after this hour on the 25th, local time, cost extra
LATE_COST = 8         # for each slot past it, so he uses those hours sparingly


class Planner:
    def __init__(self, year, speed, home, home_by=None):
        self.eve = datetime(year, 12, 24)
        epoch = self.eve.replace(tzinfo=timezone.utc)
        self.slots = [epoch + timedelta(minutes=MINUTES * i)
                      for i in range(38 * 60 // MINUTES + 1)]
        self.step = speed * MINUTES / 60
        self.towns = load_cities()  # all of them: bedtimes still apply in flight
        self.vec = unit(np.array([c["lat"] for c in self.towns]),
                        np.array([c["lon"] for c in self.towns]))
        self.home, self.home_by = home, home_by

    def dark(self, lat, lon, t):
        """Full dusk in the evening, up to sunrise in the morning."""
        now = sun_elevation(lat, lon, t)
        rising = sun_elevation(lat, lon, t + timedelta(minutes=5)) > now
        return now < (SUNRISE if rising else DUSK)

    def past_bedtime(self, tz, t):
        return t >= self.eve.replace(hour=BEDTIME, tzinfo=tz)

    def zone_at(self, p):
        """Zone whose bedtime applies at a point in flight, None in mid-ocean."""
        dots = self.vec @ unit(*p)
        if abs(p[1]) > 160 and abs(p[0]) < 30:
            # Zones interleave around the date line: use the latest one nearby,
            # leaving out the islands on the far side, which are a day behind.
            near = {str(self.towns[j]["tz"]): self.towns[j]["tz"]
                    for j in np.flatnonzero(dots > math.cos(500 / 6371))}
            near = [z for z in near.values()
                    if z.utcoffset(self.eve) > timedelta(hours=-10)]
            if near:
                return min(near, key=lambda z: z.utcoffset(self.eve))
        i = int(dots.argmax())
        zone = self.towns[i]["tz"]
        behind = zone.utcoffset(self.eve) <= timedelta(hours=-10)
        reach = 300 if behind and abs(p[0]) < 30 else 1000
        return zone if dots[i] > math.cos(reach / 6371) else None

    def can_overfly(self, p, t):
        if not self.dark(*p, t):
            return False
        zone = self.zone_at(p)
        return zone is None or p[0] > 80 or self.past_bedtime(zone, t)

    def window(self, c):
        """First and last slot he may deliver here and still get home in time."""
        back = math.ceil(distance_km((c["lat"], c["lon"]), NORTH_POLE) / self.step)
        noon = (self.eve + timedelta(hours=36)).replace(tzinfo=c["tz"])
        good = []
        for i, t in enumerate(self.slots[:len(self.slots) - back]):
            if self.past_bedtime(c["tz"], t) and t < noon and self.dark(c["lat"], c["lon"], t):
                good.append(i)
            elif good:
                break
        return (good[0], good[-1]) if good else None

    def choose_nodes(self):
        self.nodes = []

        def add(town, required):
            if (town["country"] in NO_CHRISTMAS
                    or (town["name"], town["country"]) in NO_CHRISTMAS_CITIES):
                return False
            w = self.window(town)
            if w:
                late = self.eve.replace(tzinfo=town["tz"]) + timedelta(days=1, hours=LATE)
                late = round((late - self.slots[0]) / timedelta(minutes=MINUTES))
                self.nodes.append(dict(town, window=w, required=required, late=late))
            return bool(w)

        for code in COUNTRIES:
            options = [c for c in self.towns if c["country"] == code
                       and (code != FIRST_STOP[1] or c["name"] == FIRST_STOP[0])]
            if not any(add(c, True) for c in options):
                raise SystemExit(f"{code} is never dark enough")
        if self.home:
            near = min(self.towns, key=lambda c: distance_km(self.home, (c["lat"], c["lon"])))
            add(dict(near, lat=self.home[0], lon=self.home[1]), True)
            stop = self.nodes[-1]
            opens, closes = stop["window"]
            limit = self.eve + timedelta(days=1, hours=self.home_by.hour,
                                         minutes=self.home_by.minute)
            by = [i for i in range(opens, closes + 1)
                  if self.slots[i] <= limit.replace(tzinfo=near["tz"])]
            stop["window"] = (opens, by[-1])
        count = collections.Counter()
        for c in self.towns:
            if c["pop"] < 100000 or count[c["country"]] >= EXTRAS.get(c["country"], 0):
                continue
            if all(distance_km((c["lat"], c["lon"]), (o["lat"], o["lon"])) > EXTRA_SPACING
                   for o in self.nodes) and add(c, False):
                count[c["country"]] += 1
        self.first = next(i for i, c in enumerate(self.nodes)
                          if (c["name"], c["country"]) == FIRST_STOP)
        lat = np.array([c["lat"] for c in self.nodes])
        lon = np.array([c["lon"] for c in self.nodes])
        v = unit(lat, lon)
        self.km = 6371 * np.arccos(np.clip(v @ v.T, -1, 1))
        self.legs = np.maximum(1, np.ceil(self.km / self.step)).astype(int)
        east = (lon[None, :] - lon[:, None] + 180) % 360 - 180
        # Distance, plus a stiff charge for flying back east.
        self.cost = (self.km / 10 + np.maximum(0, east - 8) * 40).astype(int)

    def search(self, seconds, banned, start=None, countries_only=False):
        """One pass of the solver. Returns [(node, slot), ...]."""
        from ortools.constraint_solver import pywrapcp, routing_enums_pb2 as enums
        n = len(self.nodes)
        index = pywrapcp.RoutingIndexManager(n + 1, 1, [self.first], [n])
        model = pywrapcp.RoutingModel(index)
        legs = np.zeros((n + 1, n + 1), int)
        legs[:n, :n] = self.legs
        for a, b in banned:
            legs[a, b] = 10 * len(self.slots)
        cost = np.zeros((n + 1, n + 1), int)
        cost[:n, :n] = self.cost
        model.SetArcCostEvaluatorOfAllVehicles(model.RegisterTransitMatrix(cost.tolist()))
        model.AddDimension(model.RegisterTransitMatrix(legs.tolist()),
                           len(self.slots), len(self.slots), False, "time")
        clock = model.GetDimensionOrDie("time")
        for i, c in enumerate(self.nodes):
            if i == self.first:
                clock.CumulVar(model.Start(0)).SetRange(c["window"][0], c["window"][0])
                continue
            k = index.NodeToIndex(i)
            clock.CumulVar(k).SetRange(*c["window"])
            if c["late"] < c["window"][1]:
                clock.SetCumulVarSoftUpperBound(k, c["late"], LATE_COST)
            if countries_only and not c["required"]:
                model.AddDisjunction([k], 0)
                model.VehicleVar(k).SetValue(-1)
            else:
                model.AddDisjunction([k], MUST_PASS if c["required"] else SKIP_CITY)
        params = pywrapcp.DefaultRoutingSearchParameters()
        params.first_solution_strategy = (
            enums.FirstSolutionStrategy.PARALLEL_CHEAPEST_INSERTION)
        params.local_search_metaheuristic = (
            enums.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH)
        params.time_limit.seconds = seconds
        found = None
        if start:
            model.CloseModelWithParameters(params)
            hint = model.ReadAssignmentFromRoutes([start], True)
            if hint:
                found = model.SolveFromAssignmentWithParameters(hint, params)
        found = found or model.SolveWithParameters(params)
        route, k = [], model.Start(0)
        while not model.IsEnd(k):
            route.append((index.IndexToNode(k), found.Min(clock.CumulVar(k))))
            k = found.Value(model.NextVar(k))
        return route

    def bad_legs(self, route):
        """Legs that would fly over somewhere before bedtime or in daylight."""
        bad = set()
        for (a, _), (b, at) in zip(route, route[1:]):
            A, B = self.nodes[a], self.nodes[b]
            n = int(self.legs[a, b])
            path = great_circle((A["lat"], A["lon"]), (B["lat"], B["lon"]), n)[:-1]
            # He waits before leaving, so he flies the last n slots before arrival.
            if not all(self.can_overfly(p, self.slots[at - n + 1 + i])
                       for i, p in enumerate(path)):
                bad.add((a, b))
        return bad

    def hopeless_legs(self):
        """Legs of up to an ocean's length that are illegal whenever he flies them."""
        bad = set()
        for a, b in zip(*np.nonzero((self.legs > 1) & (self.legs <= 6))):
            A, B = self.nodes[a], self.nodes[b]
            n = int(self.legs[a, b])
            low = max(B["window"][0], A["window"][0] + n)
            path = great_circle((A["lat"], A["lon"]), (B["lat"], B["lon"]), n)[:-1]
            tries = range(low, B["window"][1] + 1, 6)
            if not any(all(self.can_overfly(p, self.slots[at - n + 1 + i])
                           for i, p in enumerate(path)) for at in tries):
                bad.add((int(a), int(b)))
        return bad

    def solve(self, seconds, start):
        """Countries first, then extras. Legs that break a rule are banned and
        the search repeated until none are left."""
        banned = self.hopeless_legs()
        print(f"{len(self.nodes)} places, {len(banned)} legs ruled out", flush=True)
        for only in (True, False):
            for attempt in range(15):
                route = self.search(seconds if attempt == 0 else seconds // 3,
                                    banned, start, only)
                bad = self.bad_legs(route)
                got = {self.nodes[i]["country"] for i, _ in route} & set(COUNTRIES)
                print(f"{'countries' if only else 'extras'} {attempt + 1}: {len(route)} stops, "
                      f"{len(got)} countries, {len(bad)} bad legs", flush=True)
                banned |= bad
                # Carry on from here, putting back whatever a bad leg led to.
                redo = {b for _, b in bad}
                start = [i for i, _ in route[1:] if i not in redo]
                complete = len(got) == len(COUNTRIES)
                if complete and (only or not bad):
                    break
        if bad or not complete:
            raise SystemExit("No legal route to every country. Try more --seconds.")
        return route


def problems(route, year):
    """Every way route.json breaks the rules in `year`, as text."""
    from zoneinfo import ZoneInfo
    plan = Planner(year, route["km_per_slot"] * 60 / route["minutes"], None)
    out, stops = [], route["stops"]
    for k, c in enumerate(stops):
        t = plan.slots[c["slot"]]
        if not plan.past_bedtime(ZoneInfo(c["tz"]), t) or not plan.dark(c["lat"], c["lon"], t):
            out.append(f"{place_label(c)}: too early or in daylight")
        if k == 0:
            continue
        a = stops[k - 1]
        A, B = (a["lat"], a["lon"]), (c["lat"], c["lon"])
        n = max(1, math.ceil(distance_km(A, B) / plan.step))
        if c["slot"] - a["slot"] < n:
            out.append(f"{place_label(a)} to {place_label(c)}: too fast")
        for i, p in enumerate(great_circle(A, B, n)[:-1]):
            if not plan.can_overfly(p, plan.slots[c["slot"] - n + 1 + i]):
                out.append(f"{place_label(a)} to {place_label(c)}: illegal overflight")
    for c in stops:
        if c["country"] in NO_CHRISTMAS or (c["name"], c["country"]) in NO_CHRISTMAS_CITIES:
            out.append(f"{place_label(c)}: Christmas is banned there")
    missed = set(COUNTRIES) - {c["country"] for c in stops}
    if missed:
        out.append(f"missed {sorted(missed)}")
    return out


def main():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--year", type=int, default=datetime.now().year)
    p.add_argument("--speed", type=float, default=12000, help="km/h (default 12000)")
    p.add_argument("--home", metavar="LAT,LON", help="guarantee a stop here")
    p.add_argument("--home-by", default="02:00", metavar="HH:MM",
                   help="latest arrival there on the 25th, local time (default 02:00)")
    p.add_argument("--seconds", type=int, default=240, help="search effort (default 240)")
    p.add_argument("--resume", action="store_true", help="start from route.json")
    p.add_argument("--check", action="store_true", help="only check route.json")
    args = p.parse_args()

    if args.check:
        found = problems(json.loads(ROUTE_FILE.read_text()), args.year)
        print("\n".join(found) or f"route.json is legal in {args.year}")
        raise SystemExit(bool(found))

    home = tuple(float(v) for v in args.home.split(",")) if args.home else None
    plan = Planner(args.year, args.speed, home,
                   datetime.strptime(args.home_by, "%H:%M"))
    plan.choose_nodes()
    start = None
    if args.resume:
        order = {(c["name"], c["country"]): i for i, c in enumerate(plan.nodes)}
        old = [order.get((c["name"], c["country"]))
               for c in json.loads(ROUTE_FILE.read_text())["stops"]]
        start = [i for i in old if i is not None and i != plan.first
                 and plan.nodes[i]["required"]]
    route = plan.solve(args.seconds, start)
    stops = [dict(slot=at, name=c["name"], state=c["state"], country=c["country"],
                  lat=round(c["lat"], 5), lon=round(c["lon"], 5), tz=str(c["tz"]))
             for c, at in ((plan.nodes[i], at) for i, at in route)]
    result = dict(minutes=MINUTES, km_per_slot=plan.step, stops=stops)
    found = problems(result, args.year)
    if found:
        raise SystemExit("\n".join(found))
    lines = ",\n".join("  " + json.dumps(c, ensure_ascii=False) for c in stops)
    ROUTE_FILE.write_text(f'{{"minutes": {MINUTES}, "km_per_slot": {plan.step:g}, '
                          f'"stops": [\n{lines}\n]}}\n', encoding="utf-8")
    print(f"Saved {len(stops)} stops in {ROUTE_FILE.name}")


if __name__ == "__main__":
    main()
