#!/usr/bin/env python3
"""
Video Stitcher - scan a folder for videos, pick which ones to use, reorder
them, and render them into a single video.

Requirements:
  * Python 3.8+ (uses only the standard library; tkinter ships with Python)
  * ffmpeg + ffprobe available on your PATH
      Windows: winget install ffmpeg      macOS: brew install ffmpeg
      Linux:   sudo apt install ffmpeg

Run:  python video_stitcher.py [optional_folder]

Clips of different formats / sizes / frame rates (mp4, webm, mov, mkv, avi...)
are normalised (scaled + letterboxed, same fps, same audio format) so they
join cleanly. Clips with no audio track get silence automatically.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

VIDEO_EXTS = {".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v", ".flv",
              ".wmv", ".mpg", ".mpeg", ".ts", ".3gp", ".ogv"}

RESOLUTIONS = {
    "1920x1080 (1080p)": (1920, 1080),
    "1280x720 (720p)": (1280, 720),
    "3840x2160 (4K)": (3840, 2160),
    "2560x1440 (1440p)": (2560, 1440),
    "1080x1920 (vertical)": (1080, 1920),
    "1080x1080 (square)": (1080, 1080),
    "854x480 (480p)": (854, 480),
    "Match first selected clip": None,
}

CHECK_ON, CHECK_OFF = "\u2611", "\u2610"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# --------------------------------------------------------------------------
# ffmpeg helpers
# --------------------------------------------------------------------------
def find_tool(name):
    path = shutil.which(name)
    if path:
        return path
    # Optional fallback: imageio-ffmpeg bundles an ffmpeg binary (no ffprobe)
    if name == "ffmpeg":
        try:
            import imageio_ffmpeg
            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            pass
    return None


def probe(ffprobe, path):
    """Return dict(duration, width, height, has_audio) or None on failure."""
    cmd = [ffprobe, "-v", "error", "-print_format", "json",
           "-show_format", "-show_streams", path]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30,
                             creationflags=NO_WINDOW)
        data = json.loads(out.stdout)
    except Exception:
        return None
    video = next((s for s in data.get("streams", [])
                  if s.get("codec_type") == "video"
                  and s.get("disposition", {}).get("attached_pic", 0) != 1), None)
    if not video:
        return None
    has_audio = any(s.get("codec_type") == "audio" for s in data["streams"])
    w, h = int(video.get("width", 0)), int(video.get("height", 0))
    # account for rotation metadata (phone videos)
    rot = 0
    for sd in video.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = int(float(sd["rotation"]))
    rot = rot or int(video.get("tags", {}).get("rotate", 0) or 0)
    if abs(rot) % 180 == 90:
        w, h = h, w
    try:
        dur = float(data.get("format", {}).get("duration")
                    or video.get("duration") or 0)
    except ValueError:
        dur = 0.0
    return {"duration": dur, "width": w, "height": h, "has_audio": has_audio}


def fmt_time(sec):
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def build_command(ffmpeg, clips, out_path, width, height, fps, crf, preset):
    """Build the ffmpeg command that normalises and concatenates all clips."""
    cmd = [ffmpeg, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1"]
    for c in clips:
        cmd += ["-i", c["path"]]

    parts = []
    for i, c in enumerate(clips):
        parts.append(
            f"[{i}:v:0]scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,"
            f"fps={fps},format=yuv420p[v{i}]"
        )
        if c["has_audio"]:
            parts.append(
                f"[{i}:a:0]aresample=48000,"
                f"aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]"
            )
        else:  # generate silence matching the clip length
            parts.append(
                f"anullsrc=r=48000:cl=stereo,atrim=duration={max(c['duration'], 0.05):.3f},"
                f"aformat=sample_fmts=fltp[a{i}]"
            )
    pairs = "".join(f"[v{i}][a{i}]" for i in range(len(clips)))
    parts.append(f"{pairs}concat=n={len(clips)}:v=1:a=1[outv][outa]")

    cmd += ["-filter_complex", ";".join(parts), "-map", "[outv]", "-map", "[outa]"]

    ext = os.path.splitext(out_path)[1].lower()
    if ext == ".webm":
        cmd += ["-c:v", "libvpx-vp9", "-crf", str(crf + 8), "-b:v", "0",
                "-row-mt", "1", "-c:a", "libopus", "-b:a", "160k"]
    else:
        cmd += ["-c:v", "libx264", "-preset", preset, "-crf", str(crf),
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k"]
        if ext in (".mp4", ".mov", ".m4v"):
            cmd += ["-movflags", "+faststart"]
    cmd.append(out_path)
    return cmd


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------
class App(tk.Tk):
    def __init__(self, start_folder=None):
        super().__init__()
        self.title("Video Stitcher")
        self.geometry("980x640")
        self.minsize(820, 520)

        self.ffmpeg = find_tool("ffmpeg")
        self.ffprobe = find_tool("ffprobe")
        self.items = {}            # iid -> info dict
        self.proc = None
        self.cancelled = False
        self.folder = tk.StringVar()
        self.recursive = tk.BooleanVar(value=False)
        self.drag_item = None

        self._build_ui()

        if not (self.ffmpeg and self.ffprobe):
            messagebox.showerror(
                "ffmpeg not found",
                "ffmpeg and ffprobe must be installed and on your PATH.\n\n"
                "Windows: winget install ffmpeg\n"
                "macOS:   brew install ffmpeg\n"
                "Linux:   sudo apt install ffmpeg")
        if start_folder and os.path.isdir(start_folder):
            self.folder.set(start_folder)
            self.scan()

    # ---- layout ----------------------------------------------------------
    def _build_ui(self):
        pad = {"padx": 6, "pady": 4}

        top = ttk.Frame(self)
        top.pack(fill="x", **pad)
        ttk.Label(top, text="Folder:").pack(side="left")
        ttk.Entry(top, textvariable=self.folder).pack(side="left", fill="x",
                                                      expand=True, padx=4)
        ttk.Button(top, text="Browse...", command=self.browse).pack(side="left")
        ttk.Button(top, text="Scan", command=self.scan).pack(side="left", padx=4)
        ttk.Checkbutton(top, text="Include subfolders",
                        variable=self.recursive).pack(side="left", padx=4)
        ttk.Button(top, text="Add files...", command=self.add_files).pack(side="left")

        mid = ttk.Frame(self)
        mid.pack(fill="both", expand=True, **pad)

        cols = ("use", "name", "duration", "res", "audio")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings",
                                 selectmode="extended")
        for col, text, w, anchor in (
                ("use", "Use", 50, "center"), ("name", "File", 460, "w"),
                ("duration", "Length", 80, "center"),
                ("res", "Resolution", 100, "center"),
                ("audio", "Audio", 60, "center")):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=w, anchor=anchor,
                             stretch=(col == "name"))
        sb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")

        self.tree.bind("<ButtonPress-1>", self.on_press)
        self.tree.bind("<B1-Motion>", self.on_drag)
        self.tree.bind("<ButtonRelease-1>", lambda e: setattr(self, "drag_item", None))
        self.tree.bind("<Double-1>", self.on_double)
        self.tree.bind("<space>", self.toggle_selected)
        self.tree.bind("<Delete>", lambda e: self.remove_selected())

        side = ttk.Frame(mid)
        side.pack(side="left", fill="y", padx=(8, 0))
        for text, cmd in (
                ("Move to top", lambda: self.move("top")),
                ("\u25B2 Move up", lambda: self.move("up")),
                ("\u25BC Move down", lambda: self.move("down")),
                ("Move to bottom", lambda: self.move("bottom")),
                (None, None),
                ("Check selected", lambda: self.set_checked(True, selected=True)),
                ("Uncheck selected", lambda: self.set_checked(False, selected=True)),
                ("Check all", lambda: self.set_checked(True)),
                ("Uncheck all", lambda: self.set_checked(False)),
                (None, None),
                ("Sort by name", self.sort_by_name),
                ("Remove from list", self.remove_selected),
                ("Preview clip", self.preview)):
            if text is None:
                ttk.Separator(side).pack(fill="x", pady=6)
            else:
                ttk.Button(side, text=text, command=cmd).pack(fill="x", pady=1)

        ttk.Label(self, text="Tip: click the checkbox to include a clip, drag rows "
                  "(or use the buttons) to reorder. Order top-to-bottom = order in "
                  "the final video.", foreground="#666").pack(anchor="w", padx=8)

        # output options
        opt = ttk.LabelFrame(self, text="Output")
        opt.pack(fill="x", **pad)

        self.out_path = tk.StringVar(value=os.path.abspath("stitched.mp4"))
        self.res_var = tk.StringVar(value="1920x1080 (1080p)")
        self.fps_var = tk.StringVar(value="30")
        self.crf_var = tk.IntVar(value=20)
        self.preset_var = tk.StringVar(value="medium")

        r1 = ttk.Frame(opt)
        r1.pack(fill="x", padx=6, pady=3)
        ttk.Label(r1, text="Save as:").pack(side="left")
        ttk.Entry(r1, textvariable=self.out_path).pack(side="left", fill="x",
                                                       expand=True, padx=4)
        ttk.Button(r1, text="Browse...", command=self.browse_out).pack(side="left")

        r2 = ttk.Frame(opt)
        r2.pack(fill="x", padx=6, pady=3)
        ttk.Label(r2, text="Resolution:").pack(side="left")
        ttk.Combobox(r2, textvariable=self.res_var, values=list(RESOLUTIONS),
                     state="readonly", width=24).pack(side="left", padx=(4, 12))
        ttk.Label(r2, text="FPS:").pack(side="left")
        ttk.Combobox(r2, textvariable=self.fps_var,
                     values=["24", "25", "30", "50", "60"],
                     width=5).pack(side="left", padx=(4, 12))
        ttk.Label(r2, text="Quality (CRF, lower=better):").pack(side="left")
        ttk.Spinbox(r2, from_=14, to=32, textvariable=self.crf_var,
                    width=4).pack(side="left", padx=(4, 12))
        ttk.Label(r2, text="Speed:").pack(side="left")
        ttk.Combobox(r2, textvariable=self.preset_var, state="readonly", width=10,
                     values=["ultrafast", "veryfast", "fast", "medium", "slow"]
                     ).pack(side="left", padx=4)

        bottom = ttk.Frame(self)
        bottom.pack(fill="x", **pad)
        self.progress = ttk.Progressbar(bottom, maximum=100)
        self.progress.pack(side="left", fill="x", expand=True)
        self.status = tk.StringVar(value="Pick a folder to begin.")
        self.render_btn = ttk.Button(bottom, text="Render video",
                                     command=self.render)
        self.render_btn.pack(side="left", padx=(8, 0))
        self.cancel_btn = ttk.Button(bottom, text="Cancel", command=self.cancel,
                                     state="disabled")
        self.cancel_btn.pack(side="left", padx=4)
        ttk.Label(self, textvariable=self.status).pack(anchor="w", padx=8, pady=(0, 6))

    # ---- scanning --------------------------------------------------------
    def browse(self):
        d = filedialog.askdirectory(title="Choose folder with videos")
        if d:
            self.folder.set(d)
            self.scan()

    def add_files(self):
        exts = " ".join("*" + e for e in sorted(VIDEO_EXTS))
        files = filedialog.askopenfilenames(
            title="Add video files", filetypes=[("Video files", exts), ("All", "*.*")])
        if files:
            self._probe_and_add(list(files))

    def scan(self):
        folder = self.folder.get().strip()
        if not os.path.isdir(folder):
            messagebox.showwarning("Folder", "That folder doesn't exist.")
            return
        found = []
        if self.recursive.get():
            for root, _, files in os.walk(folder):
                found += [os.path.join(root, f) for f in files]
        else:
            found = [os.path.join(folder, f) for f in os.listdir(folder)]
        found = [f for f in found if os.path.isfile(f)
                 and os.path.splitext(f)[1].lower() in VIDEO_EXTS]
        found.sort(key=lambda p: p.lower())
        self.tree.delete(*self.tree.get_children())
        self.items.clear()
        if not found:
            self.status.set("No video files found in that folder.")
            return
        self._probe_and_add(found)

    def _probe_and_add(self, paths):
        if not self.ffprobe:
            messagebox.showerror("ffprobe missing", "Cannot read videos without ffprobe.")
            return
        existing = {i["path"] for i in self.items.values()}
        paths = [p for p in paths if p not in existing]
        self.status.set(f"Reading {len(paths)} file(s)...")

        def worker():
            for p in paths:
                info = probe(self.ffprobe, p)
                self.after(0, self._add_row, p, info)
            self.after(0, lambda: self.status.set("Ready.") or self.update_summary())

        threading.Thread(target=worker, daemon=True).start()

    def _add_row(self, path, info):
        if not info:
            return  # unreadable / not a video
        info = dict(info, path=path, checked=True)
        iid = self.tree.insert("", "end", values=self._row_values(info))
        self.items[iid] = info
        self.update_summary()

    def _row_values(self, info):
        res = f"{info['width']}x{info['height']}"
        return (CHECK_ON if info["checked"] else CHECK_OFF,
                os.path.basename(info["path"]), fmt_time(info["duration"]),
                res, "yes" if info["has_audio"] else "no")

    def refresh_row(self, iid):
        self.tree.item(iid, values=self._row_values(self.items[iid]))

    def update_summary(self):
        sel = [i for i in self.items.values() if i["checked"]]
        total = sum(i["duration"] for i in sel)
        self.status.set(f"{len(sel)} of {len(self.items)} clips selected "
                        f"- total length {fmt_time(total)}")

    # ---- selection / ordering -------------------------------------------
    def on_press(self, event):
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        if (self.tree.identify_region(event.x, event.y) == "cell"
                and self.tree.identify_column(event.x) == "#1"):
            self.items[iid]["checked"] = not self.items[iid]["checked"]
            self.refresh_row(iid)
            self.update_summary()
            return "break"
        self.drag_item = iid

    def on_drag(self, event):
        if not self.drag_item:
            return
        target = self.tree.identify_row(event.y)
        if target and target != self.drag_item:
            self.tree.move(self.drag_item, "", self.tree.index(target))

    def on_double(self, event):
        if self.tree.identify_column(event.x) != "#1":
            self.preview()

    def toggle_selected(self, _event=None):
        for iid in self.tree.selection():
            self.items[iid]["checked"] = not self.items[iid]["checked"]
            self.refresh_row(iid)
        self.update_summary()
        return "break"

    def set_checked(self, state, selected=False):
        ids = self.tree.selection() if selected else self.tree.get_children()
        for iid in ids:
            self.items[iid]["checked"] = state
            self.refresh_row(iid)
        self.update_summary()

    def move(self, where):
        sel = sorted(self.tree.selection(), key=self.tree.index)
        if not sel:
            return
        n = len(self.tree.get_children())
        if where == "up":
            for iid in sel:
                i = self.tree.index(iid)
                if i > 0:
                    self.tree.move(iid, "", i - 1)
        elif where == "down":
            for iid in reversed(sel):
                i = self.tree.index(iid)
                if i < n - 1:
                    self.tree.move(iid, "", i + 1)
        elif where == "top":
            for k, iid in enumerate(sel):
                self.tree.move(iid, "", k)
        elif where == "bottom":
            for iid in sel:
                self.tree.move(iid, "", "end")
        self.tree.see(sel[0])

    def sort_by_name(self):
        ids = sorted(self.tree.get_children(),
                     key=lambda i: os.path.basename(self.items[i]["path"]).lower())
        for k, iid in enumerate(ids):
            self.tree.move(iid, "", k)

    def remove_selected(self):
        for iid in self.tree.selection():
            self.items.pop(iid, None)
            self.tree.delete(iid)
        self.update_summary()

    def preview(self):
        sel = self.tree.selection()
        if not sel:
            return
        path = self.items[sel[0]]["path"]
        try:
            if sys.platform.startswith("win"):
                os.startfile(path)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as e:
            messagebox.showerror("Preview", str(e))

    # ---- rendering -------------------------------------------------------
    def browse_out(self):
        p = filedialog.asksaveasfilename(
            defaultextension=".mp4", initialfile=os.path.basename(self.out_path.get()),
            filetypes=[("MP4", "*.mp4"), ("MKV", "*.mkv"), ("MOV", "*.mov"),
                       ("WebM", "*.webm")])
        if p:
            self.out_path.set(p)

    def render(self):
        if self.proc:
            return
        if not self.ffmpeg:
            messagebox.showerror("ffmpeg missing", "ffmpeg is not installed.")
            return
        clips = [self.items[i] for i in self.tree.get_children()
                 if self.items[i]["checked"]]
        if not clips:
            messagebox.showwarning("Nothing selected", "Check at least one clip.")
            return
        out = self.out_path.get().strip()
        if not out:
            return
        if any(os.path.abspath(out) == os.path.abspath(c["path"]) for c in clips):
            messagebox.showerror("Output", "Output file can't be one of the inputs.")
            return
        if os.path.exists(out) and not messagebox.askyesno(
                "Overwrite?", f"{os.path.basename(out)} exists. Overwrite?"):
            return

        size = RESOLUTIONS[self.res_var.get()]
        if size is None:
            size = (clips[0]["width"], clips[0]["height"])
        w, h = (size[0] // 2) * 2, (size[1] // 2) * 2  # must be even for H.264
        try:
            fps = float(self.fps_var.get())
            fps = int(fps) if fps == int(fps) else fps
            crf = int(self.crf_var.get())
        except ValueError:
            messagebox.showerror("Settings", "FPS and quality must be numbers.")
            return

        cmd = build_command(self.ffmpeg, clips, out, w, h, fps, crf,
                            self.preset_var.get())
        total = sum(c["duration"] for c in clips) or 1
        self.cancelled = False
        self.render_btn.config(state="disabled")
        self.cancel_btn.config(state="normal")
        self.progress["value"] = 0
        self.status.set("Rendering...")
        threading.Thread(target=self._run_ffmpeg, args=(cmd, total, out),
                         daemon=True).start()

    def _run_ffmpeg(self, cmd, total, out):
        tail = []
        try:
            self.proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                errors="replace", creationflags=NO_WINDOW)
            for line in self.proc.stdout:
                line = line.strip()
                if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                    try:
                        sec = int(line.split("=")[1]) / 1_000_000
                    except ValueError:
                        continue
                    pct = max(0, min(100, sec / total * 100))
                    self.after(0, self._progress, pct, sec, total)
                elif "=" not in line or line.startswith(("Error", "[")):
                    tail.append(line)
                    tail = tail[-25:]
            code = self.proc.wait()
        except Exception as e:
            code, tail = -1, [str(e)]
        self.after(0, self._finished, code, "\n".join(tail), out)

    def _progress(self, pct, sec, total):
        self.progress["value"] = pct
        self.status.set(f"Rendering... {pct:.0f}%  ({fmt_time(sec)} / {fmt_time(total)})")

    def _finished(self, code, tail, out):
        self.proc = None
        self.render_btn.config(state="normal")
        self.cancel_btn.config(state="disabled")
        if self.cancelled:
            self.status.set("Cancelled.")
            if os.path.exists(out):
                try:
                    os.remove(out)
                except OSError:
                    pass
        elif code == 0:
            self.progress["value"] = 100
            self.status.set(f"Done: {out}")
            if messagebox.askyesno("Finished", f"Saved to:\n{out}\n\nOpen the folder?"):
                self._reveal(out)
        else:
            self.status.set("Render failed.")
            messagebox.showerror("ffmpeg error", tail or f"Exit code {code}")

    def cancel(self):
        if self.proc:
            self.cancelled = True
            self.proc.terminate()

    @staticmethod
    def _reveal(path):
        folder = os.path.dirname(os.path.abspath(path))
        try:
            if sys.platform.startswith("win"):
                os.startfile(folder)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
        except Exception:
            pass


if __name__ == "__main__":
    App(sys.argv[1] if len(sys.argv) > 1 else os.getcwd()).mainloop()
