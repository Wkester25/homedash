#!/usr/bin/env python3
"""Canon Video Disk Reader — export DVD camcorder chapters as individual video files.

Cross-platform (Linux/macOS/Windows). Windows-specific notes:
  - ffmpeg is located with shutil.which() (which understands PATHEXT/.exe)
    plus a search of common Windows install locations (winget, scoop,
    Chocolatey, manual C:\\ffmpeg installs).
  - Every subprocess call is launched with CREATE_NO_WINDOW / SW_HIDE so a
    black console window doesn't flash on top of the GUI for each ffmpeg
    invocation (this happens on Windows whenever a console app is spawned
    from a windowed Python process).
  - The raw-sector pipe to ffmpeg (used for DVD chapter extraction) writes
    from a background thread while the main thread drains ffmpeg's stdout
    concurrently, avoiding a write/read pipe deadlock — Windows anonymous
    pipes have a much smaller buffer than Linux's, so the naive
    "write everything, then read" approach that happens to work on Linux
    reliably deadlocks on Windows for anything but the shortest chapters.
  - The DPI awareness call keeps the Tk UI from rendering blurry/tiny on
    Windows' default per-monitor DPI scaling.
  - Source paths are normalized so a bare drive letter ("D:") or a
    quote-wrapped path (pasted from Explorer's address bar) both work.
"""

import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext
import subprocess
import os
import shutil
import sys
import threading
import struct
from pathlib import Path
import platform
import queue

IS_WINDOWS = platform.system() == "Windows"

# ──────────────────────────────────────────────────────────────────
# Export format definitions
# ──────────────────────────────────────────────────────────────────

FORMATS = {
    "MP4 — H.264 (re-encode)":  {"ext": "mp4",  "vcodec": "libx264", "acodec": "aac",  "copy": False},
    "MKV — H.264 (re-encode)":  {"ext": "mkv",  "vcodec": "libx264", "acodec": "aac",  "copy": False},
    "MKV — stream copy (fast)": {"ext": "mkv",  "vcodec": "copy",    "acodec": "copy", "copy": True},
    "MP4 — stream copy (fast)": {"ext": "mp4",  "vcodec": "copy",    "acodec": "copy", "copy": True},
}

# ──────────────────────────────────────────────────────────────────
# Windows helpers
# ──────────────────────────────────────────────────────────────────

def _subprocess_flags():
    """Extra Popen/run kwargs that stop a console window from flashing on
    screen when a console app (ffmpeg) is spawned from a windowed
    (pythonw-style) Python process on Windows. No-op elsewhere."""
    if not IS_WINDOWS:
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    return {"startupinfo": si, "creationflags": subprocess.CREATE_NO_WINDOW}


def _enable_dpi_awareness():
    """Ask Windows not to bitmap-scale the window — otherwise Tk renders
    blurry/tiny on a scaled-DPI display. No-op on other platforms."""
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # per-monitor DPI aware
    except Exception:
        try:
            import ctypes
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def normalize_source_path(raw: str) -> str:
    """Clean up a path typed/pasted by the user.

    Handles paths copied from Windows Explorer's address bar (which come
    wrapped in double quotes) and a bare drive letter like "D:", which
    Python/Windows treats as "current directory on drive D:" rather than
    "the root of drive D:" unless a trailing separator is added.
    """
    p = raw.strip().strip('"').strip("'")
    if IS_WINDOWS and len(p) == 2 and p[1] == ':':
        p += '\\'
    return p


# ──────────────────────────────────────────────────────────────────
# Utility
# ──────────────────────────────────────────────────────────────────

def find_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        try:
            r = subprocess.run([exe, "-version"], capture_output=True,
                                timeout=5, **_subprocess_flags())
            if r.returncode == 0:
                return exe
        except Exception:
            pass

    if IS_WINDOWS:
        extras = [
            r"C:\ffmpeg\bin\ffmpeg.exe",
            r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
            r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe"),
            os.path.expandvars(r"%USERPROFILE%\scoop\shims\ffmpeg.exe"),
            os.path.expandvars(r"%ProgramData%\chocolatey\bin\ffmpeg.exe"),
        ]
    else:
        extras = ["/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg"]

    for p in extras:
        if p and os.path.isfile(p):
            return p
    return None


