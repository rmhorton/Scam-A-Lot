# Image to SVG 1.0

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
  examples/captain/captain-trump-canonical-parts-v0.3.assets.json -o output/captain

# Assemble a mesh-gradient humanoid with nested groups and pivots.
python3 image_to_svg.py mesh examples/humanoid/exploded-parts.png \
  -o output/humanoid/assembled.svg --background '#ffffff' --threshold 10 \
  --min-area 10 --expected-components 8 --rows 8 --cols 8 \
  --manifest examples/humanoid/generic-inflatable-humanoid.json \
  --reference examples/humanoid/assembled-reference.png
```

## Input and output

- `bitmap` imports a single image by default. `assets` accepts the same image
  input or a semantic manifest for sheets, hierarchy, placement and mirroring.
  Both use the asset importer and can read the same manifests. Asset bundles
  include SVG, descriptors, a catalog, an HTML report, and any extracted PNGs.
- `mesh` takes an image and optionally a mesh rig manifest. Use
  `--segmentation alpha` for transparency, or use chroma segmentation with
  `--background` and `--threshold` for a solid background. Use
  `--expected-components` to catch segmentation surprises.
- `layered` traces connected components and approximates lighting with vector
  overlays. Use `--mode rigid` or `--mode deformable` and pick a quality from 1 to 5.
- `linear` and `radial` use the supplied paint JSON for colors and geometry.
  Coordinates are relative to the shape bounds. Stops use
  `[offset, color, optionalOpacity]`. To assign paints per part, use an asset
  manifest with `profile: "explicit"` and an inline `paint` object.

The mesh rig manifest and the semantic asset manifest use different schemas.
Existing files stay with their original workflow. Add `mesh`, `layered`, or
`assets` before the old command's arguments when moving from the three
standalone scripts to the unified command.

## Tests

```sh
python3 -m unittest discover -v
```

The tests run the real CLI using the bundled inputs and use temporary output
directories. They check generated SVG and sidecars without requiring Inkscape.
