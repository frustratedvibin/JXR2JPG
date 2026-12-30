# JXR2JPG - HDR JXR to SDR Batch Converter

Windows desktop utility that converts HDR JPEG XR (`.jxr`) screenshots - such as
those saved by the NVIDIA App - into SDR JPEG or PNG that looks the way the
original looks on an HDR display.

## Why

Screenshots taken with HDR enabled are stored as JPEG XR with an extended dynamic
range. Most viewers and image hosts cannot display those correctly: they look
washed out, or the neon signs and highlights clip into flat white. This tool
tone-maps them down to SDR using a colour-preserving curve that keeps saturated
colours intact.

## Download

Grab the latest `JXR2JPG.exe` from the Releases page. It is a single
self-contained executable - no installer, no Python required.

## Features

- **MaxRGB ratio-preserving tone map** - compresses by the largest channel rather
  than luminance, so saturated red/orange/magenta neon keeps its hue instead of
  clipping or shifting toward yellow.
- **Scene-aware white point** - estimates the image's peak light level (99.95th
  percentile of max(R,G,B), blended with the absolute peak) and anchors the white
  point there, so dark rooms stay dark and bright highlights stay bright.
- **Live before/after preview** - 720x405 maximum per view, scaling down together
  when the window is narrow. The "Before" view is the raw clipped SDR.
- **Three guardrailed adjustments** - Brightness, Shadow Detail and Highlight
  Recovery, each -50 to +50 with 0 matching the Windows HDR viewer default.
- **Batch processing** - threaded across CPU cores, with a stop that always lets
  the in-flight image finish before halting.
- **Optional source deletion** - removes each `.jxr` only after its replacement
  is confirmed written and non-empty.
- **Subfolder handling** - recurse, and optionally mirror the source tree into
  the output folder.

## Requirements (running from source)

- Windows 10/11
- Python 3.10 or newer

```
pip install -r requirements.txt
```

## Running from source

```
python jxr_converter.py
```

## Building a single-file executable

```
python -m pip install pyinstaller
python make_icon.py
python -m PyInstaller --noconfirm jxr_converter.spec
```

`make_icon.py` writes `assets/jxr2jpg.ico`, which the spec embeds as the exe icon
and the app loads for its window/taskbar icon. The result is `dist/JXR2JPG.exe`
with no console window. (`python -m PyInstaller` is used rather than a bare
`pyinstaller` command because the Scripts directory is not always on PATH.)

## Usage

1. **Select Entire Folder** or **Select Individual Files** to load `.jxr` files.
2. Choose an output folder, or tick *Save alongside original .JXR files*.
3. Pick JPEG or PNG, then adjust the sliders if you want - the preview updates
   live and the "After" pane shows the result.
4. **Start Batch Conversion**.

## Notes and limitations

- Decoding uses `imagecodecs.jpegxr_decode`; the conversion is HDR in, SDR out.
  There is no HDR-to-HDR path.
- The MaxCLL estimate is a heuristic, not a measurement - it reads the image's
  own pixel data rather than any embedded metadata.
- Pressing **Stop** finishes the image(s) currently converting, then stops. Any
  already-completed file has had its original removed if that option is on.
- Tested against screenshots from the NVIDIA App on Windows 11.

## License

MIT - see [LICENSE](LICENSE).