def bcd_to_seconds(data, off):
    """Parse 4-byte DVD BCD time (HH MM SS FF) → float seconds."""
    h  = ((data[off]   >> 4) & 0xF) * 10 + (data[off]   & 0xF)
    m  = ((data[off+1] >> 4) & 0xF) * 10 + (data[off+1] & 0xF)
    s  = ((data[off+2] >> 4) & 0xF) * 10 + (data[off+2] & 0xF)
    fp = (data[off+3] >> 6) & 0x3  # 3 → 30 fps, else 25 fps
    f  = ((data[off+3] >> 4) & 0x3) * 10 + (data[off+3] & 0xF)
    fps = 30.0 if fp == 3 else 25.0
    return h * 3600 + m * 60 + s + f / fps


def hms(s):
    h, r = divmod(int(s), 3600)
    m, s2 = divmod(r, 60)
    return f"{h:02d}:{m:02d}:{s2:02d}"


def ffts(s):
    """Seconds → 'HH:MM:SS.mmm' for ffmpeg timestamps."""
    h, r = divmod(s, 3600)
    m, s2 = divmod(r, 60)
    return f"{int(h):02d}:{int(m):02d}:{s2:06.3f}"


# ──────────────────────────────────────────────────────────────────
# MPEG-2 GOP scanning — fixes "green flash" at the start of stream-copied
# DVD chapters. DVD cells are often cut from an "open GOP": the bitstream
# immediately after the cell's leading I-frame contains 1-2 leftover
# B-frames that reference a picture from the excluded footage before the
# cut (signaled by the GOP header's broken_link flag). Those B-frames
# display *before* the I-frame that follows them in the bitstream, so a
# stream copy shows them first as corrupted/green frames. Re-encoding
# doesn't show this because ffmpeg's own decoder honors broken_link and
# conceals them; stream copy just forwards the compressed bytes as-is.
# ──────────────────────────────────────────────────────────────────

def _find_start_codes(data):
    """Yield (offset, code_byte) for each MPEG start code 00 00 01 XX."""
    start = 0
    while True:
        idx = data.find(b'\x00\x00\x01', start)
        if idx == -1 or idx + 3 >= len(data):
            return
        yield idx, data[idx + 3]
        start = idx + 3


def _picture_coding_type(data, off):
    """picture_coding_type (1=I, 2=P, 3=B) from a picture_start_code offset."""
    if off + 6 > len(data):
        return None
    return (data[off + 5] >> 3) & 0x7


def _find_leading_broken_link_range(data):
    """
    Scan raw MPEG-PS bytes for the first GOP header. If its broken_link bit
    is set, return the (start, end) byte range of the leading B-picture(s)
    immediately following the GOP's I-frame — these are the orphaned frames
    that decode as green/corrupted when the cell is copied in isolation.
    Returns None if no adjustment is needed.
    """
    gop_off = None
    codes = list(_find_start_codes(data))
    for off, code in codes:
        if code == 0xB8:  # GOP header
            gop_off = off
            break
    if gop_off is None or gop_off + 8 > len(data):
        return None

    broken_link = (data[gop_off + 7] >> 5) & 1
    if not broken_link:
        return None

    pictures = [(off, _picture_coding_type(data, off))
                for off, code in codes if code == 0x00 and off > gop_off]
    if not pictures or pictures[0][1] != 1:  # first picture must be the I-frame
        return None

    b_start = None
    resume_off = None
    for off, pt in pictures[1:]:
        if pt == 3:
            if b_start is None:
                b_start = off
        else:
            resume_off = off
            break

    if b_start is None or resume_off is None:
        return None
    return (b_start, resume_off)


# ──────────────────────────────────────────────────────────────────
# DVD IFO parser
# ──────────────────────────────────────────────────────────────────

