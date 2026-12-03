# Image to SVG 1.1

One Python command imports raster artwork into editable SVG for Inkscape and
prepares bitmap component bundles for ToonScape.

## Install

Use Python 3.10 or later. Run from the extracted package directory.

```sh
python3 -m pip install -r requirements.txt
python3 image_to_svg.py --help
```

Inkscape is optional for conversion and tests. Open mesh output in Inkscape
for rendering and editing. The optional `--render-previews` flag on asset,
bitmap and direct gradient imports uses the Inkscape executable on PATH.

## Examples

These commands use the included artwork. Each workflow gets its own output
directory so asset catalogs and standalone component files stay together.

```sh
# Bitmap with transparency. The SVG embeds the image.
python3 image_to_svg.py bitmap examples/alpha-shape.png -o output/bitmap/shape.svg

# Vector silhouette and separate lighting shapes.
python3 image_to_svg.py layered examples/alpha-shape.png -o output/layered/shape.svg \
  --mode deformable --quality 3 --expected-components 1

# Sample the image's color and transparency into an editable mesh.
python3 image_to_svg.py mesh examples/alpha-shape.png -o output/mesh/shape.svg \
  --segmentation alpha --min-area 25 --expected-components 1 --rows 3 --cols 4

# Trace a silhouette and apply a supplied linear or radial gradient.
python3 image_to_svg.py linear examples/alpha-shape.png -o output/linear/shape.svg \
  --paint examples/linear-paint.json
python3 image_to_svg.py radial examples/alpha-shape.png -o output/radial/shape.svg \
  --paint examples/radial-paint.json

# Mix bitmap and vector paint within one asset.
python3 image_to_svg.py assets examples/mixed.assets.json -o output/mixed

# Assemble the Captain from the detected-grid parts plate.
python3 image_to_svg.py assets \
  examples/captain/pirate-captain-canonical-parts.assets.json -o output/captain

# Assemble a mesh-gradient humanoid with nested groups and pivots.
python3 image_to_svg.py assets examples/humanoid/generic-inflatable-humanoid.json \
  -o output/humanoid
```

## Input and output

- `bitmap` imports a single image by default. `assets` accepts the same image
  input or a semantic manifest for sheets, hierarchy, placement and mirroring.
  Both use the asset importer and can read the same manifests. Asset bundles
  include SVG, descriptors, a catalog, an HTML report, and any extracted PNGs.
- `mesh` takes an image. Use
  `--segmentation alpha` for transparency, or use chroma segmentation with
  `--background` and `--threshold` for a solid background. Use
  `--expected-components` to catch segmentation surprises.
- `layered` traces connected components and approximates lighting with vector
  overlays. Use `--mode rigid` or `--mode deformable` and pick a quality from 1 to 5.
- `linear` and `radial` use the supplied paint JSON for colors and geometry.
  Coordinates are relative to the shape bounds. Stops use
  `[offset, color, optionalOpacity]`. To assign paints per part, use an asset
  manifest with `profile: "explicit"` and an inline `paint` object.

## Unified manifest

Use `assets` for all manifest-driven imports. A manifest starts with
`"format": "image-to-svg", "version": 1`. The version is the format revision.
It contains `plate`, optional `defaults`, and an `assets` array.

| Field | Meaning |
| --- | --- |
| `plate.source` | Source image path relative to the manifest |
| `plate.sources` | Optional map of registered images of the same dimensions |
| `plate.layout` | Optional fixed or detected grid |
| `asset.parts` | Named source parts, each with an `id` and optional `cell` or normalized `sourceBox: [x, y, width, height]`. Without a crop the whole image is used. |
| `part.profile` | `embedded_raster`, `reference_layered`, `explicit`, or `mesh`. Use `defaults.profile` to share a choice across parts. |
| `part.mesh` | Mesh options `rows`, `cols`, `blur`, `simplify`, and `smoothing`. May inherit from `defaults.mesh`. |
| `asset.groups` | Optional hierarchy. Use `id`, `parent`, `zIndex`, and a canvas-space `pivot: [x, y]` where needed. |
| `asset.instances` | Optional repeated or posed artwork. Each instance names its source using `part`. When omitted, parts are drawn directly. |
| `asset.canvas` | Optional `[width, height]` in SVG units. Defaults to 1000 × 1000. |
| `asset.reference` | Optional reference image path for a hidden SVG layer |

Put placement on a part or on an instance. Choose normalized `center` and
`size` for box fitting, or canvas-space `position` with `scale` and optional
`rotation` in degrees for posing. `position` places the part's normalized
`anchor` within its foreground bounds, defaulting to the center. Both styles
accept `mirrorX`. Use `parent` and `zIndex` for stacking and `pivot` for an
explicit rotation center in canvas coordinates. The humanoid example shows
stacking implemented with ordinary groups.

The earlier manifest formats need to be rewritten to use this schema. The
three bundled manifests illustrate mixed rendering, grid extraction, and an
articulated mesh rig.

## Tests

```sh
python3 -m unittest discover -v
```

The tests run the real CLI using the bundled inputs and use temporary output
directories. They check generated SVG and sidecars without requiring Inkscape.
