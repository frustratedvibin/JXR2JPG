"""
HDR JXR -> SDR Batch Converter (v2.5)

Changes from v2.4
-----------------
1. Responsive before/after thumbnails: both previews now scale down together to
   fit the window instead of forcing a fixed 720x405 per view.
2. Stop handling: the conversion queue is now submitted in bounded batches so a
   Stop press lets the image(s) currently converting finish completely (including
   deleting their original .JXR when that option is ticked) and simply stops
   submitting new work. No queued-but-unstarted file is ever touched.
3. NVIDIA green (#76B900) applied to the header and action buttons; Stop stays red.
4. Output is verified (exists, non-empty) before a source .JXR is deleted.
5. Window/taskbar icon loaded from assets/jxr2jpg.ico, with an explicit Windows
   AppUserModelID so the taskbar uses the app icon rather than python.exe's.
"""

import os
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, ttk, messagebox

import numpy as np
import imagecodecs
from PIL import Image, ImageTk


# --------------------------------------------------------------------------
# Palette
# --------------------------------------------------------------------------
NVIDIA_GREEN = "#76B900"        # NVIDIA brand green (digital equivalent)
NVIDIA_GREEN_HOVER = "#5E9400"
NVIDIA_GREEN_DEEP = "#3A6B00"   # readable green for text on light backgrounds
NVIDIA_INK = "#000000"
STOP_RED = "#DC3545"
STOP_RED_HOVER = "#B02A37"
NEUTRAL_BTN = "#E2E8F0"
NEUTRAL_BTN_HOVER = "#CBD5E1"
BG_LIGHT = "#F0F0F0"

APP_USER_MODEL_ID = "frustratedvibin.JXR2JPG"


# --------------------------------------------------------------------------
# Packaged-resource helpers
# --------------------------------------------------------------------------
def _resource_path(rel: str) -> str:
    """
    Resolve a bundled data file both when running from source and when frozen by
    PyInstaller (which unpacks datas to a temporary _MEIPASS directory).
    """
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