def parse_vts_ifo(ifo_path: Path):
    """
    Parse VTS_XX_0.IFO and return chapter list.
    Each entry: {pgc, number, start, end, duration, cells}
    cells = list of (first_sector, last_sector) tuples — used for sector-based extraction.
    """
    try:
        data = ifo_path.read_bytes()
    except OSError:
        return []

    if len(data) < 0x100 or data[:12] != b'DVDVIDEO-VTS':
        return []

    pgcit_sector = struct.unpack('>I', data[0xCC:0xD0])[0]
    if not pgcit_sector:
        return []
    pgcit = pgcit_sector * 2048

    if pgcit + 8 > len(data):
        return []

    num_pgci = struct.unpack('>H', data[pgcit:pgcit+2])[0]
    chapters = []

    for pi in range(num_pgci):
        ptr = pgcit + 8 + pi * 8
        if ptr + 8 > len(data):
            break
        pgc_rel = struct.unpack('>I', data[ptr+4:ptr+8])[0]
        pgc = pgcit + pgc_rel
        if pgc + 0xEC > len(data):
            continue

        n_prog  = data[pgc + 0x02]
        n_cells = data[pgc + 0x03]
        if not n_prog or not n_cells:
            continue

        pgmap_off  = struct.unpack('>H', data[pgc+0xE6:pgc+0xE8])[0]
        cellpb_off = struct.unpack('>H', data[pgc+0xE8:pgc+0xEA])[0]
        if not pgmap_off or not cellpb_off:
            continue

        pgmap = list(data[pgc + pgmap_off: pgc + pgmap_off + n_prog])
        CELL = 24

        # Parse cell timing AND sector ranges
        ctimes, csectors = [], []
        for i in range(n_cells):
            base = pgc + cellpb_off + i * CELL
            if base + CELL > len(data):
                break
            ctimes.append(bcd_to_seconds(data, base + 4))
            first_s = struct.unpack('>I', data[base+8:base+12])[0]
            last_s  = struct.unpack('>I', data[base+20:base+24])[0]
            csectors.append((first_s, last_s))

        if not ctimes:
            continue

        running = 0.0
        for ci in range(n_prog):
            t_start    = running
            first_cell = pgmap[ci] - 1          # 0-based
            last_cell  = (pgmap[ci+1] - 1) if ci+1 < n_prog else n_cells
            cell_range = range(first_cell, min(last_cell, len(ctimes)))
            dur = sum(ctimes[x] for x in cell_range)
            running += dur
            if dur < 0.5:
                continue
            chapters.append({
                'pgc':      pi + 1,
                'number':   ci + 1,
                'start':    t_start,
                'end':      running,
                'duration': dur,
                'cells':    [csectors[x] for x in cell_range],
            })

    return chapters


def find_vobs(video_ts: Path, vts_num: int):
    """Sorted title VOB files for a given VTS number (excludes menu _0.VOB)."""
    prefix = f"VTS_{vts_num:02d}_"
    return sorted(
        f for f in video_ts.iterdir()
        if f.name.upper().startswith(prefix.upper())
        and f.suffix.upper() == '.VOB'
        and not f.name.upper().endswith('_0.VOB')
    )


# ──────────────────────────────────────────────────────────────────
# Disk scanner
# ──────────────────────────────────────────────────────────────────

def find_dir(root: Path, *names):
    for name in names:
        d = root / name
        if d.is_dir():
            return d
    return None


