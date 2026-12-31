# UCM 推理加速验收工具

面向客户现网环境的 LLM 推理加速验收工具。对 OpenAI 兼容推理服务（vLLM / SGLang / TGI 等）执行**基础性能、多轮对话、SLA 自动调优、精度一致性、Agent 长会话**五项验收测试，自动采集每一项 / 每一轮测试前后的 **HBM 与外部缓存命中率**，生成自包含 HTML 验收报告与多版本对比报告。测试由 [EvalScope](https://github.com/modelscope/evalscope) 原生执行，工具负责参数编排、离线资产调度、执行监控与结果呈现。

支持 100% 离线部署（含 Docker 只读挂载 `:ro` 资产包）：工具、依赖、tokenizer 与数据集可全部预置于交付包内。

### 核心能力速览

- **左右等高分栏工作台 & 三形态一致体验**：容器 + 浏览器 GUI（推荐）、Windows 纯界面 exe、纯 CLI；GUI 顶部提供 5 步可视化引导，左侧全量平铺设置与「快速冒烟 / 标准验收 / 全量验收」三档预设，右侧实时展示进度与 8,000 行自动跟随日志，底部全宽呈现报告与对比。
- **多源 / 分层 / 存储层缓存命中率**：自动识别 vLLM / SGLang `/metrics`（支持 PD 分离多节点 `--metrics-endpoints`），同端口自动识别 **`ucm:*` 分层命中率**（HBM / Cache / Posix / YuanRong DRAM & SSD），填入 **MemCache / Mooncake** 端点时自动采集 Get Key 级存储层命中率；精度测试逐轮、逐数据集独立记录。
- **AgentX 256K / 1M 自动适配**：支持按目标上下文长度自动选择 `256k`（≤256K）或 `full`（1M 全量）traces 变体，也支持手工指定；离线目录布局全面兼容。
- **失败补跑、事后署名与收益对比**：支持基于历史报告仅补跑失败/取消/待执行项并自动同步原始产物（GUI「补跑失败项」/ CLI `--rerun-from`）；报告支持验收后「编辑交付信息」即时重渲染、一键离线 PDF 打印与客户签字栏；2–5 份结果对比自动展示**核心加速收益卡片与 Delta 变化列**。
- **内置离线 AI 排障助手 + 容器排障工具箱（`pi` / `pi-web`）**：直接复用现网被测 LLM（或独立辅助模型）辅助排查网络连通性、代理劫持、存储挂载权限、Tokenizer 与报错日志；提供 Web GUI 宽屏抽屉（流式打字机、Markdown 表格/代码高亮、多会话持久化、报错截图粘贴、模型连通检测、默认关闭的 Bash 开关）与 CLI 入口，Docker 镜像默认内置 `pi`、`pi-web` 及常用网络/存储/中间件排障工具。

![UCM 验收工具 GUI](docs/gui-preview.png)

> 界面实时预览：main 分支每次更新后，CI 自动截图发布到 GitHub Pages ——
> **https://ucm-system.github.io/ucm-accept/**

## 快速上手（三形态完整操作指南）

> 步骤由三轮现场级盲测校准（下载→安装→导入资源包→检测配置→连通性→确认验收项目→运行日志→结果查看→FAQ），站点首页按部署形态分页展示（**默认首屏为服务器容器部署 + 浏览器访问**）：

- **服务器容器部署 + 浏览器访问（推荐）**：`docker load` → 挂载运行 → 工作台浏览器操作（见 1.1）
- **Windows 纯界面**（exe 双击 + GUI）：解压 → 导入资源包 → 填端点即可
- **服务器 Docker 纯 CLI**（非交互）：`docker run` + `--items` 全 5 项非交互执行

> **内存要求（重要）**：完整跑完五项验收（尤其高并发压测、SLA 与 AgentX 256K）建议执行机可用内存 **≥12GB（推荐 16GB）**。AgentX 256K 重建数据集实测峰值约 12.4GB，7GB 内存会 OOM。**内存低于 12GB 时，不要运行高并发（并发 ≥32）以及 AgentX 测试**，只跑低并发 perf / 多轮 / 精度小样本，或设置 `agent.force_smoke: true` 跑 smoke 冒烟；工具会在 AgentX 执行前自动预检内存并给出可读提示，同时按可用内存自动调低 `WEKA_PARALLEL_WORKERS`。

FAQ 覆盖：tokenizer 缺失的三种补充方式（服务器拷贝 / ModelScope / HuggingFace，含具体文件清单与放置目录）、内置 tokenizer 的 chat_template 说明、连不通六步排查、资源包哈希不一致、SLA 实测耗时预算、AgentX 内存不足/OOM、PDF 后备方案等。

---

## 1. 安装

### 1.1 容器部署 + 浏览器访问（推荐）

服务器（Linux x86_64，Docker 20.10+）上一条命令起 GUI，工作台浏览器访问，服务器无需桌面环境：

```bash
docker load -i ucm-accept-1.7.2-amd64.tar.gz
docker run --rm -it -p 8080:8080 \
  --add-host=host.docker.internal:host-gateway \
  -v /data/ucm-assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm-outputs:/data/outputs \
  -v /data/models/<模型目录名>:/models/<模型目录名>:ro \
  -e UCM_TOKENIZER_PATH=/models/<模型目录名> \
  ucm-accept:1.7.2 --gui --host 0.0.0.0 --port 8080
```

在浏览器访问 `http://<服务器IP>:8080`。**推荐把推理服务使用的模型目录只读挂进容器当 tokenizer**（`UCM_TOKENIZER_PATH` 指向 `/models/<模型目录名>`），分词口径与线上完全一致；模型目录不可用时再由资源包内置 tokenizer 兜底。资源包目录支持 **只读挂载（`:ro`）**，仅 `/data/outputs` 需要容器内 uid 999 可写（详见 [docs/offline-build.md](docs/offline-build.md) 与操作指南）；去除 `--gui` 相关参数则进入 CLI 菜单模式。

> **代理环境提示**：工具默认对被测端点启用 `endpoint.no_proxy: true`（自动绕过 `HTTP_PROXY`/`HTTPS_PROXY`），同时若宿主机代理指向不可达地址，仍建议在 `docker run` 时清除代理环境变量，避免影响容器内其他探测。

### 1.2 Windows

1. 解压 `ucm-accept-windows-x64.zip` 至任意目录（需保留 `_internal` 目录与 exe 同级）；
2. 打开命令提示符，进入解压目录：

```bat
cd /d D:\ucm-accept
ucm-accept.exe --gui
```

浏览器将自动打开工具页面。**Windows 完整五项验收建议可用内存 ≥12GB（推荐 16GB）；内存不足时不要跑高并发与 AgentX 测试。**

### 1.3 Linux

```bash
# deb 包（麒麟 V10 / Ubuntu / Debian）
sudo dpkg -i ucm-accept_1.7.2_amd64.deb

# rpm 包（openEuler / 麒麟）
sudo rpm -ivh ucm-accept-1.7.2-1.x86_64.rpm

# portable tar 包（无需管理员权限）
tar -xzf ucm-accept-linux-amd64.tar.gz
./ucm-accept-linux-amd64/ucm-accept --gui
```

deb/rpm 安装后会在桌面创建「UCM 验收工具」入口，亦可直接执行 `ucm-accept --gui`。

### 1.4 离线工具包（含全部依赖）

`ucm-accept-offline-tooling-<版本>-<架构>.tar.gz` 内含验收工具、全部依赖 wheel、离线配置模板与本文档：

```bash
tar -xzf ucm-accept-offline-tooling-1.7.2-amd64.tar.gz -C offline && cd offline
python -m venv .venv && source .venv/bin/activate
pip install --no-index --find-links wheelhouse "ucm-accept==1.7.2" "evalscope[perf,service]>=1.15,<2"
ucm-accept --doctor --probe
```

安装要求：Python 3.10+（Agent 场景需 3.11–3.13）。

---

## 2. 配置

### 2.1 必填项（GUI「验收执行」页顶部）

| 参数 | 说明 |
|---|---|
| 服务地址 | 被测推理服务地址，格式 `http://<IP>:<端口>/v1` |
| 模型名称 | 被测模型名称，可通过「检测连通」获取服务实际提供的名称 |
| API Key | 可选，服务启用鉴权时填写 |

填写后点击「检测连通」，状态为绿色即配置生效。

### 2.2 可选项（GUI「验收项目」每项「配置」 / `config.yaml`）

全部参数均有默认值，默认口径为：基础性能两组（32K 输入 × 并发 8/16/32 × 256 请求；64K 输入 × 并发 8/16/32 × 128 请求，输出 512、命中率 90%）；SLA 输入 65536 / 输出 512 / 命中率 90% / 前缀种数 8 / 搜索上限 256，阈值 avg_ttft ≤ 30s、avg_tpot ≤ 50ms（avg / P99 档位均可配置）；精度默认两轮（先全量一轮再全量第二轮）。可修改项包括：性能多组口径、并发梯度、SLA 阈值档位、精度数据集启停、报告标题与署名等。

修改后的配置可点击左侧面板底部的「保存配置」持久化，后续启动通过 `--config <路径>` 复用；环境间迁移直接拷贝该 YAML 文件。API Key 不写入配置文件。交付信息（客户、硬件、UCM 版本等）可在验收后直接在报告工具栏「编辑交付信息」补填并重渲染。

配置文件完整说明见 [`ucm_accept/resources/config.yaml`](ucm_accept/resources/config.yaml) 内注释，支持 `${ENV_VAR:-默认值}` 形式的环境变量展开。

### 2.3 测试范围与三档预设

默认采用「标准验收」（`perf`、`multiturn`、`accuracy`）；GUI 顶部提供三档一键预设，也可按需微调：

- **快速冒烟**（约 2 分钟）：关闭 SLA，小上下文 / 抽样 5 条 / Agent 1 分钟 smoke，快速验证全链路；
- **标准验收**（推荐，约 1 小时）：基础性能 + 多轮对话 + 精度测试（2 轮一致性）；
- **全量验收**（约 2~2.5 小时，需 ≥12GB 内存）：勾选全部 5 项全口径参数（含 SLA 自动调优与 AgentX）；
- CLI：`--items perf,sla`（支持名称或编号，如 `--items 1,3`）或 `--smoke`；配置文件：`run.items`。

报告结论按实际执行范围计算，并在报告中标注；**基础性能、多轮对话、Agent 三项不设验收阈值（跑完即通过）**，仅 SLA 自动调优与精度一致性（`<1.0pp` 优秀 / `1.0–3.0pp` 良好 / `3.0–5.0pp` 关注 / `>5.0pp` 超差）参与达标判定。

---

## 3. 执行验收测试

### 3.1 前置检查

```bash
ucm-accept --doctor --probe
```

自检覆盖 Python 版本、配置合法性、EvalScope 版本（≥1.15）、资产包完整性（SHA256）、tokenizer、数据集缓存、服务连通性。全部通过后方可执行验收。

### 3.2 执行

**GUI**：在「验收项目」用开关选好本次范围，点击「执行勾选的验收测试」按范围顺序执行。

**CLI 常用命令**：

```bash
# 按默认范围执行验收并打包归档 zip
ucm-accept --all --base-url http://<IP>:<端口>/v1 --model <模型名> --bundle

# 2 分钟快速冒烟验证链路（小上下文 / 抽样 5 条 / Agent smoke）
ucm-accept --smoke --all --base-url http://<IP>:<端口>/v1 --model <模型名>

# 仅补跑失败项并合并到历史报告；对比两份历史报告
ucm-accept --items accuracy --rerun-from <旧任务号> --base-url http://<IP>:<端口>/v1 --model <模型名>
ucm-accept --compare <任务号A>,<任务号B> --report compare.html

# PD 分离多 P 节点采集 HBM / 外部缓存命中率
ucm-accept --all --base-url http://<IP>:<端口>/v1 --model <模型名> --metrics-endpoints 10.0.0.1:8000,10.0.0.2:8000
```

执行过程中输出实时进度与 EvalScope 日志摘要。五项全跑约 2~2.5 小时（SLA 实测量级 60 分钟以上，建议排期按半天）；各项预计耗时见第 7 节。

### 3.3 中断与容错

| 场景 | 行为 |
|---|---|
| 浏览器页面被关闭 | 测试在后台继续执行，结果正常落盘；重新打开页面后工具自动加载最近一次报告 |
| 应用进程被关闭（`Ctrl+C` / 关闭终端 / `kill`） | 当前测试项被终止（EvalScope 子进程一并终止），该项标记为「已取消」，报告与已完成项的原始数据立即落盘到 `<报告目录>/runs/<任务号>/` |
| 单项失败 / 中断后再执行 | 每次执行独立生成新 `<任务号>` 目录，避免覆盖原数据；GUI 报告工具栏提供「补跑失败项」、CLI 提供 `--rerun-from <旧任务号> --items <失败项>`，可仅补跑失败项并自动沿用原报告中已通过项生成合并后的新报告 |

报告目录中每次执行独立成 `<任务号>` 目录，包含 `report.html`、`report.json` 与各项原始数据，可直接归档。

---

## 4. 获取结果

| 位置 | 说明 |
|---|---|
| GUI「验收报告」区域 | 自动预览当前报告，点击操作区「导出 HTML」保存 |
| CLI 输出 | 命令结束时打印报告路径 |
| 输出目录 | `<报告目录>/runs/<任务号>/`，含 `report.html`、`report.json` 与各项原始数据 |

报告为自包含单文件 HTML（顶部吸顶导航、内嵌图表、UCM 分层堆叠条、可复现命令、客户/交付方签字栏），可直接分发。点击报告栏「导出 PDF」优先服务端导出，离线环境自动无缝切换浏览器打印/另存为 PDF。

验收结论分为四种：**通过**（所选范围达标；基础性能、多轮对话、Agent 跑完即通过）、**有条件通过**（存在需关注项，如精度 3–5pp 波动）、**不通过**（SLA 未达标或精度超差 >5pp / 执行失败）、**未完成**（执行中断）。

---

## 5. 状态与错误处理

### 5.1 连通检测失败

| 现象 | 处理 |
|---|---|
| 无法连接服务 | 确认服务地址与端口；在服务所在机器执行 `curl http://<地址>/models` 验证 |
| 地址格式错误 | 服务地址须以 `/v1` 结尾 |
| 模型名称不匹配 | 访问 `http://<地址>/v1/models` 获取实际模型名称 |

### 5.2 自检异常

| 检查项 | 处理 |
|---|---|
| EvalScope 未找到 / 版本 < 1.15 | 打包版内置钉版验证过的 EvalScope（1.15.0），不依赖现场环境，无需处理；源码运行需自备 `evalscope[perf]>=1.15,<2`（版本由使用者自管，工具只在日志中标注） |
| Tokenizer 不存在 | 将离线资产包置于工具同级 `assets/` 目录，或通过 `UCM_ASSETS_DIR` 指定路径 |
| 数据集缓存缺失 | 在联网环境预热（见第 6 节），或暂不执行精度项 |
| 报告目录不可写 | 通过 `--outputs` 或配置 `app.report_dir` 更换目录，并确认属主权限 |

> **EvalScope 版本来源透明化**：每次验收启动日志都会标注实际使用的版本与来源
> （如 `evalscope 1.15.0（打包内置）`）。打包版只使用内置版本自举
> （`ucm-accept.exe --run-evalscope-cli ...`）：`evalscope.executable` 在打包态被忽略、
> PATH 不参与解析，现场即使装了同版本也不用——绝不串用环境；产物缺内置 EvalScope
> 时直接报错而非回退。仅源码/开发模式才使用 `evalscope.executable` 指向的环境。

### 5.3 验收结论为不通过

报告中包含未达标项的实测值与阈值差距、各项原始输出目录及可复现命令。性能未达标转调优处理；精度不稳定核对两遍得分明细。

### 5.4 现网 AI 排障助手与容器工具箱（Harness + `pi` / `pi-web`）

面向无外网客户机房，工具内置**双轨离线排障能力**，直接调用现网 OpenAI 兼容推理服务（或单独指定的辅助模型端点）辅助排查网络、存储挂载、权限与日志异常：

#### 入口一览

| 形态 | 默认入口 | 说明 |
|---|---|---|
| **Web GUI（内置 Python Harness）** | 页面右下角 **「AI 排障助手」** 悬浮按钮 / 日志栏 **「AI 诊断日志」** | 宽屏/全屏双栏工作台：左侧支持 **「会话 / ⚙ 设置」**（独立模型配置、连通与工具支持检测、6 项内置只读诊断工具开关、默认关闭的 `run_bash` 开关）；右侧支持 SSE 流式打字机、Markdown 表格与代码高亮、Ctrl+V/拖拽截图、多会话持久化至 `outputs/diagnostics/sessions/` |
| **CLI（内置 Python Harness）** | 交互菜单按 **`[H]`**，或直接执行 `ucm-accept --assistant` / `--ask` | 支持交互式流式排障与单次提问，支持 `--image` 传图、`--assistant-url/--assistant-model` 指定独立模型、`--allow-bash` 手动开启 Shell 排障 |
| **Docker 内置 `pi` / `pi-web`** | 启动容器时加 `--with-pi`（或 `-e UCM_ENABLE_PI=1`）并映射 `-p 8081:8081` | 后台自动拉起 `pi-web`（`http://<服务器IP>:8081`），GUI 排障抽屉顶部同步出现 **`pi-web ↗`** 直达入口；也可直接 `docker run ... ucm-accept pi` 或 `docker exec -it <容器> pi` 进入终端 Agent（已预置 UCM 排障 Skill） |

#### 常用命令示例

```bash
# CLI 交互式排障助手（/doctor 一键巡检网络+挂载，/image 附带截图，/export 导出记录）
ucm-accept --assistant --base-url http://<IP>:<端口>/v1 --model <模型名>

# CLI 单次排障提问（可选 --allow-bash 允许执行受控 Shell 诊断命令）
ucm-accept --ask "为什么连不上服务，请检查网络与存储挂载" --base-url http://<IP>:<端口>/v1 --model <模型名>

# Docker 同时开启验收 GUI（8080）与 pi-web 深度排障工作台（8081）
docker run --rm -it -p 8080:8080 -p 8081:8081 \
  --add-host=host.docker.internal:host-gateway \
  -v /data/ucm-assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm-outputs:/data/outputs \
  -e UCM_BASE_URL=http://host.docker.internal:8000/v1 \
  -e UCM_MODEL=<模型名> \
  ucm-accept:latest --with-pi --gui --host 0.0.0.0 --port 8080
```

#### 安全护栏与兼容机制
- **默认只读**：内置 Python Harness 默认仅开放 6 个只读/受控诊断工具（`check_network_connectivity`、`check_storage_mounts`、`run_doctor`、`read_recent_logs`、`read_file`、`export_diag_note`），自动脱敏 API Key / Bearer Token；**`run_bash` 默认关闭**，需在设置中手动开启或传 `--allow-bash`，且内置高危破坏指令拦截与超时保护。
- **压测防干扰**：验收任务运行期间调用同一个被测端点会自动给出警示，建议在左侧「⚙ 设置」中配置独立辅助模型端点。
- **无 Tool Calling 自动降级**：若现网推理服务未开启 `--enable-auto-tool-choice`，自动切换为「本地采集网络 + 存储 + 日志快照 → 单轮纯文本诊断」模式；纯文本模型收到截图时给出清晰提示。
- **精简镜像选项**：CI 默认构建包含 `pi`、`pi-web`、**OpenJDK 17 + `vdbench` 50407（含 amd64/arm64 原生 JNI 库及 `vdbench-storage` 排障 Skill）**，以及常用网络/存储/中间件工具（`curl`、`ping`、`dig`、`nc`、`socat`、`nmap`、`tcpdump`、`ssh`/`sshpass`、`redis-cli`、`psql`、`sqlite3`、`htop`、`strace`、`jq` 等）；如需最小化纯 Python 镜像，构建时传 `--build-arg WITH_PI=0 --build-arg WITH_VDBENCH=0`。

---

## 6. 离线环境

工具与全部依赖支持离线部署，需两个交付物：

1. **工具安装包**（第 1 节任一形态）；
2. **离线资产包 `ucm-assets/`**：tokenizer、多轮预设、精度数据集缓存、SHA256 清单。

接入方式：Docker 通过 `-v <资产包>:/opt/ucm-accept/assets:ro` 挂载；deb/rpm 安装至 `/opt/ucm-accept/assets`；Windows/portable 将资产包目录命名为 `assets/` 放置于可执行文件同级；其余场景设置环境变量 `UCM_ASSETS_DIR=<路径>` 或配置 `app.assets_dir`。工具按固定顺序自动发现并逐文件校验 SHA256。

精度数据集的离线预热与资产包组装流程（含 ModelScope snapshot 下载、arrow 缓存移植、环境变量清单）见 **[docs/offline-build.md](docs/offline-build.md)**。

---

## 7. 验收项说明

| 验收项 | 内容 | 默认口径 | 预计耗时 |
|---|---|---|---|
| 基础性能 | 多组口径下的吞吐、TTFT、TPOT、总延迟及并发趋势 | 默认两组口径（32K/64K 输入 × 并发 8/16/32） | 约 18~28 分钟 |
| 多轮对话 | 多轮吞吐（tok/s）、RPS、TTFT/TPOT（avg/P90/P99）、会话完成率、延迟与缓存命中率 | 4 场景：ShareGPT 中/英（12 组会话）、SWE-smith 预构建（256 条，首轮 16K/后续 4K，8–20 轮）、Trie 三合一轨迹回放（~8K） | 约 1 分钟 |
| SLA 自动调优 | avg / P99 时延是否满足阈值（EvalScope `--sla-auto-tune` 原生判定） | 上限 256 并发、avg_ttft≤30s、avg_tpot≤50ms | 约 60~75 分钟 |
| 精度测试 | 数学/问答/长文本/工具调用得分与两遍一致性 | GPQA、GSM8K、LongBench-v2、General-FC 各 2 遍 | 约 18~33 分钟 |
| Agent 场景 | 256K 长会话服务级压测（AgentX） | 持续 15 分钟负载（需 ≥12GB 可用内存） | 约 15 分钟 |

---

## 附录

- **架构原则**：全部测试由 EvalScope 原生命令执行（`perf` / `eval` / `--sla-auto-tune` / `--scenario agentx`），本工具不实现压测或评分算法；所有数值可追溯至 EvalScope 原始输出与 `command.txt` 记录的可复现命令。
- **模拟模式**：`ucm-accept --mock --fast --all` 在不接模型服务的情况下完整执行流程，用于交付演示与 CI 虚跑；报告标注「模拟数据，不作为验收结论」。
- **配置参考**：[`ucm_accept/resources/config.yaml`](ucm_accept/resources/config.yaml)；可用 `evalscope.<x>_command` 整体覆写 argv 以适配客户侧 EvalScope 版本差异。
- **资产包构建**：[docs/offline-build.md](docs/offline-build.md)（统一资产包一次构建，Docker / deb / rpm / exe / wheel 四形态共用）。
- **现场验收 SOP 与排障手册**：[docs/field-sop.md](docs/field-sop.md)（出差前物料清单、执行节奏、故障排查决策树与报告解读口径）。
- **打包流水线**：[docs/packaging-pipeline.md](docs/packaging-pipeline.md)。产物：wheel/sdist、Windows exe、Linux deb/rpm/portable tar、amd64/arm64 Docker 镜像、离线 wheelhouse、SHA256SUMS。
- **开发**：`pip install -e ".[dev,gui]"`；`ruff check ucm_accept tests scripts && pytest -q`。
- **版本**：[CHANGELOG.md](CHANGELOG.md)，当前 1.7.2。
