#!/usr/bin/env python3
"""
Mass Image Conversion App (GUI)
--------------------------------
A simple, robust batch image converter with a Tkinter GUI.

Features:
- Convert a single file or an entire folder (optionally recursive)
- Choose target format: PNG, JPEG, WEBP, TIFF, BMP, GIF
- Quality control for JPEG/WEBP, compression tune for PNG
- Option to keep basic EXIF metadata (when supported)
- Skip existing files, add suffix to converted names
- Progress bar + live log output
- Non-blocking UI via background worker thread

Requirements:
- Python 3.8+
- Pillow (pip install pillow)

Run:
    python image_batch_converter.py
"""

import os
import sys
import threading
import queue
from pathlib import Path
from typing import List, Tuple
from dataclasses import dataclass

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    TK_AVAILABLE = True
except Exception:
    TK_AVAILABLE = False

from PIL import Image, UnidentifiedImageError

SUPPORTED_EXTS = {'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.tif', '.tiff', '.gif'}
TARGET_FORMATS = ['PNG', 'JPEG', 'WEBP', 'TIFF', 'BMP', 'GIF']
DEFAULT_SUFFIX = '_conv'

@dataclass
class SaveOptions:
    target_format: str
    quality: int
    png_compress_level: int
    keep_metadata: bool
    background_for_opaque: str  # hex color like "#FFFFFF" used when removing alpha for JPEG etc.
    skip_existing: bool
    add_suffix: str

def list_images_in_dir(root: Path, recursive: bool) -> List[Path]:
    if not root.exists():
        return []
    files = []
    if root.is_file():
        if root.suffix.lower() in SUPPORTED_EXTS:
            files.append(root)
    else:
        if recursive:
            for p in root.rglob('*'):
                if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS:
                    files.append(p)
        else:
            for p in root.glob('*'):
                if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS:
                    files.append(p)
    return files

def resolve_save_path(src: Path, out_dir: Path, fmt: str, add_suffix: str) -> Path:
    # Stem + suffix + new extension
    suffix = add_suffix or ''
    new_ext = '.' + fmt.lower()
    return out_dir.joinpath(f"{src.stem}{suffix}{new_ext}")

def convert_image(
    src: Path,
    dst: Path,
    opts: SaveOptions,
) -> Tuple[bool, str]:
    """Return (success, message)."""
    try:
        with Image.open(src) as im:
            # Handle alpha or palette when target doesn't support transparency
            fmt = opts.target_format.upper()
            save_kwargs = {}
            exif_bytes = im.info.get("exif")
            if opts.keep_metadata and exif_bytes:
                # Only some formats support EXIF; Pillow will ignore when unsupported.
                save_kwargs['exif'] = exif_bytes

            # Mode conversions depending on target
            needs_opaque = fmt in ('JPEG', 'BMP', 'TIFF') and im.mode in ('RGBA', 'LA', 'P')
            if fmt == 'GIF':
                # GIF prefers palette; Pillow will handle conversion automatically,
                # but convert from RGBA to P to keep size reasonable
                if im.mode not in ('P', 'L'):
                    im = im.convert('P', palette=Image.ADAPTIVE)
            elif needs_opaque:
                # Composite over background for formats that don't support alpha
                if im.mode in ('RGBA', 'LA'):
                    bg = Image.new('RGBA', im.size, opts.background_for_opaque)
                    bg.paste(im, mask=im.split()[-1])  # use alpha channel as mask
                    im = bg.convert('RGB')
                elif im.mode == 'P':
                    im = im.convert('RGB')
                else:
                    im = im.convert('RGB')
            elif fmt in ('PNG', 'WEBP') and im.mode == 'P':
                # Avoid banding from palette in PNG/WEBP
                im = im.convert('RGBA')

            # Save parameters per format
            if fmt == 'JPEG':
                save_kwargs.update(dict(quality=opts.quality, optimize=True, progressive=True, subsampling=0))
            elif fmt == 'WEBP':
                save_kwargs.update(dict(quality=opts.quality, method=6))
            elif fmt == 'PNG':
                # Pillow compress_level: 0 (none) .. 9 (max).  png_compress_level slider maps 0..9.
                save_kwargs.update(dict(optimize=True, compress_level=opts.png_compress_level))
            elif fmt == 'TIFF':
                # Use deflate compression by default
                save_kwargs.update(dict(compression='tiff_deflate'))
            # BMP / GIF: usually no extra kwargs needed

            # Ensure output dir exists
            dst.parent.mkdir(parents=True, exist_ok=True)

            im.save(dst, format=fmt, **save_kwargs)
        return True, f"Converted: {src.name} -> {dst.name}"
    except UnidentifiedImageError:
        return False, f"Skipped (unrecognized image): {src}"
    except OSError as e:
        return False, f"Error processing {src.name}: {e}"
    except Exception as e:
        return False, f"Unexpected error on {src.name}: {e}"