def scan_source(source_path):
    """
    Detect DVD-Video or AVCHD structure and return chapter info.
    Returns:
        ('dvd',   chapters, vob_map, video_ts_path)
        ('avchd', chapters, clip_list, bdmv_path)
        (None,    [], None, None)
    """
    root = Path(normalize_source_path(str(source_path)))

    # ── DVD-Video ──────────────────────────────────────────────
    vts_dir = find_dir(root, 'VIDEO_TS', 'video_ts', 'Video_TS')
    if vts_dir is None:
        # Root might be the VIDEO_TS dir itself
        if any((root / n).exists() for n in ('VIDEO_TS.IFO', 'VIDEO_TS.ifo')):
            vts_dir = root

    if vts_dir:
        ifos = sorted(set(
            list(vts_dir.glob('VTS_*_0.IFO')) +
            list(vts_dir.glob('vts_*_0.ifo'))
        ))
        all_chapters, vob_map = [], {}
        for ifo in ifos:
            stem = ifo.stem.upper()
            try:
                vts_num = int(stem.split('_')[1])
            except (IndexError, ValueError):
                continue
            chs = parse_vts_ifo(ifo)
            if chs:
                for c in chs:
                    c['vts'] = vts_num
                vob_map[vts_num] = find_vobs(vts_dir, vts_num)
                all_chapters.extend(chs)

        if all_chapters:
            return 'dvd', all_chapters, vob_map, vts_dir

    # ── AVCHD / BDMV ──────────────────────────────────────────
    bdmv = find_dir(root, 'BDMV', 'bdmv')
    if bdmv:
        stream = find_dir(bdmv, 'STREAM', 'stream')
        if stream:
            clips = sorted(
                list(stream.glob('*.MTS')) + list(stream.glob('*.mts')) +
                list(stream.glob('*.M2TS')) + list(stream.glob('*.m2ts'))
            )
            if clips:
                chapters = [
                    {'vts': 1, 'pgc': 1, 'number': i+1,
                     'start': 0, 'end': 0, 'duration': 0,
                     'clip_path': str(c), 'clip_name': c.stem}
                    for i, c in enumerate(clips)
                ]
                return 'avchd', chapters, clips, bdmv

    return None, [], None, None


# ──────────────────────────────────────────────────────────────────
# GUI
# ──────────────────────────────────────────────────────────────────

