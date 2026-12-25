# SantaCore Tracker

A Santa tracker for [MeshCore](https://meshcore.co.uk/) LoRa mesh networks. `santa_mesh.py` drives a MeshCore companion node that shows up on the mesh as `Santa_Claus`, flies around the world on Christmas Eve, and answers people who wish him a Merry Christmas.

- **Live position.** Santa's location goes out in flood adverts, so it appears on the map in MeshCore apps.
- **Every country, following the night.** About 285 stops, working east to west, each between 8 PM and sunrise on the local clock. [Two countries](#places-he-skips) are left out.
- **Arrivals.** He names each place he reaches on the `#santa` channel.
- **Replies.** Send him "Merry Christmas" in a private message or on `#santa` and he writes back.
- **Self-configuring node.** A freshly flashed node needs no manual setup.

## Requirements

- A MeshCore node running **companion** firmware (USB serial, BLE or TCP), for example a Heltec V3 with the USB companion build
- A computer that stays on all night and can reach the node
- Python 3.9 or newer
- `meshcore`, `sgp4`, `geonamescache`, `numpy`

## Install

```bash
python3 -m venv santa
source santa/bin/activate
pip install meshcore sgp4 geonamescache numpy
```

Copy `santa_mesh.py` and `route.json` into the same folder and run the script with that environment's Python.

## Quick start

Preview the whole night. This needs no node and transmits nothing:

```bash
python santa_mesh.py --dry-run
```

Configure the node and check the settings, still without transmitting:

```bash
python santa_mesh.py --serial /dev/ttyUSB0 --setup-only
```

Run it for real:

```bash
python santa_mesh.py --serial /dev/ttyUSB0
```

On Linux, the path under `/dev/serial/by-id/` stays the same across reboots and replugging, so it is the better choice. Your user needs permission to open the port (usually the `dialout` group).

### Keeping it running

Run it inside `tmux` so it survives a closed SSH session:

```bash
tmux new -s santa
```

Start the script in that window, then press `Ctrl-b`, `d` to detach. `tmux attach -t santa` brings it back. Make sure the computer will not go to sleep.

You can start it any time before Christmas Eve. If you start or restart it partway through the night, it skips the adverts it missed and carries on.

## Options

| Option | Default | Description |
| --- | --- | --- |
| `--serial PORT` | | Connect over USB serial |
| `--ble ADDR` | | Connect over Bluetooth, by address or name |
| `--tcp HOST:PORT` | | Connect over TCP |
| `--pin PIN` | | BLE pairing PIN |
| `--name NAME` | `Santa_Claus` | Node name, at most 23 bytes |
| `--country PRESET` | `USA/Canada` | Radio preset, see [below](#radio-presets) |
| `--channel NAME` | `#santa` | Channel for arrival messages and replies, `''` for none |
| `--cool-off MINUTES` | `60` | Quiet time after the third reply to someone |
| `--setup-only` | off | Configure the node, park it at the North Pole and exit |
| `--dry-run` | off | Print the advert schedule and exit |
| `--start TIME` | 24 Dec 00:00 UTC | Start of the run, ISO format, read as local time |
| `--end TIME` | 25 Dec 14:00 UTC (11:00 for `night` and `keps`) | End of the run, inclusive, read as local time |
| `--minutes N` | `5` | Time between positions |
| `--track world\|night\|keps` | `world` | Which [route](#how-the-route-works) to fly |
| `--bedtime HOUR` | `20` | Earliest local hour for a visit, 0-23 |
| `--speed KMH` | `8000` | Sleigh speed |
| `--first-stop CITY` | first to reach bedtime | Override the first stop. It must be on the stop list |
| `--home LAT,LON` | | Guarantee a visit to this spot (with `world`, see [below](#visiting-your-house)) |
| `--home-time HH:MM` | `22:00` | Local time of the home visit |

`--minutes`, `--bedtime`, `--speed`, `--first-stop` and `--home-time` apply to the night track only. The world route has these built in.

One of `--serial`, `--ble` or `--tcp` is required unless you use `--dry-run`.

The default dates use the current year, so run it in the year you want Santa to fly.

`--dry-run` and the running log show times in the computer's time zone. Set `TZ` to see another one:

```bash
TZ=America/New_York python santa_mesh.py --dry-run
```

### Visiting your house

On the world route, [plan it again](#changing-the-route) with your location:

```bash
python plan_route.py --resume --home=LAT,LON --home-by 02:00
```

He passes when the route allows, no later than `--home-by`. The `route.json` in this repository has its home stop in Augusta, Georgia at 11:35 PM.

On the night track you pick the time:

```bash
python santa_mesh.py --serial /dev/ttyUSB0 --track night --home=LAT,LON --home-time 22:00
```

Use the `=` form so a negative number is not mistaken for an option. The home time must be past bedtime, after dark and inside the run, or the script stops with an error. Keep in mind that the coordinates you give are advertised to the whole mesh when Santa arrives.

### Radio presets

| `--country` | MHz | Bandwidth (kHz) | SF | CR |
| --- | --- | --- | --- | --- |
| `USA/Canada` | 910.525 | 62.5 | 7 | 5 |
| `USA - Southern California` | 927.875 | 62.5 | 7 | 5 |
| `Australia` | 915.8 | 250 | 10 | 5 |
| `Australia (Narrow)` | 916.575 | 62.5 | 7 | 7 |
| `New Zealand (Narrow)` | 917.375 | 62.5 | 7 | 5 |
| `EU/UK (Narrow)` | 869.618 | 62.5 | 8 | 8 |

Pick the preset your local mesh uses, and follow your local radio rules.

## Node setup

Every time it connects, the script sets the following and reads the values back. It stops with an error if the node did not keep them.

- Radio preset
- Node name
- Clock, from the computer (the node will not move its clock backward)
- GPS off, so a real fix cannot overwrite Santa's position
- Location included in adverts
- 3-byte path hashes
- Auto-add for people only (not repeaters, room servers or sensors), replacing the oldest contact when the list is full
- The `--channel` channel, added to an empty slot if the node does not have it

These settings **stay on the node** afterward. Do not point the script at a node you use for something else.

## What gets transmitted

All adverts are flood adverts.

- **Before the first stop:** one advert from the North Pole right away, then one an hour.
- **From the first stop on:** one advert each time the position changes. While Santa is waiting somewhere, nothing is sent.
- **After the last stop:** he flies back to the Pole. When the schedule is finished, the script disconnects and exits, so replies stop too.

### Channel messages

Each time Santa reaches a place, he announces it on `#santa`, for example `🎅 I'm here in Apia, Samoa! 🎄`, with different emojis each time. US places include the state. The first is from the North Pole. Points along a flight are not posted. Anyone can follow by adding the `#santa` channel in their app. If the node has no empty channel slot, the script says so and carries on without posting.

A full night is a few hundred flood adverts, one every five minutes for most of it. That is a real load on a shared mesh, so tell your local operators first. On the night track, a larger `--minutes` sends fewer.

## Messaging Santa

Say "Merry Christmas" (any capitalization, anywhere in the message) in one of two places:

- **On `#santa`.** Add the channel in your app and post. He replies on the channel, where everyone in it can see. Nothing else is needed.
- **In a private message.** Santa must have you as a contact, so send an advert while he is running if you have never done so.

| Message | Reply |
| --- | --- |
| 1st | Ho Ho Ho!! Merry Christmas to you, *name*! |
| 2nd | And Merry Christmas to you again, *name*! It was so kind of you to come back and say hello! |
| 3rd | Ok, *name*, I have a lot of boys and girls to visit this year, so I better get back to it. Merry Christmas!! |

After the third reply Santa stays quiet for that person until the cool-off has passed, then starts over. Messages on other channels, and messages without the greeting, are ignored. Private replies are retried once if no delivery receipt arrives. Private messages and `#santa` are counted separately, and `#santa` goes by username, so two people with the same name there share a count. Reply counts are kept in memory, so restarting the script resets them.

To change the wording, edit `REPLIES` in the script.

## How the route works

### World track (default)

The route is planned ahead by `plan_route.py` and stored in `route.json`, so the script starts right away. Times are counted from 0000Z on 24 December, so the same file works every year.

- **Countries.** The 193 UN members, the Vatican, Palestine, Taiwan and Kosovo, less the two below. Each gets at least one stop.
- **Extra cities** go to the bigger countries in the time left over. The US gets 27 stops.
- **A visit is allowed** from 8 PM on 24 December until sunrise on the 25th, local time. In the evening the sun must be more than 6° below the horizon.
- **Earlier is better.** Visits after 3 AM local time count against a route, so he saves the last hours before sunrise for when he needs them. `LATE` and `LATE_COST` in `plan_route.py` control this.
- **Flights** follow great circles at 12,000 km/h. Every point must be dark, and near land it must also be past 8 PM.
- **Direction.** He starts on Kiritimati (Christmas Island), zigzags north and south as the night moves west, and gets back to the North Pole at 1210Z. He keeps answering messages from there until 1400Z.

#### Places he skips

He makes no stop where Christmas is banned outright. He may still fly over.

- **North Korea.** Celebrating is punishable by prison.
- **Somalia.** The religious affairs ministry announced a ban in 2015. The minister denied it the next day, but it is still reported as in force.

Partial bans do not count: Brunei bans public celebrations but not private ones, and Tajikistan's ban covers schools. To change the list, edit `NO_CHRISTMAS` in `plan_route.py` and plan the route again.

#### Changing the route

```bash
pip install ortools
python plan_route.py --resume
python plan_route.py --check --year 2027
```

`--resume` starts from the current `route.json`. Leave it out to plan from scratch. Planning takes 10 to 20 minutes and only saves a route that reaches every country and breaks no rule. `--check` confirms that the saved route is legal in a given year.

### Night track

`--track night` plans a shorter route when the script starts, with no visits after midnight. It reaches fewer countries.


**Stops** come from the offline city list in `geonamescache`. The script takes cities of 100,000 people or more, plus the largest town for any country or time zone not yet covered, keeping stops at least 150 km apart. A few Pacific islands the database omits are added in `EXTRA_CITIES`.

**A visit is allowed** when all of these are true where Santa arrives:

- the local date is 24 December
- the local time is at or after `--bedtime`
- the sun is more than 6° below the horizon

**Flights** follow great circles. Every point along the way must be dark, and near land it must also be past bedtime (except north of 80° latitude). A single leg lasts at most 10 time slots.

**The first stop** is wherever bedtime arrives first, usually Kiritimati. Until then Santa waits at the North Pole.

**The route** is chosen by a beam search that keeps the 40 best partial routes at each time slot. It favors bigger cities and countries not yet visited, and penalizes long legs, waiting and doubling back. It tries to leave enough time to get back to the North Pole.

No sunset or time zone service is called. Everything is computed on the computer, so no internet connection is needed once the packages are installed.

### Keps track

`--track keps` flies the traditional `Santa_Claus` orbit, propagated with SGP4: over the North Pole at 2000Z on 24 December, then south over central Europe. It ignores local time and darkness, along with `--bedtime`, `--speed`, `--first-stop` and `--home`.

## Troubleshooting

| Symptom | What to try |
| --- | --- |
| `no response from node` | Check the port and that the node runs companion firmware for your connection type. For serial, give it longer to boot by putting `BOOT_WAIT=15` in front of the command (default 8 seconds). |
| `node did not keep these settings` | Update the node's firmware. |
| `No legal route` | Widen `--start`/`--end` or raise `--speed`. In `plan_route.py`, raise `--seconds`. |
| `route.json has no stop near --home` | Plan the route again with `--home`, or use `--track night`. |
| `--home-time is before bedtime, before dark, or outside the run` | Choose a later `--home-time`. |
| No new advert for a while | Santa is probably waiting for the next place to reach bedtime. Check the schedule with `--dry-run`. |

If the connection drops, the script reconnects and configures the node again.

## Known limitations

- Each country and time zone gets only one small town, so remote groups such as the Line Islands have a single stop. Santa can sit there for a while early in the night.
- On the night track, stops depend on the installed `geonamescache` version, so routes can differ slightly between computers.
