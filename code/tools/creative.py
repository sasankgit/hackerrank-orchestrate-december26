"""Creative inspection: ad copy + image/video description via a vision model (cached per ad)."""
from __future__ import annotations

import base64
import io
import json
import subprocess
import tempfile
from pathlib import Path

import config

_VIDEO = {".mp4", ".mov", ".webm", ".m4v"}
_IMAGE = {".jpg", ".jpeg", ".png", ".webp", ".gif"}

PROMPT = ("You are reviewing an ad creative for a marketing analyst. Describe only what is visible or audible-by-caption; "
          "do not guess. Return JSON: {\"summary\": str, \"frames\": [{\"t\": \"mm:ss\" or null, \"scene\": str, "
          "\"on_screen_text\": str|null, \"product_or_offer_visible\": bool, \"cta_visible\": bool}]}. "
          "For images use a single frame with t=null.")


def _img_b64(img_bytes: bytes) -> str:
    from PIL import Image
    im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    im.thumbnail((768, 768))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=80)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def _duration(path: Path) -> float:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        return float(out)
    except Exception:
        return 0.0


def _frames(path: Path, stamps: list[float]) -> list[tuple[float, str]]:
    out = []
    for t in stamps:
        with tempfile.NamedTemporaryFile(suffix=".jpg") as tmp:
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{t:.2f}", "-i", str(path), "-frames:v", "1", tmp.name],
                           capture_output=True, timeout=60)
            b = Path(tmp.name).read_bytes()
        if b:
            out.append((t, _img_b64(b)))
    return out


def _stamps(dur: float, boundaries_ms: list[int]) -> list[float]:
    base = {0.0} | {round(b / 1000, 2) for b in boundaries_ms if dur == 0 or b / 1000 < dur}
    if dur:
        base |= {round(dur * f, 2) for f in (0.25, 0.5, 0.75)} | {max(dur - 0.3, 0)}
    s = sorted(base)
    if len(s) > config.VIDEO_FRAMES:  # keep first, last and evenly spaced others
        idx = sorted({round(i * (len(s) - 1) / (config.VIDEO_FRAMES - 1)) for i in range(config.VIDEO_FRAMES)})
        s = [s[i] for i in idx]
    return s


def describe_media(client, ad: dict, boundaries_ms: list[int], case_id: str | None) -> dict:
    cache = config.CACHE_DIR / "creative" / f"{ad['ad_id']}.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    path = config.DATASET / ad["media_path"]
    ext = path.suffix.lower()
    if not config.USE_VISION or client is None or not path.exists() or ext not in _VIDEO | _IMAGE:
        return {"available": False, "reason": "vision disabled or media missing"}
    content, labels = [{"type": "text", "text": PROMPT}], []
    try:
        if ext in _IMAGE:
            content.append({"type": "image_url", "image_url": {"url": _img_b64(path.read_bytes())}})
        else:
            for t, url in _frames(path, _stamps(_duration(path), boundaries_ms)):
                labels.append(t)
                content += [{"type": "text", "text": f"Frame at {int(t // 60):02d}:{t % 60:04.1f}"},
                            {"type": "image_url", "image_url": {"url": url}}]
        resp = client.chat([{"role": "user", "content": content}], kind="vision", max_tokens=1500, case_id=case_id)
        txt = resp["message"].get("content") or ""
        s, e = txt.find("{"), txt.rfind("}")
        data = json.loads(txt[s:e + 1]) if s >= 0 else {"summary": txt}
        res = {"available": True, "model": resp["model"], "frame_times_s": labels or None, **data}
    except Exception as ex:  # vision is best-effort; the plan can still proceed on copy + metrics
        return {"available": False, "reason": f"vision call failed: {type(ex).__name__}: {str(ex)[:120]}"}
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(res), encoding="utf-8")
    return res


def inspect_creative(ctx, client, ad_id: str) -> dict:
    ad = ctx.d.ads.get(ad_id)
    if not ad:
        return {"error": f"unknown ad_id {ad_id}"}
    ctx.seen[ad_id] = "creative"
    ext = Path(ad["media_path"]).suffix.lower() if ad["media_path"] else ""
    segs = ctx.video_segments(ad_id)["segments"] if ext in _VIDEO else []
    media = describe_media(client, ad, sorted({s["start_ms"] for s in segs} | {s["end_ms"] for s in segs}), ctx.case_id) if ad["media_path"] else {"available": False, "reason": "no media"}
    return {"ad_id": ad_id, "ad_source": ad["ad_source"], "brand": ad["brand"], "ad_copy": ad["ad_copy"], "cta": ad["cta"] or None,
            "media_type": "video" if ext in _VIDEO else "image" if ext in _IMAGE else "none", "media_path": ad["media_path"],
            "media_description": media, "video_segment_metrics": segs}
