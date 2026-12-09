"""
# @Author: Yullin
# @Date: 2026-12-08
# @Description: GroundingPI OpenAI 兼容客户端；skip_special_tokens 必须为 false
# @Command: python gpi_client.py --image /path.jpg --classes car
"""
from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
from urllib import error, request

REF_RE = re.compile(
    r"<\|object_ref_start\|>(.*?)<\|object_ref_end\|>\s*<\|box_start\|>(.*?)<\|box_end\|>",
    re.S,
)
REF_RE_HTML = re.compile(
    r"<ref>(.*?)</ref>\s*<box>(.*?)</box>",
    re.S | re.I,
)

COORD_RE = re.compile(r"<(\d{1,4})>")


def encode_data_url(path: str) -> str:
    mime = mimetypes.guess_type(path)[0] or "image/jpeg"
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def locate_prompt(classes) -> str:
    names = [str(c).strip() for c in (classes or []) if str(c).strip()]
    if not names:
        raise ValueError("类别为空")
    if len(names) == 1:
        body = names[0] + "."
    else:
        body = "</c>".join(names[:-1]) + "</c>" + names[-1] + "."
    return f"Locate all the instances that match the following categories: {body}"


def grid_to_xyxy(nums, w: int, h: int):
    if len(nums) != 4:
        return None
    x1, y1, x2, y2 = [int(v) for v in nums]

    def px(v, size):
        v = max(0, min(999, int(v)))
        return int(round(v / 999.0 * (size - 1)))

    xa, ya, xb, yb = px(x1, w), px(y1, h), px(x2, w), px(y2, h)
    if xa > xb:
        xa, xb = xb, xa
    if ya > yb:
        ya, yb = yb, ya
    if xb <= xa or yb <= ya:
        return None
    return [float(xa), float(ya), float(xb), float(yb)]


def parse_boxes(raw: str, w: int, h: int) -> list:
    out = []
    text = raw or ""
    spans = list(REF_RE.finditer(text)) + list(REF_RE_HTML.finditer(text))
    for m in spans:
        label = (m.group(1) or "").strip()
        inner = (m.group(2) or "").strip()
        if not label or inner.lower() == "none":
            continue
        for g in [x.strip() for x in inner.split(",") if x.strip()]:
            nums = [int(x) for x in COORD_RE.findall(g)]
            if len(nums) < 4:
                continue
            xyxy = grid_to_xyxy(nums[:4], w, h)
            if xyxy is None:
                continue
            out.append({
                "label": label,
                "box": xyxy,
                "bbox_2d": [int(v) for v in nums[:4]],
            })
    return out


def _endpoints(cfg: dict) -> list:
    rows = []
    for key in ("primary", "fallback"):
        item = cfg.get(key) or {}
        url = str(item.get("base_url") or "").strip().rstrip("/")
        model = str(item.get("model") or "groundingpi").strip() or "groundingpi"
        if url:
            rows.append({"name": str(item.get("name") or key), "base_url": url, "model": model})
    return rows


class GroundingPIClient:
    def __init__(self, cfg: dict | None = None, timeout=120):
        self.cfg = dict(cfg or {})
        self.timeout = float(self.cfg.get("timeout") or timeout)
        self.endpoints = _endpoints(self.cfg)
        self.base_url = ""
        self.model = "groundingpi"
        self.last_error = ""

    def available(self) -> bool:
        return bool(self.endpoints)

    def health_url(self, base_url: str) -> bool:
        url = base_url.rstrip("/") + "/models"
        try:
            req = request.Request(url, method="GET")
            with request.urlopen(req, timeout=5) as resp:
                return 200 <= int(resp.status) < 300
        except Exception as exc:
            self.last_error = f"{url}: {exc}"
            return False

    def pick(self) -> tuple[str, str]:
        if self.base_url and self.health_url(self.base_url):
            return self.base_url, self.model
        errors = []
        for ep in self.endpoints:
            if self.health_url(ep["base_url"]):
                self.base_url = ep["base_url"]
                self.model = ep["model"]
                return self.base_url, self.model
            errors.append(self.last_error)
        msg = "; ".join(errors) or "no endpoint"
        raise RuntimeError(
            "GroundingPI 8082 unreachable (start the service; do not occupy 8081). "
            + msg
        )

    def chat_image(self, image_path: str, prompt: str, max_tokens=8192, base_url: str = "", model: str = "") -> str:
        if not os.path.isfile(image_path):
            raise FileNotFoundError(image_path)
        if str(base_url or "").strip() and str(model or "").strip():
            base_url, model = str(base_url).rstrip("/"), str(model).strip()
        else:
            base_url, model = self.pick()
        url = base_url.rstrip("/") + "/chat/completions"
        payload = {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": encode_data_url(image_path)}},
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
            "max_tokens": int(max_tokens),
            "temperature": 0,
            "skip_special_tokens": False,
            "spaces_between_special_tokens": False,
            "enable_thinking": False,
            "chat_template_kwargs": {"enable_thinking": False, "thinking": False},
            "reasoning_effort": "none",
        }
        req = request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except error.URLError as e:
            raise RuntimeError(f"GroundingPI 请求失败 ({url}): {e}") from e
        msg = (body.get("choices") or [{}])[0].get("message") or {}
        content = msg.get("content")
        if not isinstance(content, str) or not content.strip():
            raise RuntimeError(f"空 content: {msg!r}")
        return content

    def locate(self, image_path: str, classes, extra_text: str = "", base_url: str = "", model: str = "") -> list:
        from PIL import Image

        prompt = locate_prompt(classes)
        extra = str(extra_text or "").strip()
        if extra:
            prompt = prompt + "\n" + extra
        raw = self.chat_image(image_path, prompt, base_url=base_url, model=model)
        im = Image.open(image_path)
        w, h = im.size
        return parse_boxes(raw, w, h)
