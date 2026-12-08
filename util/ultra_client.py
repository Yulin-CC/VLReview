"""
# @Author: 算法组
# @Date: 2026-12-03
# @Description: Ultralytics Platform VLM 客户端（复核服务内自带，不依赖 Algorithm_Assistant）
"""
from __future__ import annotations

import json
import os
import tempfile
import uuid
from pathlib import Path
from urllib import error, request


def _env_value(line: str):
    text = (line or "").strip()
    if not text or text.startswith("#"):
        return None
    if text.startswith("export "):
        text = text[7:].strip()
    if "=" not in text:
        return None
    key, _, val = text.partition("=")
    key, val = key.strip(), val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        val = val[1:-1]
    return (key, val) if key else None


def load_api_key(cfg: dict, base_dir: Path) -> str:
    """优先进程环境变量，其次 .env 文件；不覆盖已有变量，也不打印值。"""
    names = [str(n) for n in (cfg.get("api_key_env") or ["ULTRALYTICS_API_KEY", "ULTRA_API_KEY"])]
    for name in names:
        val = (os.environ.get(name) or "").strip()
        if val:
            return val
    rels = [str(x) for x in (cfg.get("env_files") or [])]
    for extra in ("config/.env", "util/.env", ".env"):
        if extra not in rels:
            rels.append(extra)
    for rel in rels:
        path = Path(str(rel))
        if not path.is_absolute():
            path = base_dir / path
        if not path.is_file():
            continue
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                parsed = _env_value(line)
                if not parsed:
                    continue
                key, val = parsed
                if key in names and val:
                    return val
        except OSError:
            continue
    return ""


class UltralyticsVLM:
    def __init__(self, cfg: dict, base_dir: Path):
        base = str(cfg.get("base_url") or "https://api.ultralytics.com/v1").strip().rstrip("/")
        sub = str(cfg.get("predict_path") or "/predict").strip()
        if not sub.startswith("/"):
            sub = "/" + sub
        self.url = base + sub
        self.model = str(cfg.get("model") or "vlm-4b").strip() or "vlm-4b"
        self.timeout = float(cfg.get("timeout") or 120)
        self.max_bytes = int(cfg.get("max_upload_bytes") or 4_500_000)
        self.key = load_api_key(cfg, Path(base_dir))

    def available(self) -> bool:
        return bool(self.key)

    def _post(self, fields: dict, file_path: Path) -> dict:
        boundary = "----ul" + uuid.uuid4().hex
        body = bytearray()

        def add(name: str, value: str):
            body.extend(f"--{boundary}\r\n".encode())
            body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())

        for name, value in fields.items():
            if isinstance(value, (list, tuple)):
                for item in value:
                    add(name, str(item))
            else:
                add(name, str(value))

        body.extend(f"--{boundary}\r\n".encode())
        body.extend(
            f'Content-Disposition: form-data; name="file"; filename="{file_path.name}"\r\n'.encode()
        )
        body.extend(b"Content-Type: application/octet-stream\r\n\r\n")
        body.extend(file_path.read_bytes())
        body.extend(f"\r\n--{boundary}--\r\n".encode())

        req = request.Request(
            self.url,
            data=bytes(body),
            headers={
                "Authorization": f"Bearer {self.key}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            method="POST",
        )
        try:
            with request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
        except error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            try:
                msg = json.loads(text).get("error") or text
            except Exception:
                msg = text
            raise RuntimeError(f"Ultralytics VLM HTTP {exc.code}: {msg}"[:400]) from exc
        try:
            return json.loads(raw)
        except Exception as exc:
            raise RuntimeError(f"Ultralytics VLM 非 JSON 响应: {raw[:300]!r}") from exc

    def _fit_upload(self, path: Path):
        """超过接口上限就先转 JPEG / 逐步缩放，返回 (实际发送的文件, 临时文件或 None)。"""
        if path.stat().st_size <= self.max_bytes:
            return path, None
        from PIL import Image

        im = Image.open(path).convert("RGB")
        fd, tmp_name = tempfile.mkstemp(prefix="ulvlm-", suffix=".jpg")
        os.close(fd)
        out = Path(tmp_name)
        for quality, scale in ((92, 1.0), (88, 1.0), (90, 0.9), (86, 0.8),
                               (82, 0.7), (78, 0.6), (72, 0.5)):
            if scale != 1.0:
                size = (max(1, int(im.width * scale)), max(1, int(im.height * scale)))
                frame = im.resize(size, Image.LANCZOS)
            else:
                frame = im
            frame.save(out, "JPEG", quality=quality, optimize=True)
            if out.stat().st_size <= self.max_bytes:
                print(
                    f"[review] ultra 压缩 {path.name} {path.stat().st_size} -> {out.stat().st_size} 字节"
                    f"  {frame.width}x{frame.height} q={quality}",
                    flush=True,
                )
                return out, out
        return out, out

    def locate(self, image_path: Path, classes: list) -> list:
        if not self.key:
            raise RuntimeError("未配置 ULTRALYTICS_API_KEY（config/.env 或环境变量）")
        path = Path(image_path)
        if not path.is_file():
            raise FileNotFoundError(str(path))
        names = [str(c).strip() for c in (classes or []) if str(c).strip()]
        if not 1 <= len(names) <= 200:
            raise ValueError("类别须 1–200 个")
        send_path, tmp = self._fit_upload(path)
        try:
            body = self._post({"model": self.model, "classes": names}, send_path)
        finally:
            if tmp is not None:
                try:
                    tmp.unlink()
                except OSError:
                    pass
        images = body.get("images") or []
        results = (images[0] or {}).get("results") if images else []
        rows = []
        for rec in results or []:
            if not isinstance(rec, dict):
                continue
            name = str(rec.get("name") or "").strip()
            box = rec.get("box") or {}
            if not name or not isinstance(box, dict):
                continue
            try:
                xyxy = [float(box[k]) for k in ("x1", "y1", "x2", "y2")]
            except (KeyError, TypeError, ValueError):
                continue
            if xyxy[2] <= xyxy[0] or xyxy[3] <= xyxy[1]:
                continue
            rows.append({"label": name, "box": xyxy, "confidence": rec.get("confidence")})
        return rows
