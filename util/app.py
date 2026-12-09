"""
# @Author: 算法组 蔡雨霖
# @Date: 2026-08-26
# @Description: 复核服务 HTTP：静态页、任务 API、本地图片；推理在后台队列执行
"""
from __future__ import annotations

import json
import mimetypes
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from adapter import GroundingPIAdapter, UltralyticsAdapter, YoloeAdapter
from store import FILE_NAME_RE, TaskStore, now_iso, public_item, public_task, safe_filename


IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}
SAM_SCRIPT = Path(__file__).resolve().parent / "sam_refine.py"
SAM_ITEM_RE = re.compile(r"^/api/tasks/([^/]+)/items/(\d+)/sam/?$")
DROP_ITEM_RE = re.compile(r"^/api/tasks/([^/]+)/items/(\d+)/drop/?$")
DROP_BOX_RE = re.compile(r"^/api/tasks/([^/]+)/items/(\d+)/drop-box/?$")
APPEND_TASK_RE = re.compile(r"^/api/tasks/([^/]+)/append/?$")
RERUN_TASK_RE = re.compile(r"^/api/tasks/([^/]+)/rerun/?$")
RUN_TASK_RE = re.compile(r"^/api/tasks/([^/]+)/run/?$")
DROP_MODEL_RE = re.compile(r"^/api/tasks/([^/]+)/models/([^/]+)/?$")
SAM_PROBE_INTERVAL = 30.0
SAM_PROBE_TIMEOUT = 6.0


def _ok(data):
    return {"ok": True, "data": data}


def _err(message: str):
    return {"ok": False, "error": {"message": message}}


def looks_like_image(name: str, blob: bytes) -> str | None:
    ext = Path(name).suffix.lower()
    if ext not in IMAGE_EXTS:
        ext = ""
    if blob.startswith(b"\xff\xd8\xff"):
        return ext if ext in {".jpg", ".jpeg"} else ".jpg"
    if blob.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if blob.startswith(b"BM"):
        return ".bmp"
    if blob.startswith(b"RIFF") and blob[8:12] == b"WEBP":
        return ".webp"
    if blob[:4] in (b"II*\x00", b"MM\x00*"):
        return ext if ext in {".tif", ".tiff"} else ".tif"
    return ext or None


def parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], list[tuple[str, bytes]]]:
    match = re.search(r"boundary=([^;]+)", content_type or "", re.I)
    if not match:
        raise ValueError("缺少 multipart boundary")
    boundary = match.group(1).strip().strip('"')
    delim = b"--" + boundary.encode("ascii", "ignore")
    fields: dict[str, str] = {}
    files: list[tuple[str, bytes]] = []
    for raw in body.split(delim):
        chunk = raw
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        if not chunk or chunk.startswith(b"--"):
            continue
        header_blob, sep, data = chunk.partition(b"\r\n\r\n")
        if not sep:
            continue
        if data.endswith(b"\r\n"):
            data = data[:-2]
        header_text = header_blob.decode("utf-8", "replace")
        name_m = re.search(r'name="([^"]*)"', header_text, re.I)
        if not name_m:
            continue
        name = name_m.group(1)
        star = re.search(r"filename\*=(?:UTF-8|utf-8)''([^;\r\n]+)", header_text)
        plain = re.search(r'filename="([^"]*)"', header_text)
        if star or plain is not None:
            filename = unquote(star.group(1)) if star else (plain.group(1) if plain else "")
            files.append((filename or "image.jpg", data))
        else:
            fields[name] = data.decode("utf-8", "replace").strip()
    return fields, files