class ConverterWorker(threading.Thread):
    def __init__(self, files: List[Path], out_dir: Path, opts: SaveOptions, log_q: queue.Queue, progress_q: queue.Queue):
        super().__init__(daemon=True)
        self.files = files
        self.out_dir = out_dir
        self.opts = opts
        self.log_q = log_q
        self.progress_q = progress_q

    def run(self):
        total = len(self.files)
        done = 0
        successes = 0
        for src in self.files:
            dst = resolve_save_path(src, self.out_dir, self.opts.target_format, self.opts.add_suffix)
            if self.opts.skip_existing and dst.exists():
                self.log_q.put(f"Skipped (exists): {dst.name}")
                done += 1
                self.progress_q.put((done, total, successes))
                continue

            ok, msg = convert_image(src, dst, self.opts)
            if ok:
                successes += 1
            self.log_q.put(msg)
            done += 1
            self.progress_q.put((done, total, successes))

        self.log_q.put(f"\nFinished. {successes}/{total} converted successfully.")

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Mass Image Converter")
        self.geometry("740x620")
        self.minsize(720, 600)

        self.log_q = queue.Queue()
        self.progress_q = queue.Queue()
        self.worker = None

        self._make_widgets()
        self._after_poll()

    def _make_widgets(self):
        pad = 8

        # Input path row
        frm_in = ttk.LabelFrame(self, text="Input")
        frm_in.pack(fill="x", padx=pad, pady=(pad, 0))

        self.var_input = tk.StringVar()
        ent_in = ttk.Entry(frm_in, textvariable=self.var_input)
        ent_in.pack(side="left", fill="x", expand=True, padx=(pad, 4), pady=pad)

        ttk.Button(frm_in, text="Choose File", command=self.choose_file).pack(side="left", padx=4, pady=pad)
        ttk.Button(frm_in, text="Choose Folder", command=self.choose_folder).pack(side="left", padx=4, pady=pad)

        self.var_recursive = tk.BooleanVar(value=True)
        ttk.Checkbutton(frm_in, text="Recurse subfolders", variable=self.var_recursive).pack(side="left", padx=4, pady=pad)

        # Output path row
        frm_out = ttk.LabelFrame(self, text="Output")
        frm_out.pack(fill="x", padx=pad, pady=(pad, 0))

        self.var_outdir = tk.StringVar()
        ent_out = ttk.Entry(frm_out, textvariable=self.var_outdir)
        ent_out.pack(side="left", fill="x", expand=True, padx=(pad, 4), pady=pad)
        ttk.Button(frm_out, text="Choose Output Folder", command=self.choose_outdir).pack(side="left", padx=4, pady=pad)

        self.var_skip = tk.BooleanVar(value=True)
        ttk.Checkbutton(frm_out, text="Skip if file exists", variable=self.var_skip).pack(side="left", padx=4, pady=pad)

        # Conversion options
        frm_opts = ttk.LabelFrame(self, text="Conversion Options")
        frm_opts.pack(fill="x", padx=pad, pady=(pad, 0))

        ttk.Label(frm_opts, text="Target format:").grid(row=0, column=0, sticky="w", padx=pad, pady=(pad, 4))
        self.var_format = tk.StringVar(value="PNG")
        cmb = ttk.Combobox(frm_opts, textvariable=self.var_format, values=TARGET_FORMATS, state="readonly", width=10)
        cmb.grid(row=0, column=1, sticky="w", padx=(0, pad), pady=(pad, 4))

        ttk.Label(frm_opts, text="Quality (JPEG/WEBP):").grid(row=0, column=2, sticky="w", padx=pad, pady=(pad, 4))
        self.var_quality = tk.IntVar(value=95)
        sld_q = ttk.Scale(frm_opts, from_=10, to=100, orient="horizontal", variable=self.var_quality)
        sld_q.grid(row=0, column=3, sticky="we", padx=(0, pad), pady=(pad, 4))

        ttk.Label(frm_opts, text="PNG Compression:").grid(row=1, column=0, sticky="w", padx=pad, pady=4)
        self.var_png_comp = tk.IntVar(value=6)
        sld_png = ttk.Scale(frm_opts, from_=0, to=9, orient="horizontal", variable=self.var_png_comp)
        sld_png.grid(row=1, column=1, sticky="we", padx=(0, pad), pady=4)

        ttk.Label(frm_opts, text="Suffix:").grid(row=1, column=2, sticky="w", padx=pad, pady=4)
        self.var_suffix = tk.StringVar(value=DEFAULT_SUFFIX)
        ent_suffix = ttk.Entry(frm_opts, textvariable=self.var_suffix, width=12)
        ent_suffix.grid(row=1, column=3, sticky="w", padx=(0, pad), pady=4)

        self.var_keep_meta = tk.BooleanVar(value=True)
        ttk.Checkbutton(frm_opts, text="Keep EXIF metadata (when possible)", variable=self.var_keep_meta)\
            .grid(row=2, column=0, columnspan=2, sticky="w", padx=pad, pady=4)

        ttk.Label(frm_opts, text="Background for alpha → opaque:").grid(row=2, column=2, sticky="w", padx=pad, pady=4)
        self.var_bg = tk.StringVar(value="#FFFFFF")
        ent_bg = ttk.Entry(frm_opts, textvariable=self.var_bg, width=10)
        ent_bg.grid(row=2, column=3, sticky="w", padx=(0, pad), pady=4)

        frm_opts.columnconfigure(3, weight=1)  # allow right-most widgets to stretch

        # Actions
        frm_actions = ttk.Frame(self)
        frm_actions.pack(fill="x", padx=pad, pady=(pad, 0))

        self.btn_convert = ttk.Button(frm_actions, text="Convert", command=self.start_convert)
        self.btn_convert.pack(side="left", padx=(pad, 4), pady=4)

        self.var_count_label = tk.StringVar(value="No files selected yet")
        ttk.Label(frm_actions, textvariable=self.var_count_label).pack(side="left", padx=4, pady=4)

        # Progress
        frm_prog = ttk.Frame(self)
        frm_prog.pack(fill="x", padx=pad, pady=(pad, 0))

        self.progress = ttk.Progressbar(frm_prog, mode='determinate', maximum=100)
        self.progress.pack(fill="x", padx=(pad, pad), pady=4)

        # Log output
        frm_log = ttk.LabelFrame(self, text="Log")
        frm_log.pack(fill="both", expand=True, padx=pad, pady=(pad, pad))

        self.txt = tk.Text(frm_log, height=14, wrap="word")
        self.txt.pack(side="left", fill="both", expand=True, padx=(pad, 0), pady=(pad, pad))

        vsb = ttk.Scrollbar(frm_log, orient="vertical", command=self.txt.yview)
        vsb.pack(side="right", fill="y", padx=(0, pad), pady=(pad, pad))
        self.txt['yscrollcommand'] = vsb.set

        # Bind events
        self.var_input.trace_add('write', lambda *args: self.update_count_label())

    def choose_file(self):
        path = filedialog.askopenfilename(
            title="Choose an image file",
            filetypes=[("Image files", "*.jpg *.jpeg *.png *.webp *.bmp *.tif *.tiff *.gif"), ("All files", "*.*")],
        )
        if path:
            self.var_input.set(path)

    def choose_folder(self):
        path = filedialog.askdirectory(title="Choose a folder with images")
        if path:
            self.var_input.set(path)

    def choose_outdir(self):
        path = filedialog.askdirectory(title="Choose output folder")
        if path:
            self.var_outdir.set(path)

    def update_count_label(self):
        inp = self.var_input.get().strip()
        if not inp:
            self.var_count_label.set("No files selected yet")
            return
        p = Path(inp)
        files = list_images_in_dir(p, self.var_recursive.get())
        self.var_count_label.set(f"{len(files)} image(s) detected")

    def start_convert(self):
        inp = self.var_input.get().strip()
        outdir = self.var_outdir.get().strip()
        if not inp:
            messagebox.showwarning("Missing input", "Please choose an input file or folder.")
            return
        if not outdir:
            messagebox.showwarning("Missing output folder", "Please choose an output folder.")
            return

        in_path = Path(inp)
        out_path = Path(outdir)

        files = list_images_in_dir(in_path, self.var_recursive.get())
        if not files:
            messagebox.showinfo("No images found", "No supported images were found at the chosen path.")
            return

        target_fmt = self.var_format.get().upper()
        # Build options
        opts = SaveOptions(
            target_format=target_fmt,
            quality=int(self.var_quality.get()),
            png_compress_level=int(self.var_png_comp.get()),
            keep_metadata=bool(self.var_keep_meta.get()),
            background_for_opaque=self.var_bg.get() or "#FFFFFF",
            skip_existing=bool(self.var_skip.get()),
            add_suffix=self.var_suffix.get(),
        )

        # Reset UI
        self.txt.delete("1.0", tk.END)
        self.progress['value'] = 0
        self.btn_convert.config(state='disabled')

        # Start worker
        self.worker = ConverterWorker(files, out_path, opts, self.log_q, self.progress_q)
        self.worker.start()

    def _after_poll(self):
        # Drain log queue
        while True:
            try:
                msg = self.log_q.get_nowait()
            except queue.Empty:
                break
            else:
                self.txt.insert(tk.END, msg + "\n")
                self.txt.see(tk.END)

        # Drain progress queue
        while True:
            try:
                done, total, successes = self.progress_q.get_nowait()
            except queue.Empty:
                break
            else:
                pct = 0 if total == 0 else (done / total) * 100
                self.progress['value'] = pct
                self.var_count_label.set(f"{done}/{total} processed • {successes} succeeded")

                # Re-enable button when done
                if total > 0 and done >= total:
                    self.btn_convert.config(state='normal')

        self.after(100, self._after_poll)

def main():
    if not TK_AVAILABLE:
        print("Tkinter is not available in this Python environment.")
        sys.exit(1)
    app = App()
    app.mainloop()

if __name__ == "__main__":
    main()
