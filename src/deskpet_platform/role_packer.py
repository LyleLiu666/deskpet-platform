"""Pack animated GIFs, sprite sheets, or PNG frame directories into a validated role1 ZIP."""

from __future__ import annotations

from io import BytesIO
import json
from pathlib import Path
import re
import tempfile
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

from PIL import Image, ImageDraw, ImageOps, ImageSequence

from .image_display import _rgb565
from .role_archive import validate_manifest
from .role_example import (
    MOTION_SIZE,
    burst_effect,
    indexed_palette,
    interaction_files,
    motion_cel,
    motion_file,
    scenery,
)
from .role_install import prepare_role
from .role_layout import _load_preview_font, inspect_role_layout, render_role_home_previews
from .role_staging import stage_role


SAFE_MAX_WIDTH = 136
SAFE_MAX_HEIGHT = 144
FOOT_ANCHOR_X = 92
FOOT_ANCHOR_Y = 178
GEAR_SPEED_FACTORS = (1.45, 1.18, 0.95, 0.76, 0.60)
IMAGE_SUFFIXES = {".png", ".gif", ".webp", ".bmp"}
BACKGROUND_NAMES = {"background.png", "background.jpg", "background.jpeg", "background.webp", "bg.png", "bg.jpg"}


def _natural_key(path: Path) -> list[int | str]:
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", path.name.lower())]


def _clamp_duration(duration_ms: int | float | None, default: int = 140) -> int:
    if not duration_ms or duration_ms <= 0:
        return default
    return max(40, min(1000, int(round(duration_ms))))


def _visible_bbox(image: Image.Image) -> tuple[int, int, int, int] | None:
    alpha = image.getchannel("A").point(lambda a: 255 if a >= 16 else 0)
    return alpha.getbbox()


def _key_out_solid_background(frames: list[tuple[Image.Image, int]]) -> list[tuple[Image.Image, int]]:
    if not frames:
        return frames
    first = frames[0][0]
    corners = [
        first.getpixel((0, 0)),
        first.getpixel((first.width - 1, 0)),
        first.getpixel((0, first.height - 1)),
        first.getpixel((first.width - 1, first.height - 1)),
    ]
    opaque_corners = [c for c in corners if c[3] >= 240]
    if not opaque_corners:
        return frames
    bg_r, bg_g, bg_b, _ = opaque_corners[0]
    cleaned: list[tuple[Image.Image, int]] = []
    for frame, duration in frames:
        rgba = frame.convert("RGBA")
        pixels = bytearray(rgba.tobytes())
        for offset in range(0, len(pixels), 4):
            if (
                abs(pixels[offset] - bg_r) <= 18
                and abs(pixels[offset + 1] - bg_g) <= 18
                and abs(pixels[offset + 2] - bg_b) <= 18
            ):
                pixels[offset + 3] = 0
        cleaned.append((Image.frombytes("RGBA", rgba.size, bytes(pixels)), duration))
    return cleaned


def _slice_sprite_sheet(
    image: Image.Image,
    columns: int,
    rows: int,
    frame_duration_ms: int,
) -> list[tuple[Image.Image, int]]:
    if columns < 1 or rows < 1:
        raise ValueError("columns 与 rows 必须为正整数。")
    if image.width < columns or image.height < rows:
        raise ValueError("精灵表尺寸小于指定的行列数。")
    rgba = image.convert("RGBA")
    cell_w = rgba.width // columns
    cell_h = rgba.height // rows
    frames: list[tuple[Image.Image, int]] = []
    for row in range(rows):
        for col in range(columns):
            left = col * cell_w
            top = row * cell_h
            cell = rgba.crop((left, top, left + cell_w, top + cell_h))
            if _visible_bbox(cell) is not None:
                frames.append((cell, frame_duration_ms))
    if not frames:
        raise ValueError("精灵表中未检测到可见像素帧。")
    return frames