class ReviewApp:
    def __init__(self, cfg: dict, project_root: Path, data_dir: Path, static_dir: Path, device: str):
        self.cfg = cfg
        self.project_root = project_root
        self.static_dir = static_dir.resolve()
        self.store = TaskStore(data_dir)
        self.device = device
        self.max_bytes = int(cfg.get("max_request_bytes") or 64 * 1024 * 1024)
        self.max_files = int(cfg.get("max_files_per_task") or 50)
        self.server_dir = Path(__file__).resolve().parent.parent
        self.ultra = UltralyticsAdapter(cfg.get("ultralytics") or {}, self.server_dir)
        self.gpi = GroundingPIAdapter(cfg.get("vllm_openai") or {})
        self.models = self._load_models(cfg.get("models") or [])
        predict_cfg = self._load_predict_cfg(cfg.get("predict_config") or "")
        self.adapter = YoloeAdapter(
            project_root, device, predict_cfg,
            yoloe_root=cfg.get("yoloe_root") or os.environ.get("YOLOE_ROOT"),
        )
        self.jobs: queue.Queue[tuple] = queue.Queue()
        self.worker = threading.Thread(target=self._worker_loop, name="yoloe-review-worker", daemon=True)
        self._append_lock = threading.Lock()

        #-------------#
        # SAM 补算走独立队列 + 独立 worker，推理队列不受影响
        #-------------#
        self.sam_cfg = self._load_sam_cfg(cfg.get("sam") or {})
        self.sam_enabled = bool(self.sam_cfg.get("url") and self.sam_cfg.get("python"))
        self.sam_available = False
        self._sam_lock = threading.Lock()
        self._sam_pending: set[tuple[str, int]] = set()
        self.sam_jobs: queue.Queue[tuple[str, int]] = queue.Queue()
        self.sam_worker = threading.Thread(target=self._sam_worker_loop, name="yoloe-review-sam", daemon=True)

        n = self.store.mark_interrupted()
        if n:
            print(f"[review] marked {n} leftover running task(s) interrupted", flush=True)
        self.worker.start()

        if self.sam_enabled:
            t0 = time.monotonic()
            self.sam_available = self.probe_sam()
            print(
                f"[review] sam {self.sam_cfg['url']}  available={self.sam_available}"
                f"  probe={int((time.monotonic() - t0) * 1000)}ms",
                flush=True,
            )
            self.sam_worker.start()
            threading.Thread(
                target=self._sam_probe_loop, name="yoloe-review-sam-probe", daemon=True,
            ).start()
        else:
            print("[review] sam disabled (config.json 缺少 sam.url / sam.python)", flush=True)

    def _load_sam_cfg(self, raw: dict) -> dict:
        size = raw.get("input_size") or [684, 1024]
        try:
            input_size = (int(size[0]), int(size[1]))
        except (TypeError, ValueError, IndexError):
            input_size = (684, 1024)
        try:
            timeout = float(raw.get("timeout") or 120)
        except (TypeError, ValueError):
            timeout = 120.0
        return {
            "url": str(raw.get("url") or "").strip(),
            "python": str(raw.get("python") or "").strip(),
            "encoder": str(raw.get("encoder") or "sam_vit_h_encoder").strip(),
            "decoder": str(raw.get("decoder") or "sam_vit_h_decoder").strip(),
            "input_size": input_size,
            "timeout": timeout,
        }

    def _load_predict_cfg(self, rel: str) -> dict:
        if not rel:
            return {}
        path = Path(rel)
        if not path.is_absolute():
            path = self.project_root / path
        if not path.is_file():
            return {}
        try:
            import yaml
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            return data.get("predict") or {}
        except Exception:
            return {}


    @staticmethod
    def _backend(row) -> str:
        raw = str((row or {}).get("backend") or "yoloe_local").strip().lower()
        if raw in ("", "yoloe", "yoloe_local"):
            return "yoloe_local"
        if raw in ("vllm_openai", "groundingpi"):
            return "vllm_openai"
        return raw

    def _infer_one(self, model, image_path: Path, params: dict) -> dict:
        backend = self._backend(model)
        if backend == "yoloe_local":
            return self.adapter.infer(image_path, Path(model["weights"]), params)
        if backend == "ultralytics":
            return self.ultra.infer(image_path, params)
        if backend == "vllm_openai":
            p = dict(params or {})
            p["base_url"] = str(model.get("base_url") or "").strip()
            p["vllm_model"] = str(model.get("vllm_model") or "").strip()
            p["tag"] = str(model.get("id") or "vllm")
            return self.gpi.infer(image_path, p)
        raise ValueError(f"未知 backend: {backend}")

    def _load_models(self, rows: list) -> list[dict]:
        models = []
        for row in rows:
            mid = str(row.get("id") or "").strip()
            backend = self._backend(row)
            if not mid:
                continue
            if backend == "ultralytics":
                item = {
                    "id": mid,
                    "name": str(row.get("name") or mid),
                    "weights": "",
                    "backend": backend,
                    "available": self.ultra.available(),
                }
                models.append(item)
                if not item["available"]:
                    print(f"[review] ultra model {mid} unavailable (no API key)", flush=True)
                continue
            if backend == "vllm_openai":
                base_url = str(row.get("base_url") or "").strip().rstrip("/")
                vllm_model = str(row.get("model") or "").strip()
                ok = self.gpi.client.health_url(base_url) if base_url else self.gpi.available()
                item = {
                    "id": mid,
                    "name": str(row.get("name") or mid),
                    "weights": "",
                    "backend": backend,
                    "base_url": base_url,
                    "vllm_model": vllm_model,
                    "available": ok,
                }
                models.append(item)
                continue
            weights = str(row.get("weights") or "").strip()
            if not weights:
                continue
            path = Path(weights)
            if not path.is_absolute():
                path = (self.project_root / path).resolve()
            else:
                path = path.resolve()
            item = {
                "id": mid,
                "name": str(row.get("name") or mid),
                "weights": str(path),
                "backend": "yoloe_local",
                "available": path.is_file(),
            }
            models.append(item)
            if not item["available"]:
                print(f"[review] model missing: {mid} -> {path}", flush=True)
        return models

    def public_config(self) -> dict:
        defaults = dict(self.cfg.get("defaults") or {})
        return {
            "device": self.device,
            "maxUploadMB": round(self.max_bytes / (1024 * 1024), 1),
            "maxFilesPerTask": self.max_files,
            "defaults": {
                "conf": float(defaults.get("conf", 0.25)),
                "names": str(defaults.get("names") or "person, car"),
            },
            "models": [
                {"id": m["id"], "name": m["name"], "available": m["available"],
                 "backend": m.get("backend", "yoloe_local")}
                for m in self.models
            ],
            "sam": {
                "url": self.sam_cfg["url"] if self.sam_enabled else "",
                "available": bool(self.sam_available),
            },
        }

    def model_by_id(self, model_id: str) -> dict:
        for row in self.models:
            if row["id"] == model_id:
                return row
        raise ValueError(f"未知模型: {model_id}")

    def enqueue(self, task_id: str):
        self.jobs.put(("infer", task_id))

    def enqueue_append(self, task_id: str, params: dict):
        self.jobs.put(("append", task_id, params))

    #-------------#
    # 往已存在的任务里追加一轮推理（同一个模型、同一条队列，不另开 GPU 并发路径）
    #-------------#
    def model_weights(self, task: dict) -> Path:
        model = self.model_by_id((task.get("model") or {}).get("id", ""))
        if self._backend(model) != "yoloe_local":
            raise ValueError(f"{model['id']} 不是本地权重模型")
        return Path(model["weights"])

    @staticmethod
    def _iou(a: dict, b: dict) -> float:
        ax1, ay1 = float(a.get("x", 0)), float(a.get("y", 0))
        bx1, by1 = float(b.get("x", 0)), float(b.get("y", 0))
        ax2, ay2 = ax1 + float(a.get("w", 0)), ay1 + float(a.get("h", 0))
        bx2, by2 = bx1 + float(b.get("w", 0)), by1 + float(b.get("h", 0))
        iw = max(0.0, min(ax2, bx2) - max(ax1, bx1))
        ih = max(0.0, min(ay2, by2) - max(ay1, by1))
        inter = iw * ih
        union = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter
        return inter / union if union > 0 else 0.0

    def _stamp_regions(self, regions: list, model: dict) -> list:
        mid = str((model or {}).get("id") or "")
        name = str((model or {}).get("name") or mid)
        out = []
        for r in regions or []:
            if not isinstance(r, dict):
                continue
            rec = dict(r)
            rec["model"] = mid
            rec["modelName"] = name
            out.append(rec)
        return out

    def _region_model(self, region: dict, default_mid: str = "") -> str:
        return str((region or {}).get("model") or default_mid or "")

    def merge_regions(self, result: dict, fresh: list, default_mid: str = "") -> tuple[dict, int]:
        """同 label 且 IoU >= 0.95 视为重复；其余并入。
        整类删除只是整理这一轮的结果，不当永久黑名单：用同一个词重新追加，
        删过的类会正常回来（droppedLabels 仍然记着，只是不再影响追加）。"""
        merged = dict(result or {})
        regions = list(merged.get("regions") or [])
        added = 0
        for cand in fresh or []:
            if not isinstance(cand, dict):
                continue
            label = str(cand.get("label") or "")
            box = cand.get("box") or {}
            cand_m = self._region_model(cand, default_mid)
            if any(
                str((exist or {}).get("label") or "") == label
                and self._region_model(exist, default_mid) == cand_m
                and self._iou(box, (exist or {}).get("box") or {}) >= 0.95
                for exist in regions
            ):
                continue
            regions.append(cand)
            added += 1
        merged["regions"] = regions
        return merged, added

    def request_run_pending(self, task_id: str, body: dict | None = None) -> tuple[int, dict]:
        body = body if isinstance(body, dict) else {}
        want = body.get("indexes")
        want_set = None
        if want is not None:
            try:
                want_set = set(int(x) for x in want)
            except (TypeError, ValueError):
                return 400, _err("indexes 无效")
        task = self.store.load_task(task_id)
        n = 0
        for item in task.get("items") or []:
            idx = int(item.get("index", 0))
            if want_set is not None and idx not in want_set:
                continue
            if item.get("status") == "pending":
                self.store.update_item(task_id, idx, {"status": "queued", "error": None})
                n += 1
        if n == 0:
            return 409, _err("没有待推理的图像")
        self.store.update_task(task_id, {"status": "running", "appending": False})
        self.enqueue(task_id)
        return 202, _ok({"queued": n})

    def request_append(self, task_id: str, body: dict) -> tuple[int, dict]:
        task = self.store.load_task(task_id)
        params = self.adapter.validate_params({
            "names": (body or {}).get("names"),
            "conf": (body or {}).get("conf", (task.get("params") or {}).get("conf", 0.25)),
        })
        want = str((body or {}).get("model") or "").strip()
        try:
            model = self.model_by_id(want or ((task.get("model") or {}).get("id") or ""))
        except ValueError:
            return 400, _err("模型不可用")
        if not model.get("available"):
            return 400, _err("模型不可用")
        params["model"] = model["id"]
        scope = str((body or {}).get("scope") or "all").strip().lower()
        if scope == "current":
            try:
                idx = int((body or {}).get("index"))
            except (TypeError, ValueError):
                return 400, _err("缺少当前图像")
            params["indexes"] = [idx]
        else:
            params["indexes"] = None
        with self._append_lock:
            task = self.store.load_task(task_id)
            if task.get("appending"):
                return 409, _err("这条任务正在推理，等它跑完")
            if task.get("status") in ("running", "queued"):
                return 409, _err("这条任务正在推理，等它跑完")
            success = [it for it in (task.get("items") or []) if it.get("status") == "success"]
            want = params.get("indexes")
            if want is not None:
                success = [it for it in success if int(it.get("index", -1)) in set(int(x) for x in want)]
            if not success:
                return 409, _err("这条任务里没有推理成功的图，无法追加")
            models = list(task.get("models") or [])
            if not any(str((m or {}).get("id") or "") == model["id"] for m in models):
                models.append({"id": model["id"], "name": model.get("name") or model["id"]})
            self.store.update_task(task_id, {
                "appending": True,
                "status": "running",
                "models": models,
            })
        self.enqueue_append(task_id, params)
        print(
            f"[review] append {task_id}  model={model['id']}  names={params['names']}  conf={params['conf']}",
            flush=True,
        )
        return 202, _ok({
            "queued": True,
            "names": params["names"],
            "conf": params["conf"],
            "model": {"id": model["id"], "name": model.get("name") or model["id"]},
        })

    def request_rerun(self, task_id: str, body: dict) -> tuple[int, dict]:
        task = self.store.load_task(task_id)
        model_id = str((body or {}).get("model") or "").strip()
        try:
            model = self.model_by_id(model_id)
        except ValueError:
            return 400, _err("模型不可用")
        if not model.get("available"):
            return 400, _err("模型不可用")
        params = self.adapter.validate_params({
            "names": (body or {}).get("names"),
            "conf": (body or {}).get("conf", (task.get("params") or {}).get("conf", 0.25)),
        })
        old_items = task.get("items") or []
        if not old_items:
            return 409, _err("这条任务没有图片，没法重新推理")

        plan = []
        for old in old_items:
            inputs = old.get("inputs") or []
            if not inputs:
                continue
            filename = Path(inputs[0]["url"]).name
            src = self.store.resolve_file(task_id, filename)
            if not src.is_file():
                return 400, _err(f"原任务的图片不见了: {filename}")
            plan.append((filename, str(old.get("name") or filename), src))
        if not plan:
            return 409, _err("这条任务没有图片，没法重新推理")

        items = [
            {
                "index": i,
                "name": name,
                "status": "queued",
                "inputs": [{"role": "image", "url": f"/data/PLACEHOLDER/files/{filename}"}],
                "result": None,
                "error": None,
                "costMs": None,
            }
            for i, (filename, name, _src) in enumerate(plan)
        ]
        created = self.store.create_task(
            model={"id": model["id"], "name": model["name"]},
            params={"names": params["names"], "conf": params["conf"]},
            items=items,
            source=str(task.get("source") or ""),
        )
        new_id = created["id"]
        files_dir = self.store.files_dir(new_id)
        for filename, _name, src in plan:
            # 原样复制字节，不重新编码
            shutil.copyfile(src, files_dir / filename)
        for item in created["items"]:
            filename = Path(item["inputs"][0]["url"]).name
            item["inputs"][0]["url"] = f"/data/{new_id}/files/{filename}"
        self.store.save_task(created)
        self.enqueue(new_id)
        print(
            f"[review] rerun {task_id} -> {new_id}  model={model['id']}"
            f"  names={params['names']}  images={len(plan)}",
            flush=True,
        )
        return 202, _ok({
            "taskId": new_id,
            "model": {"id": model["id"], "name": model["name"]},
            "names": params["names"],
            "conf": params["conf"],
        })

    def drop_model(self, task_id: str, model_id: str) -> dict:
        task = self.store.load_task(task_id)
        mid = str(model_id or "").strip()
        default_mid = str((task.get("model") or {}).get("id") or "")
        for item in task.get("items") or []:
            index = int(item.get("index", 0))
            result = dict(item.get("result") or {})
            regs = [
                r for r in (result.get("regions") or [])
                if isinstance(r, dict) and self._region_model(r, default_mid) != mid
            ]
            result["regions"] = regs
            self.store.update_item(task_id, index, {"result": result})
        models = [m for m in (task.get("models") or []) if str((m or {}).get("id") or "") != mid]
        patch = {"models": models}
        if default_mid == mid and models:
            patch["model"] = {"id": models[0]["id"], "name": models[0].get("name") or models[0]["id"]}
        self.store.update_task(task_id, patch)
        return self.store.load_task(task_id)

    def _run_append(self, task_id: str, params: dict):
        try:
            task = self.store.load_task(task_id)
            model = self.model_by_id(str(params.get("model") or (task.get("model") or {}).get("id") or ""))
            names = list(params.get("names") or [])
            conf = float(params.get("conf") or 0.25)
            default_mid = str((task.get("model") or {}).get("id") or "")
            want = params.get("indexes")
            want_set = set(int(x) for x in want) if want is not None else None
            for item in task.get("items") or []:
                if item.get("status") != "success":
                    continue
                index = int(item.get("index", 0))
                if want_set is not None and index not in want_set:
                    continue
                try:
                    filename = Path(item["inputs"][0]["url"]).name
                    image_path = self.store.resolve_file(task_id, filename)
                    t0 = time.monotonic()
                    out = self._infer_one(model, image_path, {"names": names, "conf": conf})
                    fresh = self._stamp_regions((out.get("result") or {}).get("regions") or [], model)
                    merged, added = self.merge_regions(
                        item.get("result") or {},
                        fresh,
                        default_mid=default_mid,
                    )
                    runs = list(item.get("runs") or [])
                    runs.append({
                        "at": now_iso(),
                        "model": model["id"],
                        "names": names,
                        "conf": conf,
                        "added": added,
                        "costMs": out.get("costMs"),
                        "elapsedMs": int((time.monotonic() - t0) * 1000),
                    })
                    self.store.update_item(task_id, index, {"result": merged, "runs": runs})
                    print(
                        f"[review] append {task_id}#{index}  +{added}  regions={len(merged.get('regions') or [])}",
                        flush=True,
                    )
                except Exception as exc:
                    print(f"[review] append {task_id}#{index} failed: {exc}", flush=True)
        finally:
            try:
                self.store.update_task(task_id, {"appending": False})
                self.store.finish_task(task_id)
            except Exception:
                traceback.print_exc()

    #-------------#
    # 删除单个框（画布上选中一个 region 再删）
    #-------------#
    def request_drop_box(self, task_id: str, index: int, region_index: int) -> tuple[int, dict]:
        task = self.store.load_task(task_id)
        items = task.get("items") or []
        if index < 0 or index >= len(items):
            return 404, _err("该任务没有这张图")
        item = items[index]
        if item.get("status") != "success":
            return 409, _err("该图还没推理成功，暂不能删除结果")
        result = dict(item.get("result") or {})
        regions = list(result.get("regions") or [])
        try:
            position = int(region_index)
        except (TypeError, ValueError):
            raise ValueError("index 需为整数")
        if position < 0 or position >= len(regions):
            raise ValueError(f"下标越界（共 {len(regions)} 个框）")
        removed = regions.pop(position)
        result["regions"] = regions
        updated = self.store.update_item(task_id, index, {"result": result})
        saved = (updated.get("items") or [])[index]
        print(
            f"[review] drop-box {task_id}#{index}  idx={position}"
            f"  label={((removed or {}).get('label'))}  left={len(regions)}",
            flush=True,
        )
        return 200, _ok(public_item(saved))

    #-------------#
    # 删除当前图里某一类的全部结果（只动这一个 item，写回 task.json）
    #-------------#
    @staticmethod
    def _region_key(region: dict) -> str:
        if not isinstance(region, dict):
            return ""
        return json.dumps([region.get("label"), region.get("box")], sort_keys=True, ensure_ascii=False)

    def request_drop(self, task_id: str, index: int, labels: list) -> tuple[int, dict]:
        wanted = []
        for raw in labels or []:
            name = str(raw or "").strip()
            if name and name not in wanted:
                wanted.append(name)
        if not wanted:
            raise ValueError("labels 不能为空")
        task = self.store.load_task(task_id)
        items = task.get("items") or []
        if index < 0 or index >= len(items):
            return 404, _err("该任务没有这张图")
        item = items[index]
        if item.get("status") != "success":
            return 409, _err("该图还没推理成功，暂不能删除结果")

        result = dict(item.get("result") or {})
        regions = list(result.get("regions") or [])
        kept = [r for r in regions if str((r or {}).get("label") or "") not in wanted]
        removed = len(regions) - len(kept)
        #-------------#
        # 0 条被删也照样记一笔「本图已删」：regions 不动，只写 droppedLabels，刷新后标记还在
        #-------------#
        dropped = list(item.get("droppedLabels") or [])
        marked = [name for name in wanted if name not in dropped]
        if removed <= 0 and not marked:
            return 200, _ok(public_item(item))

        result["regions"] = kept
        dropped.extend(marked)
        patch = {"result": result, "droppedLabels": dropped}
        updated = self.store.update_item(task_id, index, patch)
        saved = (updated.get("items") or [])[index]
        print(
            f"[review] drop {task_id}#{index}  labels={wanted}  removed={removed}"
            f"  marked={marked}  left={len(kept)}",
            flush=True,
        )
        return 200, _ok(public_item(saved))

    #-------------#
    # SAM：探活
    #-------------#
    def _sam_run(self, extra: list[str], timeout: float) -> dict:
        cmd = [self.sam_cfg["python"], str(SAM_SCRIPT)]
        cmd += [
            "--url", self.sam_cfg["url"],
            "--encoder", self.sam_cfg["encoder"],
            "--decoder", self.sam_cfg["decoder"],
            "--input-size", str(self.sam_cfg["input_size"][0]), str(self.sam_cfg["input_size"][1]),
            "--timeout", str(min(self.sam_cfg["timeout"], timeout)),
        ]
        fd, out_path = tempfile.mkstemp(prefix="sam-", suffix=".json")
        os.close(fd)
        try:
            proc = subprocess.run(
                cmd + extra + ["--out", out_path],
                capture_output=True, text=True, timeout=timeout,
            )
            try:
                text = Path(out_path).read_text(encoding="utf-8").strip()
            except OSError:
                text = (proc.stdout or "").strip()
            if not text:
                return {"ok": False, "error": {"message": (proc.stderr or "").strip()[-300:] or "sam_refine 无输出"}}
            return json.loads(text.splitlines()[-1])
        except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as exc:
            return {"ok": False, "error": {"message": f"{type(exc).__name__}: {exc}"}}
        finally:
            try:
                Path(out_path).unlink()
            except OSError:
                pass

    def probe_sam(self) -> bool:
        if not self.sam_enabled or not SAM_SCRIPT.is_file():
            return False
        data = self._sam_run(["--health"], timeout=SAM_PROBE_TIMEOUT)
        return bool(data.get("available"))

    def _sam_probe_loop(self):
        while True:
            time.sleep(SAM_PROBE_INTERVAL)
            try:
                self.sam_available = self.probe_sam()
            except Exception:
                self.sam_available = False

    #-------------#
    # SAM：受理与队列
    #-------------#
    @staticmethod
    def _sam_missing(item: dict) -> bool:
        regions = ((item.get("result") or {}).get("regions") or [])
        if not regions:
            return False
        return any("samPoints" not in r for r in regions if isinstance(r, dict))

    def request_sam(self, task_id: str, index: int) -> tuple[int, dict]:
        task = self.store.load_task(task_id)
        items = task.get("items") or []
        if index < 0 or index >= len(items):
            return 404, _err("该任务没有这张图")
        item = items[index]
        if item.get("status") != "success":
            return 409, _err("该图还没推理成功，暂不能补算 SAM")
        if not self.sam_enabled:
            return 503, _err("服务端未配置 SAM")
        if not self.sam_available:
            return 503, _err("Triton SAM 暂时不可用，稍后重试")
        if not self._sam_missing(item):
            return 200, _ok(public_item(item))

        key = (task_id, index)
        with self._sam_lock:
            if key in self._sam_pending:
                return 202, _ok({"status": "running", "index": index, "taskId": task_id})
            self._sam_pending.add(key)
        try:
            updated = self.store.update_item(task_id, index, {"sam": {"status": "running"}})
        except Exception:
            with self._sam_lock:
                self._sam_pending.discard(key)
            raise
        self.sam_jobs.put(key)
        return 202, _ok({"status": "queued", "index": index, "taskId": task_id,
                         "item": public_item((updated.get("items") or [])[index])})

    def _sam_worker_loop(self):
        while True:
            task_id, index = self.sam_jobs.get()
            try:
                self._run_sam(task_id, index)
            except Exception as exc:
                print(f"[review] sam {task_id}#{index} error: {exc}", flush=True)
                traceback.print_exc()
                try:
                    self.store.update_item(task_id, index, {
                        "sam": {"status": "error", "message": str(exc)[:500]},
                    })
                except Exception:
                    pass
            finally:
                with self._sam_lock:
                    self._sam_pending.discard((task_id, index))
                self.sam_jobs.task_done()

    def _run_sam(self, task_id: str, index: int):
        task = self.store.load_task(task_id)
        items = task.get("items") or []
        if index < 0 or index >= len(items):
            raise ValueError("该任务没有这张图")
        item = items[index]
        if item.get("status") != "success":
            raise ValueError("该图还没推理成功")
        result = item.get("result") or {}
        regions = result.get("regions") or []
        if not regions:
            self.store.update_item(task_id, index, {
                "sam": {"status": "done", "regions": 0, "failed": 0, "ms": 0},
            })
            return

        filename = Path(item["inputs"][0]["url"]).name
        image_path = self.store.resolve_file(task_id, filename)
        boxes = self.adapter.sam_boxes(result)
        t0 = time.monotonic()
        data = self.adapter.sam_polygons(image_path, boxes, self.sam_cfg)
        ms = int((time.monotonic() - t0) * 1000)
        applied = self.adapter.apply_sam(result, data)

        #-------------#
        # 重新读一次再按 (label, box) 合并：期间可能有别的写入（比如删了某一类），
        # 按 key 合并不会把已删的 region 复活，也不会错位
        #-------------#
        points_by_key = {
            self._region_key(r): r.get("samPoints")
            for r in (applied["result"].get("regions") or [])
        }
        fresh = (self.store.load_task(task_id).get("items") or [])[index]
        fresh_result = dict(fresh.get("result") or {})
        fresh_regions = [dict(r) for r in (fresh_result.get("regions") or [])]
        matched = 0
        failed = 0
        for region in fresh_regions:
            key = self._region_key(region)
            if key not in points_by_key:
                continue
            region["samPoints"] = points_by_key[key]
            matched += 1
            if region["samPoints"] is None:
                failed += 1
        if not matched and fresh_regions:
            raise RuntimeError("图上的框在补算期间变了，请重试")
        fresh_result["regions"] = fresh_regions
        fresh_result["maskSource"] = "sam"
        self.store.update_item(task_id, index, {
            "result": fresh_result,
            "sam": {
                "status": "done",
                "regions": len(fresh_regions),
                "matched": matched,
                "failed": failed,
                "ms": ms,
                "encodeMs": data.get("encodeMs"),
                "decodeMs": data.get("decodeMs"),
            },
        })
        print(
            f"[review] sam {task_id}#{index}  regions={len(fresh_regions)}"
            f"  matched={matched}  failed={failed}  {ms}ms",
            flush=True,
        )

    def _worker_loop(self):
        while True:
            job = self.jobs.get()
            task_id = job[1] if len(job) > 1 else ""
            try:
                if job[0] == "append":
                    self._run_append(job[1], job[2])
                else:
                    self._run_task(job[1])
            except Exception as exc:
                print(f"[review] {job[0]} {task_id} worker error: {exc}", flush=True)
                traceback.print_exc()
                try:
                    if job[0] == "append":
                        self.store.update_task(task_id, {"appending": False})
                        self.store.finish_task(task_id)
                    else:
                        self.store.finish_task(task_id, "failed")
                except Exception:
                    pass
            finally:
                self.jobs.task_done()

    def _run_task(self, task_id: str):
        task = self.store.load_task(task_id)
        model = self.model_by_id((task.get("model") or {}).get("id", ""))
        weights = None if model.get("backend") != "yoloe" else Path(model["weights"])
        params = task.get("params") or {}
        items = task.get("items") or []
        for item in items:
            if item.get("status") not in ("queued", "running"):
                continue
            index = int(item["index"])
            self.store.update_item(task_id, index, {"status": "running", "error": None})
            try:
                filename = Path(item["inputs"][0]["url"]).name
                image_path = self.store.resolve_file(task_id, filename)
                t0 = time.monotonic()
                out = self._infer_one(model, image_path, params)
                result = dict(out.get("result") or {})
                result["regions"] = self._stamp_regions(result.get("regions") or [], model)
                self.store.update_item(task_id, index, {
                    "status": "success",
                    "result": result,
                    "error": None,
                    "costMs": out["costMs"],
                    "elapsedMs": int((time.monotonic() - t0) * 1000),
                })
            except Exception as exc:
                print(f"[review] item {task_id}#{index} failed: {exc}", flush=True)
                self.store.update_item(task_id, index, {
                    "status": "failed",
                    "result": None,
                    "error": {"message": str(exc)},
                })
        self.store.finish_task(task_id)


