# 🔌 环境与接模型

本仓是推理页和适配层：上传图 + 文本提示词，叠框 / 掩膜。不含 vLLM 源码，也不含权重大文件。

模型只有三种读法。页面下拉里的每一条，都来自本机 `config/config.json` 的 `models[]`，靠 `backend` 区分。

---

## 1 三种读法

| 读法 | `backend` | 本仓做什么 | 你要先准备 |
| --- | --- | --- | --- |
| **API Key** | `ultralytics` | 调 Ultralytics Platform | `config/.env` 里的 `ULTRALYTICS_API_KEY` |
| **vLLM** | `vllm_openai` | 调 OpenAI 兼容 `/v1/chat/completions` | 已经在跑的 vLLM（或同协议服务） |
| **本地脚本** | `yoloe_local` | 在 8088 进程里 `from ultralytics import YOLOE` | YOLOE 源码 + conda + 本仓 `weights/*.pt` |

Triton SAM 只给已有框补掩膜，不是第四种读模型。本仓**不起** vLLM，也**不起** SAM。

---

## 2 这里有哪些服务

| 角色 | 常见入口 | 谁负责起 | 本仓怎么连 |
| --- | --- | --- | --- |
| 本页 VLReview | `http://<host>:8088` | `0-QuickStart/0-start.sh` | 浏览器 |
| YOLOE 本地 | 无独立 HTTP | 随 8088 加载 | `YOLOE_ROOT` + `models[].weights` |
| Ultralytics 云 | `https://api.ultralytics.com/v1` | 对方平台 | `.env` + `backend=ultralytics` |
| GroundingPI | 常见 `:8082/v1` | 仓外 vLLM 启动脚本 | `models[]` 的 `base_url` + `model` |
| WeVisOne-VL | 常见 `:8083/v1` | 仓外 vLLM 启动脚本 | 同上，`backend` 仍是 `vllm_openai` |
| Triton SAM | gRPC `host:port` | 仓外 Triton | `sam.url`，不要加 `http://` |

口开了但业务没接上，下拉里会是灰色 / `available=false`。只看端口在听不够。

---

## 3 本页怎么起

先复制示例，填本机路径和已经存在的服务地址，**不要**把填好的 `config.json` / `.env` 提交回去。

```bash
cp config/config.example.json config/config.json
cp config/.env.example config/.env
# 编辑 config/config.json：yoloe_root、models[]、sam.url
# 编辑 config/.env：ULTRALYTICS_API_KEY（用云端时）
# 编辑 0-QuickStart/0-start.sh：CONDA_SH、conda 环境名、devices、YOLOE_ROOT 默认值
export YOLOE_ROOT=/path/to/YOLOE
bash 0-QuickStart/0-start.sh
```

默认监听 `0.0.0.0:8088`。本机打开 `http://127.0.0.1:8088`。

探活：

```bash
curl -sS http://127.0.0.1:8088/api/config
```

看 `models[].available`，不要只看 `ss` 有没有 `:8088`。改 json 或 adapter 后要重启 8088；只改 `util/static/` 强刷浏览器即可。

需要：能 `import ultralytics` 且加载 YOLOE 的 Python（脚本默认 conda 环境名 `yoloe`）、一张可推理的 GPU。GroundingPI / WeVisOne / SAM 指向已有服务即可，没有也可以先只用本地权重或 API Key。

---

## 4 相关服务怎么起、怎么连

### 4.1 API Key（Ultralytics）

1. 在 Ultralytics Platform 申请 key。
2. 写入 `config/.env`（或进程环境），变量名 `ULTRALYTICS_API_KEY` 或 `ULTRA_API_KEY`。不要写进 json。
3. `models[]` 增加一条 `backend: "ultralytics"`。云端模型名在 `ultralytics.model`（示例是 `vlm-4b`）。
4. 单图有大小上限（约 4.5 MB）。本仓不部署这份云端模型。

没有 key 时，这一条 `available=false`，下拉里仍可能出现但点不了推理。

### 4.2 vLLM（GroundingPI、WeVisOne 同一种 backend）

在**该模型自己的仓库**里起 OpenAI 兼容服务，不要改本仓去拉 vLLM 源码。起好后本机探活：

```bash
curl -sS http://127.0.0.1:<port>/v1/models
```

通了再写进本仓 `models[]`：

```json
{
  "id": "gpi",
  "name": "GroundingPI",
  "backend": "vllm_openai",
  "base_url": "http://<ip>:8082/v1",
  "model": "groundingpi"
}
```

WeVisOne 同样写 `vllm_openai`，只换 `base_url`、`model`、`id`。同一台机器上两个 vLLM 必须分端口、分对外模型名。

