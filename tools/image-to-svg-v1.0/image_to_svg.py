#!/usr/bin/env python3
"""Import bitmap artwork into Inkscape SVG. Run with --help for modes.

Requires Pillow, NumPy, SciPy, and contourpy. Use Inkscape for mesh rendering.

For a single linear or radial fill, pass --paint with a JSON object. For
example, {"stops": [[0, "#ffffff"], [1, "#242438"]]} works for either mode.
Linear geometry uses "from" and "to" coordinate pairs. Radial geometry uses
"center", "focal", and "radius". Coordinates are relative to the traced shape.
A third value in a stop sets its opacity. These modes trace the silhouette
and apply the supplied paint, without estimating gradient stops from pixels.
Use assets with a manifest to choose paints or bitmap settings per part.
"""

from __future__ import annotations

import argparse
import base64
import html
import io
import json
import math
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable
from xml.etree import ElementTree as ET

import contourpy
import numpy as np
from PIL import Image
from scipy import ndimage


XLINK_NS = "http://www.w3.org/1999/xlink"
ET.register_namespace("xlink", XLINK_NS)

# Semantic assets, embedded bitmap components and editable paints.
SVG_NS = "http://www.w3.org/2000/svg"
INKSCAPE_NS = "http://www.inkscape.org/namespaces/inkscape"
ET.register_namespace("", SVG_NS)
ET.register_namespace("inkscape", INKSCAPE_NS)

CANVAS_SIZE = 1000.0


class ManifestError(ValueError):
    """Raised when the source manifest is invalid."""


@dataclass(frozen=True)
class QualityProfile:
    shadow_layers: int
    highlight_layers: int
    simplify_fraction: float
    minimum_region_fraction: float
    illumination_sigma_fraction: float
    overlay_blur_fraction: float
    retain_detail: bool


PROFILES = {
    1: QualityProfile(1, 1, 0.0100, 0.0120, 0.055, 0.028, False),
    2: QualityProfile(1, 1, 0.0065, 0.0070, 0.045, 0.024, False),
    3: QualityProfile(2, 2, 0.0040, 0.0035, 0.036, 0.020, False),
    4: QualityProfile(2, 2, 0.0025, 0.0018, 0.029, 0.016, True),
    5: QualityProfile(3, 3, 0.0015, 0.0008, 0.023, 0.013, True),
}


@dataclass
class RasterRegion:
    mask: np.ndarray
    area: int
    bbox: tuple[int, int, int, int]


@dataclass
class BuiltAsset:
    asset_id: str
    name: str
    svg_path: Path
    descriptor_path: Path
    descriptor: dict[str, Any]
    warnings: list[str]


def svg_element(parent: ET.Element, name: str, attributes: dict[str, str]) -> ET.Element:
    return ET.SubElement(parent, f"{{{SVG_NS}}}{name}", attributes)


def label_attr(value: str) -> dict[str, str]:
    return {f"{{{INKSCAPE_NS}}}label": value}