def make_handler(app: ReviewApp):
    class ReviewHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            print(f"[http] {self.address_string()} {fmt % args}", flush=True)

        def _send(self, code: int, payload: dict | bytes, content_type: str = "application/json; charset=utf-8"):
            if isinstance(payload, dict):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            else:
                body = payload
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, payload: dict):
            self._send(code, payload)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            if length > app.max_bytes:
                got = length / (1024 * 1024)
                lim = app.max_bytes / (1024 * 1024)
                raise ValueError(f"请求过大：收到 {got:.1f} MB，上限 {lim:.0f} MB，请少选几张")
            raw = self.rfile.read(length)
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8"))

        def do_GET(self):
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            if path in ("/", "/index.html"):
                return self._static("index.html")
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            if path == "/api/config":
                return self._json(200, _ok(app.public_config()))
            if path == "/api/health":
                return self._json(200, _ok({"status": "ok"}))
            if path == "/api/tasks":
                return self._json(200, _ok(app.store.list_tasks()))
            if path.startswith("/api/tasks/"):
                task_id = path[len("/api/tasks/"):].strip("/")
                try:
                    task = app.store.load_task(task_id)
                    return self._json(200, _ok(public_task(task)))
                except FileNotFoundError:
                    return self._json(404, _err("任务不存在"))
                except ValueError as exc:
                    return self._json(400, _err(str(exc)))
            if path.startswith("/data/"):
                return self._data_file(path[len("/data/"):])
            return self._json(404, _err("未找到"))

        def do_DELETE(self):
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            if not path.startswith("/api/tasks/"):
                return self._json(404, _err("not found"))
            match = DROP_MODEL_RE.match(path)
            if match:
                try:
                    task = app.drop_model(match.group(1), match.group(2))
                    return self._json(200, _ok(public_task(task)))
                except FileNotFoundError:
                    return self._json(404, _err("not found"))
                except ValueError as exc:
                    return self._json(400, _err(str(exc)))
            task_id = path[len("/api/tasks/"):].strip("/")
            try:
                summary = app.store.delete_task(task_id)
                return self._json(200, _ok(summary))
            except FileNotFoundError:
                return self._json(404, _err("任务不存在"))
            except ValueError as exc:
                return self._json(400, _err(str(exc)))

        def do_POST(self):
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            if path != "/api/tasks":
                match = SAM_ITEM_RE.match(path)
                if match:
                    return self._sam(match.group(1), int(match.group(2)))
                match = DROP_BOX_RE.match(path)
                if match:
                    return self._drop_box(match.group(1), int(match.group(2)))
                match = DROP_ITEM_RE.match(path)
                if match:
                    return self._drop(match.group(1), int(match.group(2)))
                match = APPEND_TASK_RE.match(path)
                if match:
                    return self._append(match.group(1))
                match = RERUN_TASK_RE.match(path)
                if match:
                    return self._rerun(match.group(1))
                match = RUN_TASK_RE.match(path)
                if match:
                    return self._run_pending(match.group(1))
                return self._json(404, _err("未找到"))
            try:
                task = self._create_task()
                app.enqueue(task["id"])
                return self._json(202, _ok(app.store.summarize(task)))
            except ValueError as exc:
                print(f"[http] POST /api/tasks 400: {exc}", flush=True)
                return self._json(400, _err(str(exc)))
            except Exception as exc:
                traceback.print_exc()
                return self._json(500, _err(str(exc)))

        def _sam(self, task_id: str, index: int):
            try:
                code, payload = app.request_sam(task_id, index)
                if code == 202:
                    print(f"[http] POST sam {task_id}#{index} -> {payload.get('data', {}).get('status')}", flush=True)
                return self._json(code, payload)
            except FileNotFoundError:
                return self._json(404, _err("任务不存在"))
            except ValueError as exc:
                return self._json(400, _err(str(exc)))
            except Exception as exc:
                traceback.print_exc()
                return self._json(500, _err(str(exc)))

        def _drop(self, task_id: str, index: int):
            try:
                body = self._read_json()
                labels = body.get("labels") if isinstance(body, dict) else None
                if isinstance(labels, str):
                    labels = [labels]
                if not isinstance(labels, list):
                    raise ValueError("labels 需为数组")
                code, payload = app.request_drop(task_id, index, labels)
                return self._json(code, payload)
            except FileNotFoundError:
                return self._json(404, _err("任务不存在"))
            except ValueError as exc:
                return self._json(400, _err(str(exc)))
            except Exception as exc:
                traceback.print_exc()
                return self._json(500, _err(str(exc)))

        def _drop_box(self, task_id: str, index: int):
            try:
                body = self._read_json()
                if not isinstance(body, dict):
                    raise ValueError("请求体需为 JSON 对象")
                code, payload = app.request_drop_box(task_id, index, body.get("index"))
                return self._json(code, payload)
            except FileNotFoundError:
                return self._json(404, _err("任务不存在"))
            except ValueError as exc:
                return self._json(400, _err(str(exc)))
            except Exception as exc:
                traceback.print_exc()
                return self._json(500, _err(str(exc)))

        def _run_pending(self, task_id: str):
            try:
                body = self._read_json() if int(self.headers.get("Content-Length") or 0) else {}
                code, payload = app.request_run_pending(task_id, body if isinstance(body, dict) else {})
                return self._json(code, payload)
            except FileNotFoundError:
                return self._json(404, _err("任务不存在"))
            except ValueError as exc:
                return self._json(400, _err(str(exc)))
            except Exception as exc:
                traceback.print_exc()
                return self._json(500, _err(str(exc)))

        def _append(self, task_id: str):
            try:
                body = self._read_json()
                if not isinstance(body, dict):
                    raise ValueError("请求体需为 JSON 对象")
                code, payload = app.request_append(task_id, body)
                return self._json(code, payload)
            except FileNotFoundError:
                return self._json(404, _err("任务不存在"))
            except ValueError as exc:
                return self._json(400, _err(str(exc)))
            except Exception as exc:
                traceback.print_exc()
                return self._json(500, _err(str(exc)))

        def _rerun(self, task_id: str):
            try:
                body = self._read_json()
                if not isinstance(body, dict):
                    raise ValueError("请求体需为 JSON 对象")
                code, payload = app.request_rerun(task_id, body)
                return self._json(code, payload)
            except FileNotFoundError:
                return self._json(404, _err("任务不存在"))
            except ValueError as exc:
                return self._json(400, _err(str(exc)))
            except Exception as exc:
                traceback.print_exc()
                return self._json(500, _err(str(exc)))

        def _create_task(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                raise ValueError("空请求")
            if length > app.max_bytes:
                got = length / (1024 * 1024)
                lim = app.max_bytes / (1024 * 1024)
                raise ValueError(f"请求过大：收到 {got:.1f} MB，上限 {lim:.0f} MB，请少选几张")
            ctype = self.headers.get("Content-Type") or ""
            if "multipart/form-data" not in ctype.lower():
                raise ValueError("请使用 multipart 上传图片")
            body = self.rfile.read(length)
            fields, files = parse_multipart(ctype, body)
            model_id = (fields.get("model") or "").strip()
            names = (fields.get("names") or "").strip()
            conf_raw = (fields.get("conf") or "").strip()
            #-------------#
            # 一次「选图/选文件夹」= 一个任务，来源路径记在任务顶层
            #-------------#
            source = (fields.get("source") or "").strip()[:300]
            if not names:
                names = str((app.cfg.get("defaults") or {}).get("names") or "person, car")
            model = app.model_by_id(model_id)
            if not model["available"]:
                raise ValueError(f"模型不可用: {model['id']}")
            params = app.adapter.validate_params({
                "names": names,
                "conf": conf_raw if conf_raw else app.cfg.get("defaults", {}).get("conf", 0.25),
            })
            if not files:
                raise ValueError("请至少上传一张图片")
            if len(files) > app.max_files:
                raise ValueError(f"单次最多 {app.max_files} 张")

            from PIL import Image
            import io

            items = []
            blobs = []
            for i, (orig, blob) in enumerate(files):
                if not blob:
                    raise ValueError(f"空文件: {orig}")
                ext = looks_like_image(orig, blob)
                try:
                    im = Image.open(io.BytesIO(blob))
                    fmt = (im.format or "").upper()
                    im.verify()
                    fmt_ext = {
                        "JPEG": ".jpg", "PNG": ".png", "BMP": ".bmp",
                        "WEBP": ".webp", "TIFF": ".tif",
                    }.get(fmt)
                    ext = ext or fmt_ext or Path(orig).suffix.lower() or ".jpg"
                except Exception as exc:
                    raise ValueError(f"无法解码图片: {orig}") from exc
                if ext not in IMAGE_EXTS:
                    raise ValueError(f"不支持的文件: {orig}")
                filename = f"{i:04d}_{safe_filename(orig)}"
                if not FILE_NAME_RE.match(filename):
                    filename = f"{i:04d}_image{ext}"
                blobs.append((filename, blob))
                items.append({
                    "index": i,
                    "name": Path(orig).name,
                    "status": "queued",
                    "inputs": [{"role": "image", "url": f"/data/PLACEHOLDER/files/{filename}"}],
                    "result": None,
                    "error": None,
                    "costMs": None,
                })
            scope = str(fields.get("scope") or "all").strip().lower()
            if scope == "current" and items:
                try:
                    want = int(fields.get("index"))
                except (TypeError, ValueError):
                    want = 0
                want = max(0, min(len(items) - 1, want))
                for it in items:
                    if int(it.get("index", 0)) != want:
                        it["status"] = "pending"
            task = app.store.create_task(
                model={"id": model["id"], "name": model["name"]},
                params={"names": params["names"], "conf": params["conf"]},
                items=items,
                source=source,
            )
            files_dir = app.store.files_dir(task["id"])
            for filename, blob in blobs:
                (files_dir / filename).write_bytes(blob)
            for item in task["items"]:
                filename = Path(item["inputs"][0]["url"]).name
                item["inputs"][0]["url"] = f"/data/{task['id']}/files/{filename}"
            app.store.save_task(task)
            return task

        def _static(self, rel: str):
            rel = rel.lstrip("/")
            if not rel or ".." in rel.split("/"):
                return self._json(400, _err("非法路径"))
            path = (app.static_dir / rel).resolve()
            if app.static_dir not in path.parents and path != app.static_dir:
                return self._json(400, _err("路径越界"))
            if not path.is_file():
                return self._json(404, _err("静态文件不存在"))
            mime = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            self._send(200, path.read_bytes(), mime)

        def _data_file(self, rel: str):
            parts = [p for p in rel.split("/") if p]
            if len(parts) != 3 or parts[1] != "files":
                return self._json(400, _err("非法数据路径"))
            task_id, _, filename = parts
            try:
                path = app.store.resolve_file(task_id, filename)
            except ValueError as exc:
                return self._json(400, _err(str(exc)))
            if not path.is_file():
                return self._json(404, _err("文件不存在"))
            mime = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
            self._send(200, path.read_bytes(), mime)

    return ReviewHandler


def make_server(cfg: dict, project_root: Path, data_dir: Path, static_dir: Path,
                host: str, port: int, device: str) -> ThreadingHTTPServer:
    app = ReviewApp(cfg, project_root, data_dir, static_dir, device)
    handler = make_handler(app)
    server = ThreadingHTTPServer((host, port), handler)
    print(f"[review] models: {', '.join(m['id'] + ('*' if m['available'] else '') for m in app.models) or '(none)'}", flush=True)
    print("[review] * = weight file found", flush=True)
    return server
