"""
# @Author: 算法组 蔡雨霖
# @Date: 2026-08-26
# @Description: YOLOE 开集文本推理 adapter：校验参数、本地 predict、规范化框/多边形
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from store import clip01


SAM_SCRIPT = Path(__file__).resolve().parent / "sam_refine.py"


def find_project_root(start: Path) -> Path:
    """Review server root (contains util/server.py), not the YOLOE tree."""
    if start.name == "util" and (start / "server.py").is_file():
        return start.parent
    for parent in [start, *start.parents]:
        if (parent / "util" / "server.py").is_file() and (parent / "0-build_server.sh").is_file():
            return parent
    return start.parent


def resolve_yoloe_root(explicit: str | Path | None = None) -> Path:
    raw = str(explicit or os.environ.get("YOLOE_ROOT") or "").strip()
    if raw:
        return Path(raw)
    return Path("/path/to/YOLOE")


#-------------#
# 分隔符口径：对外只承诺「英文逗号 , 和英文分号 ;」。
# 下面正则里顺带认的中文逗号「，」、顿号「、」、斜杠「/」是历史实现遗留，
# 不算对外契约，文案里也不提；中文分号「；」按此口径不切分。
#-------------#
def parse_names(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        parts = [str(x) for x in raw]
    else:
        parts = re.split(r"[,;，、/]+", str(raw))
    return [x.strip() for x in parts if x.strip()]


def _finite(value) -> bool:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v)


class YoloeAdapter:
    def __init__(self, project_root: Path, device: str, predict_cfg: dict | None = None, yoloe_root: str | Path | None = None):
        self.project_root = Path(project_root)
        self.yoloe_root = resolve_yoloe_root(yoloe_root)
        self.device = device
        self.predict_cfg = dict(predict_cfg or {})
        self._model = None
        self._weights = None
        self._names: tuple[str, ...] | None = None

    def validate_params(self, params: dict) -> dict:
        names = parse_names(params.get("names"))
        if not names:
            raise ValueError("提示词不能为空")
        if len(names) > 64:
            raise ValueError("提示词过多（最多 64 个）")
        try:
            conf = float(params.get("conf", 0.25))
        except (TypeError, ValueError) as exc:
            raise ValueError("conf 必须是数字") from exc
        if not 0 < conf <= 1:
            raise ValueError("conf 需在 (0, 1] 内")
        return {"names": names, "conf": conf}

    def _discard(self):
        if self._model is None:
            return
        try:
            del self._model
        except Exception:
            pass
        self._model = None
        self._weights = None
        self._names = None
        try:
            import torch
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    def _load_weights(self, weights: Path):
        root = str(self.yoloe_root)
        if root not in sys.path:
            sys.path.insert(0, root)
        from ultralytics import YOLOE

        if not weights.is_file():
            raise FileNotFoundError(f"权重不存在: {weights}")
        model = YOLOE(str(weights))
        model.to(self.device)
        model.predictor = None
        self._model = model
        self._weights = str(weights.resolve())
        self._names = None
        print(f"[review] load {weights.name}", flush=True)

    def _bind_prompt(self, weights: Path, names: list[str]):
        #-------------#
        # 换词必须重载权重：第一次 predict 会 fuse TPE，旧 head 不能改类别数
        #-------------#
        name_key = tuple(names)
        same = (
            self._model is not None
            and self._weights == str(weights.resolve())
            and self._names == name_key
        )
        if not same:
            self._discard()
            self._load_weights(weights)
            self._model.set_classes(names, self._model.get_text_pe(names))
            self._names = name_key
            print(f"[review] TPE  names={list(names)}  n={len(names)}", flush=True)
        self._model.predictor = None

    def infer(self, image_path: Path, weights: Path, params: dict) -> dict:
        checked = self.validate_params(params)
        self._bind_prompt(weights, checked["names"])

        from PIL import Image

        image = Image.open(image_path).convert("RGB")
        width, height = image.size
        if width < 1 or height < 1:
            raise ValueError("图片尺寸无效")

        cfg = dict(self.predict_cfg)
        cfg["conf"] = checked["conf"]
        skip = {"weights", "mode", "names", "output", "show_mask"}
        kwargs = {k: v for k, v in cfg.items() if k not in skip and v is not None}
        kwargs.update(
            source=image, verbose=False,
            save=False, save_crop=False, save_txt=False, save_frames=False,
            conf=checked["conf"], device=self.device,
        )

        t0 = time.monotonic()
        result = self._model.predict(**kwargs)[0]
        cost_ms = int((time.monotonic() - t0) * 1000)
        n = 0 if result.boxes is None else len(result.boxes)
        print(
            f"[review] {image_path.name}  names={checked['names']}  conf={checked['conf']}  dets={n}  {cost_ms}ms",
            flush=True,
        )
        return {
            "result": self.normalize(result, width, height),
            "costMs": cost_ms,
            "width": width,
            "height": height,
        }

    def normalize(self, result, width: int, height: int) -> dict:
        #-------------#
        # 像素 → [0,1]
        #-------------#
        boxes = result.boxes
        regions = []
        if boxes is None or len(boxes) == 0:
            return {"type": "boxes", "width": width, "height": height, "regions": []}

        xyxy = boxes.xyxy.detach().cpu().numpy()
        confs = boxes.conf.detach().cpu().numpy()
        class_ids = boxes.cls.int().detach().cpu().tolist()
        names = result.names
        mask_xy = None
        if getattr(result, "masks", None) is not None and getattr(result.masks, "xy", None) is not None:
            mask_xy = result.masks.xy

        for i, (box, score, cid) in enumerate(zip(xyxy, confs, class_ids)):
            if not all(_finite(v) for v in list(box) + [score]):
                continue
            x1, y1, x2, y2 = (float(v) for v in box)
            label = names[cid] if isinstance(names, dict) else names[int(cid)]
            region = {
                "label": str(label),
                "score": round(float(score), 4),
                "box": {
                    "x": clip01(x1 / width),
                    "y": clip01(y1 / height),
                    "w": clip01((x2 - x1) / width),
                    "h": clip01((y2 - y1) / height),
                },
            }
            if mask_xy is not None and i < len(mask_xy):
                pts = mask_xy[i]
                if pts is not None and len(pts) >= 3:
                    points = []
                    ok = True
                    for pt in pts:
                        if len(pt) < 2 or not _finite(pt[0]) or not _finite(pt[1]):
                            ok = False
                            break
                        points.append({"x": clip01(float(pt[0]) / width), "y": clip01(float(pt[1]) / height)})
                    if ok:
                        region["points"] = points
            regions.append(region)
        return {"type": "boxes", "width": width, "height": height, "regions": regions}

    #-------------#
    # SAM 补算：框提示 → 掩膜多边形。走独立子进程（sam_refine.py），不动 YOLOE 的 points
    #-------------#
    @staticmethod
    def sam_boxes(result: dict) -> list:
        """归一化 region.box → 像素 xyxy；缺框的 region 占位 None 以保持下标对齐。"""
        width = float(result.get("width") or 0)
        height = float(result.get("height") or 0)
        boxes = []
        for region in result.get("regions") or []:
            box = region.get("box") if isinstance(region, dict) else None
            if not box or width <= 0 or height <= 0:
                boxes.append(None)
                continue
            try:
                x = float(box.get("x"))
                y = float(box.get("y"))
                w = float(box.get("w"))
                h = float(box.get("h"))
            except (TypeError, ValueError):
                boxes.append(None)
                continue
            if not all(math.isfinite(v) for v in (x, y, w, h)) or w <= 0 or h <= 0:
                boxes.append(None)
                continue
            boxes.append([
                round(x * width, 2), round(y * height, 2),
                round((x + w) * width, 2), round((y + h) * height, 2),
            ])
        return boxes

    def sam_polygons(self, image_path: Path, boxes: list, sam_cfg: dict) -> dict:
        """调 sam_refine.py 子进程：一批像素框 → 原图像素多边形（失败的框为 None）。"""
        python = str(sam_cfg.get("python") or "").strip()
        if not python:
            raise RuntimeError("config.json 缺少 sam.python")
        if not SAM_SCRIPT.is_file():
            raise RuntimeError(f"缺少 {SAM_SCRIPT}")
        url = str(sam_cfg.get("url") or "").strip()
        if not url:
            raise RuntimeError("config.json 缺少 sam.url")
        size = sam_cfg.get("input_size") or (684, 1024)
        try:
            in_h, in_w = int(size[0]), int(size[1])
        except (TypeError, ValueError, IndexError):
            in_h, in_w = 684, 1024
        try:
            timeout = float(sam_cfg.get("timeout") or 120)
        except (TypeError, ValueError):
            timeout = 120.0

        fd, out_path = tempfile.mkstemp(prefix="sam-refine-", suffix=".json")
        os.close(fd)
        cmd = [
            python, str(SAM_SCRIPT),
            "--image", str(image_path),
            "--boxes", json.dumps(boxes, ensure_ascii=False),
            "--url", url,
            "--encoder", str(sam_cfg.get("encoder") or "sam_vit_h_encoder"),
            "--decoder", str(sam_cfg.get("decoder") or "sam_vit_h_decoder"),
            "--input-size", str(in_h), str(in_w),
            "--timeout", str(timeout),
            "--out", out_path,
        ]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout + 30,
            )
            text = ""
            try:
                text = Path(out_path).read_text(encoding="utf-8").strip()
            except OSError:
                text = (proc.stdout or "").strip()
            if not text:
                detail = (proc.stderr or "").strip().splitlines()
                detail = detail[-1] if detail else f"exit={proc.returncode}"
                raise RuntimeError(f"SAM 子进程无输出: {detail}"[-300:])
            data = json.loads(text.splitlines()[-1])
            if not data.get("ok"):
                message = (data.get("error") or {}).get("message") or "SAM 调用失败"
                raise RuntimeError(f"SAM 失败: {message}"[-400:])
            return data
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"SAM 超时（>{int(timeout + 30)}s）") from exc
        finally:
            try:
                Path(out_path).unlink()
            except OSError:
                pass

    def apply_sam(self, result: dict, sam_data: dict) -> dict:
        """把 SAM 多边形写进每个 region 的 samPoints（归一化 {x,y}），maskSource 置 sam。"""
        regions = result.get("regions") or []
        width = int(result.get("width") or sam_data.get("width") or 0)
        height = int(result.get("height") or sam_data.get("height") or 0)
        polygons = sam_data.get("polygons") or []
        out = dict(result)
        new_regions = []
        failed = 0
        for i, region in enumerate(regions):
            item = dict(region) if isinstance(region, dict) else {}
            polygon = polygons[i] if i < len(polygons) else None
            points = []
            ok = bool(polygon) and width > 0 and height > 0
            if ok:
                for pt in polygon:
                    if (
                        not isinstance(pt, (list, tuple))
                        or len(pt) < 2
                        or not _finite(pt[0])
                        or not _finite(pt[1])
                    ):
                        ok = False
                        break
                    points.append({
                        "x": clip01(float(pt[0]) / width),
                        "y": clip01(float(pt[1]) / height),
                    })
            if ok and len(points) >= 3:
                item["samPoints"] = points
            else:
                item["samPoints"] = None
                failed += 1
            new_regions.append(item)
        out["regions"] = new_regions
        out["maskSource"] = "sam"
        return {"result": out, "failed": failed, "regions": len(new_regions)}


class UltralyticsAdapter:
    """云端 Ultralytics Platform VLM：只要框，不占本机 GPU。"""

    def __init__(self, cfg: dict, base_dir: Path):
        from ultra_client import UltralyticsVLM

        self.client = UltralyticsVLM(cfg, base_dir)

    def available(self) -> bool:
        return self.client.available()

    def infer(self, image_path: Path, params: dict) -> dict:
        names = parse_names(params.get("names"))
        if not names:
            raise ValueError("提示词不能为空")
        from PIL import Image

        image = Image.open(image_path).convert("RGB")
        width, height = image.size
        t0 = time.monotonic()
        rows = self.client.locate(image_path, names)
        cost_ms = int((time.monotonic() - t0) * 1000)

        regions = []
        for row in rows or []:
            box = row.get("box") or []
            if len(box) < 4:
                continue
            x1, y1, x2, y2 = (float(v) for v in box[:4])
            if not all(_finite(v) for v in (x1, y1, x2, y2)):
                continue
            regions.append({
                "label": str(row.get("label") or ""),
                "score": 1.0,
                "box": {
                    "x": clip01(x1 / width),
                    "y": clip01(y1 / height),
                    "w": clip01((x2 - x1) / width),
                    "h": clip01((y2 - y1) / height),
                },
            })
        print(
            f"[review] ultra {image_path.name}  names={names}  dets={len(regions)}  {cost_ms}ms",
            flush=True,
        )
        return {
            "result": {"type": "boxes", "width": width, "height": height, "regions": regions},
            "costMs": cost_ms,
            "width": width,
            "height": height,
        }


class GroundingPIAdapter:
    """vLLM OpenAI 兼容 GroundingPI（8082）；不占 8081。"""

    def __init__(self, cfg: dict):
        from gpi_client import GroundingPIClient

        self.client = GroundingPIClient(cfg)

    def available(self) -> bool:
        return self.client.available()

    def infer(self, image_path: Path, params: dict) -> dict:
        names = parse_names(params.get("names"))
        if not names:
            raise ValueError("提示词不能为空")
        from PIL import Image

        image = Image.open(image_path).convert("RGB")
        width, height = image.size
        t0 = time.monotonic()
        base_url = str(params.get("base_url") or "").strip()
        vllm_model = str(params.get("vllm_model") or "").strip()
        rows = self.client.locate(str(image_path), names, base_url=base_url, model=vllm_model)
        cost_ms = int((time.monotonic() - t0) * 1000)
        regions = []
        for row in rows or []:
            box = row.get("box") or []
            if len(box) < 4:
                continue
            x1, y1, x2, y2 = (float(v) for v in box[:4])
            if not all(_finite(v) for v in (x1, y1, x2, y2)):
                continue
            regions.append({
                "label": str(row.get("label") or ""),
                "score": 1.0,
                "box": {
                    "x": clip01(x1 / width),
                    "y": clip01(y1 / height),
                    "w": clip01((x2 - x1) / width),
                    "h": clip01((y2 - y1) / height),
                },
            })
        print(
            f"[review] {params.get('tag') or 'gpi'} {image_path.name}  ep={vllm_model or '-'} {base_url or 'pick'}  names={names}  dets={len(regions)}  {cost_ms}ms",
            flush=True,
        )
        return {
            "result": {"type": "boxes", "width": width, "height": height, "regions": regions},
            "costMs": cost_ms,
            "width": width,
            "height": height,
        }
