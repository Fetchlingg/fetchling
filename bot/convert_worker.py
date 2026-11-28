"""Disposable bounded image/PDF/pandoc worker; no Telegram imports."""

from __future__ import annotations

import json
import math

try:
    import resource
except ImportError:  # Windows: no rlimits; the parent's timeout and size checks still apply
    resource = None
import subprocess
import sys
import warnings
import zipfile
from contextlib import closing
from pathlib import Path

from . import conversion as cv
from .errors import UserFacingError


def size(path, cap):
    if not path.is_file() or not 0 < path.stat().st_size <= cap:
        raise UserFacingError("convert_limit")


def pillow(pixels):
    from PIL import Image

    Image.MAX_IMAGE_PIXELS = pixels
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    try:
        from pillow_heif import register_heif_opener

        register_heif_opener(thumbnails=False)
    except ImportError:
        pass
    return Image


def dimensions(w, h, cap):
    if not all(math.isfinite(n) and 0 < n <= 16384 for n in (w, h)) or w * h > cap:
        raise UserFacingError("convert_limit")


def image(source, output, target, caps):
    from PIL import ImageOps

    Image = pillow(caps["pixels"])
    with Image.open(source) as im:
        dimensions(*im.size, caps["pixels"])
        # First frame only. Decode after checking dimensions and transpose before metadata removal.
        im.seek(0)
        fixed = ImageOps.exif_transpose(im)
        mode = "RGBA" if target in ("png", "webp", "avif", "heic", "tiff", "ico") else "RGB"
        clean = Image.new(mode, fixed.size, "white")
        rgba = fixed.convert("RGBA")
        clean.paste(rgba, mask=rgba.getchannel("A"))
        clean.info.clear()
        if target == "ico":
            clean.thumbnail((256, 256))
        fmt = {"jpg": "JPEG", "heic": "HEIF", "tiff": "TIFF"}.get(target, target.upper())
        clean.save(output, format=fmt, **({"quality": 85} if target in ("jpg", "webp", "avif", "heic") else {}))
        clean.close()
        rgba.close()
        fixed.close()
    size(output, caps["output"])


def album(sources, output, target, caps):
    from PIL import ImageOps

    Image = pillow(caps["pixels"])
    if not 1 < len(sources) <= min(10, caps["pages"]) or target not in ("inspect", "pdf"):
        raise UserFacingError("convert_limit")
    images = []
    pixels = 0
    try:
        for source in sources:
            if source.parent != output.parent or cv.detect(source, "image.png") not in cv.IMAGES:
                raise UserFacingError("convert_type")
            with Image.open(source) as im:
                dimensions(*im.size, caps["pixels"])
                pixels += im.width * im.height
                if pixels > caps["pixels"]:
                    raise UserFacingError("convert_limit")
                if target != "inspect":
                    fixed = ImageOps.exif_transpose(im).convert("RGB")
                    clean = Image.new("RGB", fixed.size, "white")
                    clean.paste(fixed)
                    fixed.close()
                    clean.info.clear()
                    images.append(clean)
        if target == "pdf":
            images[0].save(output, format="PDF", save_all=True, append_images=images[1:])
            size(output, caps["output"])
        return {"format": "album"}
    finally:
        for im in images:
            im.close()


def pdf(source, output, target, caps):
    import pypdfium2 as pdfium

    if target != "txt":
        pillow(caps["pixels"])
    with pdfium.PdfDocument(source) as doc:
        if not 0 < len(doc) <= caps["pages"]:
            raise UserFacingError("convert_limit")
        if target == "txt":
            with output.open("wb") as f:
                for i in range(len(doc)):
                    with closing(doc[i]) as page, closing(page.get_textpage()) as text:
                        if text.count_chars() > caps["output"]:
                            raise UserFacingError("convert_limit")
                        f.write((text.get_text_range() + "\n\n").encode("utf-8"))
                        if f.tell() > caps["output"]:
                            raise UserFacingError("convert_limit")
        else:
            total = 0
            with zipfile.ZipFile(output, "w", zipfile.ZIP_STORED) as z:
                for i in range(len(doc)):
                    with closing(doc[i]) as page:
                        w, h = page.get_size()
                        dimensions(math.ceil(w * 1.5), math.ceil(h * 1.5), caps["pixels"])
                        with closing(page.render(scale=1.5, may_draw_forms=False, limit_image_cache=True)) as bitmap:
                            im = bitmap.to_pil()
                            ext = target[:3]
                            path = output.parent / f"page-{i + 1:03}.{ext}"
                            im.save(path, format="PNG" if ext == "png" else "JPEG")
                            im.close()
                        total += path.stat().st_size
                        if total > caps["output"] - 65536:
                            raise UserFacingError("convert_limit")
                        z.write(path, path.name)
                        path.unlink()
    size(output, caps["output"])


def run(source, name, output, target, caps):
    size(source, caps["input"])
    fmt = cv.detect(source, name)
    if fmt in ("heic", "heif") or target == "heic":
        pass  # required only for this codec; main returns a safe unavailable error
    if target == "inspect":
        if fmt in cv.IMAGES:
            Image = pillow(caps["pixels"])
            with Image.open(source) as im:
                dimensions(*im.size, caps["pixels"])
        elif fmt == "pdf":
            import pypdfium2 as pdfium

            with pdfium.PdfDocument(source) as doc:
                if not 0 < len(doc) <= caps["pages"]:
                    raise UserFacingError("convert_limit")
        return {"format": fmt}
    if target not in cv.targets(fmt, office=False):
        raise UserFacingError("convert_type")
    if fmt in cv.IMAGES:
        image(source, output, target, caps)
    elif fmt == "pdf":
        pdf(source, output, target, caps)
    else:
        # No filters/Lua, PDF engines, media extraction, user options or filenames.
        subprocess.run(
            cv.pandoc_argv(source, output, fmt, target),
            cwd=source.parent,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=60,
        )
        size(output, caps["output"])
    return {"format": fmt}


def main():
    source, name, output, target, raw = sys.argv[1:]
    caps = json.loads(raw)
    # Inherited by pandoc. Aggregate intermediate files are also bounded by algorithms above.
    if resource is not None:
        resource.setrlimit(resource.RLIMIT_AS, (800 * 1024**2, 800 * 1024**2))
        resource.setrlimit(resource.RLIMIT_FSIZE, (caps["output"], caps["output"]))
        resource.setrlimit(resource.RLIMIT_CPU, (90, 90))
    try:
        if caps.get("album"):
            sources = [Path(p) for p in caps["album"]]
            if sum(p.stat().st_size for p in sources) > caps["input"]:
                raise UserFacingError("convert_limit")
            result = album(sources, Path(output), target, caps)
        else:
            result = run(Path(source), name, Path(output), target, caps)
    except (ImportError, FileNotFoundError):
        result = {"error": "convert_unavailable"}
    except UserFacingError as exc:
        result = {"error": exc.code}
    except Exception:
        result = {"error": "convert_failed"}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
