"""Tests for the TomTom trial. They never call TomTom."""

from __future__ import annotations

import contextlib
import io
from pathlib import Path
import sys
import unittest
from unittest import mock

import mapbox_vector_tile
import networkx as nx
import osmnx as ox
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import try_tomtom_speeds as trial

KEY = "not-a-real-key"


def tile_bytes(level):
    """A road straight across the middle of a tile, west to east."""
    return mapbox_vector_tile.encode(
        [
            {
                "name": "Traffic flow",
                "features": [
                    {
                        "geometry": "LINESTRING (0 2048, 4096 2048)",
                        "properties": {"traffic_level": level, "road_type": "Local road"},
                    }
                ],
            }
        ],
        default_options={"y_coord_down": True},
    )


def answer(url, **_):
    level = 45.0 if "/absolute/" in url else 0.9
    return mock.Mock(status_code=200, content=tile_bytes(level))


class Tiles(unittest.TestCase):
    def test_tile_numbers_match_the_standard_map_grid(self):
        # Worked example from the OpenStreetMap wiki, "Slippy map tilenames".
        self.assertEqual(trial.tile_at(35.6590699, 139.7006793, 18), (232798, 103246))

    def test_corner_is_inside_its_own_tile(self):
        x, y = trial.tile_at(38.235, -85.7)
        lon, lat = trial.tile_corner(x + 0.5, y + 0.5)
        self.assertEqual(trial.tile_at(lat, lon), (x, y))

    def test_roads_are_placed_correctly(self):
        x, y = trial.tile_at(38.235, -85.7)
        with mock.patch("try_tomtom_speeds.requests.get", side_effect=answer):
            (road,) = trial.download_tile("absolute", x, y, KEY)
        west, middle = trial.tile_corner(x, y + 0.5)
        east, _ = trial.tile_corner(x + 1, y)
        self.assertEqual(road["value"], 45)
        for actual, wanted in zip(road["geometry"].bounds, (west, middle, east, middle)):
            self.assertAlmostEqual(actual, wanted, places=6)


class KeySafety(unittest.TestCase):
    def assert_key_hidden(self, **patch):
        with mock.patch("try_tomtom_speeds.requests.get", **patch):
            with self.assertRaises(SystemExit) as caught:
                trial.download_tile("absolute", 1, 1, KEY)
        self.assertNotIn(KEY, str(caught.exception))
        self.assertTrue(
            caught.exception.__cause__ is None
            and (caught.exception.__suppress_context__ or not caught.exception.__context__)
        )

    def test_key_is_not_shown_in_errors(self):
        self.assert_key_hidden(
            side_effect=requests.ConnectionError(f"https://api.tomtom.com/?key={KEY}")
        )
        self.assert_key_hidden(
            return_value=mock.Mock(status_code=403, reason="Forbidden", content=b"")
        )


class WholeTrial(unittest.TestCase):
    def test_compares_driven_speed_with_the_limit(self):
        x, y = trial.tile_at(38.235, -85.7)
        graph = nx.MultiDiGraph(crs="epsg:4326", simplified=True)
        points = {
            1: trial.tile_corner(x + 0.1, y + 0.5),
            2: trial.tile_corner(x + 0.9, y + 0.5),
            3: trial.tile_corner(x + 0.1, y + 0.9),
        }
        for node, (lon, lat) in points.items():
            graph.add_node(node, x=lon, y=lat)
        tags = {"highway": "residential", "speed_source": "osm", "speed_mph": 20}
        graph.add_edge(1, 2, length=1500.0, name="Fast Street", **tags)
        graph.add_edge(1, 3, length=800.0, name="Side Street", **tags)

        output = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["trial", __file__, "--tiles", "1"]),
            mock.patch.dict("os.environ", {trial.KEY_VARIABLE: KEY}),
            mock.patch.object(ox, "load_graphml", return_value=graph),
            mock.patch("try_tomtom_speeds.requests.get", side_effect=answer) as get,
            contextlib.redirect_stdout(output),
        ):
            trial.main()

        self.assertEqual(get.call_count, 2)
        # 45 km/h at 90% of free flow is 50 km/h, or 31 mph.
        self.assertIn("Fast Street: driven 31, limit 20", output.getvalue())
        self.assertNotIn("Side Street", output.getvalue())
        self.assertNotIn(KEY, output.getvalue())


if __name__ == "__main__":
    unittest.main()
