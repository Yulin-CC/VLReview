<div align="center">

# 🧭 VLReview

**开集视觉多模态推理：本地 YOLOE、Ultralytics 云端、GroundingPI，同一套网页**

| 🔌 已接线后端 | 🧩 可选 | 📦 示例配置 |
| :---: | :---: | :---: |
| **3** | WeVisOne · SAM | config.example.json |

本地框 · 云端框 · 开集 VLM

[🚀 怎么开始](#start) · [📁 仓库](#layout) · [⚙️ 配置](#config)

</div>

<a id="start"></a>
## 1 怎么开始

先复制示例配置，填本机路径和服务地址，再起页面。不要把填好的 `util/config.json` 和 `util/.env` 提交回去。

```bash
cp config.example.json util/config.json
cp .env.example util/.env
# 编辑 util/config.json：yoloe_root、gpi.endpoints、sam.url
# 编辑 util/.env：ULTRALYTICS_API_KEY（用 Ultralytics 时）
export YOLOE_ROOT=/path/to/YOLOE
bash 0-build_server.sh
```

默认监听 `0.0.0.0:8088`。浏览器打开本机 `http://127.0.0.1:8088`。

需要：能跑 YOLOE 的 Python（conda 环境名自定）、一张可推理的 GPU。GroundingPI / WeVisOne / Triton SAM 按配置指向已有服务，本仓库不负责起它们。

---

<a id="layout"></a>
## 2 仓库

```
.
├── 0-build_server.sh      # 起页面；YOLOE_ROOT / conda 用环境变量或本机脚本默认值
├── config.example.json    # 提交用的配置模板（无主机路径）
├── .env.example           # Ultralytics 密钥名
├── config/
│   └── default_notrain.yaml
└── util/
    ├── server.py          # HTTP 入口
    ├── app.py             # 任务与页面
    ├── adapter.py         # YOLOE 本地推理
    ├── ultra_client.py    # Ultralytics 云端
    ├── gpi_client.py      # GroundingPI OpenAI 兼容口
    ├── sam_refine.py      # Triton SAM 细化（可选）
    └── static/            # 单页
```

`data/`、`weights/`、运行日志不进 git。权重放到本机 `weights/`，或在配置里指向 YOLOE 仓。

---

<a id="config"></a>
## 3 配置

| 键 | 作用 |
| --- | --- |
| `backend` / `backend_order` | 默认后端与回退顺序：`yoloe_local` → `ultralytics` → `vllm_openai` |
| `yoloe_root` | YOLOE 源码根；也可用环境变量 `YOLOE_ROOT` |
| `gpi.endpoints` | GroundingPI OpenAI 兼容 `base_url` 列表 |
| `wevisone` | 默认关闭；地址自填 |
| `sam.url` | Triton SAM `host:port`；本机 loopback 可用 `127.0.0.1` |
| `device` | 如 `cuda:0` |

Ultralytics 密钥只写在 `util/.env` 或进程环境，不要写进 json。

---

## 4 注意

本仓库是页面与适配层，不含 vLLM 源码、不含模型权重。克隆后按本机目录改 `0-build_server.sh` 里的 conda 与 `YOLOE_ROOT` 默认值。