def _load_file_frames(
    path: Path,
    *,
    columns: int = 1,
    rows: int = 1,
    frame_duration_ms: int = 140,
) -> list[tuple[Image.Image, int]]:
    with Image.open(path) as img:
        if columns > 1 or rows > 1:
            return _slice_sprite_sheet(img, columns, rows, frame_duration_ms)
        if getattr(img, "n_frames", 1) > 1:
            extracted: list[tuple[Image.Image, int]] = []
            for frame in ImageSequence.Iterator(img):
                duration = _clamp_duration(frame.info.get("duration"), default=frame_duration_ms)
                rgba = frame.convert("RGBA")
                if _visible_bbox(rgba) is not None:
                    extracted.append((rgba, duration))
            if not extracted:
                raise ValueError(f"动图 {path.name} 中没有包含可见像素的画帧。")
            return extracted[:32]
        rgba = img.convert("RGBA")
        if _visible_bbox(rgba) is None:
            raise ValueError(f"图片 {path.name} 中没有可见像素。")
        return [(rgba, frame_duration_ms)]


def _normalize_canvas_sizes(frames: list[tuple[Image.Image, int]]) -> list[tuple[Image.Image, int]]:
    sizes = {img.size for img, _ in frames}
    if len(sizes) <= 1:
        return frames
    max_w = max(w for w, _ in sizes)
    max_h = max(h for _, h in sizes)
    normalized: list[tuple[Image.Image, int]] = []
    for img, duration in frames:
        canvas = Image.new("RGBA", (max_w, max_h), (0, 0, 0, 0))
        paste_x = (max_w - img.width) // 2
        paste_y = max_h - img.height
        canvas.paste(img, (paste_x, paste_y))
        normalized.append((canvas, duration))
    return normalized


def _load_directory_clip(directory: Path, frame_duration_ms: int) -> list[tuple[Image.Image, int]]:
    files = sorted(
        (
            p
            for p in directory.iterdir()
            if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES and p.name.lower() not in BACKGROUND_NAMES
        ),
        key=_natural_key,
    )
    if not files:
        raise ValueError(f"目录 {directory} 中未找到可用的 PNG / GIF / WebP 画帧。")
    if len(files) == 1 and files[0].suffix.lower() in {".gif", ".webp"}:
        return _load_file_frames(files[0], frame_duration_ms=frame_duration_ms)
    frames: list[tuple[Image.Image, int]] = []
    for file_path in files[:32]:
        frames.extend(_load_file_frames(file_path, frame_duration_ms=frame_duration_ms))
    return _normalize_canvas_sizes(frames[:32])


def load_role_artwork(
    source: Path,
    *,
    columns: int = 1,
    rows: int = 1,
    frame_duration_ms: int = 140,
    remove_bg: bool = False,
) -> dict[str, Any]:
    """Load idle/run frames and optional background from a GIF, sprite sheet, or frame directory."""
    if not source.exists():
        raise ValueError(f"找不到素材路径：{source}")
    duration = _clamp_duration(frame_duration_ms)
    detected_bg: Path | None = None

    if source.is_file():
        main_frames = _load_file_frames(source, columns=columns, rows=rows, frame_duration_ms=duration)
        if remove_bg:
            main_frames = _key_out_solid_background(main_frames)
        return {"idle": main_frames, "run": main_frames, "background": None}

    if not source.is_dir():
        raise ValueError("source 必须是图片文件或包含序列帧的目录。")

    for bg_name in sorted(BACKGROUND_NAMES):
        candidate = source / bg_name
        if candidate.is_file():
            detected_bg = candidate
            break

    idle_dir = source / "idle"
    run_dir = source / "run" if (source / "run").is_dir() else (source / "dance" if (source / "dance").is_dir() else None)
    if idle_dir.is_dir() or run_dir is not None:
        idle_frames = _load_directory_clip(idle_dir if idle_dir.is_dir() else run_dir, duration)
        run_frames = _load_directory_clip(run_dir if run_dir is not None else idle_dir, duration)
    else:
        idle_frames = _load_directory_clip(source, duration)
        run_frames = idle_frames

    if remove_bg:
        idle_frames = _key_out_solid_background(idle_frames)
        run_frames = _key_out_solid_background(run_frames)
    return {"idle": idle_frames, "run": run_frames, "background": detected_bg}


