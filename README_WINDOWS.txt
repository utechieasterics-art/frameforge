FrameForge — Standalone Windows Executable Package
==================================================

Pre-configured for your ComfyUI Qwen Image 2.1 workflow:
- Input LoadImage Node:  530
- Output Save Node:      461
- Prompt Switch Node:    459:484 (Enhancer: OFF)
- KSampler Node:         459:458 (Steps: 25, CFG: 1, Seed Mode: locked)
- Output Encoding:       H.264 (libx264), CRF 18, Preset medium, yuv420p, Exact Source FPS

Prerequisites on Windows:
1. FFmpeg & FFprobe:
   Install FFmpeg (e.g. "winget install Gyan.FFmpeg" in PowerShell) so both
   ffmpeg.exe and ffprobe.exe are available in PATH, OR drop ffmpeg.exe and
   ffprobe.exe directly next to FrameForge.exe.
2. Local ComfyUI Server:
   Start ComfyUI locally at http://127.0.0.1:8188 with all required Qwen Image 2.1
   models installed (qwen_image_2.1_int8_convrot.safetensors,
   qwen3vl_8b_int8_convrot.safetensors, qwen_image_2.1_vae_bf16.safetensors).

How to Build the Standalone .exe:
1. Extract all files from this ZIP into a folder (e.g. C:\FrameForge).
2. Double-click "build_windows_exe.bat".
3. Wait 1–2 minutes for PyInstaller to compile dist\FrameForge.exe.
4. Launch dist\FrameForge.exe, select any H.264 .mp4 file, verify ComfyUI
   connection, and click "Start Automation Pipeline".

Optional (Run Immediately Without Building .exe):
- Double-click "run_without_build.bat" to launch the desktop GUI directly.