坐标在特殊 token 里。请求必须带 `skip_special_tokens=false`（适配层已经带上）。解析同时认 GroundingPI 量化 token 和 WeVisOne 的 `<ref>/<box>`。缺了特殊 token，页面会显示「有调用、0 个框」。

`gpi.endpoints` 是历史回退列表；**下拉真正用的是 `models[]` 每一行自己的 `base_url`**。

### 4.3 本地脚本（YOLOE）

见第 6 节。没有独立「YOLOE 服务端口」。

### 4.4 Triton SAM（可选）

`sam.url` 填 `host:port`（gRPC），例如 `<ip>:9001`。`encoder` / `decoder` 名称要和 Triton 模型仓库目录一致。页面按钮「Triton SAM」只处理**当前图已经有的框**。SAM 不通时按钮会提示，不挡住三种读模型。

---

## 5 要连新服务怎么办

先归到上面三种读法之一。协议没变就不要新开 `backend`。

**还是 OpenAI chat + 图（新的 vLLM / 同协议模型）**

1. 在仓外起服务，确认 `/v1/models` 通。
2. 在 `models[]` 再加一行，`backend` 用 `vllm_openai`，填 `id`、`name`、`base_url`、`model`。
3. 重启 8088。
4. 若返回既不是 GroundingPI token、也不是 `<ref>/<box>`，要改 `util/gpi_client.py` 的解析，只改 json 不够。

**新的云端 API Key**

1. Key 放 `config/.env`，json 只写环境变量名。
2. 在 `util/adapter.py` 增加适配器，在 `util/app.py` 的 `_load_models` / `_infer_one` 接上新的 `backend` 字符串。
3. `models[]` 登记。重启 8088。

**新的本地 YOLOE 权重（还是开集文本提示）**

1. 把 `.pt` 放到本仓 `weights/`（可拷贝或软链，不进 git）。
2. `models[]` 加 `backend: "yoloe_local"` 和 `weights: "weights/<file>.pt"`。
3. 重启 8088。不需要新 HTTP 口。

---

## 6 本地 YOLOE 怎么部署

YOLOE 随推理页进程加载，不是再起一个 HTTP。换词（`set_classes` + 文本 PE）会重载权重。

```
VLReview/                          # 本仓（页面）
├── 0-QuickStart/0-start.sh        # conda + YOLOE_ROOT + 8088
├── config/default_notrain.yaml    # 本地 predict 超参
├── config/config.json             # models[] 登记权重
├── weights/*.pt                   # 本机权重，不进 git
└── util/adapter.py                # 进程内 YOLOE.predict

YOLOE/                             # 另一个仓，路径是 YOLOE_ROOT
└── ultralytics/                   # 供 `from ultralytics import YOLOE`
```

步骤：

1. 克隆或解压 YOLOE 源码到本机某目录。该树需要能 `from ultralytics import YOLOE`（通常是 conda 环境 `yoloe`，含匹配的 CUDA torch）。
2. 改 `0-QuickStart/0-start.sh`：`CONDA_SH`、`conda activate yoloe`、`devices`（变成 `cuda:$devices`）、默认 `YOLOE_ROOT`。环境变量 `YOLOE_ROOT` 优先于 json 里的 `yoloe_root`。
3. 把可推理的检测/分割权重放到本仓 `weights/`，开集文本模式还要 `weights/mobileclip_blt.pt`（可用环境变量 `MOBILECLIP_PATH`）。
4. 在 `models[]` 登记 `yoloe_local`。`config/default_notrain.yaml` 的 `predict` 段提供 `conf` / `imgsz` / `iou` 等；页面上的 conf 会覆盖 yaml。
5. 本仓**不依赖** YOLOE 仓里是否有 `0-QuickStart/scripts/predict.py`。推理参数在适配器里组装。

训练、评测仍在 YOLOE 仓做。本页只读已经导出的 `.pt`。权重和运行任务目录都不进 git。

---

## 7 文件对照

| 文件 | 进 git | 作用 |
| --- | --- | --- |
| `config/config.example.json` | 是 | 占位符模板，含三种 `backend` 示例 |
| `config/config.json` | 否 | 本机真地址、真路径 |
| `config/.env.example` | 是 | 只给变量名 |
| `config/.env` | 否 | 真 API Key |
| `0-QuickStart/0-start.sh` | 是（占位符） | 起 8088；工作区里是本机 conda / YOLOE 路径 |
| `config/default_notrain.yaml` | 是 | 本地 YOLOE 超参 |

Git 里的路径应是 `/path/to/YOLOE`、`http://<ip>:8082/v1` 这种占位符。工作区保留本机值。