def align_frames_to_canvas(
    idle_frames: list[tuple[Image.Image, int]],
    run_frames: list[tuple[Image.Image, int]],
) -> tuple[list[tuple[Image.Image, int]], list[tuple[Image.Image, int]]]:
    """Align all frames to the 184x192 motion canvas using a single shared union anchor (zero jitter)."""
    combined = _normalize_canvas_sizes(idle_frames + run_frames)
    idle_norm = combined[: len(idle_frames)]
    run_norm = combined[len(idle_frames) :]

    bboxes = [box for img, _ in combined if (box := _visible_bbox(img)) is not None]
    if not bboxes:
        raise ValueError("素材中未检测到任何可见像素（alpha >= 16）。")

    u_left = min(b[0] for b in bboxes)
    u_top = min(b[1] for b in bboxes)
    u_right = max(b[2] for b in bboxes)
    u_bottom = max(b[3] for b in bboxes)
    union_w = max(1, u_right - u_left)
    union_h = max(1, u_bottom - u_top)

    scale = min(SAFE_MAX_WIDTH / union_w, SAFE_MAX_HEIGHT / union_h, 4.0)
    resample = Image.Resampling.NEAREST if scale >= 1.5 else Image.Resampling.LANCZOS
    scaled_w = max(1, int(round(union_w * scale)))
    scaled_h = max(1, int(round(union_h * scale)))
    target_left = FOOT_ANCHOR_X - scaled_w // 2
    target_top = FOOT_ANCHOR_Y - scaled_h

    def _transform(seq: list[tuple[Image.Image, int]]) -> list[tuple[Image.Image, int]]:
        aligned: list[tuple[Image.Image, int]] = []
        for img, duration in seq:
            cropped = img.crop((u_left, u_top, u_right, u_bottom))
            if (scaled_w, scaled_h) != cropped.size:
                cropped = cropped.resize((scaled_w, scaled_h), resample)
            canvas = Image.new("RGBA", MOTION_SIZE, (0, 0, 0, 0))
            canvas.paste(cropped, (target_left, target_top))
            aligned.append((canvas, duration))
        return aligned

    return _transform(idle_norm), _transform(run_norm)


def _shift_vertical(image: Image.Image, dy: int) -> Image.Image:
    if dy == 0:
        return image.copy()
    shifted = Image.new("RGBA", image.size, (0, 0, 0, 0))
    shifted.paste(image, (0, dy))
    return shifted


def _nudge_unique_cel(image: Image.Image, seen_cels: set[bytes], step: int) -> tuple[Image.Image, bytes]:
    candidate = _shift_vertical(image, -min(step, 3))
    cel = motion_cel(candidate)
    if cel not in seen_cels:
        return candidate, cel
    bbox = _visible_bbox(candidate)
    if bbox is not None:
        nudged = candidate.copy()
        px, py = bbox[0], bbox[1]
        r, g, b, a = nudged.getpixel((px, py))
        nudged.putpixel((px, py), ((r + step * 9) % 256, (g + step * 5) % 256, b, max(16, a)))
        cel = motion_cel(nudged)
        if cel not in seen_cels:
            return nudged, cel
    return candidate, cel


