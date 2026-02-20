# gpu_vram_monitor_v12.py
# Windows 11-friendly: stable UI, no PowerShell Get-Counter by default.
# Tracks NVIDIA dedicated VRAM via nvidia-smi, keeps peak, writes CSV.

import csv
import os
import subprocess
import sys
import time
import tkinter as tk
from dataclasses import dataclass
from datetime import datetime
from tkinter import ttk

# =========================
# Config
# =========================

APP_TITLE = "GPU VRAM Monitor v12 (Dedicated VRAM + Peak + CSV)"
FPS = 60  # UI redraw rate; data polling is separate
POLL_INTERVAL_SEC = 0.25  # nvidia-smi polling cadence; keep small for peak capture
CSV_FLUSH_EVERY_N_ROWS = 1  # flush each row to survive freezes

# If you later want shared GPU memory (Task Manager style), keep this False by default.
ENABLE_SHARED_WDDM = False  # reserved; not implemented in this stable build

# If nvidia-smi is not found in PATH, set it here, e.g. r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"
NVIDIA_SMI_EXE = "nvidia-smi"

# If multiple GPUs, set GPU_INDEX = None to monitor all and show first in UI; CSV logs all columns.
GPU_INDEX = None  # None => query all GPUs in one call

# CSV output - 修改为指定文件夹
OUT_DIR = r"C:\Users\Administrator\Desktop\gpu_vram"
# 确保文件夹存在，不存在则自动创建
os.makedirs(OUT_DIR, exist_ok=True)
CSV_FILENAME = f"vram_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
CSV_PATH = os.path.join(OUT_DIR, CSV_FILENAME)

# Chart
HISTORY_SECONDS = 60
# Store at UI FPS granularity for smoothness; we still poll separately and interpolate/hold last sample
HISTORY_LEN = int(HISTORY_SECONDS * FPS)

# Visual thresholds
WARN_AT_USED_RATIO = 0.90  # 90% of total => warn color


# =========================
# Data model
# =========================

@dataclass
class Sample:
    t: float
    used_mb: list  # per-gpu
    total_mb: list  # per-gpu


# =========================
# GPU query (dedicated VRAM via nvidia-smi)
# =========================

def _run_nvidia_smi():
    # Query all GPUs at once, returns lines like: "1234, 24576"
    cmd = [
        NVIDIA_SMI_EXE,
        "--query-gpu=memory.used,memory.total",
        "--format=csv,noheader,nounits",
    ]
    if GPU_INDEX is not None:
        cmd.insert(1, f"--id={GPU_INDEX}")

    # Keep timeout small; if it times out, we skip sample rather than freezing UI.
    # nvidia-smi should be fast; 1s is plenty.
    p = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=1.0,
        check=False,
        encoding="utf-8",
        errors="replace",
    )
    if p.returncode != 0:
        msg = (p.stderr or p.stdout or "").strip()
        raise RuntimeError(f"nvidia-smi failed (code {p.returncode}): {msg}")
    out = (p.stdout or "").strip()
    if not out:
        raise RuntimeError("nvidia-smi returned empty output")
    return out.splitlines()


