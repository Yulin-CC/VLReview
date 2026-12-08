"""
# @Author: 算法组 蔡雨霖
# @Date: 2026-12-01
# @Description: Triton SAM 独立子进程：每图 encode 一次，逐框 decode 出掩膜，转原图像素多边形
# @Command: python sam_refine.py --health
#           python sam_refine.py --image a.jpg --boxes "[[x1,y1,x2,y2]]" --out r.json
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path


SCRIPT_PATH = Path(__file__).resolve()
CONFIG_PATH = SCRIPT_PATH.parent / "config.json"

DEFAULTS = {
    "url": "127.0.0.1:6621",
    "encoder": "sam_vit_h_encoder",
    "decoder": "sam_vit_h_decoder",
    "input_size": [684, 1024],
}


#------------------------------------------#
# 配置
#------------------------------------------#
def load_config(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    sam = data.get("sam") if isinstance(data, dict) else None
    return sam if isinstance(sam, dict) else {}


def build_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Triton SAM 框提示 → 原图多边形")
    parser.add_argument("--config", default=str(CONFIG_PATH), help="config.json，读其中的 sam 段")
    parser.add_argument("--url", default="", help="Triton gRPC host:port")
    parser.add_argument("--encoder", default="")
    parser.add_argument("--decoder", default="")
    parser.add_argument("--input-size", nargs=2, type=int, default=None, metavar=("H", "W"))
    parser.add_argument("--timeout", type=float, default=0.0, help="单次 gRPC 超时秒")
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--health", action="store_true", help="只探活，不推理")
    parser.add_argument("--image", default="", help="输入图片路径")
    parser.add_argument("--boxes", default="", help="像素 xyxy 框的 JSON 数组")
    parser.add_argument("--boxes-file", default="", help="同上，从文件读")
    parser.add_argument("--min-area", type=float, default=32.0, help="掩膜面积下限（像素）")
    parser.add_argument("--simplify", type=float, default=0.5, help="shapely 简化容差")
    parser.add_argument("--max-points", type=int, default=128, help="单个多边形点数上限，超出抽样")
    parser.add_argument("--out", default="", help="结果 JSON 写到此文件（同时打印到 stdout）")
    return parser.parse_args()


def resolve_cfg(args: argparse.Namespace) -> dict:
    raw = load_config(Path(args.config)) if args.config else {}
    size = args.input_size or raw.get("input_size") or DEFAULTS["input_size"]
    try:
        input_size = (int(size[0]), int(size[1]))
    except Exception:
        input_size = tuple(DEFAULTS["input_size"])
    try:
        timeout = float(args.timeout or raw.get("timeout") or 120)
    except Exception:
        timeout = 120.0
    return {
        "url": str(args.url or raw.get("url") or DEFAULTS["url"]).strip(),
        "encoder": str(args.encoder or raw.get("encoder") or DEFAULTS["encoder"]).strip(),
        "decoder": str(args.decoder or raw.get("decoder") or DEFAULTS["decoder"]).strip(),
        "input_size": input_size,
        "timeout": timeout,
        "retries": max(1, int(args.retries or 1)),
    }


#------------------------------------------#
# 输出
#------------------------------------------#
def emit(payload: dict, out_path: str) -> None:
    text = json.dumps(payload, ensure_ascii=False)
    if out_path:
        try:
            Path(out_path).write_text(text + "\n", encoding="utf-8")
        except Exception:
            pass
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def fail(message: str, out_path: str, code: int = 2) -> int:
    emit({"ok": False, "error": {"message": str(message)}}, out_path)
    sys.stderr.write(f"[sam_refine] {message}\n")
    return code


#------------------------------------------#
# Triton 客户端
#------------------------------------------#
def make_client(cfg: dict):
    import tritonclient.grpc as grpcclient

    return grpcclient, grpcclient.InferenceServerClient(url=cfg["url"], verbose=False)


def check_ready(client, cfg: dict) -> dict:
    def _call(fn, name):
        try:
            return bool(fn(name, client_timeout=min(5.0, cfg["timeout"])))
        except TypeError:
            return bool(fn(name))
        except Exception:
            return False

    try:
        try:
            live = bool(client.is_server_live(client_timeout=min(5.0, cfg["timeout"])))
        except TypeError:
            live = bool(client.is_server_live())
    except Exception as exc:
        return {"available": False, "message": f"连不上 {cfg['url']}: {exc}"}
    if not live:
        return {"available": False, "message": f"server not live: {cfg['url']}"}
    enc = _call(client.is_model_ready, cfg["encoder"])
    dec = _call(client.is_model_ready, cfg["decoder"])
    if not (enc and dec):
        return {
            "available": False,
            "message": f"模型未就绪 {cfg['encoder']}={enc} {cfg['decoder']}={dec}",
        }
    return {"available": True, "message": "ok"}


def infer_rpc(client, model, inputs, outputs, cfg: dict):
    last = None
    for attempt in range(cfg["retries"]):
        try:
            return client.infer(
                model_name=model, inputs=inputs, outputs=outputs,
                client_timeout=cfg["timeout"],
            )
        except Exception as exc:
            last = exc
            if attempt >= cfg["retries"] - 1:
                raise
            time.sleep(0.5 * (attempt + 1))
    raise last


def read_rgb(path: Path):
    import cv2
    import numpy as np

    data = np.fromfile(str(path), dtype=np.uint8)
    if data.size == 0:
        raise FileNotFoundError(f"读不到图片: {path}")
    bgr = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if bgr is None:
        raise ValueError(f"无法解码图片: {path}")
    return cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)


def encode(client, cfg: dict, grpcclient, rgb):
    import cv2
    import numpy as np

    target_h, target_w = cfg["input_size"]
    height, width = rgb.shape[:2]
    scale = min(target_w / width, target_h / height)
    transform = np.array([[scale, 0, 0], [0, scale, 0], [0, 0, 1]], dtype=np.float32)
    warped = cv2.warpAffine(
        rgb, transform[:2], (target_w, target_h), flags=cv2.INTER_LINEAR,
    ).astype(np.float32)
    inp = grpcclient.InferInput("input_image", warped.shape, "FP32")
    inp.set_data_from_numpy(warped)
    result = infer_rpc(
        client, cfg["encoder"], [inp],
        [grpcclient.InferRequestedOutput("image_embeddings")], cfg,
    )
    return {
        "image_embedding": result.as_numpy("image_embeddings").astype(np.float32),
        "original_size": (height, width),
        "transform_matrix": transform,
    }


def decode_box(client, cfg: dict, grpcclient, encoded, box):
    """单个像素 xyxy 框 → 逆变换回原图尺寸的 float mask（布尔取值）。"""
    import cv2
    import numpy as np

    x1, y1, x2, y2 = [float(v) for v in box[:4]]
    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1
    points = np.array([[[x1, y1], [x2, y2]]], dtype=np.float32)
    labels = np.array([[2.0, 3.0]], dtype=np.float32)
    ones = np.ones((1, 2, 1), dtype=np.float32)
    coords = np.matmul(
        np.concatenate([points, ones], axis=2), encoded["transform_matrix"].T,
    )[:, :, :2].astype(np.float32)

    mask_input = np.zeros((1, 1, 256, 256), dtype=np.float32)
    has_mask = np.zeros(1, dtype=np.float32)
    orig_im_size = np.array(cfg["input_size"], dtype=np.float32)
    embedding = encoded["image_embedding"]

    inputs = [
        grpcclient.InferInput("image_embeddings", embedding.shape, "FP32"),
        grpcclient.InferInput("point_coords", coords.shape, "FP32"),
        grpcclient.InferInput("point_labels", labels.shape, "FP32"),
        grpcclient.InferInput("mask_input", mask_input.shape, "FP32"),
        grpcclient.InferInput("has_mask_input", has_mask.shape, "FP32"),
        grpcclient.InferInput("orig_im_size", orig_im_size.shape, "FP32"),
    ]
    inputs[0].set_data_from_numpy(embedding)
    inputs[1].set_data_from_numpy(coords)
    inputs[2].set_data_from_numpy(labels)
    inputs[3].set_data_from_numpy(mask_input)
    inputs[4].set_data_from_numpy(has_mask)
    inputs[5].set_data_from_numpy(orig_im_size)
    outputs = [
        grpcclient.InferRequestedOutput("masks"),
        grpcclient.InferRequestedOutput("iou_predictions"),
    ]
    result = infer_rpc(client, cfg["decoder"], inputs, outputs, cfg)
    masks = result.as_numpy("masks")
    if masks is None:
        return None

    mask = masks
    while mask.ndim > 2:
        mask = mask[0]
    original_h, original_w = encoded["original_size"]
    inv = np.linalg.inv(encoded["transform_matrix"])
    restored = cv2.warpAffine(
        mask.astype(np.float32), inv[:2], (original_w, original_h),
        flags=cv2.INTER_LINEAR,
    )
    return restored > 0.5


def mask_to_polygon(mask, min_area: float, simplify: float, max_points: int):
    import cv2
    import numpy as np

    if mask is None:
        return None
    binary = np.ascontiguousarray(mask.astype(np.uint8)) * 255
    contours, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    if not contours:
        return None
    contour = max(contours, key=cv2.contourArea)
    if float(cv2.contourArea(contour)) < min_area:
        return None
    pts = contour.reshape(-1, 2)
    if len(pts) < 3:
        return None
    coords = simplify_pts(pts, simplify, max_points)
    if len(coords) < 3:
        return None
    return [[round(float(x), 2), round(float(y), 2)] for x, y in coords]


def simplify_pts(pts, simplify: float, max_points: int):
    try:
        from shapely.geometry import Polygon

        poly = Polygon(pts)
        if not poly.is_valid:
            poly = poly.buffer(0)
        if poly.is_empty:
            raise ValueError("empty")
        if poly.geom_type == "MultiPolygon":
            poly = max(poly.geoms, key=lambda g: g.area)
        if simplify and simplify > 0:
            poly = poly.simplify(float(simplify), preserve_topology=True)
        coords = list(poly.exterior.coords)
        if len(coords) >= 2 and coords[0] == coords[-1]:
            coords = coords[:-1]
        if len(coords) >= 3:
            return sample_pts(coords, max_points)
    except Exception:
        pass
    return sample_pts([[float(x), float(y)] for x, y in pts], max_points)


def sample_pts(coords, max_points: int):
    n = len(coords)
    if not max_points or n <= max_points:
        return [[float(x), float(y)] for x, y in coords]
    step = n / float(max_points)
    return [
        [float(coords[int(i * step)][0]), float(coords[int(i * step)][1])]
        for i in range(max_points)
    ]


def load_boxes(args: argparse.Namespace):
    raw = args.boxes
    if not raw and args.boxes_file:
        raw = Path(args.boxes_file).read_text(encoding="utf-8")
    if not raw:
        return []
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError("boxes 需为数组")
    return data[:1000]


#------------------------------------------#
# 主流程
#------------------------------------------#
def main() -> int:
    args = build_args()
    cfg = resolve_cfg(args)
    out_path = args.out

    try:
        grpcclient, client = make_client(cfg)
    except ImportError as exc:
        return fail(f"缺少 tritonclient: {exc}", out_path)

    if args.health:
        state = check_ready(client, cfg)
        emit({"ok": True, "available": bool(state["available"]),
              "url": cfg["url"], "message": state["message"]}, out_path)
        return 0 if state["available"] else 1

    image = (args.image or "").strip()
    if not image:
        return fail("缺少 --image", out_path)
    image_path = Path(image)
    if not image_path.is_file():
        return fail(f"图片不存在: {image_path}", out_path)
    try:
        boxes = load_boxes(args)
    except Exception as exc:
        return fail(f"boxes 解析失败: {exc}", out_path)

    try:
        state = check_ready(client, cfg)
        if not state["available"]:
            return fail(f"SAM 不可用: {state['message']}", out_path, code=3)
        rgb = read_rgb(image_path)
        t0 = time.monotonic()
        encoded = encode(client, cfg, grpcclient, rgb)
        encode_ms = int((time.monotonic() - t0) * 1000)

        t1 = time.monotonic()
        polygons, failures = [], 0
        for box in boxes:
            if not isinstance(box, (list, tuple)) or len(box) < 4:
                polygons.append(None)
                failures += 1
                continue
            try:
                mask = decode_box(client, cfg, grpcclient, encoded, box)
                polygons.append(
                    mask_to_polygon(mask, args.min_area, args.simplify, args.max_points)
                )
            except Exception as exc:
                sys.stderr.write(f"[sam_refine] box {box} 失败: {exc}\n")
                polygons.append(None)
            if polygons[-1] is None:
                failures += 1
        decode_ms = int((time.monotonic() - t1) * 1000)
    except Exception as exc:
        return fail(str(exc), out_path)

    height, width = encoded["original_size"]
    emit({
        "ok": True,
        "url": cfg["url"],
        "width": int(width),
        "height": int(height),
        "count": len(polygons),
        "failed": failures,
        "encodeMs": encode_ms,
        "decodeMs": decode_ms,
        "totalMs": encode_ms + decode_ms,
        "polygons": polygons,
    }, out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