def _build_idle_cels(idle_frames: list[tuple[Image.Image, int]]) -> tuple[list[Image.Image], list[tuple[bytes, int]]]:
    selected = list(idle_frames[:9])
    while len(selected) < 3:
        base_img, base_ms = selected[0]
        lift = len(selected)
        selected.append((_shift_vertical(base_img, -lift), max(140, base_ms)))

    poses: list[Image.Image] = []
    cels: list[tuple[bytes, int]] = []
    seen: set[bytes] = set()
    for idx, (img, duration) in enumerate(selected):
        cel = motion_cel(img)
        if cel in seen:
            img, cel = _nudge_unique_cel(img, seen, idx + 1)
        seen.add(cel)
        poses.append(img)
        cels.append((cel, _clamp_duration(duration, default=240)))
    return poses, cels


def _build_gear_cels(run_frames: list[tuple[Image.Image, int]]) -> list[list[tuple[bytes, int]]]:
    if len(run_frames) == 1:
        base_img, base_ms = run_frames[0]
        gears: list[list[tuple[bytes, int]]] = []
        for gear_idx, factor in enumerate(GEAR_SPEED_FACTORS, start=1):
            step_ms = _clamp_duration(base_ms * factor, default=140)
            lifted = _shift_vertical(base_img, -min(gear_idx + 1, 5))
            gears.append([(motion_cel(base_img), step_ms), (motion_cel(lifted), step_ms)])
        return gears

    clipped = run_frames[:16]
    raw_cels = [motion_cel(img) for img, _ in clipped]
    base_durations = [ms for _, ms in clipped]
    return [
        [(cel, _clamp_duration(ms * factor)) for cel, ms in zip(raw_cels, base_durations)]
        for factor in GEAR_SPEED_FACTORS
    ]


def _build_interactions(
    idle_poses: list[Image.Image],
    run_frames: list[tuple[Image.Image, int]],
) -> tuple[bytes, bytes]:
    pool: list[Image.Image] = list(idle_poses[:4])
    for img, _ in run_frames[:4]:
        if len(pool) < 8:
            pool.append(img)
    while len(pool) < 4:
        pool.append(_shift_vertical(pool[0], -len(pool)))

    n = len(pool)
    idx = lambda i: min(i, n - 1)
    cycle = tuple(range(min(n, 6))) + (0,)
    clips = {
        "idle_breathe": ((0, idx(1), 0), 1400, True),
        "idle_blink": ((0, idx(1), 0), 420, False),
        "wake": ((idx(1), idx(2), 0), 720, False),
        "focus": ((0, idx(1)), 900, True),
        "raise_hand": ((0, idx(3), idx(3), 0), 1100, False),
        "show_approval": ((0, idx(2), idx(2), 0), 1000, False),
        "point_list": ((0, idx(3), 0), 900, False),
        "wait_reply": ((0, idx(1), 0), 1600, True),
        "celebrate_small": (cycle, 1300, False),
        "startled": ((idx(2), idx(1), 0), 600, False),
        "touched": ((0, idx(3), idx(2), 0), 960, False),
        "disconnected": ((0, idx(1), idx(1)), 1500, True),
    }
    return interaction_files(pool, clips)


def _encode_land_background(background_path: Path | None) -> bytes:
    if background_path is None:
        stage = scenery()
    else:
        with Image.open(background_path) as bg_img:
            stage = ImageOps.fit(bg_img.convert("RGB"), (336, 240), Image.Resampling.LANCZOS)
    indexed, palette = indexed_palette(stage)
    return palette + indexed.tobytes()