def query_dedicated_vram_mb():
    lines = _run_nvidia_smi()
    used = []
    total = []
    for line in lines:
        # robust split
        parts = [x.strip() for x in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            u = int(float(parts[0]))
            t = int(float(parts[1]))
        except ValueError:
            continue
        used.append(u)
        total.append(t)

    if not used or not total or len(used) != len(total):
        raise RuntimeError(f"Unable to parse nvidia-smi output: {lines!r}")

    return used, total


# =========================
# CSV logger
# =========================

class CsvLogger:
    def __init__(self, path: str):
        self.path = path
        self.f = open(self.path, "w", newline="", encoding="utf-8")
        self.w = None
        self.rows = 0

    def write_header(self, gpu_count: int):
        # timestamp columns
        fieldnames = [
            "ts_iso",
            "ts_unix",
        ]
        # per-gpu used/total
        for i in range(gpu_count):
            fieldnames += [f"gpu{i}_used_mb", f"gpu{i}_total_mb"]
        # derived
        for i in range(gpu_count):
            fieldnames += [f"gpu{i}_peak_mb", f"gpu{i}_over_dedicated"]
        self.w = csv.DictWriter(self.f, fieldnames=fieldnames)
        self.w.writeheader()
        self.f.flush()

    def write_row(self, sample: Sample, peaks: list):
        if self.w is None:
            self.write_header(len(sample.used_mb))

        row = {
            "ts_iso": datetime.fromtimestamp(sample.t).isoformat(timespec="milliseconds"),
            "ts_unix": f"{sample.t:.3f}",
        }
        for i, (u, tot) in enumerate(zip(sample.used_mb, sample.total_mb)):
            row[f"gpu{i}_used_mb"] = u
            row[f"gpu{i}_total_mb"] = tot

        for i, (peak, u, tot) in enumerate(zip(peaks, sample.used_mb, sample.total_mb)):
            row[f"gpu{i}_peak_mb"] = int(peak)
            # "over_dedicated" here means: used > total (shouldn't happen for nvidia-smi),
            # but we keep it because you asked for a marker; also mark >= total as 1.
            row[f"gpu{i}_over_dedicated"] = 1 if u >= tot else 0

        self.w.writerow(row)
        self.rows += 1
        if self.rows % CSV_FLUSH_EVERY_N_ROWS == 0:
            self.f.flush()

    def close(self):
        try:
            self.f.flush()
        finally:
            self.f.close()


# =========================
# UI
# =========================

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("980x520")
        self.minsize(880, 420)

        self.style = ttk.Style(self)
        try:
            self.style.theme_use("clam")
        except tk.TclError:
            pass

        # State
        self.last_sample = None  # type: Sample|None
        self.last_poll_t = 0.0
        self.peaks = []  # per-gpu peak used
        self.err_text = ""

        # History for GPU0 chart (you can extend to multi chart later)
        self.history_used0 = [0.0] * HISTORY_LEN
        self.history_tot0 = [1.0] * HISTORY_LEN  # avoid div0
        self.history_t = [time.time()] * HISTORY_LEN
        self.hist_i = 0

        self.csv = CsvLogger(CSV_PATH)

        self._build_ui()

        # Kick loops
        self.after(int(1000 / FPS), self._ui_tick)

    def _build_ui(self):
        root = ttk.Frame(self, padding=10)
        root.pack(fill="both", expand=True)

        # Top stats
        self.top = ttk.Frame(root)
        self.top.pack(fill="x")

        self.lbl_now = ttk.Label(self.top, text="Now: -", font=("Segoe UI", 12, "bold"))
        self.lbl_now.pack(side="left", padx=(0, 18))

        self.lbl_peak = ttk.Label(self.top, text="Peak: -", font=("Segoe UI", 12, "bold"))
        self.lbl_peak.pack(side="left", padx=(0, 18))

        self.lbl_ratio = ttk.Label(self.top, text="Usage: -", font=("Segoe UI", 12, "bold"))
        self.lbl_ratio.pack(side="left", padx=(0, 18))

        self.lbl_csv = ttk.Label(self.top, text=f"CSV: {os.path.basename(CSV_PATH)}", font=("Segoe UI", 10))
        self.lbl_csv.pack(side="right")

        # Warning / error line
        self.lbl_status = ttk.Label(root, text="", foreground="#aa0000")
        self.lbl_status.pack(fill="x", pady=(8, 8))

        # Canvas chart
        self.canvas = tk.Canvas(root, bg="#111111", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)

        # Footer
        self.footer = ttk.Frame(root)
        self.footer.pack(fill="x", pady=(8, 0))

        self.btn_quit = ttk.Button(self.footer, text="Quit", command=self._quit)
        self.btn_quit.pack(side="right")

        self.lbl_hint = ttk.Label(
            self.footer,
            text="Dedicated VRAM only (nvidia-smi). Peak captured; CSV flushed each row.",
        )
        self.lbl_hint.pack(side="left")

        # Handle close
        self.protocol("WM_DELETE_WINDOW", self._quit)

    def _quit(self):
        try:
            self.csv.close()
        finally:
            self.destroy()

    def _poll_if_needed(self, now_t: float):
        if now_t - self.last_poll_t < POLL_INTERVAL_SEC:
            return

        self.last_poll_t = now_t
        try:
            used, total = query_dedicated_vram_mb()
            s = Sample(t=now_t, used_mb=used, total_mb=total)
            self.last_sample = s
            self.err_text = ""

            # Ensure peaks length
            if not self.peaks or len(self.peaks) != len(used):
                self.peaks = [0.0 for _ in used]
            for i, u in enumerate(used):
                if u > self.peaks[i]:
                    self.peaks[i] = float(u)

            # History for GPU0
            u0 = float(used[0])
            t0 = float(total[0]) if total[0] > 0 else 1.0
            self.history_used0[self.hist_i] = u0
            self.history_tot0[self.hist_i] = t0
            self.history_t[self.hist_i] = now_t
            self.hist_i = (self.hist_i + 1) % HISTORY_LEN

            # CSV
            self.csv.write_row(s, self.peaks)

        except Exception as e:
            # Don't crash; keep UI running
            self.err_text = str(e)

    def _ui_tick(self):
        now_t = time.time()
        self._poll_if_needed(now_t)
        self._render()
        self.after(int(1000 / FPS), self._ui_tick)

    def _render(self):
        s = self.last_sample
        if s is None:
            self.lbl_now.config(text="Now: -")
            self.lbl_peak.config(text="Peak: -")
            self.lbl_ratio.config(text="Usage: -")
            self.lbl_status.config(text=self.err_text or "Waiting for first sample...")
            self._draw_chart(used_color="#66ccff")
            return

        used0 = s.used_mb[0]
        total0 = s.total_mb[0] if s.total_mb[0] > 0 else 1
        peak0 = int(self.peaks[0]) if self.peaks else used0
        ratio = used0 / total0

        self.lbl_now.config(text=f"Now: {used0} / {total0} MB")
        self.lbl_peak.config(text=f"Peak: {peak0} MB")
        self.lbl_ratio.config(text=f"Usage: {ratio*100:.1f}%")

        status = ""
        if self.err_text:
            status = self.err_text
        elif ratio >= WARN_AT_USED_RATIO:
            status = "Warning: VRAM near full; desktop may stutter under WDDM paging pressure."
        self.lbl_status.config(text=status)

        used_color = "#ff4444" if ratio >= WARN_AT_USED_RATIO else "#66ccff"
        self._draw_chart(used_color=used_color)

    def _draw_chart(self, used_color: str):
        c = self.canvas
        w = c.winfo_width()
        h = c.winfo_height()
        if w <= 2 or h <= 2:
            return

        c.delete("all")

        # Axes padding
        pad_l = 50
        pad_r = 14
        pad_t = 12
        pad_b = 26

        # Determine scale from latest total (GPU0)
        tot = self.history_tot0[(self.hist_i - 1) % HISTORY_LEN]
        max_y = max(1.0, float(tot))

        # grid
        c.create_rectangle(pad_l, pad_t, w - pad_r, h - pad_b, outline="#333333")
        for frac in (0.25, 0.5, 0.75):
            y = pad_t + (h - pad_b - pad_t) * (1 - frac)
            c.create_line(pad_l, y, w - pad_r, y, fill="#222222")
            c.create_text(
                6, y, anchor="w", fill="#aaaaaa",
                text=f"{int(max_y*frac):d}MB", font=("Segoe UI", 9)
            )

        # polyline data (oldest -> newest)
        xs = []
        ys = []
        for k in range(HISTORY_LEN):
            idx = (self.hist_i + k) % HISTORY_LEN
            u = self.history_used0[idx]
            x = pad_l + (w - pad_r - pad_l) * (k / max(1, HISTORY_LEN - 1))
            y = pad_t + (h - pad_b - pad_t) * (1 - (u / max_y))
            xs.append(x)
            ys.append(y)

        # Fill under curve
        pts = []
        for x, y in zip(xs, ys):
            pts.extend([x, y])
        pts.extend([xs[-1], h - pad_b, xs[0], h - pad_b])
        c.create_polygon(*pts, fill="#1b2a33", outline="")

        # Line
        line_pts = []
        for x, y in zip(xs, ys):
            line_pts.extend([x, y])
        c.create_line(*line_pts, fill=used_color, width=2)

        # Current text (top-left)
        idx_latest = (self.hist_i - 1) % HISTORY_LEN
        cur_used = float(self.history_used0[idx_latest])
        cur_tot = float(self.history_tot0[idx_latest])
        c.create_text(
            pad_l + 6, pad_t + 2,
            anchor="nw",
            fill="#dddddd",
            text=f"GPU0 used: {int(cur_used)} / {int(cur_tot)} MB",
            font=("Segoe UI", 10, "bold"),
        )

        # "Total" line
        y_full = pad_t
        c.create_line(pad_l, y_full, w - pad_r, y_full, fill="#444444")
        c.create_text(
            w - pad_r - 4, y_full + 2,
            anchor="ne", fill="#aaaaaa", text="Total", font=("Segoe UI", 9)
        )

        # =========================
        # Floating "current VRAM" label that follows the last point
        # =========================
        x_last = xs[-1]
        y_last = ys[-1]

        # Draw the current point marker
        r = 4
        c.create_oval(
            x_last - r, y_last - r, x_last + r, y_last + r,
            fill=used_color, outline=""
        )

        label_text = f"{int(cur_used)} MB"

        # Compute label position: try above-right; if out of bounds, flip below; also clamp X.
        # We create text first (hidden-ish) to measure bbox accurately.
        tmp_id = c.create_text(
            x_last + 10,
            y_last - 14,  # 固定位置，无动画
            anchor="sw",
            fill="#ffffff",
            text=label_text,
            font=("Segoe UI", 10, "bold"),
        )
        bbox = c.bbox(tmp_id)  # (x1,y1,x2,y2)
        if bbox is None:
            return
        x1, y1, x2, y2 = bbox

        # Background padding
        bg_pad_x = 6
        bg_pad_y = 3

        # Check bounds (plot area)
        left_bound = pad_l
        right_bound = w - pad_r
        top_bound = pad_t
        bottom_bound = h - pad_b

        # If label goes beyond right edge, move to left of point
        dx = 0
        if x2 + bg_pad_x > right_bound:
            dx = (right_bound - (x2 + bg_pad_x))
        if x1 - bg_pad_x < left_bound:
            dx = max(dx, left_bound - (x1 - bg_pad_x))

        # If label goes above top, flip to below the point
        dy = 0
        if y1 - bg_pad_y < top_bound:
            # move it to below the point，无动画
            target_y = y_last + 14
            c.coords(tmp_id, x_last + 10 + dx, target_y)
            bbox = c.bbox(tmp_id)
            if bbox is None:
                return
            x1, y1, x2, y2 = bbox

        # Apply x clamp shift
        if dx != 0:
            cx, cy = c.coords(tmp_id)
            c.coords(tmp_id, cx + dx, cy)
            bbox = c.bbox(tmp_id)
            if bbox is None:
                return
            x1, y1, x2, y2 = bbox

        # Draw rounded-ish background (rectangle) behind text
        bg_id = c.create_rectangle(
            x1 - bg_pad_x, y1 - bg_pad_y, x2 + bg_pad_x, y2 + bg_pad_y,
            fill="#000000", outline="#333333"
        )
        # Ensure background is behind text
        c.tag_lower(bg_id, tmp_id)

        # 已删除引导线相关代码


def main():
    # Basic sanity check early, but don't block UI too long.
    try:
        query_dedicated_vram_mb()
    except Exception as e:
        # We'll still open UI; it will show the error.
        sys.stderr.write(f"[warn] initial nvidia-smi query failed: {e}\n")

    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()