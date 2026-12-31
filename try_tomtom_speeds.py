#!/usr/bin/env python3
"""Trial: does TomTom know how fast people really drive on our roads?

Compares TomTom speeds with posted limits in a small area and prints the result.
It does not save any TomTom data or change any scores. See
docs/adr/0003-no-live-traffic-yet.md.
"""

from __future__ import annotations

import argparse
import getpass
import math
import os
from pathlib import Path

import geopandas as gpd
import mapbox_vector_tile
import networkx as nx
import numpy as np
import osmnx as ox
import pandas as pd
import requests
import shapely
from shapely.geometry import shape

from calm_score import CAR_FREE, road_kind
from road_pruning import iter_streets
from state_roads import VALUES, match_state_roads

KEY_VARIABLE = "TOMTOM_TRAFFIC_API_KEY"
URL = "https://api.tomtom.com/traffic/map/4/tile/flow/{kind}/{zoom}/{x}/{y}.pbf"
ZOOM = 14  # each tile is about 1.2 miles wide in Louisville
MAX_TILES_PER_SIDE = 5
KM_PER_MILE = 1.609344
METERS_PER_MILE = 1609.344
# In heavy traffic, dividing by the relative speed is too imprecise.
MIN_RELATIVE_SPEED = 0.5


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compare TomTom driving speeds with posted limits in a small area."
    )
    parser.add_argument(
        "input",
        nargs="?",
        type=Path,
        default=Path("output/roads_scored.graphml"),
        help="Road graph (.graphml) written by score_roads.py.",
    )
    parser.add_argument(
        "--lat", type=float, default=38.235, help="Center latitude (default: Highlands)."
    )
    parser.add_argument("--lon", type=float, default=-85.700, help="Center longitude.")
    parser.add_argument(
        "--tiles",
        type=int,
        default=3,
        choices=range(1, MAX_TILES_PER_SIDE + 1),
        help="Tiles per side. Uses 2 x tiles x tiles requests (default: 3, so 18).",
    )
    return parser.parse_args()


def tile_at(lat: float, lon: float, zoom: int = ZOOM) -> tuple[int, int]:
    count = 2**zoom
    x = (lon + 180) / 360 * count
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * count
    return int(x), int(y)


def tile_corner(x: float, y: float, zoom: int = ZOOM) -> tuple[float, float]:
    """Return (lon, lat) of a tile's northwest corner. Fractions go inside it."""
    count = 2**zoom
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / count))))
    return x / count * 360 - 180, lat


def download_tile(kind: str, x: int, y: int, key: str) -> list[dict]:
    """Get one tile's roads. ``kind`` is "absolute" (km/h) or "relative" (0 to 1)."""
    try:
        response = requests.get(
            URL.format(kind=kind, zoom=ZOOM, x=x, y=y),
            params={"key": key, "roadTypes": "[0,1,2,3,4,5,6,7,8]"},
            timeout=30,
        )
    except requests.RequestException as error:
        # The error text contains the web address, and that contains the key.
        raise SystemExit(f"Could not reach TomTom: {type(error).__name__}") from None
    if response.status_code != 200:
        raise SystemExit(
            f"TomTom refused the request: HTTP {response.status_code} "
            f"{response.reason}. Check the key and its limits."
        )
    if not response.content:
        return []

    def to_lon_lat(points: np.ndarray) -> np.ndarray:
        return np.array([tile_corner(x + a / extent, y + b / extent) for a, b in points])

    roads = []
    layers = mapbox_vector_tile.decode(
        response.content, default_options={"y_coord_down": True}
    )
    for layer in layers.values():
        extent = layer["extent"]
        for feature in layer["features"]:
            level = feature["properties"].get("traffic_level")
            line = shape(feature["geometry"])
            if level and "LineString" in line.geom_type:
                roads.append({"value": level, "geometry": shapely.transform(line, to_lon_lat)})
    return roads


def match_values(graph: nx.MultiDiGraph, roads: list[dict]) -> pd.Series:
    """Match one TomTom value to each street of a projected graph."""
    if not roads:
        return pd.Series(np.nan, index=range(len(list(iter_streets(graph)))))
    table = gpd.GeoDataFrame(roads, crs="epsg:4326")
    table["speed_mph"] = table.pop("value")
    table["name"] = None
    for column in set(VALUES) - {"speed_mph"}:
        table[column] = np.nan
    return match_state_roads(graph, table)["speed_mph"]