def _set_windows_app_id() -> None:
    """
    Give the running process its own AppUserModelID.

    Windows decides which icon the taskbar shows from the process AppUserModelID.
    Without this, a script launched by python.exe is grouped under Python's own
    identity and the taskbar button keeps Tk's default feather. Must be called
    BEFORE the first window is created.
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass


# --------------------------------------------------------------------------
# Colour pipeline (unchanged from v2.4)
# --------------------------------------------------------------------------
def linear_to_srgb(linear: np.ndarray) -> np.ndarray:
    """Applies standard IEC 61966-2-1 sRGB transfer function to linear RGB [0, 1]."""
    linear = np.clip(linear, 0.0, 1.0)
    return np.where(
        linear <= 0.0031308,
        linear * 12.92,
        1.055 * np.power(linear, 1.0 / 2.4) - 0.055,
    )


def extract_normalized_rgb(img: np.ndarray) -> tuple[np.ndarray, bool]:
    """Extracts 3-channel RGB and returns (rgb_array, is_hdr_float_or_16bit)."""
    if img.ndim == 3 and img.shape[2] >= 3:
        rgb = img[..., :3]
    elif img.ndim == 2:
        rgb = np.stack([img] * 3, axis=-1)
    else:
        raise ValueError(f"Unsupported image shape: {img.shape}")

    if np.issubdtype(rgb.dtype, np.floating):
        return rgb.astype(np.float32), True
    elif rgb.dtype == np.uint16:
        return (rgb.astype(np.float32) / 65535.0), True
    elif rgb.dtype == np.uint8:
        return rgb, False
    else:
        return rgb.astype(np.float32), True


def analyze_hdr_scene(hdr_rgb: np.ndarray) -> dict[str, float]:
    """
    Measures the image's true MaxCLL (Maximum Content Light Level) across all RGB
    channels without altering the scene's intended dark/bright artistic mood.
    """
    x = np.maximum(hdr_rgb, 0.0)
    max_chan = np.max(x, axis=-1)

    flat_max = max_chan.ravel()
    if flat_max.size > 131072:
        step = max(1, flat_max.size // 131072)
        sample_max = flat_max[::step]
    else:
        sample_max = flat_max

    # 99.95th percentile of max(R,G,B) captures neon signs & specular highlights
    p9995 = float(np.percentile(sample_max, 99.95))
    abs_max = float(np.max(sample_max))

    # Blend 99.95th percentile with absolute peak so tiny neon lettering never clips
    effective_peak = max(0.7 * p9995 + 0.3 * abs_max, 1.25)
    estimated_max_cll_nits = p9995 * 80.0

    return {
        "peak_scrgb": effective_peak,
        "max_cll_nits": estimated_max_cll_nits,
    }


def raw_clipped_sdr(hdr_rgb: np.ndarray) -> np.ndarray:
    """Renders untonemapped SDR (hard clipped at 1.0 = 80 nits) for the 'Before' view."""
    srgb = linear_to_srgb(np.clip(hdr_rgb, 0.0, 1.0))
    return (np.clip(srgb, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)


def windows_sdr_tonemap_hdr(
    hdr_rgb: np.ndarray,
    brightness_val: float = 0.0,
    shadow_val: float = 0.0,
    highlight_val: float = 0.0,
    stats: dict[str, float] | None = None,
) -> np.ndarray:
    """
    Replicates the Windows 'HDR + WCG Image Viewer' SDR tonemapper using MaxRGB
    ratio-preserving compression so saturated neon signs (Red/Orange/Magenta)
    retain full color and crisp detail without blowing out or washing out dark rooms.
    """
    x = np.maximum(hdr_rgb, 0.0)
    if stats is None:
        stats = analyze_hdr_scene(x)

    # Normalize sliders from [-50 .. +50] to [-1.0 .. +1.0]
    b_norm = float(np.clip(brightness_val / 50.0, -1.0, 1.0))
    s_norm = float(np.clip(shadow_val / 50.0, -1.0, 1.0))
    h_norm = float(np.clip(highlight_val / 50.0, -1.0, 1.0))

    # 1. Windows SDR Reference White Normalization (~180 nits paper white at 0 default)
    exposure = 0.45 * (2.0 ** (b_norm * 0.95))
    x_exp = x * exposure

    # 2. Highlight Compression Parameter (Highlight Recovery slider)
    compression_k = 1.0 * (1.85 ** h_norm)
    x_work = x_exp * compression_k

    # Guardrailed White Point anchored to the image's real MaxCLL peak
    wp = max(stats["peak_scrgb"] * exposure * compression_k, 1.15)
    wp2 = wp * wp

    # 3. MaxRGB Ratio-Preserving Extended Reinhard Tone Map
    max_rgb = np.max(x_work, axis=-1, keepdims=True)
    mapped_max = (max_rgb * (1.0 + (max_rgb / wp2))) / (1.0 + max_rgb)
    scale_ratio = np.where(max_rgb > 1e-6, mapped_max / max_rgb, 1.0)
    rgb_hue_locked = x_work * scale_ratio

    # 4. Subtle 15% Per-Channel Roll-Off for Natural White-Hot Specular Cores
    rgb_per_channel = (x_work * (1.0 + (x_work / wp2))) / (1.0 + x_work)
    linear_mapped = np.clip(0.85 * rgb_hue_locked + 0.15 * rgb_per_channel, 0.0, 1.0)

    # Convert linear tone-mapped RGB to sRGB [0.0 .. 1.0]
    u = linear_to_srgb(linear_mapped)

    # 5. Guardrailed Shadow Detail Adjustment (Untouched at 0 default)
    if abs(s_norm) > 1e-3:
        c_sh = s_norm * 0.75
        u_max = np.max(u, axis=-1, keepdims=True)
        u_max_shifted = u_max + c_sh * u_max * ((1.0 - u_max) ** 2)
        sh_ratio = np.where(u_max > 1e-5, u_max_shifted / u_max, 1.0)
        u = np.clip(u * sh_ratio, 0.0, 1.0)

    return (u * 255.0 + 0.5).astype(np.uint8)


def downsample_float_rgb(rgb: np.ndarray, target_w: int, target_h: int) -> np.ndarray:
    """High-quality C-accelerated bilinear downsampling for float32 RGB arrays."""
    h, w = rgb.shape[:2]
    scale = min(target_w / max(w, 1), target_h / max(h, 1))
    new_w = max(1, int(w * scale))
    new_h = max(1, int(h * scale))

    channels = []
    for c in range(3):
        pil_f = Image.fromarray(rgb[..., c].astype(np.float32), mode="F")
        pil_resized = pil_f.resize((new_w, new_h), Image.Resampling.BILINEAR)
        channels.append(np.asarray(pil_resized, dtype=np.float32))
    return np.stack(channels, axis=-1)


# --------------------------------------------------------------------------
# Worker
# --------------------------------------------------------------------------
def process_single_file(
    input_path: Path,
    output_path: Path,
    fmt: str,
    jpg_quality: int,
    brightness_val: float,
    shadow_val: float,
    highlight_val: float,
    delete_original: bool,
) -> tuple[bool, str]:
    """Worker function to decode, tone-map, and save a single JXR file."""
    try:
        raw_bytes = input_path.read_bytes()
        img = imagecodecs.jpegxr_decode(raw_bytes)
        rgb, is_hdr = extract_normalized_rgb(img)

        if is_hdr:
            stats = analyze_hdr_scene(rgb)
            out_u8 = windows_sdr_tonemap_hdr(
                rgb, brightness_val, shadow_val, highlight_val, stats
            )
        else:
            out_u8 = rgb

        output_path.parent.mkdir(parents=True, exist_ok=True)
        pil_img = Image.fromarray(out_u8, mode="RGB")

        if fmt == "JPEG":
            pil_img.save(output_path, "JPEG", quality=jpg_quality, subsampling=0, optimize=True)
        else:
            pil_img.save(output_path, "PNG", compress_level=6)

        # Never delete a source unless the replacement is actually on disk and non-empty.
        if delete_original:
            if not output_path.is_file() or output_path.stat().st_size == 0:
                return False, (
                    f"{input_path.name}: output missing or empty - original NOT deleted"
                )
            input_path.unlink()

        return True, f"{input_path.name} -> {output_path.name}"
    except Exception as exc:
        return False, f"{input_path.name} ({exc})"


class JXRConverterV25:
    THUMB_W = 720
    THUMB_H = 405
    THUMB_MIN_W = 240

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("HDR JXR to SDR Batch Converter v2.5 (MaxRGB Tonemap)")
        self.root.geometry("1520x950")
        self.root.minsize(1200, 760)
        self.root.configure(bg=BG_LIGHT)
        self._apply_window_icon()

        self.files: list[Path] = []
        self.source_root: Path | None = None
        self.output_dir: Path | None = None

        # Stop is an Event so the worker thread can read it safely.
        self.stop_event = threading.Event()

        # Preview state
        self.preview_idx: int = 0
        self.preview_rgb_proxy: np.ndarray | None = None
        self.preview_stats: dict[str, float] | None = None
        self.preview_is_hdr: bool = True
        self.preview_load_token: int = 0
        self.before_photo: ImageTk.PhotoImage | None = None
        self.after_photo: ImageTk.PhotoImage | None = None

        # Cached 720x405 render targets so a resize is a cheap PIL resize, not a re-tonemap.
        self._before_u8: np.ndarray | None = None
        self._after_u8: np.ndarray | None = None

        # Responsive thumbnail geometry
        self._thumb_size: tuple[int, int] = (self.THUMB_W, self.THUMB_H)
        self._resize_job: str | None = None
        self._last_container_w: int = -1

        # Settings variables
        self.recursive_var = tk.BooleanVar(value=True)
        self.same_dir_var = tk.BooleanVar(value=False)
        self.preserve_tree_var = tk.BooleanVar(value=True)
        self.delete_orig_var = tk.BooleanVar(value=False)
        self.format_var = tk.StringVar(value="JPEG")
        self.quality_var = tk.IntVar(value=95)

        # Guardrailed adjustment sliders (-50 to +50, 0 = Windows SDR Tonemap Default)
        self.brightness_var = tk.DoubleVar(value=0.0)
        self.shadow_var = tk.DoubleVar(value=0.0)
        self.highlight_var = tk.DoubleVar(value=0.0)

        self.log_visible = True

        self.setup_ui()
        self.root.bind("<Escape>", self.on_escape_pressed)

    def _apply_window_icon(self):
        """
        Set the title-bar / taskbar icon.

        Two mechanisms, because on Windows a single one is not reliable:
          - iconbitmap(default=...) sets the Win32 window icon (title bar, Alt-Tab).
          - iconphoto(...) takes Tk PhotoImages, which also survive the taskbar
            button being repainted by the shell.
        PhotoImage references are kept on self; Tk does not hold its own reference.
        A missing or unreadable .ico must never stop the app from starting.
        """
        ico = _resource_path(os.path.join("assets", "jxr2jpg.ico"))

        try:
            self.root.iconbitmap(default=ico)
        except Exception:
            pass

        try:
            source = Image.open(ico)
            self._icon_small = ImageTk.PhotoImage(
                source.resize((16, 16), Image.Resampling.LANCZOS)
            )
            self._icon_large = ImageTk.PhotoImage(
                source.resize((256, 256), Image.Resampling.LANCZOS)
            )
            self.root.iconphoto(False, self._icon_small, self._icon_large)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Small helpers
    # ------------------------------------------------------------------
    def _bind_hover(self, btn: tk.Button, normal: str, hover: str):
        """Flat look but with a visible hover state; no-op while disabled."""
        def _enter(_event):
            if str(btn.cget("state")) != tk.DISABLED:
                btn.config(bg=hover)

        def _leave(_event):
            if str(btn.cget("state")) != tk.DISABLED:
                btn.config(bg=normal)

        btn.bind("<Enter>", _enter)
        btn.bind("<Leave>", _leave)

    def _make_button(self, parent, text: str, command, *, primary: bool = True,
                     danger: bool = False, bold: bool = True,
                     font_size: int = 9, padx: int = 12, pady: int = 5) -> tk.Button:
        if danger:
            bg, hover, fg = STOP_RED, STOP_RED_HOVER, "white"
        elif primary:
            bg, hover, fg = NVIDIA_GREEN, NVIDIA_GREEN_HOVER, NVIDIA_INK
        else:
            bg, hover, fg = NEUTRAL_BTN, NEUTRAL_BTN_HOVER, "#1A202C"

        btn = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=hover,
            activeforeground=fg,
            font=("Segoe UI", font_size, "bold" if bold else "normal"),
            padx=padx,
            pady=pady,
            relief=tk.FLAT,
            cursor="hand2",
            highlightthickness=0,
        )
        self._bind_hover(btn, bg, hover)
        return btn

    # ------------------------------------------------------------------
    # UI
    # ------------------------------------------------------------------
    def setup_ui(self):
        header = tk.Frame(self.root, bg=NVIDIA_GREEN, height=64)
        header.pack(fill=tk.X)
        header.pack_propagate(False)

        tk.Label(
            header,
            text="HDR JXR to SDR Batch Converter",
            font=("Segoe UI", 16, "bold"),
            bg=NVIDIA_GREEN,
            fg=NVIDIA_INK,
        ).pack(pady=(6, 1))

        tk.Label(
            header,
            text="MaxRGB Color-Preserving SDR Tonemap - Retains neon colors, dark shadows, and bright highlights",
            font=("Segoe UI", 9),
            bg=NVIDIA_GREEN,
            fg="#0E2B00",
        ).pack()

        self.content = tk.Frame(self.root, bg=BG_LIGHT, padx=16, pady=8)
        self.content.pack(fill=tk.BOTH, expand=True)

        # Top row: Step 1 and Step 2 side by side
        top_grid = tk.Frame(self.content, bg=BG_LIGHT)
        top_grid.pack(fill=tk.X, pady=(0, 6))

        # 1. Source Selection
        file_frame = tk.LabelFrame(
            top_grid,
            text="1. Select Source Folder or Files",
            font=("Segoe UI", 10, "bold"),
            bg=BG_LIGHT,
            padx=10,
            pady=6,
        )
        file_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 6))

        btn_row = tk.Frame(file_frame, bg=BG_LIGHT)
        btn_row.pack(fill=tk.X)

        self.select_folder_btn = self._make_button(
            btn_row, "Select Entire Folder", self.select_folder, padx=12
        )
        self.select_folder_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.select_files_btn = self._make_button(
            btn_row, "Select Individual Files", self.select_files, bold=False, padx=10
        )
        self.select_files_btn.pack(side=tk.LEFT, padx=(0, 10))

        tk.Checkbutton(
            btn_row,
            text="Include Subfolders",
            variable=self.recursive_var,
            bg=BG_LIGHT,
            font=("Segoe UI", 9),
            command=self.rescan_folder_if_needed,
        ).pack(side=tk.LEFT)

        self.file_count_label = tk.Label(
            file_frame,
            text="No files selected",
            font=("Segoe UI", 9, "italic"),
            bg=BG_LIGHT,
            fg="#333333",
        )
        self.file_count_label.pack(anchor=tk.W, pady=(4, 0))

        # 2. Output Folder Selection
        output_frame = tk.LabelFrame(
            top_grid,
            text="2. Output Destination",
            font=("Segoe UI", 10, "bold"),
            bg=BG_LIGHT,
            padx=10,
            pady=6,
        )
        output_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(6, 0))

        out_top = tk.Frame(output_frame, bg=BG_LIGHT)
        out_top.pack(fill=tk.X)

        self.output_btn = self._make_button(
            out_top, "Select Output Folder", self.select_output, padx=12
        )
        self.output_btn.pack(side=tk.LEFT, padx=(0, 10))

        self.output_label = tk.Label(
            out_top, text="Not selected", font=("Segoe UI", 9), bg=BG_LIGHT
        )
        self.output_label.pack(side=tk.LEFT, pady=4)

        out_opts = tk.Frame(output_frame, bg=BG_LIGHT)
        out_opts.pack(fill=tk.X, pady=(4, 0))

        tk.Checkbutton(
            out_opts,
            text="Save alongside original .JXR files",
            variable=self.same_dir_var,
            bg=BG_LIGHT,
            font=("Segoe UI", 9),
            command=self.toggle_output_controls,
        ).pack(side=tk.LEFT, padx=(0, 12))

        tk.Checkbutton(
            out_opts,
            text="Preserve subfolder structure",
            variable=self.preserve_tree_var,
            bg=BG_LIGHT,
            font=("Segoe UI", 9),
        ).pack(side=tk.LEFT)

        # 3. Output Format & Guardrailed Image Adjustments
        settings_frame = tk.LabelFrame(
            self.content,
            text="3. Format & Guardrailed SDR Fine-Tuning (0 = Windows HDR Viewer Default)",
            font=("Segoe UI", 10, "bold"),
            bg=BG_LIGHT,
            padx=10,
            pady=6,
        )
        settings_frame.pack(fill=tk.X, pady=(0, 6))

        fmt_row = tk.Frame(settings_frame, bg=BG_LIGHT)
        fmt_row.pack(fill=tk.X, pady=(0, 6))

        tk.Label(fmt_row, text="Format:", font=("Segoe UI", 9, "bold"), bg=BG_LIGHT).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Combobox(
            fmt_row, textvariable=self.format_var, values=["JPEG", "PNG"], state="readonly", width=8
        ).pack(side=tk.LEFT, padx=(0, 16))

        tk.Label(fmt_row, text="JPG Quality:", font=("Segoe UI", 9), bg=BG_LIGHT).pack(
            side=tk.LEFT, padx=(0, 6)
        )
        ttk.Spinbox(fmt_row, from_=70, to=100, textvariable=self.quality_var, width=5).pack(
            side=tk.LEFT, padx=(0, 20)
        )

        tk.Checkbutton(
            fmt_row,
            text="Delete original .JXR after conversion",
            variable=self.delete_orig_var,
            bg=BG_LIGHT,
            font=("Segoe UI", 9),
        ).pack(side=tk.LEFT, padx=(0, 20))

        tk.Label(
            fmt_row,
            text="MaxRGB Color Guardrail Active: Neon hues, shadows & highlights protected",
            font=("Segoe UI", 9, "italic"),
            bg=BG_LIGHT,
            fg=NVIDIA_GREEN_DEEP,
        ).pack(side=tk.RIGHT)

        # Guardrailed Sliders Row
        sliders_row = tk.Frame(settings_frame, bg=BG_LIGHT)
        sliders_row.pack(fill=tk.X, pady=2)

        self.bright_lbl = self._add_slider(sliders_row, "Brightness:", self.brightness_var)
        self.shadow_lbl = self._add_slider(sliders_row, "Shadow Detail:", self.shadow_var)
        self.highlight_lbl = self._add_slider(
            sliders_row, "Highlight Recovery:", self.highlight_var
        )

        self.reset_btn = self._make_button(
            sliders_row, "Reset to Default (0)", self.reset_sliders,
            primary=False, font_size=8, padx=10, pady=4,
        )
        self.reset_btn.pack(side=tk.RIGHT)

        # Action Buttons & Progress Bar
        action_bar = tk.Frame(self.content, bg=BG_LIGHT)
        action_bar.pack(fill=tk.X, pady=(2, 4))

        btn_center = tk.Frame(action_bar, bg=BG_LIGHT)
        btn_center.pack()

        self.convert_btn = self._make_button(
            btn_center, "Start Batch Conversion", self.start_conversion,
            font_size=10, padx=22, pady=6,
        )
        self.convert_btn.pack(side=tk.LEFT, padx=6)
        self.convert_btn.config(state=tk.DISABLED)

        self.stop_btn = self._make_button(
            btn_center, "Stop (ESC)", lambda: self.on_escape_pressed(None),
            danger=True, font_size=10, padx=14, pady=6,
        )
        self.stop_btn.pack(side=tk.LEFT, padx=6)
        self.stop_btn.config(state=tk.DISABLED)

        self.progress = ttk.Progressbar(self.content, mode="determinate")
        self.progress.pack(fill=tk.X, pady=(2, 1))

        self.progress_label = tk.Label(
            self.content, text="Ready", font=("Segoe UI", 8), bg=BG_LIGHT
        )
        self.progress_label.pack(pady=(0, 4))

        # 4. Live Before/After Thumbnail Section (responsive)
        self.preview_frame = tk.LabelFrame(
            self.content,
            text="Live Before / After Comparison (720 x 405 max per view)",
            font=("Segoe UI", 10, "bold"),
            bg=BG_LIGHT,
            padx=8,
            pady=6,
        )
        self.preview_frame.pack(fill=tk.X, pady=(0, 6))

        nav_row = tk.Frame(self.preview_frame, bg=BG_LIGHT)
        nav_row.pack(fill=tk.X, pady=(0, 4))

        self.prev_img_btn = tk.Button(
            nav_row,
            text="< Prev Image",
            command=self.prev_preview_image,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=2,
            state=tk.DISABLED,
        )
        self.prev_img_btn.pack(side=tk.LEFT)

        self.preview_file_label = tk.Label(
            nav_row,
            text="Select a folder or .JXR file to generate live preview",
            font=("Segoe UI", 9, "bold"),
            bg=BG_LIGHT,
            fg="#2D3748",
        )
        self.preview_file_label.pack(side=tk.LEFT, expand=True)

        self.next_img_btn = tk.Button(
            nav_row,
            text="Next Image >",
            command=self.next_preview_image,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=2,
            state=tk.DISABLED,
        )
        self.next_img_btn.pack(side=tk.RIGHT)

        self.thumbs_container = tk.Frame(self.preview_frame, bg=BG_LIGHT)
        self.thumbs_container.pack(fill=tk.X)
        self.thumbs_container.bind("<Configure>", self._on_thumbs_container_configure)

        # Left Thumbnail: Before (Untonemapped Clipped SDR)
        left_col = tk.Frame(self.thumbs_container, bg=BG_LIGHT)
        left_col.pack(side=tk.LEFT, expand=True, padx=4)

        tk.Label(
            left_col,
            text="Before (Untonemapped Raw SDR Clip - Blown Neon & Highlights)",
            font=("Segoe UI", 9, "bold"),
            bg=BG_LIGHT,
            fg="#4A5568",
        ).pack(pady=(0, 3))

        self.before_canvas = tk.Canvas(
            left_col,
            width=self.THUMB_W,
            height=self.THUMB_H,
            bg="#18181B",
            highlightthickness=1,
            highlightbackground="#CBD5E1",
        )
        self.before_canvas.pack()

        # Right Thumbnail: After (Windows SDR Tonemap + MaxRGB Color Preservation)
        right_col = tk.Frame(self.thumbs_container, bg=BG_LIGHT)
        right_col.pack(side=tk.LEFT, expand=True, padx=4)

        tk.Label(
            right_col,
            text="After (Windows SDR Tonemap + MaxRGB Color Guardrail)",
            font=("Segoe UI", 9, "bold"),
            bg=BG_LIGHT,
            fg=NVIDIA_GREEN_DEEP,
        ).pack(pady=(0, 3))

        self.after_canvas = tk.Canvas(
            right_col,
            width=self.THUMB_W,
            height=self.THUMB_H,
            bg="#18181B",
            highlightthickness=1,
            highlightbackground=NVIDIA_GREEN,
        )
        self.after_canvas.pack()

        # 5. Collapsible Status Log at the Very Bottom
        self.log_outer = tk.Frame(self.content, bg=BG_LIGHT)
        self.log_outer.pack(fill=tk.BOTH, expand=True)

        log_header_bar = tk.Frame(self.log_outer, bg="#E2E8F0", padx=6, pady=3)
        log_header_bar.pack(fill=tk.X)

        tk.Label(
            log_header_bar,
            text="Status Log",
            font=("Segoe UI", 9, "bold"),
            bg="#E2E8F0",
            fg="#1A202C",
        ).pack(side=tk.LEFT)

        self.toggle_log_btn = tk.Button(
            log_header_bar,
            text="v Collapse",
            command=self.toggle_status_log,
            font=("Segoe UI", 8, "bold"),
            bg="#CBD5E1",
            fg="#1A202C",
            relief=tk.FLAT,
            padx=8,
            pady=1,
            cursor="hand2",
        )
        self.toggle_log_btn.pack(side=tk.RIGHT)

        self.log_body = tk.Frame(self.log_outer, bg=BG_LIGHT)
        self.log_body.pack(fill=tk.BOTH, expand=True)

        self.log_text = tk.Text(
            self.log_body,
            height=5,
            bg="white",
            font=("Consolas", 9),
            relief=tk.FLAT,
            padx=6,
            pady=6,
        )
        self.log_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, pady=(2, 0))

        scrollbar = ttk.Scrollbar(self.log_body, command=self.log_text.yview)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y, pady=(2, 0))
        self.log_text.config(yscrollcommand=scrollbar.set)

        self.log("Ready. Select a folder of .JXR files (or individual files) to begin.")

        # Establish the correct thumbnail size once Tk has laid the window out.
        self.root.after(60, self._sync_thumb_size)

    def _add_slider(self, parent, label_text: str, var: tk.DoubleVar) -> tk.Label:
        tk.Label(
            parent, text=label_text, font=("Segoe UI", 9, "bold"), bg=BG_LIGHT
        ).pack(side=tk.LEFT, padx=(0, 4))
        tk.Scale(
            parent,
            from_=-50,
            to=50,
            orient=tk.HORIZONTAL,
            variable=var,
            command=self._on_slider_change,
            bg=BG_LIGHT,
            highlightthickness=0,
            length=150,
            sliderlength=16,
            showvalue=False,
        ).pack(side=tk.LEFT)
        lbl = tk.Label(parent, text="0", font=("Segoe UI", 9, "bold"),
                       bg=BG_LIGHT, width=4)
        lbl.pack(side=tk.LEFT, padx=(2, 18))
        return lbl

    # ------------------------------------------------------------------
    # Responsive thumbnails
    # ------------------------------------------------------------------
    def _on_thumbs_container_configure(self, event):
        # Only react to width changes; our own canvas resizes change height only.
        if event.width == self._last_container_w:
            return
        self._last_container_w = event.width
        if self._resize_job is not None:
            try:
                self.root.after_cancel(self._resize_job)
            except tk.TclError:
                pass
        self._resize_job = self.root.after(40, self._sync_thumb_size)

    def _sync_thumb_size(self):
        self._resize_job = None
        try:
            container_w = self.thumbs_container.winfo_width()
        except tk.TclError:
            return
        if container_w <= 1:
            return

        # Two columns, each with 4px padx on both sides (8px each), plus 4px for
        # the canvas border on each side.
        col_w = (container_w - 16) // 2 - 4
        w = max(self.THUMB_MIN_W, min(self.THUMB_W, col_w))
        h = max(1, round(w * self.THUMB_H / self.THUMB_W))

        if (w, h) == self._thumb_size:
            return
        self._thumb_size = (w, h)

        self.before_canvas.config(width=w, height=h)
        self.after_canvas.config(width=w, height=h)
        try:
            self.preview_frame.config(
                text=f"Live Before / After Comparison ({w} x {h} per view)"
            )
        except tk.TclError:
            pass
        self._repaint_thumbnails()

    def _repaint_thumbnails(self):
        self._paint_before_canvas()
        self._paint_after_canvas()

    def _paint_before_canvas(self):
        if self._before_u8 is None:
            return
        w, h = self._thumb_size
        pil = Image.fromarray(self._before_u8, mode="RGB")
        if pil.size != (w, h):
            pil = pil.resize((w, h), Image.Resampling.LANCZOS)
        self.before_photo = ImageTk.PhotoImage(pil)
        self.before_canvas.delete("all")
        self.before_canvas.create_image(
            w // 2, h // 2, image=self.before_photo, anchor=tk.CENTER
        )

    def _paint_after_canvas(self):
        if self._after_u8 is None:
            return
        w, h = self._thumb_size
        pil = Image.fromarray(self._after_u8, mode="RGB")
        if pil.size != (w, h):
            pil = pil.resize((w, h), Image.Resampling.LANCZOS)
        self.after_photo = ImageTk.PhotoImage(pil)
        self.after_canvas.delete("all")
        self.after_canvas.create_image(
            w // 2, h // 2, image=self.after_photo, anchor=tk.CENTER
        )

    # ------------------------------------------------------------------
    # Docs / log helpers
    # ------------------------------------------------------------------
    def reset_sliders(self):
        self.brightness_var.set(0.0)
        self.shadow_var.set(0.0)
        self.highlight_var.set(0.0)
        self._on_slider_change()

    def toggle_status_log(self):
        if self.log_visible:
            self.log_body.pack_forget()
            self.toggle_log_btn.config(text="> Expand")
            self.log_visible = False
            self.root.geometry(f"{self.root.winfo_width()}x820")
        else:
            self.log_body.pack(fill=tk.BOTH, expand=True)
            self.toggle_log_btn.config(text="v Collapse")
            self.log_visible = True
            self.root.geometry(f"{self.root.winfo_width()}x950")

    def log(self, message: str):
        self.log_text.insert(tk.END, message + "\n")
        self.log_text.see(tk.END)

    # ------------------------------------------------------------------
    # Preview navigation / decoding
    # ------------------------------------------------------------------
    def _update_preview_nav_buttons(self):
        total = len(self.files)
        if total == 0:
            self.prev_img_btn.config(state=tk.DISABLED)
            self.next_img_btn.config(state=tk.DISABLED)
            self.preview_file_label.config(text="No .JXR files loaded")
            return

        self.prev_img_btn.config(state=tk.NORMAL if self.preview_idx > 0 else tk.DISABLED)
        self.next_img_btn.config(state=tk.NORMAL if self.preview_idx < total - 1 else tk.DISABLED)

    def prev_preview_image(self):
        if self.preview_idx > 0:
            self.preview_idx -= 1
            self.load_preview_async()

    def next_preview_image(self):
        if self.preview_idx < len(self.files) - 1:
            self.preview_idx += 1
            self.load_preview_async()

    def load_preview_async(self):
        if not self.files:
            return
        self._update_preview_nav_buttons()
        target_path = self.files[self.preview_idx]
        self.preview_load_token += 1
        current_token = self.preview_load_token

        self.preview_file_label.config(
            text=f"Loading [{self.preview_idx + 1}/{len(self.files)}]: {target_path.name}..."
        )

        threading.Thread(
            target=self._decode_preview_worker,
            args=(target_path, current_token),
            daemon=True,
        ).start()

    def _decode_preview_worker(self, path: Path, token: int):
        try:
            raw_bytes = path.read_bytes()
            img = imagecodecs.jpegxr_decode(raw_bytes)
            rgb, is_hdr = extract_normalized_rgb(img)

            stats = analyze_hdr_scene(rgb) if is_hdr else None
            proxy = downsample_float_rgb(rgb, self.THUMB_W, self.THUMB_H)

            if token == self.preview_load_token:
                self.root.after(0, self._apply_loaded_proxy, path, proxy, stats, is_hdr)
        except Exception as exc:
            if token == self.preview_load_token:
                self.root.after(0, self.log, f"Preview load error ({path.name}): {exc}")

    def _apply_loaded_proxy(
        self, path: Path, proxy: np.ndarray, stats: dict[str, float] | None, is_hdr: bool
    ):
        self.preview_rgb_proxy = proxy
        self.preview_stats = stats
        self.preview_is_hdr = is_hdr

        total = len(self.files)
        if stats:
            est_nits = int(round(stats["max_cll_nits"]))
            self.preview_file_label.config(
                text=(
                    f"[{self.preview_idx + 1}/{total}] {path.name}   |   "
                    f"Estimated MaxCLL: {est_nits} nits ({stats['peak_scrgb']:.2f}x scRGB)"
                )
            )
        else:
            self.preview_file_label.config(text=f"[{self.preview_idx + 1}/{total}] {path.name}")

        self._render_before_thumbnail()
        self._render_after_thumbnail()

    def _render_before_thumbnail(self):
        if self.preview_rgb_proxy is None:
            return
        if self.preview_is_hdr:
            self._before_u8 = raw_clipped_sdr(self.preview_rgb_proxy)
        else:
            self._before_u8 = self.preview_rgb_proxy
        self._paint_before_canvas()

    def _render_after_thumbnail(self):
        if self.preview_rgb_proxy is None:
            return
        b_val = float(self.brightness_var.get())
        s_val = float(self.shadow_var.get())
        h_val = float(self.highlight_var.get())

        if self.preview_is_hdr:
            self._after_u8 = windows_sdr_tonemap_hdr(
                self.preview_rgb_proxy,
                brightness_val=b_val,
                shadow_val=s_val,
                highlight_val=h_val,
                stats=self.preview_stats,
            )
        else:
            self._after_u8 = self.preview_rgb_proxy
        self._paint_after_canvas()

    def _on_slider_change(self, *_args):
        b_val = float(self.brightness_var.get())
        s_val = float(self.shadow_var.get())
        h_val = float(self.highlight_var.get())
        self.bright_lbl.config(text=f"{int(b_val):+d}" if int(b_val) != 0 else "0")
        self.shadow_lbl.config(text=f"{int(s_val):+d}" if int(s_val) != 0 else "0")
        self.highlight_lbl.config(text=f"{int(h_val):+d}" if int(h_val) != 0 else "0")
        self._render_after_thumbnail()

    # ------------------------------------------------------------------
    # File selection
    # ------------------------------------------------------------------
    def toggle_output_controls(self):
        if self.same_dir_var.get():
            self.output_btn.config(state=tk.DISABLED)
            self.output_label.config(text="Saving alongside original files")
        else:
            self.output_btn.config(state=tk.NORMAL)
            txt = str(self.output_dir) if self.output_dir else "Not selected"
            self.output_label.config(text=txt if len(txt) < 50 else "..." + txt[-47:])
        self.update_convert_button()

    def scan_directory(self, folder: Path) -> list[Path]:
        if self.recursive_var.get():
            found = [p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() == ".jxr"]
        else:
            found = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".jxr"]
        return sorted(found)

    def select_folder(self):
        folder_str = filedialog.askdirectory(title="Select Folder Containing JXR Files")
        if not folder_str:
            return
        self.source_root = Path(folder_str)
        self.files = self.scan_directory(self.source_root)
        self.file_count_label.config(
            text=f"Found {len(self.files)} .JXR file(s) in {self.source_root}"
        )
        self.log(f"Scanned folder: {self.source_root} ({len(self.files)} .JXR files found)")
        self.preview_idx = 0
        self.load_preview_async()
        self.update_convert_button()

    def rescan_folder_if_needed(self):
        if self.source_root and self.source_root.is_dir():
            self.files = self.scan_directory(self.source_root)
            self.file_count_label.config(
                text=f"Found {len(self.files)} .JXR file(s) in {self.source_root}"
            )
            self.log(f"Rescanned folder: {len(self.files)} .JXR files found")
            self.preview_idx = 0
            self.load_preview_async()
            self.update_convert_button()

    def select_files(self):
        selected = filedialog.askopenfilenames(
            title="Select JXR Files",
            filetypes=[("JXR Files", "*.jxr *.JXR"), ("All Files", "*.*")],
        )
        if selected:
            self.source_root = None
            self.files = [Path(f) for f in selected]
            self.file_count_label.config(text=f"{len(self.files)} individual file(s) selected")
            self.log(f"Selected {len(self.files)} individual .JXR file(s)")
            self.preview_idx = 0
            self.load_preview_async()
            self.update_convert_button()

    def select_output(self):
        directory = filedialog.askdirectory(title="Select Output Folder")
        if directory:
            self.output_dir = Path(directory)
            short_path = directory if len(directory) < 50 else "..." + directory[-47:]
            self.output_label.config(text=short_path)
            self.log(f"Output folder: {self.output_dir}")
            self.update_convert_button()

    def update_convert_button(self):
        ready = bool(self.files) and (self.same_dir_var.get() or self.output_dir is not None)
        self.convert_btn.config(state=tk.NORMAL if ready else tk.DISABLED)

    # ------------------------------------------------------------------
    # Conversion control
    # ------------------------------------------------------------------
    def on_escape_pressed(self, _event):
        if str(self.stop_btn["state"]) == "normal" and not self.stop_event.is_set():
            self.stop_event.set()
            self.stop_btn.config(state=tk.DISABLED, text="Stopping...")
            if self.delete_orig_var.get():
                self.log(
                    "Stop requested - the image(s) currently converting will finish first, "
                    "including saving their output and deleting their original .JXR."
                )
            else:
                self.log("Stop requested - finishing the image(s) currently converting...")

    def start_conversion(self):
        self.stop_event.clear()
        self.convert_btn.config(state=tk.DISABLED)
        self.select_folder_btn.config(state=tk.DISABLED)
        self.select_files_btn.config(state=tk.DISABLED)
        self.output_btn.config(state=tk.DISABLED)
        self.stop_btn.config(state=tk.NORMAL, text="Stop (ESC)")

        threading.Thread(target=self.convert_files_worker, daemon=True).start()

    def _build_jobs(self, fmt: str, same_dir: bool, preserve_tree: bool):
        ext = ".jpg" if fmt == "JPEG" else ".png"
        jobs = []
        for src_path in self.files:
            if same_dir:
                dest_dir = src_path.parent
            elif preserve_tree and self.source_root and src_path.is_relative_to(self.source_root):
                dest_dir = self.output_dir / src_path.parent.relative_to(self.source_root)
            else:
                dest_dir = self.output_dir
            jobs.append((src_path, dest_dir / f"{src_path.stem}{ext}"))
        return jobs

    def convert_files_worker(self):
        t0 = time.perf_counter()
        total = len(self.files)
        completed = 0
        errors = 0
        attempted = 0

        fmt = self.format_var.get()
        qual = self.quality_var.get()
        b_val = float(self.brightness_var.get())
        s_val = float(self.shadow_var.get())
        h_val = float(self.highlight_var.get())
        del_orig = self.delete_orig_var.get()
        same_dir = self.same_dir_var.get()
        preserve_tree = self.preserve_tree_var.get()

        self.root.after(0, lambda: self.progress.configure(maximum=total, value=0))
        self.root.after(0, self.log, f"\n--- Starting conversion of {total} file(s) ---")

        workers = min(8, os.cpu_count() or 4)
        jobs = self._build_jobs(fmt, same_dir, preserve_tree)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            in_flight: dict = {}
            next_idx = 0

            def submit_more():
                nonlocal next_idx
                while (
                    next_idx < total
                    and len(in_flight) < workers
                    and not self.stop_event.is_set()
                ):
                    src, out = jobs[next_idx]
                    fut = pool.submit(
                        process_single_file,
                        src, out, fmt, qual, b_val, s_val, h_val, del_orig,
                    )
                    in_flight[fut] = src
                    next_idx += 1

            submit_more()

            # Drain everything currently running. In-flight work always completes:
            # we only stop *submitting*, never interrupt a file that has started.
            while in_flight:
                done, _ = wait(list(in_flight), return_when=FIRST_COMPLETED)
                for fut in done:
                    src = in_flight.pop(fut)
                    attempted += 1
                    try:
                        ok, msg = fut.result()
                    except Exception as exc:
                        ok, msg = False, f"{src.name} ({exc})"

                    if ok:
                        completed += 1
                        self.root.after(0, self.log, f"OK [{attempted}/{total}]: {msg}")
                    else:
                        errors += 1
                        self.root.after(0, self.log, f"ERR [{attempted}/{total}]: {msg}")

                    self.root.after(0, self._update_progress_ui, attempted, total)
                submit_more()

            skipped = total - attempted

        elapsed = time.perf_counter() - t0
        self.root.after(
            0, self._finish_ui, completed, errors, total, elapsed, skipped
        )

    def _update_progress_ui(self, current: int, total: int):
        self.progress["value"] = current
        self.progress_label.config(text=f"{current} / {total} processed")

    def _finish_ui(self, completed: int, errors: int, total: int,
                   elapsed: float, skipped: int):
        self.stop_btn.config(state=tk.DISABLED, text="Stop (ESC)")
        self.select_folder_btn.config(state=tk.NORMAL)
        self.select_files_btn.config(state=tk.NORMAL)
        self.toggle_output_controls()
        self.update_convert_button()

        summary = f"Finished in {elapsed:.2f}s | Success: {completed} | Failed: {errors}"
        if skipped:
            summary += f" | Not started: {skipped}"
        if self.stop_event.is_set():
            summary += " (Stopped early)"

        self.log(f"--- {summary} ---")
        self.progress_label.config(text=summary)
        messagebox.showinfo("Batch Conversion Complete", summary)


if __name__ == "__main__":
    _set_windows_app_id()
    root = tk.Tk()
    app = JXRConverterV25(root)
    root.mainloop()