def sanitize_id(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", value.strip()).strip("_").lower()
    if not cleaned:
        cleaned = "asset"
    if cleaned[0].isdigit():
        cleaned = f"asset_{cleaned}"
    return cleaned


def require_mapping(value: Any, context: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ManifestError(f"{context} must be an object")
    return value


def require_list(value: Any, context: str) -> list[Any]:
    if not isinstance(value, list):
        raise ManifestError(f"{context} must be an array")
    return value


def parse_hex_color(value: str, context: str = "color") -> np.ndarray:
    match = re.fullmatch(r"#?([0-9a-fA-F]{6})", str(value).strip())
    if not match:
        raise ManifestError(f"{context} must use #RRGGBB notation")
    raw = match.group(1)
    return np.array([int(raw[i : i + 2], 16) for i in (0, 2, 4)], dtype=float)


def rgb_hex(color: np.ndarray) -> str:
    values = np.clip(np.rint(color), 0, 255).astype(int)
    return "#" + "".join(f"{value:02x}" for value in values)


def srgb_luminance(rgb: np.ndarray) -> np.ndarray:
    values = np.clip(rgb.astype(float) / 255.0, 0, 1)
    linear = np.where(values <= 0.04045, values / 12.92, ((values + 0.055) / 1.055) ** 2.4)
    return 0.2126 * linear[..., 0] + 0.7152 * linear[..., 1] + 0.0722 * linear[..., 2]


def infer_background(rgb: np.ndarray) -> np.ndarray:
    height, width = rgb.shape[:2]
    band = max(1, int(round(min(height, width) * 0.025)))
    samples = np.concatenate(
        [
            rgb[:band].reshape(-1, 3),
            rgb[-band:].reshape(-1, 3),
            rgb[:, :band].reshape(-1, 3),
            rgb[:, -band:].reshape(-1, 3),
        ]
    )
    return np.median(samples, axis=0)


def foreground_mask(
    rgba: np.ndarray,
    background: np.ndarray | None,
    tolerance: float | None,
) -> tuple[np.ndarray, str]:
    alpha = rgba[:, :, 3].astype(float) / 255.0
    alpha_varies = float(alpha.max() - alpha.min()) > 1e-3 and np.any(alpha < 0.98)
    if alpha_varies:
        mask = alpha >= 0.02
        method = "alpha"
    else:
        rgb = rgba[:, :, :3].astype(float)
        bg = infer_background(rgb) if background is None else background
        distance = np.linalg.norm(rgb - bg[None, None, :], axis=2)
        if tolerance is None:
            border = np.concatenate([distance[0], distance[-1], distance[:, 0], distance[:, -1]])
            tolerance = max(5.0, float(np.percentile(border, 95)) * 1.6)
        mask = distance >= float(tolerance)
        method = f"background tolerance {float(tolerance):.2f}"

    # Close isolated antialias gaps without filling intentional holes such as
    # eye apertures and iris rings.
    mask = ndimage.binary_closing(mask, structure=np.ones((3, 3), dtype=bool))
    return mask, method


def remove_small_regions(mask: np.ndarray, min_area: int) -> np.ndarray:
    labels, count = ndimage.label(mask)
    if count == 0:
        return np.zeros_like(mask, dtype=bool)
    sizes = np.bincount(labels.ravel())
    keep = sizes >= max(1, int(min_area))
    keep[0] = False
    return keep[labels]


def largest_region(mask: np.ndarray) -> np.ndarray:
    """Keep the largest 8-connected foreground island in a component crop."""
    labels, count = ndimage.label(mask, structure=np.ones((3, 3), dtype=int))
    if count <= 1:
        return mask
    sizes = ndimage.sum(mask, labels, range(1, count + 1))
    largest_label = int(np.argmax(sizes)) + 1
    return labels == largest_label


def raster_region(mask: np.ndarray) -> RasterRegion:
    ys, xs = np.nonzero(mask)
    if not len(xs):
        raise ManifestError("no foreground pixels found in source region")
    return RasterRegion(
        mask=mask,
        area=int(mask.sum()),
        bbox=(int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1),
    )


def polygon_area(points: np.ndarray) -> float:
    if len(points) < 3:
        return 0.0
    x = points[:, 0]
    y = points[:, 1]
    return float(0.5 * np.sum(x * np.roll(y, -1) - y * np.roll(x, -1)))


def rdp(points: np.ndarray, epsilon: float) -> np.ndarray:
    if len(points) <= 2:
        return points
    start, end = points[0], points[-1]
    segment = end - start
    length = float(np.linalg.norm(segment))
    if length <= 1e-12:
        distances = np.linalg.norm(points - start, axis=1)
    else:
        offset = points - start
        distances = np.abs(segment[0] * offset[:, 1] - segment[1] * offset[:, 0]) / length
    index = int(np.argmax(distances))
    if float(distances[index]) > epsilon:
        left = rdp(points[: index + 1], epsilon)
        right = rdp(points[index:], epsilon)
        return np.vstack([left[:-1], right])
    return np.vstack([start, end])


def contours_for_mask(mask: np.ndarray, simplify: float, minimum_area: int) -> list[np.ndarray]:
    """Return all significant boundaries, including holes.

    Paths use even-odd filling so intentional transparent apertures survive.
    """

    padded = np.pad(mask.astype(float), 2)
    lines = contourpy.contour_generator(z=padded).lines(0.5)
    output: list[np.ndarray] = []
    for raw in lines:
        contour = raw.copy()
        contour[:, 0] -= 2
        contour[:, 1] -= 2
        if np.linalg.norm(contour[0] - contour[-1]) > 1e-6:
            contour = np.vstack([contour, contour[0]])
        if abs(polygon_area(contour)) < minimum_area:
            continue
        contour = rdp(contour, simplify)
        if len(contour) >= 4:
            if np.linalg.norm(contour[0] - contour[-1]) > 1e-6:
                contour = np.vstack([contour, contour[0]])
            output.append(contour)
    return output


def smooth_closed_contour(points: np.ndarray, iterations: int = 1) -> np.ndarray:
    """Round pixel stair-steps while retaining a closed editable outline."""
    values = points[:-1] if np.linalg.norm(points[0] - points[-1]) < 1e-6 else points
    for _ in range(max(0, iterations)):
        following = np.roll(values, -1, axis=0)
        quarter = 0.75 * values + 0.25 * following
        three_quarter = 0.25 * values + 0.75 * following
        merged = np.empty((len(values) * 2, 2), dtype=float)
        merged[0::2] = quarter
        merged[1::2] = three_quarter
        values = merged
    return values


def smooth_path_data(points: np.ndarray) -> str:
    values = smooth_closed_contour(points)
    if len(values) < 4:
        return ""
    chunks = [f"M {values[0, 0]:.3f},{values[0, 1]:.3f}"]
    # Closed Catmull-Rom spline expressed as cubic Bezier segments.
    for index in range(len(values)):
        p0 = values[(index - 1) % len(values)]
        p1 = values[index]
        p2 = values[(index + 1) % len(values)]
        p3 = values[(index + 2) % len(values)]
        c1 = p1 + (p2 - p0) / 6.0
        c2 = p2 - (p3 - p1) / 6.0
        chunks.append(
            f"C {c1[0]:.3f},{c1[1]:.3f} {c2[0]:.3f},{c2[1]:.3f} {p2[0]:.3f},{p2[1]:.3f}"
        )
    chunks.append("Z")
    return " ".join(chunks)


def path_data(contours: list[np.ndarray], mode: str = "smooth") -> str:
    chunks: list[str] = []
    for points in contours:
        if mode == "smooth":
            chunks.append(smooth_path_data(points))
        else:
            chunks.append(f"M {points[0, 0]:.3f},{points[0, 1]:.3f}")
            chunks.extend(f"L {point[0]:.3f},{point[1]:.3f}" for point in points[1:-1])
            chunks.append("Z")
    return " ".join(chunks)


def weighted_smooth(values: np.ndarray, weights: np.ndarray, sigma: float) -> np.ndarray:
    numerator = ndimage.gaussian_filter(values * weights, sigma=sigma)
    denominator = ndimage.gaussian_filter(weights, sigma=sigma)
    return numerator / np.maximum(denominator, 1e-8)


def robust_base_color(rgb: np.ndarray, luminance: np.ndarray, region: RasterRegion) -> np.ndarray:
    values = luminance[region.mask]
    lower, upper = np.percentile(values, [35, 65])
    midtone = region.mask & (luminance >= lower) & (luminance <= upper)
    pixels = rgb[midtone]
    if len(pixels) < 10:
        pixels = rgb[region.mask]
    return np.median(pixels, axis=0)


def layer_thresholds(values: np.ndarray, count: int, side: str) -> list[float]:
    if count <= 0 or not values.size:
        return []
    quantiles = np.linspace(42, 10, count) if side == "shadow" else np.linspace(58, 90, count)
    return [float(np.percentile(values, q)) for q in quantiles]


def add_blur_filter(defs: ET.Element, filter_id: str, sigma: float) -> None:
    element = svg_element(
        defs,
        "filter",
        {
            "id": filter_id,
            "x": "-0.35",
            "y": "-0.35",
            "width": "1.7",
            "height": "1.7",
            "color-interpolation-filters": "sRGB",
        },
    )
    svg_element(element, "feGaussianBlur", {"stdDeviation": f"{sigma:.3f}"})


def add_path(
    parent: ET.Element,
    element_id: str,
    semantic_label: str,
    contours: list[np.ndarray],
    fill: str,
    opacity: float = 1.0,
    filter_id: str | None = None,
) -> ET.Element | None:
    if not contours or opacity <= 0.005:
        return None
    attrs = {
        "id": element_id,
        **label_attr(semantic_label),
        "d": path_data(contours),
        "fill": fill,
        "fill-rule": "evenodd",
        "clip-rule": "evenodd",
        "stroke": "none",
        "opacity": f"{opacity:.4f}",
    }
    if filter_id:
        attrs["filter"] = f"url(#{filter_id})"
    return svg_element(parent, "path", attrs)


def paint_gradient(
    defs: ET.Element,
    component_id: str,
    paint: dict[str, Any],
    warnings: list[str],
) -> str:
    paint_type = str(paint.get("type", "solid"))
    if paint_type == "solid":
        return str(paint.get("color", "#808080"))

    gradient_id = f"gradient_{component_id}"
    if paint_type == "linear":
        start = paint.get("from", [0.0, 0.5])
        end = paint.get("to", [1.0, 0.5])
        gradient = svg_element(
            defs,
            "linearGradient",
            {
                "id": gradient_id,
                "gradientUnits": "objectBoundingBox",
                "x1": str(start[0]),
                "y1": str(start[1]),
                "x2": str(end[0]),
                "y2": str(end[1]),
            },
        )
    elif paint_type == "radial":
        center = paint.get("center", [0.5, 0.5])
        focal = paint.get("focal", center)
        radius = float(paint.get("radius", 0.5))
        gradient = svg_element(
            defs,
            "radialGradient",
            {
                "id": gradient_id,
                "gradientUnits": "objectBoundingBox",
                "cx": str(center[0]),
                "cy": str(center[1]),
                "fx": str(focal[0]),
                "fy": str(focal[1]),
                "r": str(radius),
            },
        )
    else:
        warnings.append(f"{component_id}: unsupported paint type {paint_type!r}; used median source color")
        return ""

    stops = paint.get("stops", [[0.0, "#ffffff"], [1.0, "#000000"]])
    for index, stop in enumerate(stops):
        if isinstance(stop, list):
            offset, color = stop[0], stop[1]
            opacity = stop[2] if len(stop) > 2 else 1.0
            role = f"stop_{index}"
        else:
            item = require_mapping(stop, f"gradient stop {index}")
            offset = item.get("offset", 0)
            color = item.get("color", "#000000")
            opacity = item.get("opacity", 1)
            role = item.get("role", f"stop_{index}")
        svg_element(
            gradient,
            "stop",
            {
                "id": f"{gradient_id}_{sanitize_id(str(role))}",
                **label_attr(f"paint={component_id}_{sanitize_id(str(role))}"),
                "offset": str(offset),
                "stop-color": str(color),
                "stop-opacity": str(opacity),
            },
        )
    return f"url(#{gradient_id})"


def build_reference_layered_component(
    parent: ET.Element,
    defs: ET.Element,
    component_id: str,
    semantic_label: str,
    paint_prefix: str,
    image: Image.Image,
    mask: np.ndarray,
    mode: str,
    quality: int,
    warnings: list[str],
) -> tuple[ET.Element, RasterRegion]:
    rgba = np.asarray(image.convert("RGBA"))
    rgb = rgba[:, :, :3].astype(float)
    alpha = rgba[:, :, 3].astype(float) / 255.0
    luminance = srgb_luminance(rgb)
    region = raster_region(mask)
    profile = PROFILES[quality]
    x0, y0, x1, y1 = region.bbox
    scale = max(1.0, math.hypot(x1 - x0, y1 - y0))
    simplify = max(0.35, scale * profile.simplify_fraction)
    minimum_region = max(4, int(region.area * profile.minimum_region_fraction))
    illumination_sigma = max(1.2, scale * profile.illumination_sigma_fraction)
    overlay_blur = max(0.6, scale * profile.overlay_blur_fraction)

    silhouette = contours_for_mask(region.mask, simplify, max(4, region.area // 600))
    if not silhouette:
        raise ManifestError(f"{component_id}: failed to trace foreground")

    group = svg_element(
        parent,
        "g",
        {
            "id": component_id,
            **label_attr(semantic_label),
            "data-layered-mode": mode,
            "data-layered-quality": str(quality),
        },
    )

    weights = region.mask.astype(float) * np.maximum(alpha, 0.05)
    smooth_luminance = weighted_smooth(luminance, weights, illumination_sigma)
    base_color = robust_base_color(rgb, luminance, region)
    base_luminance = float(srgb_luminance(base_color[None, None, :])[0, 0])
    deviations = smooth_luminance - base_luminance
    component_values = deviations[region.mask]

    base_opacity = float(np.median(alpha[region.mask])) if np.any(alpha[region.mask] < 0.999) else 1.0
    add_path(
        group,
        f"{component_id}_base",
        f"paint={paint_prefix}_base",
        silhouette,
        rgb_hex(base_color),
        base_opacity,
    )

    lighting_parent = group
    if mode == "rigid":
        clip_id = f"clip_{component_id}"
        clip = svg_element(defs, "clipPath", {"id": clip_id, "clipPathUnits": "userSpaceOnUse"})
        svg_element(
            clip,
            "path",
            {
                "d": path_data(silhouette),
                "fill-rule": "evenodd",
                "clip-rule": "evenodd",
            },
        )
        lighting_parent = svg_element(
            group,
            "g",
            {
                "id": f"{component_id}_lighting",
                **label_attr(f"detail={component_id}_lighting"),
                "clip-path": f"url(#{clip_id})",
            },
        )

    safe_mask = region.mask
    if mode == "deformable":
        erosion = max(1, int(math.ceil(overlay_blur * 1.15)))
        candidate = ndimage.binary_erosion(region.mask, iterations=erosion)
        if candidate.sum() >= max(20, region.area * 0.15):
            safe_mask = candidate

    for kind, thresholds, fill in (
        ("shadow", layer_thresholds(component_values, profile.shadow_layers, "shadow"), "#000000"),
        ("highlight", layer_thresholds(component_values, profile.highlight_layers, "highlight"), "#ffffff"),
    ):
        for layer_index, threshold in enumerate(thresholds, 1):
            if kind == "shadow":
                selected = safe_mask & (deviations <= threshold) & (deviations < -0.004)
                denominator = max(base_luminance, 0.08)
                factor = 0.72
                maximum = 0.72
            else:
                selected = safe_mask & (deviations >= threshold) & (deviations > 0.004)
                denominator = max(1.0 - base_luminance, 0.08)
                factor = 0.82
                maximum = 0.78
            selected = ndimage.binary_opening(selected, iterations=1)
            contours = contours_for_mask(selected, simplify * 1.25, minimum_region)
            if not contours:
                continue
            mean_delta = abs(float(np.median(deviations[selected])))
            opacity = min(maximum, max(0.08, mean_delta / denominator * factor))
            filter_id = f"blur_{component_id}_{kind}_{layer_index}"
            add_blur_filter(defs, filter_id, overlay_blur * (1.15 - 0.12 * (layer_index - 1)))
            add_path(
                lighting_parent,
                f"{component_id}_{kind}_{layer_index}",
                # Keep the first semantic target unsuffixed; higher-detail
                # layers receive numeric suffixes.
                f"paint={paint_prefix}_{kind}"
                if layer_index == 1
                else f"paint={paint_prefix}_{kind}_{layer_index}",
                contours,
                fill,
                opacity,
                filter_id,
            )

    if profile.retain_detail:
        fine_sigma = max(0.8, illumination_sigma * 0.23)
        fine = weighted_smooth(luminance, weights, fine_sigma) - smooth_luminance
        fine_values = np.abs(fine[region.mask])
        cutoff = float(np.percentile(fine_values, 94 if quality == 4 else 90))
        detail_blur = max(0.35, overlay_blur * 0.28)
        for kind, comparison, fill in (
            ("dark_detail", fine <= -cutoff, "#000000"),
            ("light_detail", fine >= cutoff, "#ffffff"),
        ):
            selected = safe_mask & comparison
            contours = contours_for_mask(selected, max(0.25, simplify * 0.55), max(3, minimum_region // 3))
            if not contours:
                continue
            filter_id = f"blur_{component_id}_{kind}"
            add_blur_filter(defs, filter_id, detail_blur)
            add_path(
                lighting_parent,
                f"{component_id}_{kind}",
                f"detail={paint_prefix}_{kind}",
                contours,
                fill,
                0.22,
                filter_id,
            )

    if len(silhouette) > 12:
        warnings.append(f"{component_id}: silhouette has {len(silhouette)} disconnected boundaries")
    return group, region


def build_explicit_component(
    parent: ET.Element,
    defs: ET.Element,
    component_id: str,
    semantic_label: str,
    image: Image.Image,
    mask: np.ndarray,
    component: dict[str, Any],
    warnings: list[str],
) -> tuple[ET.Element, RasterRegion]:
    region = raster_region(mask)
    x0, y0, x1, y1 = region.bbox
    scale = max(1.0, math.hypot(x1 - x0, y1 - y0))
    contours = contours_for_mask(region.mask, max(0.4, scale * 0.0025), max(4, region.area // 600))
    if not contours:
        raise ManifestError(f"{component_id}: failed to trace foreground")
    group = svg_element(parent, "g", {"id": component_id, **label_attr(semantic_label)})
    paint = require_mapping(component.get("paint", {}), f"{component_id}.paint")
    fill = paint_gradient(defs, component_id, paint, warnings)
    if not fill:
        rgb = np.asarray(image.convert("RGB"), dtype=float)
        fill = rgb_hex(np.median(rgb[region.mask], axis=0))
    opacity = float(paint.get("opacity", component.get("opacity", 1.0)))
    blur = float(component.get("blur", 0.0))
    filter_id = None
    if blur > 0:
        filter_id = f"blur_{component_id}"
        add_blur_filter(defs, filter_id, blur)
    add_path(group, f"{component_id}_art", semantic_label, contours, fill, opacity, filter_id)
    return group, region


def normalized_box(value: Any, context: str) -> tuple[float, float, float, float]:
    items = require_list(value, context)
    if len(items) != 4:
        raise ManifestError(f"{context} must contain [x, y, width, height]")
    x, y, width, height = (float(item) for item in items)
    if width <= 0 or height <= 0:
        raise ManifestError(f"{context} width and height must be positive")
    return x, y, width, height


def consecutive_runs(indices: np.ndarray) -> list[tuple[int, int]]:
    if not len(indices):
        return []
    starts = [int(indices[0])]
    ends: list[int] = []
    for previous, current in zip(indices[:-1], indices[1:]):
        if int(current) != int(previous) + 1:
            ends.append(int(previous))
            starts.append(int(current))
    ends.append(int(indices[-1]))
    return list(zip(starts, ends))


def detect_grid_layout(image: Image.Image, spec: dict[str, Any]) -> dict[str, Any]:
    rgb = np.asarray(image.convert("RGB"), dtype=float)
    height, width = rgb.shape[:2]
    background = infer_background(rgb)
    coverage = float(spec.get("lineCoverage", 0.98))
    color_tolerance = float(spec.get("lineColorTolerance", 4.0))
    background_distance = float(spec.get("minimumBackgroundDistance", 20.0))

    def line_indices(axis: int) -> np.ndarray:
        count = height if axis == 0 else width
        matches: list[int] = []
        for index in range(count):
            pixels = rgb[index, :, :] if axis == 0 else rgb[:, index, :]
            color = np.median(pixels, axis=0)
            close = np.linalg.norm(pixels - color[None, :], axis=1) <= color_tolerance
            if float(close.mean()) >= coverage and float(np.linalg.norm(color - background)) >= background_distance:
                matches.append(index)
        return np.asarray(matches, dtype=int)

    horizontal = consecutive_runs(line_indices(0))
    vertical = consecutive_runs(line_indices(1))
    if len(horizontal) < 2 or len(vertical) < 2:
        raise ManifestError("detectedGrid could not find at least two horizontal and vertical divider lines")
    rows = len(horizontal) - 1
    columns = len(vertical) - 1
    expected_rows = spec.get("expectedRows")
    expected_columns = spec.get("expectedColumns")
    if expected_rows is not None and rows != int(expected_rows):
        raise ManifestError(f"detectedGrid found {rows} rows; expected {expected_rows}")
    if expected_columns is not None and columns != int(expected_columns):
        raise ManifestError(f"detectedGrid found {columns} columns; expected {expected_columns}")
    result = dict(spec)
    result.update(
        {
            "type": "detectedGrid",
            "rows": rows,
            "columns": columns,
            "horizontalRuns": horizontal,
            "verticalRuns": vertical,
        }
    )
    return result


def crop_for_component(
    image: Image.Image,
    component: dict[str, Any],
    layout: dict[str, Any] | None,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    width, height = image.size
    if "sourceBox" in component:
        x, y, w, h = normalized_box(component["sourceBox"], f"{component.get('id', 'component')}.sourceBox")
    elif "cell" in component:
        if not layout or layout.get("type") not in {"grid", "detectedGrid"}:
            raise ManifestError(f"{component.get('id', 'component')}: cell requires a grid layout")
        cell = require_list(component["cell"], f"{component.get('id', 'component')}.cell")
        if len(cell) != 2:
            raise ManifestError("cell must contain [row, column]")
        rows = int(layout["rows"])
        columns = int(layout["columns"])
        row, column = int(cell[0]), int(cell[1])
        if not (0 <= row < rows and 0 <= column < columns):
            raise ManifestError(f"cell [{row}, {column}] lies outside {rows}x{columns} grid")
        if layout.get("type") == "detectedGrid":
            horizontal = layout["horizontalRuns"]
            vertical = layout["verticalRuns"]
            inset = int(layout.get("cellInset", 4))
            left = int(vertical[column][1]) + 1 + inset
            right = int(vertical[column + 1][0]) - inset
            top = int(horizontal[row][1]) + 1 + inset
            bottom = int(horizontal[row + 1][0]) - inset
            if right <= left or bottom <= top:
                raise ManifestError(f"cell [{row}, {column}] has no interior after inset")
            return image.crop((left, top, right, bottom)).convert("RGBA"), (left, top, right, bottom)
        padding = float(layout.get("cellPadding", 0.0))
        x = column / columns + padding / columns
        y = row / rows + padding / rows
        w = (1.0 - 2.0 * padding) / columns
        h = (1.0 - 2.0 * padding) / rows
    else:
        x, y, w, h = 0.0, 0.0, 1.0, 1.0

    left = max(0, min(width - 1, int(round(x * width))))
    top = max(0, min(height - 1, int(round(y * height))))
    right = max(left + 1, min(width, int(round((x + w) * width))))
    bottom = max(top + 1, min(height, int(round((y + h) * height))))
    return image.crop((left, top, right, bottom)).convert("RGBA"), (left, top, right, bottom)


def source_config(manifest: dict[str, Any], manifest_dir: Path) -> tuple[dict[str, Image.Image], dict[str, Any], dict[str, Any]]:
    plate = require_mapping(manifest.get("plate", {}), "plate")
    layout = plate.get("layout")
    if layout is not None:
        layout = require_mapping(layout, "plate.layout")
    sources: dict[str, str] = {}
    if "source" in plate:
        sources["reference"] = str(plate["source"])
    for key, value in require_mapping(plate.get("sources", {}), "plate.sources").items():
        sources[str(key)] = str(value)
    if not sources:
        raise ManifestError("plate must specify source or sources")
    images: dict[str, Image.Image] = {}
    for key, relative in sources.items():
        path = (manifest_dir / relative).resolve()
        if not path.exists():
            raise ManifestError(f"source image not found: {relative}")
        images[key] = Image.open(path).convert("RGBA")
    sizes = {image.size for image in images.values()}
    if len(sizes) != 1:
        raise ManifestError("registered source images must have identical dimensions")
    if layout and layout.get("type") == "detectedGrid":
        layout = detect_grid_layout(images["reference"], layout)
    return images, layout or {}, plate


def component_source_image(
    component: dict[str, Any],
    images: dict[str, Image.Image],
    layout: dict[str, Any],
) -> Image.Image:
    source_name = str(component.get("source", "reference"))
    if source_name not in images:
        raise ManifestError(f"{component.get('id', 'component')}: unknown source {source_name!r}")
    crop, _ = crop_for_component(images[source_name], component, layout)
    return crop


def mask_for_component(
    image: Image.Image,
    plate: dict[str, Any],
    component: dict[str, Any],
    defaults: dict[str, Any],
) -> tuple[np.ndarray, str]:
    background_spec = component.get("background", plate.get("background"))
    background = None
    tolerance = None
    if background_spec:
        spec = require_mapping(background_spec, "background")
        if spec.get("type") == "keep":
            rgba = np.asarray(image.convert("RGBA"))
            return np.ones(rgba.shape[:2], dtype=bool), "kept canvas"
        if spec.get("type") == "color":
            background = parse_hex_color(spec.get("value", "#ffffff"), "background.value")
            tolerance = float(spec.get("tolerance", 8))
    mask, method = foreground_mask(np.asarray(image.convert("RGBA")), background, tolerance)
    min_area = int(component.get("minArea", defaults.get("minArea", 20)))
    mask = remove_small_regions(mask, min_area)
    region_policy = str(component.get("regionPolicy", defaults.get("regionPolicy", "all")))
    if region_policy == "largest":
        mask = largest_region(mask)
        method += "; largest foreground region"
    elif region_policy != "all":
        raise ManifestError(
            f"{component.get('id', 'component')}: regionPolicy must be 'all' or 'largest'"
        )
    return mask, method


def sort_import_z(parent: ET.Element) -> None:
    """Apply manifest zIndex values without retaining importer-only metadata."""
    decorated = [
        (float(child.get("data-import-z", "0")), index, child)
        for index, child in enumerate(list(parent))
    ]
    decorated.sort(key=lambda item: (item[0], item[1]))
    parent[:] = [item[2] for item in decorated]
    for child in parent:
        child.attrib.pop("data-import-z", None)
        sort_import_z(child)


def placement_transform(region: RasterRegion, placement: dict[str, Any] | None) -> str:
    x0, y0, x1, y1 = region.bbox
    source_width = max(1.0, float(x1 - x0))
    source_height = max(1.0, float(y1 - y0))
    if placement:
        center = placement.get("center", [0.5, 0.5])
        size = placement.get("size", [0.9, 0.9])
        dest_width = float(size[0]) * CANVAS_SIZE
        dest_height = float(size[1]) * CANVAS_SIZE
        dest_x = float(center[0]) * CANVAS_SIZE - dest_width / 2.0
        dest_y = float(center[1]) * CANVAS_SIZE - dest_height / 2.0
        if str(placement.get("fit", "stretch")) == "contain":
            uniform = min(dest_width / source_width, dest_height / source_height)
            scale_x = scale_y = uniform
            actual_width = source_width * uniform
            actual_height = source_height * uniform
            dest_x += (dest_width - actual_width) / 2.0
            dest_y += (dest_height - actual_height) / 2.0
            dest_width = actual_width
            dest_height = actual_height
        else:
            scale_x = dest_width / source_width
            scale_y = dest_height / source_height
    else:
        available = CANVAS_SIZE * 0.9
        uniform = min(available / source_width, available / source_height)
        scale_x = scale_y = uniform
        dest_width = source_width * uniform
        dest_height = source_height * uniform
        dest_x = (CANVAS_SIZE - dest_width) / 2.0
        dest_y = (CANVAS_SIZE - dest_height) / 2.0
    mirror_x = bool(placement.get("mirrorX", False)) if placement else False
    if mirror_x:
        scale_x = -scale_x
        tx = dest_x + dest_width - x0 * scale_x
    else:
        tx = dest_x - x0 * scale_x
    ty = dest_y - y0 * scale_y
    return f"matrix({scale_x:.8f} 0 0 {scale_y:.8f} {tx:.8f} {ty:.8f})"


def asset_runtime_descriptor(asset: dict[str, Any], svg_name: str, labels: list[str]) -> dict[str, Any]:
    descriptor: dict[str, Any] = {
        "format": "toonscape-asset",
        "version": 1,
        "id": asset["id"],
        "name": asset.get("name", asset["id"]),
        "artwork": svg_name,
        "partType": asset.get("partType", "generic"),
        "tags": asset.get("tags", []),
        "semanticLabels": labels,
    }
    for key in (
        "rig",
        "side",
        "parameters",
        "anchors",
        "headSpace",
        "placement",
        "eyeDefinition",
        "canonicalParts",
        "instances",
        "notes",
    ):
        if key in asset:
            descriptor[key] = asset[key]
    return descriptor


def raster_component_rgba(
    image: Image.Image,
    mask: np.ndarray,
    background: np.ndarray | None,
    feather: float = 0.7,
) -> tuple[Image.Image, RasterRegion]:
    """Return a tightly cropped RGBA component without reinterpreting its colors.

    Only a narrow boundary band is feathered. Interior pixels remain fully
    opaque, so multicolor details and source shading survive unchanged.
    """
    region = raster_region(mask)
    x0, y0, x1, y1 = region.bbox
    rgba = np.asarray(image.convert("RGBA"), dtype=np.float32).copy()
    source_alpha = rgba[:, :, 3] / 255.0
    if feather > 0:
        soft = ndimage.gaussian_filter(mask.astype(np.float32), sigma=feather)
        soft = np.clip((soft - 0.04) / 0.92, 0.0, 1.0)
        # Keep the body of the object lossless; smoothing is for its edge only.
        interior = ndimage.binary_erosion(mask, iterations=2)
        soft[interior] = 1.0
    else:
        soft = mask.astype(np.float32)
    alpha = np.minimum(source_alpha, soft)

    # Remove the light fringe introduced when antialiased source pixels were
    # composited against a known plate background.
    if background is not None:
        edge = (alpha > 0.02) & (alpha < 0.995)
        if np.any(edge):
            a = np.maximum(alpha[edge, None], 0.05)
            rgb = rgba[:, :, :3]
            rgb[edge] = np.clip((rgb[edge] - (1.0 - a) * background[None, :]) / a, 0, 255)

    rgba[:, :, 3] = alpha * 255.0
    pad = 3
    left, top = max(0, x0 - pad), max(0, y0 - pad)
    right, bottom = min(rgba.shape[1], x1 + pad), min(rgba.shape[0], y1 + pad)
    result = Image.fromarray(np.rint(rgba[top:bottom, left:right]).astype(np.uint8), "RGBA")
    padded_region = RasterRegion(mask=mask, area=region.area, bbox=(left, top, right, bottom))
    return result, padded_region


def build_embedded_raster_component(
    parent: ET.Element,
    component_id: str,
    semantic_label: str,
    image: Image.Image,
    mask: np.ndarray,
    plate: dict[str, Any],
    component: dict[str, Any],
    output_dir: Path,
) -> tuple[ET.Element, RasterRegion, str]:
    background_spec = component.get("background", plate.get("background"))
    background = None
    if isinstance(background_spec, dict) and background_spec.get("type") == "color":
        background = parse_hex_color(background_spec.get("value", "#ffffff"), "background.value")
    feather = float(component.get("edgeFeather", 0.7))
    raster, region = raster_component_rgba(image, mask, background, feather)
    components_dir = output_dir / "components"
    components_dir.mkdir(parents=True, exist_ok=True)
    png_name = f"{component_id}.png"
    png_path = components_dir / png_name
    raster.save(png_path, optimize=True)
    buffer = io.BytesIO()
    raster.save(buffer, format="PNG", optimize=True)
    href = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    x0, y0, x1, y1 = region.bbox
    group = svg_element(parent, "g", {"id": component_id, **label_attr(semantic_label)})
    svg_element(
        group,
        "image",
        {
            "id": f"{component_id}_art",
            "x": str(x0),
            "y": str(y0),
            "width": str(x1 - x0),
            "height": str(y1 - y0),
            "preserveAspectRatio": "none",
            "href": href,
            **label_attr(f"raster={component_id}"),
        },
    )
    return group, region, f"components/{png_name}"


def build_asset(
    asset: dict[str, Any],
    images: dict[str, Image.Image],
    layout: dict[str, Any],
    plate: dict[str, Any],
    defaults: dict[str, Any],
    output_dir: Path,
) -> BuiltAsset:
    asset_id = sanitize_id(str(asset.get("id", "")))
    if not asset_id:
        raise ManifestError("asset id is required")
    name = str(asset.get("name", asset_id))
    warnings: list[str] = []
    root = ET.Element(
        f"{{{SVG_NS}}}svg",
        {
            "width": str(int(CANVAS_SIZE)),
            "height": str(int(CANVAS_SIZE)),
            "viewBox": f"0 0 {int(CANVAS_SIZE)} {int(CANVAS_SIZE)}",
            "version": "1.1",
        },
    )
    defs = svg_element(root, "defs", {})
    top = svg_element(
        root,
        "g",
        {
            "id": asset_id,
            **label_attr(f"asset={asset_id}"),
        },
    )

    groups: dict[str, ET.Element] = {asset_id: top}
    labels = [f"asset={asset_id}"]
    pending = [require_mapping(item, f"{asset_id}.groups[]") for item in asset.get("groups", [])]
    while pending:
        progressed = False
        for item in pending[:]:
            group_id = sanitize_id(str(item.get("id", "")))
            parent_id = sanitize_id(str(item.get("parent", asset_id)))
            if parent_id not in groups:
                continue
            semantic_label = str(item.get("label", f"part={group_id}"))
            attributes = {
                "id": group_id,
                "data-import-z": str(item.get("zIndex", 0)),
                **label_attr(semantic_label),
            }
            if item.get("layer"):
                attributes[f"{{{INKSCAPE_NS}}}groupmode"] = "layer"
            if item.get("hidden"):
                attributes["style"] = "display:none"
            groups[group_id] = svg_element(
                groups[parent_id],
                "g",
                attributes,
            )
            labels.append(semantic_label)
            pending.remove(item)
            progressed = True
        if not progressed:
            unresolved = ", ".join(str(item.get("id")) for item in pending)
            raise ManifestError(f"{asset_id}: unresolved group parents for {unresolved}")

    components = require_list(asset.get("components", []), f"{asset_id}.components")
    if not components:
        raise ManifestError(f"{asset_id}: at least one component is required")
    seen_component_ids: set[str] = set()
    raster_components: list[dict[str, Any]] = []
    for raw_component in components:
        component = require_mapping(raw_component, f"{asset_id}.components[]")
        component_id = sanitize_id(str(component.get("id", "")))
        if not component_id:
            raise ManifestError(f"{asset_id}: component id is required")
        if component_id in seen_component_ids:
            raise ManifestError(f"{asset_id}: duplicate component id {component_id}")
        seen_component_ids.add(component_id)
        parent_id = sanitize_id(str(component.get("parent", asset_id)))
        if parent_id not in groups:
            raise ManifestError(f"{asset_id}.{component_id}: unknown parent {parent_id}")
        semantic_label = str(component.get("label", f"part={component_id}"))
        labels.append(semantic_label)
        image = component_source_image(component, images, layout)
        mask, method = mask_for_component(image, plate, component, defaults)
        if not np.any(mask):
            raise ManifestError(f"{asset_id}.{component_id}: no foreground found ({method})")
        warning_margin = int(component.get("boundaryWarningPixels", defaults.get("boundaryWarningPixels", 3)))
        if warning_margin > 0:
            border = np.zeros_like(mask, dtype=bool)
            border[:warning_margin, :] = True
            border[-warning_margin:, :] = True
            border[:, :warning_margin] = True
            border[:, -warning_margin:] = True
            if np.any(mask & border):
                warnings.append(f"{component_id}: foreground touches its crop boundary")

        profile = str(component.get("profile", defaults.get("profile", "reference_layered")))
        holder = svg_element(
            groups[parent_id],
            "g",
            {
                "id": f"holder_{component_id}",
                "data-import-z": str(component.get("zIndex", 0)),
            },
        )
        raster_file = None
        if profile == "embedded_raster":
            component_group, region, raster_file = build_embedded_raster_component(
                holder,
                component_id,
                semantic_label,
                image,
                mask,
                plate,
                component,
                output_dir,
            )
        elif profile == "reference_layered":
            paint_prefix = sanitize_id(str(component.get("paintPrefix", component_id)))
            component_group, region = build_reference_layered_component(
                holder,
                defs,
                component_id,
                semantic_label,
                paint_prefix,
                image,
                mask,
                str(component.get("deformation", defaults.get("deformation", "rigid"))),
                int(component.get("quality", defaults.get("quality", 3))),
                warnings,
            )
        else:
            component_group, region = build_explicit_component(
                holder,
                defs,
                component_id,
                semantic_label,
                image,
                mask,
                component,
                warnings,
            )
        holder.set("transform", placement_transform(region, component.get("placement")))
        # The holder is visible structure, not a non-rendering guide. Its
        # child carries the semantic part label.
        component_group.set("data-segmentation", method)
        if raster_file:
            component_group.set("data-raster-source", raster_file)
            raster_components.append(
                {
                    "id": component_id,
                    "label": semantic_label,
                    "parent": parent_id,
                    "file": raster_file,
                    "placement": component.get("placement", {}),
                }
            )

    sort_import_z(top)

    svg_name = f"{asset_id}.svg"
    descriptor_name = f"{asset_id}.asset.json"
    svg_path = output_dir / svg_name
    descriptor_path = output_dir / descriptor_name
    ET.indent(ET.ElementTree(root), space="  ")
    ET.ElementTree(root).write(svg_path, encoding="utf-8", xml_declaration=True)
    descriptor = asset_runtime_descriptor(asset, svg_name, labels)
    if raster_components:
        descriptor["rasterComponents"] = raster_components
    descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n", encoding="utf-8")
    return BuiltAsset(asset_id, name, svg_path, descriptor_path, descriptor, warnings)


def write_catalog(output_dir: Path, built: list[BuiltAsset]) -> Path:
    catalog = {
        "format": "toonscape-asset-catalog",
        "version": 1,
        "assets": [
            {
                "id": item.asset_id,
                "name": item.name,
                "descriptor": item.descriptor_path.name,
                "artwork": item.svg_path.name,
                "partType": item.descriptor.get("partType", "generic"),
                "tags": item.descriptor.get("tags", []),
            }
            for item in built
        ],
    }
    path = output_dir / "catalog.json"
    path.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
    return path


def write_report(output_dir: Path, built: list[BuiltAsset], title: str) -> Path:
    cards: list[str] = []
    for item in built:
        warning_html = "".join(f"<li>{html.escape(value)}</li>" for value in item.warnings)
        if not warning_html:
            warning_html = "<li>None</li>"
        cards.append(
            f"""
            <article>
              <h2>{html.escape(item.name)}</h2>
              <div class="preview"><img src="{html.escape(item.svg_path.name)}" alt=""></div>
              <dl>
                <dt>ID</dt><dd><code>{html.escape(item.asset_id)}</code></dd>
                <dt>Type</dt><dd>{html.escape(str(item.descriptor.get('partType', 'generic')))}</dd>
                <dt>SVG</dt><dd><a href="{html.escape(item.svg_path.name)}">{html.escape(item.svg_path.name)}</a></dd>
                <dt>Descriptor</dt><dd><a href="{html.escape(item.descriptor_path.name)}">{html.escape(item.descriptor_path.name)}</a></dd>
              </dl>
              <h3>Warnings</h3><ul>{warning_html}</ul>
            </article>
            """
        )
    document = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{html.escape(title)}</title>
<style>
body{{font-family:system-ui,sans-serif;margin:2rem;background:#eee;color:#222}}
main{{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:1rem}}
article{{background:white;border-radius:12px;padding:1rem;box-shadow:0 2px 8px #0002}}
.preview{{aspect-ratio:1;background:repeating-conic-gradient(#eee 0 25%,#fff 0 50%) 0/24px 24px;border:1px solid #bbb}}
.preview img{{width:100%;height:100%;object-fit:contain}}dt{{font-weight:700;float:left;clear:left;margin-right:.5rem}}
dd{{margin-bottom:.35rem}}code{{font-size:.9em}}h1{{margin-top:0}}
</style></head><body><h1>{html.escape(title)}</h1><main>{''.join(cards)}</main></body></html>"""
    path = output_dir / "report.html"
    path.write_text(document, encoding="utf-8")
    return path


def render_previews(built: list[BuiltAsset]) -> list[str]:
    warnings: list[str] = []
    inkscape = shutil.which("inkscape")
    if not inkscape:
        return ["Inkscape executable not found; PNG previews were not rendered"]
    for item in built:
        target = item.svg_path.with_suffix(".preview.png")
        process = subprocess.run(
            [
                inkscape,
                str(item.svg_path),
                "--export-type=png",
                f"--export-filename={target}",
                "--export-width=512",
                "--export-height=512",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if process.returncode:
            warnings.append(f"failed to render {item.svg_path.name}: {process.stderr.strip()}")
    return warnings


def expand_canonical_assembly(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand canonical parts and independently editable instances into one asset."""
    canonical_items = require_list(manifest.get("canonicalParts", []), "canonicalParts")
    assembly = require_mapping(manifest.get("assembly", {}), "assembly")
    if not canonical_items or not assembly:
        return require_list(manifest.get("assets", []), "assets")
    canonical: dict[str, dict[str, Any]] = {}
    for raw in canonical_items:
        item = require_mapping(raw, "canonicalParts[]")
        part_id = sanitize_id(str(item.get("id", "")))
        if not part_id or part_id in canonical:
            raise ManifestError(f"invalid or duplicate canonical part id {part_id!r}")
        canonical[part_id] = item

    asset_id = sanitize_id(str(assembly.get("id", "assembled_puppet")))
    groups = [
        {
            "id": "canonical_parts",
            "label": "library=canonical_parts",
            "layer": True,
            "hidden": True,
            "zIndex": -100,
        },
        {
            "id": "rig_guides",
            "label": "guides=rig",
            "layer": True,
            "hidden": True,
            "zIndex": -90,
        },
        {
            "id": "assembled_puppet",
            "label": "assembly=puppet",
            "layer": True,
            "zIndex": 0,
        },
    ]
    groups.extend(require_list(assembly.get("groups", []), "assembly.groups"))
    components: list[dict[str, Any]] = []
    # Canonical artwork is kept in a hidden grid for later extraction.
    for index, (part_id, item) in enumerate(canonical.items()):
        row, column = divmod(index, 5)
        component = dict(item)
        component.update(
            {
                "id": f"source_{part_id}",
                "parent": "canonical_parts",
                "label": f"source={part_id}",
                "placement": {
                    "center": [(column + 0.5) / 5.0, (row + 0.5) / 5.0],
                    "size": [0.17, 0.17],
                    "fit": "contain",
                },
            }
        )
        components.append(component)

    instances = require_list(assembly.get("instances", []), "assembly.instances")
    for raw in instances:
        instance = require_mapping(raw, "assembly.instances[]")
        source_id = sanitize_id(str(instance.get("source", "")))
        if source_id not in canonical:
            raise ManifestError(f"assembly instance references unknown source {source_id!r}")
        instance_id = sanitize_id(str(instance.get("id", "")))
        if not instance_id:
            raise ManifestError("assembly instance id is required")
        component = dict(canonical[source_id])
        component.update(instance)
        component.pop("source", None)
        component.update(
            {
                "id": instance_id,
                "parent": str(instance.get("parent", "assembled_puppet")),
                "label": str(instance.get("label", f"part={instance_id}")),
            }
        )
        components.append(component)

    return [
        {
            "id": asset_id,
            "name": assembly.get("name", asset_id),
            "rig": assembly.get("rig", "toonscape-humanoid-v1-draft"),
            "partType": "puppet",
            "tags": assembly.get("tags", []),
            "groups": groups,
            "components": components,
            "parameters": assembly.get("parameters", {}),
            "canonicalParts": canonical_items,
            "instances": instances,
            "notes": assembly.get("notes", ""),
        }
    ]


def build_manifest(manifest_path: Path, output_dir: Path, render_png: bool) -> list[BuiltAsset]:
    manifest = require_mapping(json.loads(manifest_path.read_text(encoding="utf-8")), "manifest")
    assets = expand_canonical_assembly(manifest)
    if not assets:
        raise ManifestError("manifest contains no assets")
    images, layout, plate = source_config(manifest, manifest_path.parent)
    defaults = require_mapping(manifest.get("defaults", {}), "defaults")
    output_dir.mkdir(parents=True, exist_ok=True)
    built = [
        build_asset(require_mapping(asset, "assets[]"), images, layout, plate, defaults, output_dir)
        for asset in assets
    ]
    write_catalog(output_dir, built)
    write_report(output_dir, built, f"ToonScape asset import: {manifest_path.stem}")
    if render_png:
        extra = render_previews(built)
        if extra and built:
            built[0].warnings.extend(extra)
            write_report(output_dir, built, f"ToonScape asset import: {manifest_path.stem}")
    return built


def implicit_manifest_for_image(image_path: Path) -> dict[str, Any]:
    asset_id = sanitize_id(image_path.stem)
    return {
        "format": "toonscape-asset-plate-source",
        "version": 1,
        "plate": {"source": image_path.name},
        "defaults": {
            "profile": "embedded_raster",
            "componentPolicy": "single_group",
            "quality": 3,
            "deformation": "rigid",
        },
        "assets": [
            {
                "id": asset_id,
                "name": image_path.stem.replace("_", " ").replace("-", " ").title(),
                "partType": "generic",
                "components": [
                    {
                        "id": "art",
                        "label": "part=art",
                        "profile": "embedded_raster",
                        "paintPrefix": "primary",
                    }
                ],
                "parameters": {
                    "primaryColor": {
                        "type": "color",
                        "label": "Primary Color",
                        "default": "#808080",
                        "targetPatterns": [
                            {"label": "paint=primary_base", "operation": "replace"},
                            {"label": "paint=primary_shadow_*", "operation": "shade", "amount": -0.35},
                            {"label": "paint=primary_highlight_*", "operation": "shade", "amount": 0.3},
                        ],
                    }
                },
            }
        ],
    }


def build_image(
    image_path: Path,
    output: Path | None,
    render_png: bool,
    paint: dict[str, Any] | None = None,
) -> list[BuiltAsset]:
    manifest = implicit_manifest_for_image(image_path)
    if paint is not None:
        asset = manifest["assets"][0]
        asset.pop("parameters", None)
        asset["components"][0].update(profile="explicit", paint=paint)
    if output is None:
        output_dir = image_path.parent
        requested_svg = image_path.with_suffix(".svg")
    elif output.suffix.lower() == ".svg":
        output_dir = output.parent
        requested_svg = output
    else:
        output_dir = output
        requested_svg = output_dir / f"{sanitize_id(image_path.stem)}.svg"
    output_dir.mkdir(parents=True, exist_ok=True)
    # Use a temporary source-manifest-shaped document without writing it.
    manifest["plate"]["source"] = image_path.name
    images = {"reference": Image.open(image_path).convert("RGBA")}
    built = [
        build_asset(manifest["assets"][0], images, {}, manifest["plate"], manifest["defaults"], output_dir)
    ]
    generated_svg = built[0].svg_path
    if generated_svg.resolve() != requested_svg.resolve():
        generated_svg.replace(requested_svg)
        built[0].svg_path = requested_svg
        built[0].descriptor["artwork"] = requested_svg.name
        built[0].descriptor_path.write_text(json.dumps(built[0].descriptor, indent=2) + "\n", encoding="utf-8")
    write_catalog(output_dir, built)
    write_report(output_dir, built, f"ToonScape asset import: {image_path.name}")
    if render_png:
        render_previews(built)
    return built


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="image_to_svg.py assets",
        description="Create semantic Inkscape SVG library assets from an image or source manifest."
    )
    result.add_argument("input", type=Path, help="source image or .json asset manifest")
    result.add_argument(
        "-o",
        "--output",
        type=Path,
        help="manifest output directory, or image output SVG/directory",
    )
    result.add_argument(
        "--render-previews",
        action="store_true",
        help="also ask Inkscape CLI to render 512px PNG previews when available",
    )
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    input_path = args.input.resolve()
    if not input_path.exists():
        raise ManifestError(f"input not found: {args.input}")
    if input_path.suffix.lower() == ".json":
        output_dir = (args.output or Path(f"{input_path.stem}-dist")).resolve()
        if output_dir.suffix:
            raise ManifestError("manifest output must be a directory")
        built = build_manifest(input_path, output_dir, args.render_previews)
    else:
        output = args.output.resolve() if args.output else None
        built = build_image(input_path, output, args.render_previews)
        output_dir = built[0].svg_path.parent
    print(f"Input: {input_path}")
    print(f"Assets: {len(built)}")
    for item in built:
        print(f"  {item.asset_id}: {item.svg_path.name}, {item.descriptor_path.name}")
        for warning in item.warnings:
            print(f"    WARNING: {warning}")
    print(f"Catalog: {(output_dir / 'catalog.json').resolve()}")
    print(f"Report: {(output_dir / 'report.html').resolve()}")
    return 0



# Mesh-gradient import and rig assembly (image-to-mesh-svg 0.5.0).
@dataclass
class Component:
    mask: np.ndarray
    area: int
    bbox: tuple[int, int, int, int]  # x0, y0, x1, y1; x1/y1 exclusive
    center: tuple[float, float]


def mesh_parse_hex_color(value: str) -> np.ndarray:
    match = re.fullmatch(r"#?([0-9a-fA-F]{6})", value.strip())
    if not match:
        raise argparse.ArgumentTypeError("colors must use #RRGGBB notation")
    raw = match.group(1)
    return np.array([int(raw[i : i + 2], 16) for i in (0, 2, 4)], dtype=float)


def mesh_foreground_mask(rgb: np.ndarray, background: np.ndarray, threshold: float) -> np.ndarray:
    # Euclidean RGB distance is intentionally predictable for generated chroma
    # plates.  A small binary opening removes isolated compression/noise pixels;
    # closing reconnects antialiased edges.
    distance = np.linalg.norm(rgb.astype(float) - background[None, None, :], axis=2)
    mask = distance >= threshold
    mask = ndimage.binary_opening(mask, structure=np.ones((3, 3), dtype=bool))
    mask = ndimage.binary_closing(mask, structure=np.ones((3, 3), dtype=bool))
    mask = ndimage.binary_fill_holes(mask)
    return mask


def alpha_foreground_mask(alpha: np.ndarray, cutoff: float) -> np.ndarray:
    """Return component support without destroying wisps or internal holes.

    Alpha plates often contain a nearly invisible full-frame residue.  The
    cutoff excludes that residue, while min-area filtering later removes any
    remaining isolated specks.  Deliberately avoid opening and hole filling:
    both operations damage smoke, mist, hair, and other translucent artwork.
    """
    return alpha >= cutoff


def find_components(mask: np.ndarray, min_area: int) -> list[Component]:
    labels, count = ndimage.label(mask)
    objects = ndimage.find_objects(labels)
    components: list[Component] = []
    for label_id in range(1, count + 1):
        region = objects[label_id - 1]
        if region is None:
            continue
        local = labels[region] == label_id
        area = int(local.sum())
        if area < min_area:
            continue
        full = np.zeros_like(mask, dtype=bool)
        full[region] = local
        ys, xs = np.nonzero(full)
        x0, x1 = int(xs.min()), int(xs.max()) + 1
        y0, y1 = int(ys.min()), int(ys.max()) + 1
        components.append(
            Component(
                mask=full,
                area=area,
                bbox=(x0, y0, x1, y1),
                center=(float(xs.mean()), float(ys.mean())),
            )
        )
    # Reading order matches a conventional parts sheet.
    components.sort(key=lambda c: (c.center[1], c.center[0]))
    return components


def mesh_rdp(points: np.ndarray, epsilon: float) -> np.ndarray:
    """Ramer-Douglas-Peucker simplification for an open polyline."""
    if len(points) <= 2:
        return points
    start, end = points[0], points[-1]
    segment = end - start
    length = float(np.linalg.norm(segment))
    if length == 0:
        distances = np.linalg.norm(points - start, axis=1)
    else:
        offsets = points - start
        # Scalar 2-D cross product; spelling it out avoids NumPy's deprecated
        # treatment of 2-vector inputs to np.cross.
        distances = np.abs(segment[0] * offsets[:, 1] - segment[1] * offsets[:, 0]) / length
    index = int(np.argmax(distances))
    maximum = float(distances[index])
    if maximum > epsilon:
        left = mesh_rdp(points[: index + 1], epsilon)
        right = mesh_rdp(points[index:], epsilon)
        return np.vstack([left[:-1], right])
    return np.vstack([start, end])


def component_contour(component: Component, simplify: float) -> np.ndarray:
    x0, y0, x1, y1 = component.bbox
    pad = 2
    local = np.pad(component.mask[y0:y1, x0:x1].astype(float), pad)
    generator = contourpy.contour_generator(z=local)
    contours = generator.lines(0.5)
    if not contours:
        raise RuntimeError("could not trace a component contour")
    contour = max(contours, key=len).copy()
    contour[:, 0] += x0 - pad
    contour[:, 1] += y0 - pad
    if np.linalg.norm(contour[0] - contour[-1]) > 1e-6:
        contour = np.vstack([contour, contour[0]])
    # Simplify as an open ring and explicitly close it afterward.
    simplified = mesh_rdp(contour, simplify)
    if np.linalg.norm(simplified[0] - simplified[-1]) > 1e-6:
        simplified = np.vstack([simplified, simplified[0]])
    return simplified


def svg_path(points: np.ndarray) -> str:
    chunks = [f"M {points[0, 0]:.3f},{points[0, 1]:.3f}"]
    chunks.extend(f"L {p[0]:.3f},{p[1]:.3f}" for p in points[1:-1])
    chunks.append("Z")
    return " ".join(chunks)


def smoothed_source(rgb: np.ndarray, mask: np.ndarray, sigma: float) -> np.ndarray:
    weights = ndimage.gaussian_filter(mask.astype(float), sigma=sigma)
    result = np.empty_like(rgb, dtype=float)
    for channel in range(3):
        numerator = ndimage.gaussian_filter(rgb[:, :, channel].astype(float) * mask, sigma=sigma)
        result[:, :, channel] = numerator / np.maximum(weights, 1e-6)
    return np.clip(result, 0, 255)


def smoothed_rgba_source(
    rgb: np.ndarray,
    alpha: np.ndarray,
    component: Component,
    sigma: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Blur RGBA in premultiplied-alpha space.

    RGB values in fully transparent pixels are undefined.  Premultiplication
    prevents those values from producing colored or dark fringes.  Limiting
    the support to a dilation of this component keeps neighboring parts on a
    source plate from bleeding into one another.
    """
    radius = max(1, int(math.ceil(3 * sigma)))
    support = ndimage.binary_dilation(component.mask, iterations=radius)
    component_alpha = np.where(support, alpha, 0.0)
    smooth_alpha = ndimage.gaussian_filter(component_alpha, sigma=sigma)
    smooth_rgb = np.empty_like(rgb, dtype=float)
    for channel in range(3):
        premultiplied = rgb[:, :, channel].astype(float) * component_alpha
        numerator = ndimage.gaussian_filter(premultiplied, sigma=sigma)
        smooth_rgb[:, :, channel] = numerator / np.maximum(smooth_alpha, 1e-8)
    return np.clip(smooth_rgb, 0, 255), np.clip(smooth_alpha, 0, 1)


def mesh_node_samples(
    rgb: np.ndarray,
    alpha: np.ndarray,
    component: Component,
    rows: int,
    cols: int,
    blur: float,
    alpha_mode: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray | None]:
    x0, y0, x1, y1 = component.bbox
    xs = np.linspace(x0, x1 - 1, cols + 1)
    ys = np.linspace(y0, y1 - 1, rows + 1)
    if alpha_mode:
        smooth, smooth_alpha = smoothed_rgba_source(rgb, alpha, component, blur)
        # Image generators and cutout tools sometimes leave saturated RGB in
        # nearly transparent edge pixels.  Preserve their opacity, but borrow
        # color from the nearest reliably visible sample so those hidden RGB
        # values cannot become colored mesh fringes.
        reliable_color = smooth_alpha >= 0.15
        if not np.any(reliable_color):
            reliable_color = component.mask
        _, color_indices = ndimage.distance_transform_edt(
            ~reliable_color, return_indices=True
        )
    else:
        smooth = smoothed_source(rgb, component.mask, blur)
        smooth_alpha = None
        color_indices = None
    # Chroma mode snaps exterior samples inward to prevent background leakage.
    # Alpha mode borrows only RGB for invisible nodes; opacity remains sampled
    # at the actual node so soft edges and internal transparent areas survive.
    _, indices = ndimage.distance_transform_edt(~component.mask, return_indices=True)
    colors = np.empty((rows + 1, cols + 1, 3), dtype=np.uint8)
    opacities = np.empty((rows + 1, cols + 1), dtype=float) if alpha_mode else None
    for iy, y in enumerate(ys):
        for ix, x in enumerate(xs):
            px = int(round(x))
            py = int(round(y))
            sample_x, sample_y = px, py
            if alpha_mode:
                assert smooth_alpha is not None and opacities is not None
                opacities[iy, ix] = float(smooth_alpha[py, px])
                if smooth_alpha[py, px] < 0.15:
                    assert color_indices is not None
                    sample_y = int(color_indices[0, py, px])
                    sample_x = int(color_indices[1, py, px])
            elif not component.mask[py, px]:
                sample_y = int(indices[0, py, px])
                sample_x = int(indices[1, py, px])
            colors[iy, ix] = np.rint(smooth[sample_y, sample_x]).astype(np.uint8)
    return xs, ys, colors, opacities


def color_hex(color: np.ndarray) -> str:
    return "#" + "".join(f"{int(v):02x}" for v in color)


def straight_cubic(dx: float, dy: float) -> str:
    return f"c {dx / 3:.6g},{dy / 3:.6g} {2 * dx / 3:.6g},{2 * dy / 3:.6g} {dx:.6g},{dy:.6g}"


def add_stop(
    parent: ET.Element,
    path: str,
    color: np.ndarray | None,
    opacity: float | None,
    stop_id: str,
) -> None:
    attrs = {"path": path, "id": stop_id}
    if color is not None:
        stop_opacity = 1.0 if opacity is None else min(1.0, max(0.0, float(opacity)))
        attrs["style"] = (
            f"stop-color:{color_hex(color)};stop-opacity:{stop_opacity:.6g}"
        )
    ET.SubElement(parent, f"{{{SVG_NS}}}stop", attrs)


def add_mesh(
    defs: ET.Element,
    mesh_id: str,
    xs: np.ndarray,
    ys: np.ndarray,
    colors: np.ndarray,
    opacities: np.ndarray | None,
    smoothing: str,
) -> None:
    rows = len(ys) - 1
    cols = len(xs) - 1
    mesh = ET.SubElement(
        defs,
        f"{{{SVG_NS}}}meshgradient",
        {
            "id": mesh_id,
            "gradientUnits": "userSpaceOnUse",
            "x": f"{xs[0]:.6g}",
            "y": f"{ys[0]:.6g}",
            "type": smoothing,
            f"{{{INKSCAPE_NS}}}collect": "always",
        },
    )
    stop_number = 0
    for row in range(rows):
        meshrow = ET.SubElement(mesh, f"{{{SVG_NS}}}meshrow", {"id": f"{mesh_id}_row_{row}"})
        for col in range(cols):
            patch = ET.SubElement(
                meshrow,
                f"{{{SVG_NS}}}meshpatch",
                {"id": f"{mesh_id}_patch_{row}_{col}"},
            )
            width = float(xs[col + 1] - xs[col])
            height = float(ys[row + 1] - ys[row])
            if row == 0:
                stop_number += 1
                add_stop(
                    patch,
                    straight_cubic(width, 0),
                    colors[row, col] if col == 0 else None,
                    opacities[row, col] if opacities is not None and col == 0 else None,
                    f"{mesh_id}_stop_{stop_number}",
                )
                stop_number += 1
                add_stop(
                    patch,
                    straight_cubic(0, height),
                    colors[row, col + 1],
                    opacities[row, col + 1] if opacities is not None else None,
                    f"{mesh_id}_stop_{stop_number}",
                )
                stop_number += 1
                add_stop(
                    patch,
                    straight_cubic(-width, 0),
                    colors[row + 1, col + 1],
                    opacities[row + 1, col + 1] if opacities is not None else None,
                    f"{mesh_id}_stop_{stop_number}",
                )
                if col == 0:
                    stop_number += 1
                    add_stop(
                        patch,
                        straight_cubic(0, -height),
                        colors[row + 1, col],
                        opacities[row + 1, col] if opacities is not None else None,
                        f"{mesh_id}_stop_{stop_number}",
                    )
            else:
                stop_number += 1
                add_stop(
                    patch,
                    straight_cubic(0, height),
                    None,
                    None,
                    f"{mesh_id}_stop_{stop_number}",
                )
                stop_number += 1
                add_stop(
                    patch,
                    straight_cubic(-width, 0),
                    colors[row + 1, col + 1],
                    opacities[row + 1, col + 1] if opacities is not None else None,
                    f"{mesh_id}_stop_{stop_number}",
                )
                if col == 0:
                    stop_number += 1
                    add_stop(
                        patch,
                        straight_cubic(0, -height),
                        colors[row + 1, col],
                        opacities[row + 1, col] if opacities is not None else None,
                        f"{mesh_id}_stop_{stop_number}",
                    )


def embedded_png(image: Image.Image) -> str:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def safe_name(value: str, fallback: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", value.strip()).strip("_")
    return cleaned or fallback


def load_manifest(path: Path | None) -> dict | None:
    if path is None:
        return None
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if data.get("format") != "image-to-mesh-rig-v2":
        raise RuntimeError("manifest format must be image-to-mesh-rig-v2")
    if not data.get("sources"):
        raise RuntimeError("manifest must define at least one source")
    return data


def match_manifest_sources(
    components: list[Component], manifest: dict, width: int, height: int
) -> list[tuple[Component, dict]]:
    """Match named sources by nearest normalized center, not sheet order."""
    unused = set(range(len(components)))
    matched: list[tuple[Component, dict]] = []
    for source in manifest["sources"]:
        expected = source.get("center")
        if not isinstance(expected, list) or len(expected) != 2:
            raise RuntimeError(f"source {source.get('name', '?')} needs center: [x, y]")
        ex, ey = float(expected[0]) * width, float(expected[1]) * height
        if not unused:
            raise RuntimeError("manifest defines more sources than detected components")
        index = min(
            unused,
            key=lambda i: (components[i].center[0] - ex) ** 2
            + (components[i].center[1] - ey) ** 2,
        )
        component = components[index]
        distance = math.hypot(component.center[0] - ex, component.center[1] - ey)
        tolerance = float(source.get("match_tolerance", 0.12)) * math.hypot(width, height)
        if distance > tolerance:
            raise RuntimeError(
                f"source {source.get('name', '?')} has no component near its expected center "
                f"(distance {distance:.1f}px, tolerance {tolerance:.1f}px)"
            )
        unused.remove(index)
        matched.append((component, source))
    if unused and not manifest.get("allow_unmatched_components", False):
        raise RuntimeError(
            f"found {len(unused)} unmatched component(s); update the manifest or set "
            "allow_unmatched_components"
        )
    return matched


def instance_matrix(component: Component, source: dict, instance: dict) -> np.ndarray:
    x0, y0, x1, y1 = component.bbox
    pivot_norm = source.get("pivot", [0.5, 0.5])
    pivot_x = x0 + float(pivot_norm[0]) * (x1 - x0)
    pivot_y = y0 + float(pivot_norm[1]) * (y1 - y0)
    position = instance["position"]
    scale = instance.get("scale", [1.0, 1.0])
    if isinstance(scale, (int, float)):
        scale = [scale, scale]
    sx, sy = float(scale[0]), float(scale[1])
    if instance.get("mirror", False):
        sx = -sx
    angle = float(instance.get("rotation", 0.0))
    tx, ty = float(position[0]), float(position[1])
    radians = math.radians(angle)
    cosine, sine = math.cos(radians), math.sin(radians)
    translate_to_origin = np.array([[1, 0, -pivot_x], [0, 1, -pivot_y], [0, 0, 1]])
    scale_matrix = np.array([[sx, 0, 0], [0, sy, 0], [0, 0, 1]])
    rotation_matrix = np.array(
        [[cosine, -sine, 0], [sine, cosine, 0], [0, 0, 1]]
    )
    translate_to_target = np.array([[1, 0, tx], [0, 1, ty], [0, 0, 1]])
    return translate_to_target @ rotation_matrix @ scale_matrix @ translate_to_origin


def svg_matrix(matrix: np.ndarray) -> str:
    # SVG matrix(a b c d e f) maps x'=a*x+c*y+e, y'=b*x+d*y+f.
    return (
        f"matrix({matrix[0, 0]:.8g},{matrix[1, 0]:.8g},"
        f"{matrix[0, 1]:.8g},{matrix[1, 1]:.8g},"
        f"{matrix[0, 2]:.8g},{matrix[1, 2]:.8g})"
    )


def transformed_bbox(component: Component, matrix: np.ndarray) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = component.bbox
    corners = np.array(
        [[x0, y0, 1], [x1, y0, 1], [x1, y1, 1], [x0, y1, 1]], dtype=float
    ).T
    result = matrix @ corners
    return (
        float(result[0].min()),
        float(result[1].min()),
        float(result[0].max()),
        float(result[1].max()),
    )


def union_bboxes(boxes: list[tuple[float, float, float, float]]) -> tuple[float, float, float, float]:
    if not boxes:
        raise RuntimeError("cannot calculate a rig pivot for an empty group")
    return (
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    )


def set_inkscape_pivot(
    element: ET.Element, pivot: tuple[float, float], bbox: tuple[float, float, float, float]
) -> None:
    center_x = (bbox[0] + bbox[2]) / 2
    center_y = (bbox[1] + bbox[3]) / 2
    element.set(f"{{{INKSCAPE_NS}}}transform-center-x", f"{pivot[0] - center_x:.6g}")
    # Inkscape records vertical transform-center offsets in Cartesian (up-positive) coordinates.
    element.set(f"{{{INKSCAPE_NS}}}transform-center-y", f"{center_y - pivot[1]:.6g}")


def add_embedded_reference(
    root: ET.Element, image: Image.Image, width: int, height: int, label: str = "Reference (hidden)"
) -> None:
    layer = ET.SubElement(
        root,
        f"{{{SVG_NS}}}g",
        {
            "id": safe_name(label.lower(), "reference"),
            "style": "display:none",
            f"{{{INKSCAPE_NS}}}groupmode": "layer",
            f"{{{INKSCAPE_NS}}}label": label,
        },
    )
    ET.SubElement(
        layer,
        f"{{{SVG_NS}}}image",
        {
            "id": "reference_bitmap",
            "x": "0",
            "y": "0",
            "width": str(width),
            "height": str(height),
            "preserveAspectRatio": "xMidYMid meet",
            f"{{{XLINK_NS}}}href": embedded_png(image),
        },
    )


def build_svg(args: argparse.Namespace) -> tuple[ET.ElementTree, list[Component]]:
    opened = Image.open(args.input)
    had_alpha = "A" in opened.getbands()
    source = opened.convert("RGBA")
    rgba = np.asarray(source)
    rgb = rgba[:, :, :3]
    alpha = rgba[:, :, 3].astype(float) / 255.0
    height, width = rgb.shape[:2]
    manifest = load_manifest(args.manifest)
    segmentation = args.segmentation
    if segmentation == "auto":
        segmentation = "alpha" if had_alpha and np.any(alpha < 1.0) else "chroma"
    alpha_mode = segmentation == "alpha"
    if alpha_mode:
        mask = alpha_foreground_mask(alpha, args.alpha_cutoff)
    else:
        mask = mesh_foreground_mask(rgb, args.background, args.threshold)
    components = find_components(mask, args.min_area)
    if not components:
        raise RuntimeError("no foreground components found; adjust --background or --threshold")
    if args.expected_components and len(components) != args.expected_components:
        raise RuntimeError(
            f"found {len(components)} components, expected {args.expected_components}; "
            "adjust --threshold/--min-area"
        )
    if manifest:
        matched = match_manifest_sources(components, manifest, width, height)
        named_components = [
            (component, safe_name(source_spec["name"], f"part_{i + 1:02d}"), source_spec)
            for i, (component, source_spec) in enumerate(matched)
        ]
        output_width = int(manifest.get("canvas", {}).get("width", width))
        output_height = int(manifest.get("canvas", {}).get("height", height))
    else:
        names = [safe_name(n, f"part_{i + 1:02d}") for i, n in enumerate(args.names)]
        while len(names) < len(components):
            names.append(f"part_{len(names) + 1:02d}")
        named_components = [
            (component, name, {}) for component, name in zip(components, names)
        ]
        output_width, output_height = width, height

    root = ET.Element(
        f"{{{SVG_NS}}}svg",
        {
            "width": str(output_width),
            "height": str(output_height),
            "viewBox": f"0 0 {output_width} {output_height}",
            "version": "1.1",
        },
    )
    ET.SubElement(
        root,
        f"{{{SVG_NS}}}sodipodi:namedview" if False else f"{{{SVG_NS}}}metadata",
    ).text = "Generated by image_to_mesh_svg.py; SVG 2 mesh gradients are intended for Inkscape."
    defs = ET.SubElement(root, f"{{{SVG_NS}}}defs")
    vector_layer = ET.SubElement(
        root,
        f"{{{SVG_NS}}}g",
        {
            "id": "parts_library",
            "style": "display:none" if manifest else "",
            f"{{{INKSCAPE_NS}}}groupmode": "layer",
            f"{{{INKSCAPE_NS}}}label": "Parts Library" if manifest else "Mesh parts",
        },
    )
    component_by_name: dict[str, tuple[Component, dict]] = {}
    for index, (component, name, source_spec) in enumerate(named_components, start=1):
        contour = component_contour(component, args.simplify)
        xs, ys, colors, opacities = mesh_node_samples(
            rgb, alpha, component, args.rows, args.cols, args.blur, alpha_mode
        )
        mesh_id = f"mesh_{name}"
        add_mesh(defs, mesh_id, xs, ys, colors, opacities, args.smoothing)
        ET.SubElement(
            vector_layer,
            f"{{{SVG_NS}}}path",
            {
                "id": name,
                f"{{{INKSCAPE_NS}}}label": name,
                "d": svg_path(contour),
                "style": f"fill:url(#{mesh_id});fill-opacity:1;stroke:none",
            },
        )
        component_by_name[name] = (component, source_spec)

    if manifest and manifest.get("instances"):
        assembly = ET.SubElement(
            root,
            f"{{{SVG_NS}}}g",
            {
                "id": safe_name(manifest.get("rig", "assembled_puppet"), "assembled_puppet"),
                f"{{{INKSCAPE_NS}}}groupmode": "layer",
                f"{{{INKSCAPE_NS}}}label": manifest.get("label", "Assembled Puppet"),
            },
        )
        stack_names = manifest.get("stacks", ["body"])
        stack_groups: dict[str, ET.Element] = {}
        for stack_name in stack_names:
            stack_groups[stack_name] = ET.SubElement(
                assembly,
                f"{{{SVG_NS}}}g",
                {
                    "id": f"stack_{safe_name(stack_name, 'body')}",
                    f"{{{INKSCAPE_NS}}}label": stack_name,
                },
            )

        group_specs = {safe_name(g["id"], g["id"]): g for g in manifest.get("groups", [])}
        group_elements: dict[str, ET.Element] = {}
        group_children: dict[str, list[str]] = {name: [] for name in group_specs}
        group_direct_boxes: dict[str, list[tuple[float, float, float, float]]] = {
            name: [] for name in group_specs
        }
        visiting: set[str] = set()

        def create_rig_group(name: str) -> ET.Element:
            if name in group_elements:
                return group_elements[name]
            if name in visiting:
                raise RuntimeError(f"cycle in rig group parents involving {name}")
            if name not in group_specs:
                raise RuntimeError(f"unknown rig group {name}")
            visiting.add(name)
            spec = group_specs[name]
            parent_name = spec.get("parent")
            if parent_name:
                parent_name = safe_name(parent_name, parent_name)
                parent = create_rig_group(parent_name)
                group_children[parent_name].append(name)
            else:
                stack_name = spec.get("stack", "body")
                if stack_name not in stack_groups:
                    raise RuntimeError(f"rig group {name} uses unknown stack {stack_name}")
                parent = stack_groups[stack_name]
            element = ET.SubElement(
                parent,
                f"{{{SVG_NS}}}g",
                {"id": name, f"{{{INKSCAPE_NS}}}label": spec.get("label", name)},
            )
            group_elements[name] = element
            visiting.remove(name)
            return element

        for group_name in group_specs:
            create_rig_group(group_name)

        guide_points: list[tuple[str, float, float]] = []
        corrections: list[str] = []
        instance_boxes: dict[str, tuple[float, float, float, float]] = {}
        for instance in manifest["instances"]:
            source_name = safe_name(instance["source"], instance["source"])
            if source_name not in component_by_name:
                raise RuntimeError(f"instance {instance.get('id', '?')} uses unknown source {source_name}")
            component, source_spec = component_by_name[source_name]
            instance_id = safe_name(instance["id"], source_name)
            parent_name = instance.get("parent")
            if parent_name:
                parent_name = safe_name(parent_name, parent_name)
                if parent_name not in group_elements:
                    raise RuntimeError(f"instance {instance_id} uses unknown parent {parent_name}")
                parent = group_elements[parent_name]
            else:
                stack_name = instance.get("stack", "body")
                if stack_name not in stack_groups:
                    raise RuntimeError(f"instance {instance_id} uses unknown stack {stack_name}")
                parent = stack_groups[stack_name]
            matrix = instance_matrix(component, source_spec, instance)
            bbox = transformed_bbox(component, matrix)
            group = ET.SubElement(
                parent,
                f"{{{SVG_NS}}}g",
                {
                    "id": instance_id,
                    f"{{{INKSCAPE_NS}}}label": instance_id,
                    "transform": svg_matrix(matrix),
                },
            )
            ET.SubElement(
                group,
                f"{{{SVG_NS}}}use",
                {
                    "id": f"{instance_id}_art",
                    f"{{{XLINK_NS}}}href": f"#{source_name}",
                    "href": f"#{source_name}",
                },
            )
            pivot = (float(instance["position"][0]), float(instance["position"][1]))
            set_inkscape_pivot(group, pivot, bbox)
            instance_boxes[instance_id] = bbox
            if parent_name:
                group_direct_boxes[parent_name].append(bbox)
            guide_points.append((instance_id, pivot[0], pivot[1]))
            scale = instance.get("scale", [1.0, 1.0])
            if isinstance(scale, (int, float)):
                scale = [scale, scale]
            if max(abs(float(scale[0]) - 1), abs(float(scale[1]) - 1)) >= 0.15:
                corrections.append(
                    f"{instance_id}: scale {float(scale[0]):.3g} x {float(scale[1]):.3g}"
                )

        calculated_group_boxes: dict[str, tuple[float, float, float, float]] = {}

        def calculate_group_bbox(name: str) -> tuple[float, float, float, float]:
            if name in calculated_group_boxes:
                return calculated_group_boxes[name]
            boxes = list(group_direct_boxes[name])
            boxes.extend(calculate_group_bbox(child) for child in group_children[name])
            bbox = union_bboxes(boxes)
            calculated_group_boxes[name] = bbox
            return bbox

        for group_name, spec in group_specs.items():
            pivot_data = spec.get("pivot")
            if not isinstance(pivot_data, list) or len(pivot_data) != 2:
                raise RuntimeError(f"rig group {group_name} needs pivot: [x, y]")
            pivot = (float(pivot_data[0]), float(pivot_data[1]))
            set_inkscape_pivot(group_elements[group_name], pivot, calculate_group_bbox(group_name))
            guide_points.append((group_name, pivot[0], pivot[1]))

        guides = ET.SubElement(
            root,
            f"{{{SVG_NS}}}g",
            {
                "id": "rig_guides",
                "style": "display:none",
                f"{{{INKSCAPE_NS}}}groupmode": "layer",
                f"{{{INKSCAPE_NS}}}label": "Rig Guides (hidden)",
            },
        )
        for name, x, y in guide_points:
            ET.SubElement(
                guides,
                f"{{{SVG_NS}}}circle",
                {
                    "id": f"pivot_{name}",
                    f"{{{INKSCAPE_NS}}}label": f"pivot={name}",
                    "cx": f"{x:.6g}",
                    "cy": f"{y:.6g}",
                    "r": "5",
                    "style": "fill:#ff00ff;fill-opacity:0.8;stroke:#ffffff;stroke-width:1",
                },
            )
        if corrections:
            root.find(f"{{{SVG_NS}}}metadata").text += " Large scale corrections: " + "; ".join(corrections)

    if args.reference:
        reference_image = Image.open(args.reference).convert("RGBA")
        add_embedded_reference(root, reference_image, output_width, output_height)
    elif args.embed_reference:
        add_embedded_reference(root, source, output_width, output_height, "Source Plate (hidden)")
    return ET.ElementTree(root), components


def mesh_parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="image_to_svg.py mesh",
        description="Approximate isolated chroma-key or RGBA artwork with editable Inkscape mesh-gradient shapes."
    )
    result.add_argument("input", type=Path, help="source PNG/JPEG parts sheet")
    result.add_argument("-o", "--output", type=Path, required=True, help="destination SVG")
    result.add_argument("--background", type=mesh_parse_hex_color, default=mesh_parse_hex_color("#0000ff"))
    result.add_argument("--threshold", type=float, default=55.0, help="RGB distance from chroma background")
    result.add_argument(
        "--segmentation",
        choices=("chroma", "alpha", "auto"),
        default="chroma",
        help="component detection mode; auto uses alpha when the input contains transparency",
    )
    result.add_argument(
        "--alpha-cutoff",
        type=float,
        default=0.04,
        help="minimum normalized alpha (0..1) used to detect components in alpha mode",
    )
    result.add_argument("--min-area", type=int, default=1500, help="discard smaller connected components")
    result.add_argument("--expected-components", type=int, default=0, help="fail unless exactly N parts are found")
    result.add_argument("--rows", type=int, default=6, help="mesh patch rows per part")
    result.add_argument("--cols", type=int, default=6, help="mesh patch columns per part")
    result.add_argument("--blur", type=float, default=4.0, help="color sampling blur radius in pixels")
    result.add_argument("--simplify", type=float, default=2.0, help="silhouette simplification tolerance in pixels")
    result.add_argument("--smoothing", choices=("coons", "bicubic"), default="bicubic")
    result.add_argument(
        "--names",
        default="",
        help="comma-separated part names in sheet reading order (top-to-bottom, left-to-right)",
    )
    result.add_argument("--embed-reference", action="store_true", help="include source bitmap on a hidden layer")
    result.add_argument(
        "--manifest", type=Path, help="JSON rig manifest; names, matches, mirrors, transforms, and assembly"
    )
    result.add_argument(
        "--reference", type=Path, help="assembled reference image embedded on a hidden layer"
    )
    return result


def mesh_main(argv: list[str] | None = None) -> int:
    args = mesh_parser().parse_args(argv)
    if args.rows < 1 or args.cols < 1:
        raise SystemExit("--rows and --cols must be at least 1")
    if not 0 <= args.alpha_cutoff <= 1:
        raise SystemExit("--alpha-cutoff must be between 0 and 1")
    args.names = [name for name in args.names.split(",") if name.strip()]
    try:
        tree, components = build_svg(args)
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    ET.indent(tree, space="  ")
    tree.write(args.output, encoding="utf-8", xml_declaration=True)
    print(f"Input: {args.input.resolve()}")
    print(f"Segmentation: {args.segmentation}")
    print(f"Components: {len(components)}")
    print(f"Mesh per component: {args.rows} rows x {args.cols} columns")
    print(f"Output: {args.output.resolve()}")
    return 0



# Connected-component vector tracing (image-to-layered-svg 0.1.0).
@dataclass
class layered_Component:
    mask: np.ndarray
    area: int
    bbox: tuple[int, int, int, int]
    center: tuple[float, float]


@dataclass(frozen=True)
class layered_QualityProfile:
    shadow_layers: int
    highlight_layers: int
    simplify_fraction: float
    minimum_region_fraction: float
    illumination_sigma_fraction: float
    overlay_blur_fraction: float
    retain_detail: bool


layered_PROFILES = {
    1: layered_QualityProfile(1, 1, 0.0100, 0.0120, 0.055, 0.028, False),
    2: layered_QualityProfile(1, 1, 0.0065, 0.0070, 0.045, 0.024, False),
    3: layered_QualityProfile(2, 2, 0.0040, 0.0035, 0.036, 0.020, False),
    4: layered_QualityProfile(2, 2, 0.0025, 0.0018, 0.029, 0.016, True),
    5: layered_QualityProfile(3, 3, 0.0015, 0.0008, 0.023, 0.013, True),
}


def layered_parse_hex_color(value: str) -> np.ndarray:
    match = re.fullmatch(r"#?([0-9a-fA-F]{6})", value.strip())
    if not match:
        raise argparse.ArgumentTypeError("colors must use #RRGGBB notation")
    raw = match.group(1)
    return np.array([int(raw[i : i + 2], 16) for i in (0, 2, 4)], dtype=float)


def layered_srgb_luminance(rgb: np.ndarray) -> np.ndarray:
    values = np.clip(rgb.astype(float) / 255.0, 0, 1)
    linear = np.where(values <= 0.04045, values / 12.92, ((values + 0.055) / 1.055) ** 2.4)
    return 0.2126 * linear[..., 0] + 0.7152 * linear[..., 1] + 0.0722 * linear[..., 2]


def layered_infer_background(rgb: np.ndarray) -> np.ndarray:
    height, width = rgb.shape[:2]
    band = max(1, int(round(min(height, width) * 0.025)))
    samples = np.concatenate([
        rgb[:band].reshape(-1, 3), rgb[-band:].reshape(-1, 3),
        rgb[:, :band].reshape(-1, 3), rgb[:, -band:].reshape(-1, 3),
    ])
    return np.median(samples, axis=0)


def foreground_from_color(rgb: np.ndarray, background: np.ndarray) -> np.ndarray:
    distance = np.linalg.norm(rgb.astype(float) - background[None, None, :], axis=2)
    border = np.concatenate([distance[0], distance[-1], distance[:, 0], distance[:, -1]])
    noise = float(np.percentile(border, 95))
    threshold = max(5.0, noise * 1.6)
    mask = distance >= threshold
    mask = ndimage.binary_opening(mask, structure=np.ones((3, 3), dtype=bool))
    mask = ndimage.binary_closing(mask, structure=np.ones((3, 3), dtype=bool))
    return ndimage.binary_fill_holes(mask)


def layered_foreground_mask(rgba: np.ndarray, background: np.ndarray | None) -> tuple[np.ndarray, bool]:
    alpha = rgba[:, :, 3].astype(float) / 255.0
    alpha_varies = float(alpha.max() - alpha.min()) > 1e-3 and np.any(alpha < 0.98)
    if alpha_varies:
        # Generated cutouts commonly contain a one-code-value alpha residue
        # across nominally empty pixels.  This is an artwork/puppet importer,
        # rather than the separate smoke-mesh importer, so discard that residue
        # while retaining ordinary antialiased edges.
        cutoff = 0.02
        return alpha >= cutoff, True
    rgb = rgba[:, :, :3]
    bg = layered_infer_background(rgb) if background is None else background
    return foreground_from_color(rgb, bg), False


def layered_find_components(mask: np.ndarray, min_area: int) -> list[layered_Component]:
    labels, count = ndimage.label(mask)
    regions = ndimage.find_objects(labels)
    result: list[layered_Component] = []
    for label_id in range(1, count + 1):
        region = regions[label_id - 1]
        if region is None:
            continue
        local = labels[region] == label_id
        area = int(local.sum())
        if area < min_area:
            continue
        full = np.zeros_like(mask, dtype=bool)
        full[region] = local
        ys, xs = np.nonzero(full)
        result.append(layered_Component(
            mask=full,
            area=area,
            bbox=(int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1),
            center=(float(xs.mean()), float(ys.mean())),
        ))
    result.sort(key=lambda item: (item.center[1], item.center[0]))
    return result


def layered_rdp(points: np.ndarray, epsilon: float) -> np.ndarray:
    if len(points) <= 2:
        return points
    start, end = points[0], points[-1]
    segment = end - start
    length = float(np.linalg.norm(segment))
    if length <= 1e-12:
        distances = np.linalg.norm(points - start, axis=1)
    else:
        offset = points - start
        distances = np.abs(segment[0] * offset[:, 1] - segment[1] * offset[:, 0]) / length
    index = int(np.argmax(distances))
    if float(distances[index]) > epsilon:
        left = layered_rdp(points[: index + 1], epsilon)
        right = layered_rdp(points[index:], epsilon)
        return np.vstack([left[:-1], right])
    return np.vstack([start, end])


def layered_contours_for_mask(mask: np.ndarray, simplify: float, minimum_area: int) -> list[np.ndarray]:
    labels, count = ndimage.label(mask)
    output: list[np.ndarray] = []
    for label_id in range(1, count + 1):
        region = labels == label_id
        if int(region.sum()) < minimum_area:
            continue
        ys, xs = np.nonzero(region)
        x0, x1 = int(xs.min()), int(xs.max()) + 1
        y0, y1 = int(ys.min()), int(ys.max()) + 1
        pad = 2
        local = np.pad(region[y0:y1, x0:x1].astype(float), pad)
        lines = contourpy.contour_generator(z=local).lines(0.5)
        if not lines:
            continue
        contour = max(lines, key=len).copy()
        contour[:, 0] += x0 - pad
        contour[:, 1] += y0 - pad
        if np.linalg.norm(contour[0] - contour[-1]) > 1e-6:
            contour = np.vstack([contour, contour[0]])
        contour = layered_rdp(contour, simplify)
        if len(contour) >= 4:
            if np.linalg.norm(contour[0] - contour[-1]) > 1e-6:
                contour = np.vstack([contour, contour[0]])
            output.append(contour)
    return output


def layered_path_data(contours: list[np.ndarray]) -> str:
    chunks: list[str] = []
    for points in contours:
        chunks.append(f"M {points[0, 0]:.3f},{points[0, 1]:.3f}")
        chunks.extend(f"L {point[0]:.3f},{point[1]:.3f}" for point in points[1:-1])
        chunks.append("Z")
    return " ".join(chunks)


def layered_robust_base_color(rgb: np.ndarray, luminance: np.ndarray, component: layered_Component) -> np.ndarray:
    values = luminance[component.mask]
    lower, upper = np.percentile(values, [35, 65])
    midtone = component.mask & (luminance >= lower) & (luminance <= upper)
    pixels = rgb[midtone]
    if len(pixels) < 10:
        pixels = rgb[component.mask]
    return np.median(pixels, axis=0)


def layered_weighted_smooth(values: np.ndarray, weights: np.ndarray, sigma: float) -> np.ndarray:
    numerator = ndimage.gaussian_filter(values * weights, sigma=sigma)
    denominator = ndimage.gaussian_filter(weights, sigma=sigma)
    return numerator / np.maximum(denominator, 1e-8)


def layered_layer_thresholds(values: np.ndarray, count: int, side: str) -> list[float]:
    if count <= 0 or not values.size:
        return []
    # Nested regions: broad first, concentrated/deep last.
    if side == "shadow":
        quantiles = np.linspace(42, 10, count)
    else:
        quantiles = np.linspace(58, 90, count)
    return [float(np.percentile(values, q)) for q in quantiles]


def layered_rgb_hex(color: np.ndarray) -> str:
    values = np.clip(np.rint(color), 0, 255).astype(int)
    return "#" + "".join(f"{value:02x}" for value in values)


def layered_svg_element(parent: ET.Element, name: str, attributes: dict[str, str]) -> ET.Element:
    return ET.SubElement(parent, f"{{{SVG_NS}}}{name}", attributes)


def layered_add_blur_filter(defs: ET.Element, filter_id: str, sigma: float) -> None:
    element = layered_svg_element(defs, "filter", {
        "id": filter_id, "x": "-0.3", "y": "-0.3", "width": "1.6", "height": "1.6",
        "color-interpolation-filters": "sRGB",
    })
    layered_svg_element(element, "feGaussianBlur", {"stdDeviation": f"{sigma:.3f}"})


def add_lighting_path(
    parent: ET.Element,
    name: str,
    contours: list[np.ndarray],
    fill: str,
    opacity: float,
    filter_id: str | None,
) -> None:
    if not contours or opacity <= 0.005:
        return
    attrs = {
        "id": name,
        f"{{{INKSCAPE_NS}}}label": name,
        "d": layered_path_data(contours),
        "fill": fill,
        "fill-rule": "nonzero",
        "stroke": "none",
        "opacity": f"{opacity:.4f}",
    }
    if filter_id:
        attrs["filter"] = f"url(#{filter_id})"
    layered_svg_element(parent, "path", attrs)


def component_name(index: int, names: list[str] | None) -> str:
    if names and index < len(names):
        return names[index]
    return f"component_{index + 1}"


def layered_build_svg(
    image: Image.Image,
    components: list[layered_Component],
    names: list[str] | None,
    mode: str,
    quality: int,
    embed_reference: bool,
    source_bytes: bytes,
) -> ET.ElementTree:
    rgba = np.asarray(image.convert("RGBA"))
    rgb = rgba[:, :, :3].astype(float)
    alpha = rgba[:, :, 3].astype(float) / 255.0
    luminance = layered_srgb_luminance(rgb)
    width, height = image.size
    profile = layered_PROFILES[quality]

    root = ET.Element(f"{{{SVG_NS}}}svg", {
        "width": str(width), "height": str(height), "viewBox": f"0 0 {width} {height}",
        "version": "1.1",
    })
    defs = layered_svg_element(root, "defs", {})
    artwork = layered_svg_element(root, "g", {
        "id": "layered_artwork",
        f"{{{INKSCAPE_NS}}}groupmode": "layer",
        f"{{{INKSCAPE_NS}}}label": "Layered Artwork",
    })

    if embed_reference:
        reference = layered_svg_element(root, "g", {
            "id": "source_reference",
            f"{{{INKSCAPE_NS}}}groupmode": "layer",
            f"{{{INKSCAPE_NS}}}label": "Source Reference (hidden)",
            "style": "display:none",
        })
        encoded = base64.b64encode(source_bytes).decode("ascii")
        layered_svg_element(reference, "image", {
            "x": "0", "y": "0", "width": str(width), "height": str(height),
            f"{{{XLINK_NS}}}href": f"data:image/png;base64,{encoded}",
        })

    for index, component in enumerate(components):
        name = component_name(index, names)
        x0, y0, x1, y1 = component.bbox
        scale = max(1.0, math.hypot(x1 - x0, y1 - y0))
        simplify = max(0.35, scale * profile.simplify_fraction)
        minimum_region = max(4, int(component.area * profile.minimum_region_fraction))
        illumination_sigma = max(1.2, scale * profile.illumination_sigma_fraction)
        overlay_blur = max(0.6, scale * profile.overlay_blur_fraction)

        weights = component.mask.astype(float) * np.maximum(alpha, 0.05)
        smooth_luminance = layered_weighted_smooth(luminance, weights, illumination_sigma)
        base_color = layered_robust_base_color(rgb, luminance, component)
        base_luminance = float(layered_srgb_luminance(base_color[None, None, :])[0, 0])
        deviations = smooth_luminance - base_luminance
        component_values = deviations[component.mask]

        silhouette_contours = layered_contours_for_mask(component.mask, simplify, max(4, component.area // 4))
        if not silhouette_contours:
            continue

        group = layered_svg_element(artwork, "g", {
            "id": name,
            f"{{{INKSCAPE_NS}}}label": name,
            "data-layered-mode": mode,
            "data-layered-quality": str(quality),
        })

        lighting_parent = group
        clip_id: str | None = None
        if mode == "rigid":
            clip_id = f"clip_{name}"
            clip = layered_svg_element(defs, "clipPath", {"id": clip_id, "clipPathUnits": "userSpaceOnUse"})
            layered_svg_element(clip, "path", {"d": layered_path_data(silhouette_contours)})

        base_opacity = float(np.median(alpha[component.mask])) if np.any(alpha[component.mask] < 0.999) else 1.0
        layered_svg_element(group, "path", {
            "id": f"{name}_base",
            f"{{{INKSCAPE_NS}}}label": f"{name}_base",
            "d": layered_path_data(silhouette_contours),
            "fill": layered_rgb_hex(base_color), "stroke": "none",
            "opacity": f"{base_opacity:.4f}",
        })

        if mode == "rigid":
            lighting_parent = layered_svg_element(group, "g", {
                "id": f"{name}_lighting",
                f"{{{INKSCAPE_NS}}}label": f"{name}_lighting",
                "clip-path": f"url(#{clip_id})",
            })

        # In deformable mode, keep blurred regions away from the silhouette edge
        # so their filters do not visibly spill beyond the base shape.
        safe_mask = component.mask
        if mode == "deformable":
            erosion = max(1, int(math.ceil(overlay_blur * 1.15)))
            candidate = ndimage.binary_erosion(component.mask, iterations=erosion)
            if candidate.sum() >= max(20, component.area * 0.15):
                safe_mask = candidate

        shadow_thresholds = layered_layer_thresholds(component_values, profile.shadow_layers, "shadow")
        highlight_thresholds = layered_layer_thresholds(component_values, profile.highlight_layers, "highlight")

        for layer_index, threshold in enumerate(shadow_thresholds, 1):
            region = safe_mask & (deviations <= threshold) & (deviations < -0.004)
            region = ndimage.binary_opening(region, iterations=1)
            contours = layered_contours_for_mask(region, simplify * 1.25, minimum_region)
            if not contours:
                continue
            mean_delta = abs(float(np.median(deviations[region])))
            opacity = min(0.72, max(0.08, mean_delta / max(base_luminance, 0.08) * 0.72))
            filter_id = f"blur_{name}_shadow_{layer_index}"
            layered_add_blur_filter(defs, filter_id, overlay_blur * (1.15 - 0.12 * (layer_index - 1)))
            add_lighting_path(lighting_parent, f"{name}_shadow_{layer_index}", contours, "#000000", opacity, filter_id)

        for layer_index, threshold in enumerate(highlight_thresholds, 1):
            region = safe_mask & (deviations >= threshold) & (deviations > 0.004)
            region = ndimage.binary_opening(region, iterations=1)
            contours = layered_contours_for_mask(region, simplify * 1.25, minimum_region)
            if not contours:
                continue
            mean_delta = abs(float(np.median(deviations[region])))
            opacity = min(0.78, max(0.08, mean_delta / max(1.0 - base_luminance, 0.08) * 0.82))
            filter_id = f"blur_{name}_highlight_{layer_index}"
            layered_add_blur_filter(defs, filter_id, overlay_blur * (1.15 - 0.12 * (layer_index - 1)))
            add_lighting_path(lighting_parent, f"{name}_highlight_{layer_index}", contours, "#ffffff", opacity, filter_id)

        if profile.retain_detail:
            fine_sigma = max(0.8, illumination_sigma * 0.23)
            fine = layered_weighted_smooth(luminance, weights, fine_sigma) - smooth_luminance
            fine_values = np.abs(fine[component.mask])
            cutoff = float(np.percentile(fine_values, 94 if quality == 4 else 90))
            detail_blur = max(0.35, overlay_blur * 0.28)
            for kind, comparison, fill in (
                ("dark_detail", fine <= -cutoff, "#000000"),
                ("light_detail", fine >= cutoff, "#ffffff"),
            ):
                region = safe_mask & comparison
                contours = layered_contours_for_mask(region, max(0.25, simplify * 0.55), max(3, minimum_region // 3))
                if not contours:
                    continue
                filter_id = f"blur_{name}_{kind}"
                layered_add_blur_filter(defs, filter_id, detail_blur)
                add_lighting_path(lighting_parent, f"{name}_{kind}", contours, fill, 0.22, filter_id)

    return ET.ElementTree(root)


def layered_parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="image_to_svg.py layered",
        description="Approximate isolated artwork with editable layered SVG shading."
    )
    result.add_argument("input", type=Path, help="source PNG or other Pillow-readable image")
    result.add_argument("-o", "--output", type=Path, required=True, help="output SVG")
    result.add_argument("--mode", choices=("rigid", "deformable"), default="deformable")
    result.add_argument("--quality", type=int, choices=range(1, 6), default=3, metavar="1..5")
    result.add_argument("--names", help="comma-separated component names in reading order")
    result.add_argument("--expected-components", type=int)
    result.add_argument("--min-area", type=int, default=25)
    result.add_argument("--background", type=layered_parse_hex_color, help="override inferred background color")
    result.add_argument("--embed-reference", action="store_true")
    return result


def layered_main(argv: list[str] | None = None) -> int:
    args = layered_parser().parse_args(argv)
    source_bytes = args.input.read_bytes()
    image = Image.open(io.BytesIO(source_bytes)).convert("RGBA")
    rgba = np.asarray(image)
    mask, used_alpha = layered_foreground_mask(rgba, args.background)
    components = layered_find_components(mask, args.min_area)
    if not components:
        raise SystemExit("ERROR: no foreground components found")
    if args.expected_components is not None and len(components) != args.expected_components:
        raise SystemExit(
            f"ERROR: found {len(components)} components, expected {args.expected_components}; "
            "check the source plate or adjust --min-area/--background"
        )
    names = [item.strip() for item in args.names.split(",")] if args.names else None
    if names and len(names) != len(components):
        raise SystemExit(f"ERROR: supplied {len(names)} names for {len(components)} components")
    tree = layered_build_svg(image, components, names, args.mode, args.quality, args.embed_reference, source_bytes)
    ET.indent(tree, space="  ")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    tree.write(args.output, encoding="utf-8", xml_declaration=True)
    print(f"Input: {args.input.resolve()}")
    print(f"Components: {len(components)} ({'alpha' if used_alpha else 'background'} segmentation)")
    print(f"Mode: {args.mode}; quality: {args.quality}")
    print(f"Output: {args.output.resolve()}")
    return 0


def gradient_main(mode: str, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog=f"image_to_svg.py {mode}",
        description=f"Trace the image silhouette and fill it with an editable {mode} gradient.",
    )
    parser.add_argument("input", type=Path, help="source image")
    parser.add_argument("-o", "--output", type=Path, required=True, help="output SVG or asset directory")
    parser.add_argument("--paint", type=Path, required=True, help="JSON paint definition with stops and geometry")
    parser.add_argument("--render-previews", action="store_true")
    args = parser.parse_args(argv)
    paint = require_mapping(json.loads(args.paint.read_text(encoding="utf-8")), "paint")
    if paint.get("type", mode) != mode:
        raise ManifestError(f"paint.type must match the {mode} command")
    assets = build_image(
        args.input.resolve(), args.output.resolve(), args.render_previews, {**paint, "type": mode},
    )
    for asset in assets:
        print(f"Output: {asset.svg_path}")
        for warning in asset.warnings:
            print(f"WARNING: {warning}", file=sys.stderr)
    return 0


def cli(argv: list[str]) -> int:
    """Dispatch without changing the original mode-specific arguments."""
    parser = argparse.ArgumentParser(
        prog="image_to_svg.py",
        description="Import image artwork into SVG for Inkscape or ToonScape.",
        epilog=(
            "Use MODE --help for options. assets accepts gridded and registered-layer manifests "
            "with per-component bitmap, layered, solid, linear, or radial artwork."
        ),
    )
    parser.add_argument("mode", choices=("assets", "bitmap", "mesh", "layered", "linear", "radial"))
    if argv and argv[0] in ("assets", "bitmap"):
        return main(argv[1:])
    if argv and argv[0] == "mesh":
        return mesh_main(argv[1:])
    if argv and argv[0] == "layered":
        return layered_main(argv[1:])
    if argv and argv[0] in ("linear", "radial"):
        return gradient_main(argv[0], argv[1:])
    parser.parse_args(argv)
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(cli(sys.argv[1:]))
    except (OSError, ValueError, RuntimeError, TypeError, IndexError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)