def free_flow_mph(absolute_kph: pd.Series, relative: pd.Series) -> pd.Series:
    """Speed when nothing slows drivers down: current speed / share of free flow."""
    return (absolute_kph / relative / KM_PER_MILE).where(relative >= MIN_RELATIVE_SPEED)


def compare(graph: nx.MultiDiGraph, free_flow: pd.Series) -> pd.DataFrame:
    rows = []
    for (_, _, tags), speed in zip(iter_streets(graph), free_flow, strict=True):
        kind = road_kind(tags)
        if kind in CAR_FREE or kind == "service":
            continue
        name = tags.get("name")
        rows.append(
            {
                "kind": kind,
                "name": name[0] if isinstance(name, list) else name,
                "miles": float(tags["length"]) / METERS_PER_MILE,
                "limit": float(tags["speed_mph"]),
                "limit_known": tags["speed_source"] != "typical",
                "driven": speed,
            }
        )
    return pd.DataFrame(rows)


def report(streets: pd.DataFrame) -> str:
    def group(rows: pd.DataFrame, label: str) -> str:
        read = rows[rows["driven"].notna()]
        share = read["miles"].sum() / rows["miles"].sum()
        text = f"{label:<16}{rows['miles'].sum():>7.1f}{share:>10.0%}"
        if read.empty:
            return text
        over = read["driven"] - read["limit"]
        fast = read.loc[over >= 10, "miles"].sum() / read["miles"].sum()
        return text + (
            f"{read['driven'].median():>9.0f}{over.median():>+12.0f}{fast:>14.0%}"
        )

    lines = [
        f"{'Road kind':<16}{'miles':>7}{'has data':>10}{'driven':>9}"
        f"{'vs. limit':>12}{'10+ mph over':>14}"
    ]
    for known, title in ((True, "Posted limit known"), (False, "Limit assumed")):
        part = streets[streets["limit_known"] == known]
        if part.empty:
            continue
        lines.append(f"\n{title}:")
        order = part.groupby("kind")["miles"].sum().sort_values(ascending=False)
        lines += [group(part[part["kind"] == kind], kind) for kind in order.index]
        lines.append(group(part, "all"))

    named = streets[streets["name"].notna() & streets["driven"].notna()]
    by_name = named.groupby("name").agg(
        miles=("miles", "sum"), driven=("driven", "median"), limit=("limit", "median")
    )
    by_name = by_name[by_name["miles"] >= 0.25]
    by_name["over"] = by_name["driven"] - by_name["limit"]
    fastest = by_name.sort_values("over", ascending=False).head(10)
    lines.append("\nFastest compared with the limit (mph):")
    lines += [
        f"  {name}: driven {row.driven:.0f}, limit {row.limit:.0f}"
        for name, row in fastest.iterrows()
    ]
    return "\n".join(lines)


def main() -> None:
    args = parse_args()
    if not args.input.exists():
        raise SystemExit(f"{args.input} does not exist. Run score_roads.py first.")

    center_x, center_y = tile_at(args.lat, args.lon)
    first_x, first_y = center_x - args.tiles // 2, center_y - args.tiles // 2
    west, north = tile_corner(first_x, first_y)
    east, south = tile_corner(first_x + args.tiles, first_y + args.tiles)

    print(f"Loading {args.input}", flush=True)
    graph = ox.load_graphml(args.input)
    inside = [
        node
        for node, data in graph.nodes(data=True)
        if west <= data["x"] <= east and south <= data["y"] <= north
    ]
    graph = graph.subgraph(inside).copy()
    if graph.number_of_edges() == 0:
        raise SystemExit("There are no roads from this graph in that area.")
    projected = ox.project_graph(graph)

    key = os.environ.get(KEY_VARIABLE) or getpass.getpass("TomTom API key (hidden): ")
    if not key.strip():
        raise SystemExit("No API key given.")
    print(f"Making {2 * args.tiles**2} TomTom requests", flush=True)
    values = {}
    for kind in ("absolute", "relative"):
        roads = []
        for x in range(first_x, first_x + args.tiles):
            for y in range(first_y, first_y + args.tiles):
                roads += download_tile(kind, x, y, key.strip())
        values[kind] = match_values(projected, roads)

    streets = compare(projected, free_flow_mph(values["absolute"], values["relative"]))
    if streets.empty:
        raise SystemExit("There are no streets in that area.")
    print()
    print(report(streets))


if __name__ == "__main__":
    main()
