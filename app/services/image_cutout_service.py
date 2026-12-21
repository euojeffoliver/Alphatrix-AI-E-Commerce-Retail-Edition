"""Servico modular opcional para recorte de fundo claro e centralizacao em PNG transparente."""

from __future__ import annotations

import io
from collections import deque
from dataclasses import dataclass
from typing import Literal

CutoutStatus = Literal[
    "applied",
    "skipped_no_pillow",
    "preserved_complex_bg",
    "error_fallback",
]


@dataclass(frozen=True)
class CutoutResult:
    """Resultado do processamento opcional de recorte de imagem."""

    content: bytes
    extension: str
    content_type: str
    status: CutoutStatus


def standardize_product_image(
    content: bytes,
    *,
    original_extension: str,
    original_content_type: str,
    canvas_size: int = 1024,
    padding_ratio: float = 0.09,
    color_tolerance: int = 28,
) -> CutoutResult:
    """Remove fundo claro uniforme pelas bordas e centraliza em PNG transparente quadrado.

    Quando Pillow nao esta instalado ou o fundo da foto e complexo/cenografico,
    preserva integralmente a imagem original sem falhar o upload.
    """
    try:
        import numpy as np
        from PIL import Image
    except ImportError:
        return CutoutResult(
            content=content,
            extension=original_extension,
            content_type=original_content_type,
            status="skipped_no_pillow",
        )

    try:
        with Image.open(io.BytesIO(content)) as img:
            rgba = img.convert("RGBA")
            arr = np.array(rgba, dtype=np.uint8)
    except Exception:
        return CutoutResult(
            content=content,
            extension=original_extension,
            content_type=original_content_type,
            status="error_fallback",
        )

    h, w = arr.shape[:2]
    if h < 16 or w < 16:
        return CutoutResult(
            content=content,
            extension=original_extension,
            content_type=original_content_type,
            status="preserved_complex_bg",
        )

    # Ja possui transparencia real nas bordas -> apenas centraliza no quadrado padrao
    corners = np.array(
        [
            arr[0, 0],
            arr[0, w - 1],
            arr[h - 1, 0],
            arr[h - 1, w - 1],
        ],
        dtype=np.float32,
    )
    already_transparent = bool(np.mean(corners[:, 3]) < 40)

    if not already_transparent:
        corner_rgb = corners[:, :3]
        bg_rgb = np.median(corner_rgb, axis=0)
        corner_spread = float(np.max(np.linalg.norm(corner_rgb - bg_rgb, axis=1)))
        is_light_studio = float(np.mean(bg_rgb)) >= 215.0
        if not is_light_studio or corner_spread > color_tolerance * 1.4:
            return CutoutResult(
                content=content,
                extension=original_extension,
                content_type=original_content_type,
                status="preserved_complex_bg",
            )

        # Flood-fill a partir das 4 bordas para nao apagar areas brancas internas do produto
        rgb = arr[:, :, :3].astype(np.int16)
        dist = np.linalg.norm(rgb - bg_rgb.astype(np.int16), axis=2)
        bg_mask = dist <= color_tolerance
        visited = np.zeros((h, w), dtype=bool)
        queue: deque[tuple[int, int]] = deque()

        for x in range(w):
            if bg_mask[0, x]:
                visited[0, x] = True
                queue.append((0, x))
            if bg_mask[h - 1, x]:
                visited[h - 1, x] = True
                queue.append((h - 1, x))
        for y in range(h):
            if bg_mask[y, 0] and not visited[y, 0]:
                visited[y, 0] = True
                queue.append((y, 0))
            if bg_mask[y, w - 1] and not visited[y, w - 1]:
                visited[y, w - 1] = True
                queue.append((y, w - 1))

        while queue:
            cy, cx = queue.popleft()
            if cy > 0 and not visited[cy - 1, cx] and bg_mask[cy - 1, cx]:
                visited[cy - 1, cx] = True
                queue.append((cy - 1, cx))
            if cy + 1 < h and not visited[cy + 1, cx] and bg_mask[cy + 1, cx]:
                visited[cy + 1, cx] = True
                queue.append((cy + 1, cx))
            if cx > 0 and not visited[cy, cx - 1] and bg_mask[cy, cx - 1]:
                visited[cy, cx - 1] = True
                queue.append((cy, cx - 1))
            if cx + 1 < w and not visited[cy, cx + 1] and bg_mask[cy, cx + 1]:
                visited[cy, cx + 1] = True
                queue.append((cy, cx + 1))

        removed_ratio = float(np.mean(visited))
        if removed_ratio < 0.04 or removed_ratio > 0.96:
            return CutoutResult(
                content=content,
                extension=original_extension,
                content_type=original_content_type,
                status="preserved_complex_bg",
            )
        arr[visited, 3] = 0

    cleaned = Image.fromarray(arr, mode="RGBA")
    bbox = cleaned.getbbox()
    if bbox is None:
        return CutoutResult(
            content=content,
            extension=original_extension,
            content_type=original_content_type,
            status="error_fallback",
        )

    cropped = cleaned.crop(bbox)
    max_inner = max(1, int(canvas_size * (1.0 - 2.0 * padding_ratio)))
    cw, ch = cropped.size
    scale = min(max_inner / max(1, cw), max_inner / max(1, ch))
    new_w = max(1, int(round(cw * scale)))
    new_h = max(1, int(round(ch * scale)))
    resized = cropped.resize((new_w, new_h), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
    offset_x = (canvas_size - new_w) // 2
    offset_y = (canvas_size - new_h) // 2
    canvas.paste(resized, (offset_x, offset_y), resized)

    out = io.BytesIO()
    canvas.save(out, format="PNG", optimize=True)
    return CutoutResult(
        content=out.getvalue(),
        extension=".png",
        content_type="image/png",
        status="applied",
    )
