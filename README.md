<div align="center">

# 🧭 VLReview

**开集视觉多模态推理：本地 YOLOE、Ultralytics 云端、GroundingPI，同一套网页**

| 🎯 已接线后端 | 🔌 可选 | 📦 示例配置 |
| :---: | :---: | :---: |
| **3** | WeVisOne · SAM | config.example.json |

API Key · vLLM · 本地脚本

[🚀 怎么开始](#start) · [📁 仓库](#layout) · [🔌 环境](ENV.md)

</div>

<a id="start"></a>
## 1 怎么开始

先复制示例配置，填本机路径和已经存在的服务地址，再起页面。不要把填好的 `config/config.json` 和 `config/.env` 提交回去。三种读模型、起服、连新服务见 [ENV.md](ENV.md)。

```bash
cp config/config.example.json config/config.json
cp config/.env.example config/.env
# 编辑 config/config.json、config/.env、0-QuickStart/0-start.sh（见 ENV.md）
export YOLOE_ROOT=/path/to/YOLOE
bash 0-QuickStart/0-start.sh
```

默认监听 `0.0.0.0:8088`。浏览器打开本机 `http://127.0.0.1:8088`。

需要：能跑 YOLOE 的 Python（conda 环境名自定）、一张可推理的 GPU。GroundingPI / WeVisOne / Triton SAM 按配置指向已有服务，本仓库不负责起它们。

---

<a id="layout"></a>
## 2 仓库

```
.
├── README.md
├── ENV.md                   # 三种读模型、起服、连新服务、YOLOE 部署
├── 0-Agent-demo/            # 本机工作区（不进 git）：三槽 + 操作卡
├── 0-QuickStart/
│   └── 0-start.sh           # 起页面
├── config/
│   ├── config.example.json
│   ├── .env.example
│   └── default_notrain.yaml
├── util/                    # 页面与适配层
├── data/                    # 运行时任务（不进 git）
├── weights/                 # 本机权重（不进 git）
├── logs/                    # 运行日志（不进 git）
└── z-others/                # 内部笔记与参考材料
```

克隆后：`cp config/config.example.json config/config.json`，再 `bash 0-QuickStart/0-start.sh`。

---

<a id="config"></a>
## 3 配置

细项、探活和加新模型写在 [ENV.md](ENV.md)。这里只列会改到的文件：

| 文件 | 作用 |
| --- | --- |
| `config/config.json` | `models[]` 的 `backend`：`yoloe_local` / `ultralytics` / `vllm_openai` |
| `config/.env` | Ultralytics API Key，不要写进 json |
| `0-QuickStart/0-start.sh` | conda、`devices`、`YOLOE_ROOT` 默认值 |

---

## 4 注意

本仓库是页面与适配层，不含 vLLM 源码、不含模型权重。克隆后按本机目录改 `0-QuickStart/0-start.sh` 里的 conda 和 `YOLOE_ROOT` 默认值。
