#!/usr/bin/env python3
"""
FrameForge — Windows Desktop ComfyUI Video-to-Frame Automation
Extracts H.264 MP4 frames via FFmpeg, processes each frame through a local
ComfyUI API workflow (pre-configured for Qwen Image 2.1 Edit), and recombines
the edited sequence into an H.264 MP4 preserving the exact original framerate.
"""

import copy
import json
import os
import queue
import random
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from tkinter import filedialog, messagebox
import tkinter as tk

import customtkinter as ctk
import requests
import websocket

# ---------------------------------------------------------------------------
# Pre-configured defaults exported from FrameForge Studio
# ---------------------------------------------------------------------------
DEFAULT_COMFY_URL = "http://127.0.0.1:8188"
DEFAULT_FFMPEG_BIN = "ffmpeg"
DEFAULT_FFPROBE_BIN = "ffprobe"

NODE_MAP = {
    "load_image": "530",
    "save_image": "461",
    "sampler": "459:458",
    "prompt_switch": "459:484",
    "text_generate": "459:500",
    "text_encode": "459:474",
    "compare_nodes": ["472"],
}

DEFAULT_SETTINGS = {
    "positive_prompt": "my custom prompt here.",
    "negative_prompt": "mangled teeth, imperfect teeth, gapped teeth, unclear teeth. unclear eyes. shiny skin, oily skin. smooth skin. ",
    "use_prompt_enhancer": False,
    "seed": 260881277730664,
    "seed_mode": "locked",
    "steps": 25,
    "cfg": 1,
    "denoise": 1,
    "strip_compare_nodes": True,
    "output_prefix": "Qwen_image_2.1",
    "frame_prefix": "frame_",
    "frame_digits": 6,
    "frame_format": "png",
    "crf": 18,
    "preset": "medium",
    "pixel_format": "yuv420p",
    "copy_audio": True,
    "faststart": True,
}

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def resource_path(relative_path: str) -> Path:
    """Resolve bundled data files both in source mode and PyInstaller --onefile."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / relative_path


def parse_rational_fps(fps_str: str) -> float:
    if "/" in fps_str:
        num, den = fps_str.split("/", 1)
        den_f = float(den)
        return float(num) / den_f if den_f > 0 else 24.0
    return float(fps_str) if fps_str else 24.0


def probe_video(ffprobe_bin: str, video_path: str) -> dict:
    cmd = [
        ffprobe_bin,
        "-v", "error",
        "-show_entries", "stream=codec_type,codec_name,r_frame_rate,width,height,nb_frames:format=duration",
        "-of", "json",
        video_path,
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        creationflags=CREATE_NO_WINDOW,
        check=True,
    )
    data = json.loads(proc.stdout)
    streams = data.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v_stream:
        raise RuntimeError("No H.264 / video stream found in the selected MP4 file.")
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    fps_rational = v_stream.get("r_frame_rate") or "24/1"
    fps_float = parse_rational_fps(fps_rational)
    duration = float(data.get("format", {}).get("duration") or 0.0)
    nb_frames_raw = v_stream.get("nb_frames")
    if nb_frames_raw and str(nb_frames_raw).isdigit():
        total_frames = int(nb_frames_raw)
    else:
        total_frames = max(1, int(round(duration * fps_float)))
    return {
        "width": int(v_stream.get("width", 0)),
        "height": int(v_stream.get("height", 0)),
        "codec": v_stream.get("codec_name", "h264"),
        "fps_rational": fps_rational,
        "fps_float": fps_float,
        "duration": duration,
        "total_frames": total_frames,
        "has_audio": has_audio,
    }


def compute_seed(base_seed: int, frame_idx: int, mode: str) -> int:
    if mode == "locked":
        return base_seed
    if mode == "increment":
        return base_seed + max(0, frame_idx - 1)
    return random.randint(1, 2**48 - 1)


def patch_workflow(
    base_workflow: dict,
    uploaded_name: str,
    frame_idx: int,
    prompt_text: str,
    negative_text: str,
    use_enhancer: bool,
    base_seed: int,
    seed_mode: str,
    steps: int,
    cfg: float,
    denoise: float,
    strip_compare: bool,
) -> dict:
    wf = copy.deepcopy(base_workflow)
    frame_seed = compute_seed(base_seed, frame_idx, seed_mode)

    load_id = NODE_MAP["load_image"]
    if load_id in wf:
        wf[load_id]["inputs"]["image"] = uploaded_name

    save_id = NODE_MAP["save_image"]
    if save_id in wf and "filename_prefix" in wf[save_id]["inputs"]:
        wf[save_id]["inputs"]["filename_prefix"] = f"{DEFAULT_SETTINGS['output_prefix']}_f{frame_idx:06d}"

    switch_id = NODE_MAP["prompt_switch"]
    if switch_id in wf:
        wf[switch_id]["inputs"]["switch"] = bool(use_enhancer)
        wf[switch_id]["inputs"]["on_false"] = prompt_text

    gen_id = NODE_MAP["text_generate"]
    if gen_id in wf:
        wf[gen_id]["inputs"]["prompt"] = prompt_text
        if "sampling_mode.seed" in wf[gen_id]["inputs"]:
            wf[gen_id]["inputs"]["sampling_mode.seed"] = frame_seed

    enc_id = NODE_MAP["text_encode"]
    if enc_id in wf:
        if "negative_prompt" in wf[enc_id]["inputs"]:
            wf[enc_id]["inputs"]["negative_prompt"] = negative_text

    sampler_id = NODE_MAP["sampler"]
    if sampler_id in wf:
        wf[sampler_id]["inputs"]["seed"] = frame_seed
        wf[sampler_id]["inputs"]["steps"] = int(steps)
        wf[sampler_id]["inputs"]["cfg"] = float(cfg)
        wf[sampler_id]["inputs"]["denoise"] = float(denoise)

    if strip_compare:
        for cid in NODE_MAP["compare_nodes"]:
            wf.pop(cid, None)

    return wf


class ComfyUIClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.client_id = str(uuid.uuid4())

    def test_connection(self) -> dict:
        resp = requests.get(f"{self.base_url}/system_stats", timeout=5)
        resp.raise_for_status()
        return resp.json()

    def interrupt(self):
        try:
            requests.post(f"{self.base_url}/interrupt", timeout=3)
        except Exception:
            pass

    def upload_frame(self, frame_path: Path) -> str:
        with open(frame_path, "rb") as fh:
            files = {"image": (frame_path.name, fh, "image/png")}
            data = {"overwrite": "true", "type": "input"}
            resp = requests.post(f"{self.base_url}/upload/image", files=files, data=data, timeout=60)
            resp.raise_for_status()
            payload = resp.json()
            subfolder = payload.get("subfolder", "")
            name = payload["name"]
            return f"{subfolder}/{name}" if subfolder else name

    def run_workflow_and_download(
        self,
        workflow: dict,
        save_node_id: str,
        output_path: Path,
        on_step_progress,
        cancel_event: threading.Event,
    ):
        parsed = urllib.parse.urlparse(self.base_url)
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        ws_url = f"{ws_scheme}://{parsed.netloc}/ws?clientId={self.client_id}"

        ws = websocket.create_connection(ws_url, timeout=30)
        ws.settimeout(1.0)
        try:
            resp = requests.post(
                f"{self.base_url}/prompt",
                json={"prompt": workflow, "client_id": self.client_id},
                timeout=30,
            )
            resp.raise_for_status()
            prompt_id = resp.json()["prompt_id"]

            while True:
                if cancel_event.is_set():
                    self.interrupt()
                    raise InterruptedError("Cancelled by user.")
                try:
                    raw_msg = ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                if isinstance(raw_msg, bytes):
                    continue
                msg = json.loads(raw_msg)
                msg_type = msg.get("type")
                data = msg.get("data", {})

                if msg_type == "progress" and data.get("prompt_id") in (None, prompt_id):
                    val = int(data.get("value", 0))
                    mx = max(1, int(data.get("max", 1)))
                    on_step_progress(val, mx)
                elif msg_type == "execution_error" and data.get("prompt_id") == prompt_id:
                    raise RuntimeError(data.get("exception_message", "ComfyUI execution error"))
                elif msg_type == "executing" and data.get("prompt_id") == prompt_id:
                    if data.get("node") is None:
                        break
        finally:
            ws.close()

        hist_resp = requests.get(f"{self.base_url}/history/{prompt_id}", timeout=30)
        hist_resp.raise_for_status()
        history = hist_resp.json().get(prompt_id, {})
        outputs = history.get("outputs", {})

        target_images = outputs.get(save_node_id, {}).get("images", [])
        if not target_images:
            # Fallback to first node containing saved images
            for node_out in outputs.values():
                if node_out.get("images"):
                    target_images = node_out["images"]
                    break
        if not target_images:
            raise RuntimeError(f"No output images found from ComfyUI node {save_node_id}.")

        img_meta = target_images[0]
        params = urllib.parse.urlencode({
            "filename": img_meta["filename"],
            "subfolder": img_meta.get("subfolder", ""),
            "type": img_meta.get("type", "output"),
        })
        img_resp = requests.get(f"{self.base_url}/view?{params}", timeout=60)
        img_resp.raise_for_status()
        output_path.write_bytes(img_resp.content)


class FrameForgeApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title("FrameForge — ComfyUI Video Automation")
        self.geometry("980x760")
        self.minsize(860, 680)

        self.ui_queue: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.active_proc = None
        self.worker_thread = None

        self.workflow_path = resource_path("workflow_api.json")
        self.workflow_data = self._load_workflow_file(self.workflow_path)

        self._build_ui()
        self.after(80, self._poll_ui_queue)

    def _load_workflow_file(self, path: Path) -> dict:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        return {}

    def _build_ui(self):
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(3, weight=1)

        # Header
        header = ctk.CTkFrame(self, corner_radius=0, fg_color="#11161F")
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            header,
            text="FrameForge — Local ComfyUI Video Pipeline",
            font=ctk.CTkFont(size=20, weight="bold"),
        ).grid(row=0, column=0, sticky="w", padx=20, pady=(14, 2))
        ctk.CTkLabel(
            header,
            text="H.264 MP4 Frame Extraction -> ComfyUI API Batch Edit -> Exact-FPS H.264 Recombination",
            text_color="#8B9BB0",
            font=ctk.CTkFont(size=12),
        ).grid(row=1, column=0, sticky="w", padx=20, pady=(0, 14))

        # Inputs Card
        inputs_frame = ctk.CTkFrame(self, fg_color="#151B23", border_width=1, border_color="#263040")
        inputs_frame.grid(row=1, column=0, sticky="ew", padx=20, pady=(14, 10))
        inputs_frame.grid_columnconfigure(1, weight=1)

        # Input Video
        ctk.CTkLabel(inputs_frame, text="Input Video (MP4):").grid(row=0, column=0, sticky="w", padx=14, pady=(12, 6))
        self.video_var = tk.StringVar()
        ctk.CTkEntry(inputs_frame, textvariable=self.video_var, placeholder_text="Select an H.264 .mp4 file...").grid(
            row=0, column=1, sticky="ew", padx=8, pady=(12, 6)
        )
        ctk.CTkButton(inputs_frame, text="Browse Video", width=120, command=self._browse_video).grid(
            row=0, column=2, padx=(0, 14), pady=(12, 6)
        )

        # Output Folder
        ctk.CTkLabel(inputs_frame, text="Output Folder:").grid(row=1, column=0, sticky="w", padx=14, pady=6)
        self.out_dir_var = tk.StringVar(value=str(Path.home() / "Videos" / "FrameForge_Output"))
        ctk.CTkEntry(inputs_frame, textvariable=self.out_dir_var).grid(row=1, column=1, sticky="ew", padx=8, pady=6)
        ctk.CTkButton(inputs_frame, text="Browse Folder", width=120, command=self._browse_output).grid(
            row=1, column=2, padx=(0, 14), pady=6
        )

        # ComfyUI URL + Workflow JSON
        ctk.CTkLabel(inputs_frame, text="ComfyUI Server URL:").grid(row=2, column=0, sticky="w", padx=14, pady=6)
        self.url_var = tk.StringVar(value=DEFAULT_COMFY_URL)
        ctk.CTkEntry(inputs_frame, textvariable=self.url_var).grid(row=2, column=1, sticky="ew", padx=8, pady=6)
        ctk.CTkButton(inputs_frame, text="Test ComfyUI", width=120, command=self._test_comfy).grid(
            row=2, column=2, padx=(0, 14), pady=6
        )

        # Prompt
        ctk.CTkLabel(inputs_frame, text="Edit Prompt:").grid(row=3, column=0, sticky="nw", padx=14, pady=6)
        self.prompt_box = ctk.CTkTextbox(inputs_frame, height=62)
        self.prompt_box.insert("1.0", DEFAULT_SETTINGS["positive_prompt"])
        self.prompt_box.grid(row=3, column=1, columnspan=2, sticky="ew", padx=(8, 14), pady=6)

        # Options Row
        opts = ctk.CTkFrame(inputs_frame, fg_color="transparent")
        opts.grid(row=4, column=0, columnspan=3, sticky="ew", padx=14, pady=(4, 12))
        self.enhancer_var = tk.BooleanVar(value=DEFAULT_SETTINGS["use_prompt_enhancer"])
        ctk.CTkCheckBox(opts, text="Qwen Prompt Enhancer", variable=self.enhancer_var).pack(side="left", padx=(0, 16))
        self.audio_var = tk.BooleanVar(value=DEFAULT_SETTINGS["copy_audio"])
        ctk.CTkCheckBox(opts, text="Preserve Original Audio", variable=self.audio_var).pack(side="left", padx=(0, 16))
        self.resume_var = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(opts, text="Resume Existing Frames", variable=self.resume_var).pack(side="left", padx=(0, 16))

        ctk.CTkLabel(opts, text="Seed Mode:").pack(side="left", padx=(8, 6))
        self.seed_mode_var = tk.StringVar(value=DEFAULT_SETTINGS["seed_mode"])
        ctk.CTkOptionMenu(opts, values=["locked", "increment", "random"], variable=self.seed_mode_var, width=110).pack(
            side="left"
        )

        # Progress Stages Panel
        stages_frame = ctk.CTkFrame(self, fg_color="#151B23", border_width=1, border_color="#263040")
        stages_frame.grid(row=2, column=0, sticky="ew", padx=20, pady=8)
        stages_frame.grid_columnconfigure(0, weight=1)

        self.s1_label, self.s1_bar = self._make_stage_row(stages_frame, 0, "Stage 1: FFmpeg Frame Extraction")
        self.s2_label, self.s2_bar = self._make_stage_row(stages_frame, 1, "Stage 2: ComfyUI Batch Processing")
        self.s2_sub_label, self.s2_sub_bar = self._make_stage_row(
            stages_frame, 2, "Current Frame KSampler Progress", small=True
        )
        self.s3_label, self.s3_bar = self._make_stage_row(stages_frame, 3, "Stage 3: FFmpeg H.264 Recombination")

        # Action Bar + Activity Log
        bottom = ctk.CTkFrame(self, fg_color="#151B23", border_width=1, border_color="#263040")
        bottom.grid(row=3, column=0, sticky="nsew", padx=20, pady=(8, 18))
        bottom.grid_columnconfigure(0, weight=1)
        bottom.grid_rowconfigure(1, weight=1)

        controls = ctk.CTkFrame(bottom, fg_color="transparent")
        controls.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 8))
        self.start_btn = ctk.CTkButton(controls, text="Start Automation Pipeline", width=210, command=self._start_pipeline)
        self.start_btn.pack(side="left")
        self.cancel_btn = ctk.CTkButton(
            controls,
            text="Cancel",
            width=100,
            fg_color="#3B1F24",
            hover_color="#592830",
            state="disabled",
            command=self._cancel_pipeline,
        )
        self.cancel_btn.pack(side="left", padx=10)
        self.meta_label = ctk.CTkLabel(controls, text="Select an H.264 MP4 video to begin.", text_color="#8B9BB0")
        self.meta_label.pack(side="right")

        self.log_box = ctk.CTkTextbox(bottom, font=ctk.CTkFont(family="Consolas", size=12))
        self.log_box.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 14))
        self.log_box.configure(state="disabled")

    def _make_stage_row(self, parent, row: int, title: str, small: bool = False):
        wrap = ctk.CTkFrame(parent, fg_color="transparent")
        wrap.grid(row=row, column=0, sticky="ew", padx=14, pady=(8 if row == 0 else 4, 8 if row == 3 else 4))
        wrap.grid_columnconfigure(0, weight=1)
        lbl = ctk.CTkLabel(
            wrap,
            text=f"{title} — Waiting",
            anchor="w",
            text_color="#94A3B8" if small else "#E6EDF3",
            font=ctk.CTkFont(size=12 if small else 13, weight="normal" if small else "bold"),
        )
        lbl.grid(row=0, column=0, sticky="w", pady=(0, 4))
        bar = ctk.CTkProgressBar(wrap, height=8 if small else 12)
        bar.set(0)
        bar.grid(row=1, column=0, sticky="ew")
        return lbl, bar

    def _log(self, text: str):
        ts = time.strftime("%H:%M:%S")
        self.ui_queue.put(("log", f"[{ts}] {text}\n"))

    def _set_stage(self, stage: str, progress: float, label_text: str):
        self.ui_queue.put(("stage", stage, max(0.0, min(1.0, progress)), label_text))

    def _poll_ui_queue(self):
        while not self.ui_queue.empty():
            item = self.ui_queue.get_nowait()
            kind = item[0]
            if kind == "log":
                self.log_box.configure(state="normal")
                self.log_box.insert("end", item[1])
                self.log_box.see("end")
                self.log_box.configure(state="disabled")
            elif kind == "stage":
                _, stage, frac, text = item
                mapping = {
                    "s1": (self.s1_label, self.s1_bar),
                    "s2": (self.s2_label, self.s2_bar),
                    "s2_sub": (self.s2_sub_label, self.s2_sub_bar),
                    "s3": (self.s3_label, self.s3_bar),
                }
                lbl, bar = mapping[stage]
                lbl.configure(text=text)
                bar.set(frac)
            elif kind == "done":
                self.start_btn.configure(state="normal")
                self.cancel_btn.configure(state="disabled")
            elif kind == "meta":
                self.meta_label.configure(text=item[1])
        self.after(80, self._poll_ui_queue)

    def _browse_video(self):
        path = filedialog.askopenfilename(
            title="Select Input H.264 MP4 Video",
            filetypes=[("MP4 Video Files", "*.mp4"), ("All Files", "*.*")],
        )
        if path:
            self.video_var.set(path)
            try:
                info = probe_video(DEFAULT_FFPROBE_BIN, path)
                summary = (
                    f"{info['width']}x{info['height']} · {info['fps_float']:.3f} fps "
                    f"({info['fps_rational']}) · {info['total_frames']} frames"
                )
                self.meta_label.configure(text=summary)
                self._log(f"Loaded video: {Path(path).name} ({summary})")
            except Exception as exc:
                self._log(f"Warning: ffprobe failed ({exc}). Ensure FFmpeg/FFprobe are installed in PATH.")

    def _browse_output(self):
        folder = filedialog.askdirectory(title="Select Output Working Directory")
        if folder:
            self.out_dir_var.set(folder)

    def _test_comfy(self):
        url = self.url_var.get().strip()
        try:
            stats = ComfyUIClient(url).test_connection()
            devices = stats.get("devices", [])
            gpu = devices[0].get("name", "GPU detected") if devices else "Connected"
            self._log(f"ComfyUI connection OK at {url} ({gpu})")
            messagebox.showinfo("ComfyUI Connected", f"Successfully connected to {url}\n{gpu}")
        except Exception as exc:
            self._log(f"ComfyUI connection failed: {exc}")
            messagebox.showerror("Connection Failed", f"Could not reach ComfyUI at {url}:\n{exc}")

    def _cancel_pipeline(self):
        self.cancel_event.set()
        if self.active_proc and self.active_proc.poll() is None:
            try:
                self.active_proc.terminate()
            except Exception:
                pass
        self._log("Cancellation requested. Stopping active stage...")

    def _start_pipeline(self):
        video_path = self.video_var.get().strip()
        out_root = self.out_dir_var.get().strip()
        if not video_path or not Path(video_path).is_file():
            messagebox.showwarning("Input Required", "Please select a valid H.264 MP4 video file first.")
            return
        if not out_root:
            messagebox.showwarning("Output Required", "Please choose an output folder.")
            return
        if not self.workflow_data:
            messagebox.showerror("Missing Workflow", "workflow_api.json could not be loaded.")
            return

        self.cancel_event.clear()
        self.start_btn.configure(state="disabled")
        self.cancel_btn.configure(state="normal")
        self._set_stage("s1", 0, "Stage 1: FFmpeg Frame Extraction — Starting...")
        self._set_stage("s2", 0, "Stage 2: ComfyUI Batch Processing — Queued")
        self._set_stage("s2_sub", 0, "Current Frame KSampler Progress — Idle")
        self._set_stage("s3", 0, "Stage 3: FFmpeg H.264 Recombination — Queued")

        self.worker_thread = threading.Thread(
            target=self._run_pipeline_worker,
            args=(video_path, out_root),
            daemon=True,
        )
        self.worker_thread.start()

    def _run_ffmpeg_with_progress(self, cmd: list, total_frames: int, stage_key: str, prefix_title: str):
        self.active_proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=CREATE_NO_WINDOW,
        )
        assert self.active_proc.stdout is not None
        progress_keys = (
            "frame=", "fps=", "stream_", "bitrate=", "total_size=",
            "out_time_us=", "out_time_ms=", "out_time=", "dup_frames=",
            "drop_frames=", "speed=", "progress=",
        )
        diag_lines = []
        for raw_line in self.active_proc.stdout:
            if self.cancel_event.is_set():
                self.active_proc.terminate()
                raise InterruptedError("Cancelled during FFmpeg step.")
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("frame="):
                val = line.split("=", 1)[1].strip()
                if val.isdigit():
                    done = int(val)
                    frac = min(0.99, done / max(1, total_frames))
                    self._set_stage(
                        stage_key,
                        frac,
                        f"{prefix_title} — Frame {done:,} / {total_frames:,} ({int(frac * 100)}%)",
                    )
            elif not line.startswith(progress_keys):
                diag_lines.append(line)
                if len(diag_lines) > 12:
                    diag_lines.pop(0)
        rc = self.active_proc.wait()
        self.active_proc = None
        if rc != 0:
            detail = " | ".join(diag_lines[-4:]) if diag_lines else "No error output captured."
            raise RuntimeError(f"FFmpeg exited with code {rc}: {detail}")

    def _run_pipeline_worker(self, video_path: str, out_root: str):
        try:
            src = Path(video_path)
            safe_stem = src.stem[:60].strip(" .") or "video"
            work_dir = Path(out_root) / safe_stem
            raw_dir = work_dir / "01_extracted_frames"
            edited_dir = work_dir / "02_edited_frames"
            raw_dir.mkdir(parents=True, exist_ok=True)
            edited_dir.mkdir(parents=True, exist_ok=True)

            # Probe video
            self._log(f"Probing source stream with {DEFAULT_FFPROBE_BIN}...")
            info = probe_video(DEFAULT_FFPROBE_BIN, str(src))
            fps_rational = info["fps_rational"]
            total_frames = info["total_frames"]
            self._log(
                f"Detected {info['codec']} {info['width']}x{info['height']} @ "
                f"{info['fps_float']:.3f} fps ({fps_rational}), ~{total_frames} frames."
            )

            # STAGE 1: Extract frames
            digits = DEFAULT_SETTINGS["frame_digits"]
            fmt = DEFAULT_SETTINGS["frame_format"]
            prefix = DEFAULT_SETTINGS["frame_prefix"]
            pattern = f"{prefix}%0{digits}d.{fmt}"

            extract_cmd = [
                DEFAULT_FFMPEG_BIN,
                "-y",
                "-i", str(src),
                "-fps_mode", "passthrough",
                "-progress", "pipe:1",
                "-nostats",
            ]
            if fmt == "jpg":
                extract_cmd += ["-q:v", "2"]
            extract_cmd.append(str(raw_dir / pattern))

            self._log("Stage 1: Extracting numbered frames with FFmpeg...")
            self._run_ffmpeg_with_progress(
                extract_cmd, total_frames, "s1", "Stage 1: FFmpeg Frame Extraction"
            )
            extracted_files = sorted(raw_dir.glob(f"{prefix}*.{fmt}"))
            actual_total = len(extracted_files)
            if actual_total == 0:
                raise RuntimeError("FFmpeg extracted 0 frames from the input video.")
            self._set_stage(
                "s1",
                1.0,
                f"Stage 1: FFmpeg Frame Extraction — Completed ({actual_total:,} frames)",
            )
            self._log(f"Stage 1 complete: {actual_total:,} frames extracted to {raw_dir}")

            # STAGE 2: ComfyUI Batch Processing
            client = ComfyUIClient(self.url_var.get().strip())
            prompt_text = self.prompt_box.get("1.0", "end").strip()
            use_enhancer = self.enhancer_var.get()
            seed_mode = self.seed_mode_var.get()
            resume_enabled = self.resume_var.get()

            self._log(f"Stage 2: Processing {actual_total:,} frames via ComfyUI API...")
            for idx, frame_file in enumerate(extracted_files, start=1):
                if self.cancel_event.is_set():
                    raise InterruptedError("Cancelled by user.")

                target_out = edited_dir / frame_file.name
                if resume_enabled and target_out.exists() and target_out.stat().st_size > 0:
                    frac = idx / actual_total
                    self._set_stage(
                        "s2",
                        frac,
                        f"Stage 2: ComfyUI Batch Processing — Skipped existing {idx:,}/{actual_total:,} ({int(frac * 100)}%)",
                    )
                    continue

                self._set_stage(
                    "s2",
                    (idx - 1) / actual_total,
                    f"Stage 2: ComfyUI Batch Processing — Frame {idx:,}/{actual_total:,} ({frame_file.name})",
                )
                self._set_stage("s2_sub", 0.0, f"Current Frame ({frame_file.name}) — Uploading...")

                uploaded_name = client.upload_frame(frame_file)
                patched = patch_workflow(
                    self.workflow_data,
                    uploaded_name=uploaded_name,
                    frame_idx=idx,
                    prompt_text=prompt_text,
                    negative_text=DEFAULT_SETTINGS["negative_prompt"],
                    use_enhancer=use_enhancer,
                    base_seed=DEFAULT_SETTINGS["seed"],
                    seed_mode=seed_mode,
                    steps=DEFAULT_SETTINGS["steps"],
                    cfg=DEFAULT_SETTINGS["cfg"],
                    denoise=DEFAULT_SETTINGS["denoise"],
                    strip_compare=DEFAULT_SETTINGS["strip_compare_nodes"],
                )

                def on_step(step_val: int, step_max: int, fname: str = frame_file.name):
                    self._set_stage(
                        "s2_sub",
                        step_val / max(1, step_max),
                        f"Current Frame ({fname}) — KSampler Step {step_val}/{step_max}",
                    )

                client.run_workflow_and_download(
                    workflow=patched,
                    save_node_id=NODE_MAP["save_image"],
                    output_path=target_out,
                    on_step_progress=on_step,
                    cancel_event=self.cancel_event,
                )

                frac = idx / actual_total
                self._set_stage(
                    "s2",
                    frac,
                    f"Stage 2: ComfyUI Batch Processing — Completed {idx:,}/{actual_total:,} ({int(frac * 100)}%)",
                )

            self._set_stage("s2_sub", 1.0, "Current Frame KSampler Progress — All frames finished")
            self._log("Stage 2 complete: All frames edited via ComfyUI.")

            # STAGE 3: Recombine into H.264 MP4 preserving exact original framerate
            output_video = work_dir / f"{safe_stem}_comfyui_edited.mp4"
            recombine_cmd = [
                DEFAULT_FFMPEG_BIN,
                "-y",
                "-framerate", fps_rational,
                "-i", str(edited_dir / pattern),
            ]
            include_audio = self.audio_var.get() and info["has_audio"]
            if include_audio:
                recombine_cmd += ["-i", str(src), "-map", "0:v:0", "-map", "1:a:0?"]
            else:
                recombine_cmd += ["-map", "0:v:0"]

            recombine_cmd += [
                "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-c:v", "libx264",
                "-preset", DEFAULT_SETTINGS["preset"],
                "-crf", str(DEFAULT_SETTINGS["crf"]),
                "-pix_fmt", DEFAULT_SETTINGS["pixel_format"],
                "-r", fps_rational,
            ]
            if include_audio:
                recombine_cmd += ["-c:a", "copy", "-shortest"]
            if DEFAULT_SETTINGS["faststart"]:
                recombine_cmd += ["-movflags", "+faststart"]

            recombine_cmd += ["-progress", "pipe:1", "-nostats", str(output_video)]

            self._log(f"Stage 3: Encoding H.264 MP4 at exact source framerate ({fps_rational})...")
            self._run_ffmpeg_with_progress(
                recombine_cmd, actual_total, "s3", "Stage 3: FFmpeg H.264 Recombination"
            )
            self._set_stage(
                "s3",
                1.0,
                f"Stage 3: FFmpeg H.264 Recombination — Complete ({output_video.name})",
            )
            self._log(f"Pipeline finished! Saved final video to: {output_video}")
        except InterruptedError:
            self._log("Pipeline cancelled cleanly.")
        except Exception as exc:
            self._log(f"ERROR: {exc}")
        finally:
            self.ui_queue.put(("done",))


if __name__ == "__main__":
    app = FrameForgeApp()
    app.mainloop()
