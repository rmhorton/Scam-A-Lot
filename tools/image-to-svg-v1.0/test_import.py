"""End-to-end checks for the packaged importer and example inputs."""

import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from xml.etree import ElementTree as ET

from PIL import Image


ROOT = Path(__file__).resolve().parent
EXAMPLES = ROOT / "examples"
SVG = "{http://www.w3.org/2000/svg}"
INKSCAPE = "{http://www.inkscape.org/namespaces/inkscape}"


class ImportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name)

    def run_cli(self, *args, expected=0):
        result = subprocess.run(
            [sys.executable, str(ROOT / "image_to_svg.py"), *map(str, args)],
            cwd=self.output, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def read_svg(self, path):
        return ET.parse(self.output / path).getroot()

    def test_bitmap(self):
        self.run_cli("bitmap", EXAMPLES / "alpha-shape.png", "-o", "bitmap.svg")
        image = self.read_svg("bitmap.svg").find(f".//{SVG}image")
        self.assertTrue(image.get("href", "").startswith("data:image/png;base64,"))
        with Image.open(self.output / "components/art.png") as png:
            self.assertEqual(png.mode, "RGBA")
            self.assertEqual(png.getchannel("A").getextrema(), (0, 245))

    def test_layered(self):
        self.run_cli("layered", EXAMPLES / "alpha-shape.png", "-o", "layered.svg",
                     "--mode", "deformable", "--quality", 3, "--expected-components", 1)
        self.assertIsNotNone(self.read_svg("layered.svg").find(f".//{SVG}path"))

    def test_gradient_modes(self):
        for mode in ("linear", "radial"):
            with self.subTest(mode=mode):
                self.run_cli(mode, EXAMPLES / "alpha-shape.png", "-o", f"{mode}.svg",
                             "--paint", EXAMPLES / f"{mode}-paint.json")
                gradient = self.read_svg(f"{mode}.svg").find(f".//{SVG}{mode}Gradient")
                self.assertEqual(len(gradient.findall(f"{SVG}stop")), 3)
                self.assertEqual(gradient.get("gradientUnits"), "objectBoundingBox")
                if mode == "radial":
                    self.assertEqual(gradient[-1].get("stop-opacity"), "0.65")

    def test_alpha_mesh_and_component_validation(self):
        args = ("mesh", EXAMPLES / "alpha-shape.png", "-o", "alpha.svg",
                "--segmentation", "alpha", "--min-area", 25, "--rows", 3, "--cols", 4)
        self.run_cli(*args, "--expected-components", 1)
        mesh = self.read_svg("alpha.svg").find(f".//{SVG}meshgradient")
        rows = mesh.findall(f"{SVG}meshrow")
        self.assertEqual([len(row.findall(f"{SVG}meshpatch")) for row in rows], [4, 4, 4])
        opacities = [
            float(value)
            for stop in mesh.iter(f"{SVG}stop")
            for value in re.findall(r"(?:^|;)stop-opacity:([^;]+)", stop.get("style", ""))
        ]
        self.assertTrue(opacities)
        self.assertGreater(max(opacities) - min(opacities), 0.25)
        failed = self.run_cli(*args, "--expected-components", 2, expected=1)
        self.assertIn("expected 2", failed.stderr)

    def test_mixed_asset(self):
        self.run_cli("assets", EXAMPLES / "mixed.assets.json", "-o", "mixed")
        svg = self.read_svg("mixed/mixed.svg")
        self.assertIsNotNone(svg.find(f".//{SVG}image"))
        self.assertIsNotNone(svg.find(f".//{SVG}radialGradient"))

    def test_captain_grid(self):
        manifest = EXAMPLES / "captain/pirate-captain-canonical-parts-v0.3.assets.json"
        self.run_cli("assets", manifest, "-o", "captain")
        descriptor = self.output / "captain/pirate_captain_puppet.asset.json"
        data = json.loads(descriptor.read_text(encoding="utf-8"))
        self.assertEqual(len(data["canonicalParts"]), 25)
        self.assertTrue(any(item["placement"].get("mirrorX") for item in data["instances"]))
        self.assertTrue(all((descriptor.parent / item["file"]).is_file()
                            for item in data["rasterComponents"]))

    def test_mesh_rig(self):
        rig = EXAMPLES / "humanoid"
        self.run_cli("mesh", rig / "exploded-parts.png", "-o", "rig.svg",
                     "--background", "#ffffff", "--threshold", 10, "--min-area", 10,
                     "--expected-components", 8, "--rows", 8, "--cols", 8,
                     "--manifest", rig / "generic-inflatable-humanoid.json",
                     "--reference", rig / "assembled-reference.png")
        svg = self.read_svg("rig.svg")
        self.assertEqual(len(svg.findall(f".//{SVG}meshgradient")), 8)
        forearm = svg.find(f".//{SVG}g[@id='forearm_left']")
        hand = forearm.find(f"{SVG}g[@id='hand_left']")
        self.assertIsNotNone(hand.get(f"{INKSCAPE}transform-center-x"))
        self.assertIsNotNone(hand.get(f"{INKSCAPE}transform-center-y"))