def _encode_catalog_row(avatar: Image.Image, display_name: str) -> bytes:
    row = Image.new("RGB", (320, 68), "#eff5e8")
    bbox = _visible_bbox(avatar) or (0, 0, avatar.width, avatar.height)
    icon = avatar.crop(bbox)
    icon.thumbnail((54, 54), Image.Resampling.LANCZOS)
    row.paste(icon, (14 + (54 - icon.width) // 2, (68 - icon.height) // 2), icon)
    ImageDraw.Draw(row).text(
        (84, 34),
        display_name,
        anchor="lm",
        fill="#163841",
        font=_load_preview_font(18),
    )
    return _rgb565(row)


def pack_role(
    source: str | Path,
    destination: str | Path,
    *,
    role_id: str,
    name: str,
    background: str | Path | None = None,
    columns: int = 1,
    rows: int = 1,
    frame_duration_ms: int = 140,
    remove_bg: bool = False,
    preview_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Pack a GIF, sprite sheet, or PNG directory into a validated role1 ZIP with optional 320x240 previews."""
    source_path = Path(source).expanduser()
    dest_path = Path(destination).expanduser()
    if not source_path.is_absolute() or not dest_path.is_absolute():
        raise ValueError("请提供 source 与 destination 的本机绝对路径。")
    if dest_path.suffix.lower() != ".zip" or not dest_path.parent.is_dir():
        raise ValueError("destination 必须是位于已有目录中的新 .zip 文件绝对路径。")
    if dest_path.exists():
        raise ValueError("目标 ZIP 文件已存在，请选择新的文件名。")
    bg_path = Path(background).expanduser() if background is not None else None
    if bg_path is not None and (not bg_path.is_absolute() or not bg_path.is_file()):
        raise ValueError("background 必须是本机已有图片文件的绝对路径。")
    if preview_dir is not None and not Path(preview_dir).expanduser().is_absolute():
        raise ValueError("preview_dir 必须是本机目录的绝对路径。")

    manifest_str = json.dumps({"version": 1, "id": role_id, "name": name.strip()}, ensure_ascii=False)
    validate_manifest(manifest_str)

    artwork = load_role_artwork(
        source_path,
        columns=columns,
        rows=rows,
        frame_duration_ms=frame_duration_ms,
        remove_bg=remove_bg,
    )
    idle_aligned, run_aligned = align_frames_to_canvas(artwork["idle"], artwork["run"])
    idle_poses, idle_cels = _build_idle_cels(idle_aligned)
    gear_cels = _build_gear_cels(run_aligned)
    motion_bytes = motion_file(gear_cels, idle_cels, [(motion_cel(burst_effect()), 500)])
    pet_frames, pet_timeline = _build_interactions(idle_poses, run_aligned)
    land_bytes = _encode_land_background(bg_path or artwork["background"])
    row_bytes = _encode_catalog_row(idle_poses[0], name.strip())

    files = {
        "manifest.json": manifest_str,
        "kind": b"role1\n",
        "row.565": row_bytes,
        "land.bin": land_bytes,
        "motion.bin": motion_bytes,
        "pet-v2/frames.bin": pet_frames,
        "pet-v2/timeline-v2.bin": pet_timeline,
    }
    buffer = BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
        for relative, content in files.items():
            archive.writestr(relative, content)
    zip_bytes = buffer.getvalue()

    previews = None
    with tempfile.TemporaryDirectory(prefix="deskpet-pack-role-") as temp_dir:
        candidate_zip = Path(temp_dir) / "candidate.zip"
        candidate_zip.write_bytes(zip_bytes)
        staged = stage_role(candidate_zip, Path(temp_dir) / "staged")
        bundle = prepare_role(staged)
        layout = inspect_role_layout(staged)
        if preview_dir is not None:
            previews = render_role_home_previews(staged, Path(preview_dir))

    try:
        output = dest_path.open("xb")
    except FileExistsError:
        raise ValueError("目标 ZIP 文件已存在，请选择新的文件名。") from None
    try:
        with output:
            output.write(zip_bytes)
    except OSError:
        dest_path.unlink(missing_ok=True)
        raise

    result: dict[str, Any] = {
        "status": "ok",
        "path": str(dest_path),
        "id": bundle.identity,
        "name": name.strip(),
        "format": "role1",
        "version": bundle.version,
        "source_frames": len(run_aligned),
        "idle_frames": len(idle_cels),
        "actions": list(bundle.actions),
        "layout": layout,
    }
    if previews is not None:
        result["previews"] = previews
    return result
