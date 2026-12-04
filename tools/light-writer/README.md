# Light Writer

Animate text with Message Swarm or Fireworks Text. Both effects use the same
preview, look selection, and MP4 export. Pixie Dust adds brief four-point
glints and brighter motes. The app runs locally with the bundled font and
libraries.

## Start

From this folder, run:

```sh
python3 -m http.server 8018 --bind 127.0.0.1
```

Open [Light Writer](http://localhost:8018/). Choose a scene, effect, and
look. The page previews on black when Background is set to Scene default.
Choose Green screen or Blue screen to preview that background, then click
Export MP4. The Super Intelligence preset exports on green by default.
MP4 output is silent, 1920 × 1080 at 30 fps with the bundled presets. The
page rebuilds the MP4 keyframe index for video editors before downloading
and shows a download link when the file is ready.

## Import into iMovie

Current exports include an accurate keyframe index. If a clip from an earlier
version flashes in iMovie, export it again or create a fresh editing copy from
the existing MP4.
Install FFmpeg once with `brew install ffmpeg` if you use Homebrew, then run
this command from the Light Writer folder:

```sh
python3 light_writer_for_imovie.py "/path/to/Light Writer clip.mp4"
```

Import the new `-imovie.mp4` file into iMovie. For a larger ProRes LT editing
file, add `--prores` before the input path. You can pass several input files
in a single command. The script writes copies next to the source clips and
preserves their resolution and frame rate.

## Scenes and looks

- **Super Intelligence** uses `data/messages.json` for both effects. The
  optional `fixed_line` keeps INTELLIGENCE centered below the changing
  adjectives. Each cue supplies `text`, its start time `at` in seconds,
  and either a `color_slot` or a literal `color`. For Swarm the first
  cue starts at zero, and later cues need `arrive_by` after `at` and before
  the next cue. Fireworks uses cue start times and its own ignition and
  fade settings.
- **Superpower Suicide** includes both original examples. Fireworks uses
  the unchanged v2.1 `data/superpower-title.json` file, including its
  absolute per-letter timing, multiline layout, overrides, and literal
  colors. Swarm uses `data/superpower-to-suicide.json`.
- **Classic** and **Pixie Dust** live in `looks/`. Each maps color slots
  to hex colors. `key_palettes.blue` overrides the palette for blue-screen
  output, including swapping the blue SUPERIOR cue for lime. Literal cue
  colors are used as written. Each effect draws its lights on transparency
  and then the app composites the background. Test very faint trails or
  halos in your editor, as they can soften after keying.

## Customize

- Edit `data/messages.json` to change the shared scene. In Fireworks mode,
  a cue can override `reveal_duration`, `hold_duration`, `decay_duration`,
  and `letter_interval` in its `fireworks` object. All values are seconds.
  Use an array of `letter_starts` in that object for custom offsets from
  the cue's start. Each position corresponds to a character, including
  spaces. Unspecified offsets use `letter_interval`.
- Edit `presets/super-intelligence.json` for the default motion, timing,
  dimensions, and export settings. Edit `presets/aerial-embers.json` for the
  v2.1 controls, including filled/outline letters, launch trails, ember
  gravity, turbulence, and fade. The shared scene uses that effect preset
  with shorter rockets to fit the quick adjective changes.
- Edit a look to change its palette, mote sizes, glow, and twinkle. Pixie
  Dust's `lights.sparkle` sets the fraction of each flash cycle and the size
  of the stamped star. Distances for the lights are fractions of the
  shorter canvas dimension. The original fireworks preset also has a few
  explicit pixel settings, identified by their `_px` suffix.
- `?effect=fireworks&look=pixie-dust&key=green` opens a preset preview.
  Add `&export=1&seconds=3` to render just the first three seconds.

Dependencies and font licensing notices are in `vendor/` and `fonts/`.