class DiskReaderApp:

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Canon Video Disk Reader")
        self.root.geometry("860x580")
        self.root.minsize(640, 440)

        self.ffmpeg    = find_ffmpeg()
        self.src_var   = tk.StringVar()
        self.out_var   = tk.StringVar()
        self.fmt_var   = tk.StringVar(value=next(iter(FORMATS)))

        self.disk_type  = None
        self.chapters   = []
        self.vob_map    = {}
        self.avchd_clips = []
        self.ch_vars    = []
        self._logq      = queue.Queue()

        self._build_ui()
        self._check_ffmpeg()
        self._drain_log()

    # ── Build UI ────────────────────────────────────────────────

    def _build_ui(self):
        P = dict(padx=8, pady=3)
        main = ttk.Frame(self.root, padding=6)
        main.pack(fill=tk.BOTH, expand=True)

        # ── Pack bottom-anchored items FIRST so they're never hidden ──

        # Export button bar (bottommost)
        bf = ttk.Frame(main)
        bf.pack(side=tk.BOTTOM, fill=tk.X, padx=8, pady=(0, 4))
        ttk.Button(bf, text="Clear Log", command=self._clear_log).pack(side=tk.RIGHT, padx=4)
        self.exp_btn = ttk.Button(
            bf, text="Export Selected Chapters", command=self._start_export)
        self.exp_btn.pack(side=tk.RIGHT)

        # Progress bar
        pf = ttk.Frame(main)
        pf.pack(side=tk.BOTTOM, fill=tk.X, **P)
        self.progress = ttk.Progressbar(pf, mode="determinate")
        self.progress.pack(fill=tk.X)
        self.status = ttk.Label(pf, text="Ready.")
        self.status.pack(anchor=tk.W)

        # Log (collapsible height)
        lf = ttk.LabelFrame(main, text=" Log ", padding=4)
        lf.pack(side=tk.BOTTOM, fill=tk.X, **P)
        self.log = scrolledtext.ScrolledText(
            lf, height=4, state=tk.DISABLED, font=("Courier", 9))
        self.log.pack(fill=tk.BOTH)

        # ── Now pack top-anchored items ──

        # Source
        sf = ttk.LabelFrame(main, text=" Source (disk mount point or VIDEO_TS folder) ", padding=4)
        sf.pack(side=tk.TOP, fill=tk.X, **P)
        ttk.Entry(sf, textvariable=self.src_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4))
        ttk.Button(sf, text="Browse…", command=self._browse_src).pack(side=tk.LEFT)
        ttk.Button(sf, text="Scan",    command=self._scan).pack(side=tk.LEFT, padx=(4, 0))

        # Output
        of = ttk.LabelFrame(main, text=" Output Folder ", padding=4)
        of.pack(side=tk.TOP, fill=tk.X, **P)
        ttk.Entry(of, textvariable=self.out_var).pack(
            side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 4))
        ttk.Button(of, text="Browse…", command=self._browse_out).pack(side=tk.LEFT)

        # Format (2×2 grid to stay compact on narrow screens)
        ff = ttk.LabelFrame(main, text=" Export Format ", padding=4)
        ff.pack(side=tk.TOP, fill=tk.X, **P)
        for i, name in enumerate(FORMATS):
            ttk.Radiobutton(ff, text=name, variable=self.fmt_var, value=name).grid(
                row=i // 2, column=i % 2, sticky=tk.W, padx=8, pady=1)

        # Chapter list (fills remaining space)
        cf = ttk.LabelFrame(main, text=" Chapters (click row to toggle) ", padding=4)
        cf.pack(side=tk.TOP, fill=tk.BOTH, expand=True, **P)

        tb = ttk.Frame(cf)
        tb.pack(fill=tk.X, pady=(0, 3))
        ttk.Button(tb, text="Select All",  command=lambda: self._set_all(True)).pack(side=tk.LEFT, padx=2)
        ttk.Button(tb, text="Select None", command=lambda: self._set_all(False)).pack(side=tk.LEFT, padx=2)
        self.ch_lbl = ttk.Label(tb, text="No disk loaded.")
        self.ch_lbl.pack(side=tk.LEFT, padx=10)

        cols = ("export", "vts", "pgc", "ch", "start", "duration")
        self.tree = ttk.Treeview(cf, columns=cols, show="headings",
                                 selectmode="none", height=8)
        specs = [
            ("export",   "Export",   60),
            ("vts",      "Title",    50),
            ("pgc",      "PGC",      45),
            ("ch",       "Chapter",  65),
            ("start",    "Start",    90),
            ("duration", "Duration", 90),
        ]
        for col, txt, w in specs:
            self.tree.heading(col, text=txt)
            self.tree.column(col, width=w, anchor=tk.CENTER, stretch=False)

        sb = ttk.Scrollbar(cf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.bind("<Button-1>", self._toggle)

    # ── ffmpeg check ────────────────────────────────────────────

    def _check_ffmpeg(self):
        if self.ffmpeg:
            self._log(f"ffmpeg found: {self.ffmpeg}")
        else:
            self._log("WARNING: ffmpeg not found — install it and add to PATH, then restart.")
            messagebox.showwarning(
                "ffmpeg Not Found",
                "ffmpeg was not found on this system.\n\n"
                "Windows: winget install ffmpeg   (or download from\n"
                "         https://ffmpeg.org/download.html and add its\n"
                "         bin folder to PATH)\n"
                "macOS:   brew install ffmpeg\n"
                "Linux:   sudo apt install ffmpeg\n\n"
                "Restart after installing."
            )

    # ── Browse / Scan ───────────────────────────────────────────

    def _browse_src(self):
        p = filedialog.askdirectory(title="Select disk mount point or VIDEO_TS folder")
        if p:
            self.src_var.set(p)
            self._scan()

    def _browse_out(self):
        p = filedialog.askdirectory(title="Select output folder")
        if p:
            self.out_var.set(p)

    def _scan(self):
        src = normalize_source_path(self.src_var.get())
        if not src:
            messagebox.showwarning("No Source", "Select a source folder first.")
            return
        self.src_var.set(src)
        self._log(f"Scanning: {src}")
        self._clear_tree()
        self.status.config(text="Scanning…")

        dtype, chapters, extra, base = scan_source(src)

        if dtype is None:
            self.ch_lbl.config(text="No disk structure found.")
            self.status.config(text="Nothing found.")
            self._log("No DVD-Video (VIDEO_TS) or AVCHD (BDMV) structure detected.")
            messagebox.showinfo(
                "Not Found",
                "Could not find a DVD-Video or AVCHD structure at the selected path.\n\n"
                "Point to the disk mount point (e.g. /media/disc or D:\\) or directly\n"
                "to the VIDEO_TS folder."
            )
            return

        self.disk_type   = dtype
        self.chapters    = chapters
        self.vob_map     = extra if dtype == 'dvd' else {}
        self.avchd_clips = extra if dtype == 'avchd' else []

        label = f"DVD-Video — {len(chapters)} chapter(s), {len(self.vob_map)} title(s)" \
                if dtype == 'dvd' else f"AVCHD — {len(chapters)} clip(s)"
        self._log(label)
        self.status.config(text=label)
        self._populate_tree()

    # ── Chapter tree ────────────────────────────────────────────

    def _populate_tree(self):
        for ch in self.chapters:
            var = tk.BooleanVar(value=True)
            self.ch_vars.append(var)
            if 'clip_path' in ch:
                self.tree.insert("", tk.END, values=(
                    "☑", 1, 1, ch['number'], ch['clip_name'], "—"))
            else:
                self.tree.insert("", tk.END, values=(
                    "☑", ch['vts'], ch['pgc'], ch['number'],
                    hms(ch['start']), hms(ch['duration'])))
        self.ch_lbl.config(text=f"{len(self.chapters)} chapter(s) found.")

    def _clear_tree(self):
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.ch_vars.clear()

    def _toggle(self, event):
        item = self.tree.identify_row(event.y)
        if not item:
            return
        idx = list(self.tree.get_children()).index(item)
        if idx >= len(self.ch_vars):
            return
        v = self.ch_vars[idx]
        v.set(not v.get())
        vals = list(self.tree.item(item, 'values'))
        vals[0] = "☑" if v.get() else "☐"
        self.tree.item(item, values=vals)

    def _set_all(self, on: bool):
        sym = "☑" if on else "☐"
        for i, item in enumerate(self.tree.get_children()):
            if i < len(self.ch_vars):
                self.ch_vars[i].set(on)
                vals = list(self.tree.item(item, 'values'))
                vals[0] = sym
                self.tree.item(item, values=vals)

    # ── Export ──────────────────────────────────────────────────

    def _start_export(self):
        if not self.ffmpeg:
            messagebox.showerror("ffmpeg Missing", "ffmpeg is required for export.")
            return
        out = self.out_var.get().strip().strip('"').strip("'")
        if not out:
            messagebox.showwarning("No Output Folder", "Select an output folder first.")
            return
        self.out_var.set(out)
        os.makedirs(out, exist_ok=True)

        selected = [
            (i, ch)
            for i, (ch, var) in enumerate(zip(self.chapters, self.ch_vars))
            if var.get()
        ]
        if not selected:
            messagebox.showwarning("Nothing Selected", "Select at least one chapter.")
            return

        fmt = FORMATS[self.fmt_var.get()]
        self.exp_btn.config(state=tk.DISABLED)
        self.progress.config(value=0, maximum=len(selected))

        threading.Thread(
            target=self._export_worker,
            args=(selected, out, fmt),
            daemon=True,
        ).start()

    def _export_worker(self, selected, out_dir, fmt):
        total  = len(selected)
        errors = 0
        ext   = fmt['ext']
        vc    = fmt['vcodec']
        ac    = fmt['acodec']
        is_cp = fmt['copy']

        for n, (_, ch) in enumerate(selected, 1):
            self.root.after(0, lambda s=f"Exporting {n}/{total}…": self.status.config(text=s))

            if 'clip_path' in ch:
                # ── AVCHD clip ──
                out_file = os.path.join(
                    out_dir, f"clip_{ch['number']:03d}_{ch['clip_name']}.{ext}")
                self._log(f"[{n}/{total}] Clip: {ch['clip_name']}")
                cmd = [self.ffmpeg, '-y', '-i', ch['clip_path'], '-c:v', vc, '-c:a', ac]
                if not is_cp:
                    cmd += ['-crf', '18', '-preset', 'medium', '-b:a', '192k']
                cmd.append(out_file)
                ok = self._run_cmd(cmd)

            else:
                # ── DVD chapter — sector-based extraction ──
                vts  = ch['vts']
                vobs = self.vob_map.get(vts, [])
                if not vobs:
                    self._log(f"[{n}/{total}] No VOBs for title {vts} — skipped.")
                    errors += 1
                    continue

                out_file = os.path.join(
                    out_dir,
                    f"T{vts:02d}_PGC{ch['pgc']:02d}_Ch{ch['number']:03d}.{ext}"
                )
                self._log(
                    f"[{n}/{total}] T{vts} PGC{ch['pgc']} Ch{ch['number']}  "
                    f"{hms(ch['start'])} – {hms(ch['end'])}  ({hms(ch['duration'])})"
                )
                ok = self._pipe_chapter(vobs, ch['cells'], out_file, vc, ac, is_cp)

            if ok:
                self._log(f"  -> {os.path.basename(out_file)}")
            else:
                errors += 1
                self._log(f"  ERROR: chapter {ch['number']} failed")

            self.root.after(0, lambda v=n: self.progress.config(value=v))

        msg = f"Done: {total - errors}/{total} exported."
        if errors:
            msg += f"  ({errors} error(s) — check the log)"
        self._log(msg)
        self.root.after(0, lambda: self.status.config(text=msg))
        self.root.after(0, lambda: self.exp_btn.config(state=tk.NORMAL))
        self.root.after(0, lambda: (
            messagebox.showwarning if errors else messagebox.showinfo
        )("Export Complete", msg))

    def _pipe_chapter(self, vob_files, cells, out_file, vc, ac, is_cp):
        """
        Extract a DVD chapter by reading raw VOB sectors and piping to ffmpeg.
        Cells is a list of (first_sector, last_sector) tuples.
        Sectors are relative to the start of VTS_XX_1.VOB.
        """
        # Build a sector → (vob_path, relative_sector) map
        vob_map = []
        cum = 0
        for vob in vob_files:
            sz = vob.stat().st_size
            n_sectors = sz // 2048
            vob_map.append((cum, cum + n_sectors, str(vob)))
            cum += n_sectors

        # ffmpeg reads raw MPEG-2 PS from stdin
        cmd = [
            self.ffmpeg, '-y',
            '-fflags', '+genpts+discardcorrupt',
            '-f', 'mpeg',
            '-i', 'pipe:0',
            '-c:v', vc, '-c:a', ac,
        ]
        if not is_cp:
            cmd += ['-crf', '18', '-preset', 'medium', '-b:a', '192k']
        cmd += ['-async', '1', out_file]

        self._log(f"  $ {' '.join(cmd)}")

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                **_subprocess_flags(),
            )

            # Keep one handle per VOB open across the whole read instead of
            # reopening per chunk — reopening was masked by ffmpeg's own
            # encode time in re-encode mode, but against a physical drive
            # (or even just per-chunk open/seek overhead) it made stream
            # copy just as slow as re-encoding, defeating the point of it.
            open_files = {}

            def get_fh(vpath):
                f = open_files.get(vpath)
                if f is None:
                    f = open(vpath, 'rb')
                    open_files[vpath] = f
                return f

            def read_sectors(start_s, count):
                buf = bytearray()
                s, remaining = start_s, count
                while remaining > 0:
                    for (vstart, vend, vpath) in vob_map:
                        if vstart <= s < vend:
                            n = min(remaining, vend - s)
                            f = get_fh(vpath)
                            f.seek((s - vstart) * 2048)
                            buf += f.read(n * 2048)
                            s += n
                            remaining -= n
                            break
                    else:
                        break
                return bytes(buf)

            CHUNK = 512  # sectors per read
            LEADIN_SECTORS = 400  # ~800KB — enough to contain the first GOP

            # The sector data is fed to ffmpeg from a background thread while
            # this thread drains ffmpeg's stdout concurrently. Writing
            # everything first and only then reading stdout (the original
            # approach) deadlocks once ffmpeg's stdout pipe fills up and it
            # blocks trying to flush progress output — it stops reading
            # stdin, so our write() blocks forever too. Linux's larger
            # default pipe buffer (64KB) hides this for short chapters;
            # Windows' much smaller anonymous-pipe buffer hits it almost
            # immediately, hanging the export.
            writer_error = []

            def writer():
                try:
                    cell_list = list(cells)
                    skip_sectors = 0
                    if is_cp and cell_list:
                        first_s, last_s = cell_list[0]
                        leadin_count = min(LEADIN_SECTORS, last_s - first_s + 1)
                        leadin = read_sectors(first_s, leadin_count)
                        br = _find_leading_broken_link_range(leadin)
                        if br:
                            a, b = br
                            proc.stdin.write(leadin[:a] + leadin[b:])
                            self._log(f"  Trimmed {b - a} byte(s) of broken-link lead-in frame(s).")
                        else:
                            proc.stdin.write(leadin)
                        skip_sectors = leadin_count

                    for ci, (first_s, last_s) in enumerate(cell_list):
                        s = first_s + (skip_sectors if ci == 0 else 0)
                        while s <= last_s:
                            for (vstart, vend, vpath) in vob_map:
                                if vstart <= s < vend:
                                    n = min(CHUNK, last_s - s + 1, vend - s)
                                    f = get_fh(vpath)
                                    f.seek((s - vstart) * 2048)
                                    chunk = f.read(n * 2048)
                                    proc.stdin.write(chunk)
                                    s += n
                                    break
                            else:
                                break
                except BrokenPipeError:
                    pass
                except Exception as e:
                    writer_error.append(e)
                finally:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass
                    for f in open_files.values():
                        f.close()

            t = threading.Thread(target=writer, daemon=True)
            t.start()

            # Log ffmpeg output
            for line in proc.stdout:
                line = line.decode(errors='replace').rstrip()
                if line and any(kw in line for kw in
                        ('error', 'Error', 'warning', 'frame=', 'video:', 'audio:', 'Output #')):
                    self._log(f"    {line}")

            proc.wait()
            t.join()
            if writer_error:
                self._log(f"  Read error: {writer_error[0]}")
                return False
            return proc.returncode == 0

        except Exception as e:
            self._log(f"  Exception: {e}")
            return False

    def _run_cmd(self, cmd):
        display = ' '.join(f'"{a}"' if ' ' in str(a) else str(a) for a in cmd)
        self._log(f"  $ {display}")
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, encoding='utf-8', errors='replace',
                **_subprocess_flags(),
            )
            for line in proc.stdout:
                line = line.rstrip()
                if line and any(kw in line for kw in
                        ('error', 'Error', 'warning', 'frame=', 'video:', 'audio:', 'Output #')):
                    self._log(f"    {line}")
            proc.wait()
            return proc.returncode == 0
        except Exception as e:
            self._log(f"  Exception: {e}")
            return False

    # ── Logging ─────────────────────────────────────────────────

    def _log(self, msg: str):
        self._logq.put(msg)

    def _drain_log(self):
        try:
            while True:
                msg = self._logq.get_nowait()
                self.log.config(state=tk.NORMAL)
                self.log.insert(tk.END, msg + "\n")
                self.log.see(tk.END)
                self.log.config(state=tk.DISABLED)
        except queue.Empty:
            pass
        self.root.after(100, self._drain_log)

    def _clear_log(self):
        self.log.config(state=tk.NORMAL)
        self.log.delete("1.0", tk.END)
        self.log.config(state=tk.DISABLED)


# ──────────────────────────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────────────────────────

def main():
    _enable_dpi_awareness()
    root = tk.Tk()
    try:
        style = ttk.Style()
        style.theme_use('clam')
    except Exception:
        pass
    DiskReaderApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
