# 服务器 Docker + 浏览器（远程工作台）完整操作指南（草稿）

- 适用版本：**ucm-accept v1.5.4**（镜像包 `ucm-accept-1.5.4-amd64.tar.gz` + 离线资源包 `ucm-assets-1.5.4.tar.gz`）
- 适用形态：**服务器跑 Docker 容器（GUI 模式），交付工程师在远程工作台用浏览器操作**
- 本文依据：2026-12-09 纯容器形态全流程盲测（四层精度缺陷定位 + docker load / 挂载 / 连通实测）与仓库源码事实（Dockerfile、packaging/config.offline.yaml、packaging/entrypoint.sh、ucm_accept/resources/config.yaml）。标注 **（实测）** 的内容为现场踩坑验证过的行为。

---

## 0. 形态与前置条件

```text
工作台（浏览器） ──HTTP──▶ 服务器（Docker 宿主机）
                            ├─ ucm-accept GUI 容器（8080 端口）
                            │    ├─ /opt/ucm-accept/assets  ← 挂载离线资源包（解压后目录）
                            │    └─ /data/outputs           ← 挂载报告输出目录
                            └─ 被测推理服务（vLLM/SGLang，OpenAI 兼容 /v1）
```

| 前置条件 | 要求 |
|---|---|
| 服务器 | Linux x86_64，Docker Engine 20.10+（Linux 上使用 `host.docker.internal` 需 20.10+，见第 6 节） |
| 磁盘 | 预留 ≥ 12GB：镜像 tar 约 900MB + 导入后镜像约 876MB + 资源包 tar 约 2GB + 解压约 7.2GB + agent 项派生缓存约 600MB（实测）+ 输出若干 GB |
| 网络 | 服务器可达被测推理服务；能访问 GitHub Release（或经代理镜像 ghfast.top）以下载交付物 |
| 工作台 | 任意浏览器，能访问服务器 8080 端口 |

> 权限要点（实测）：容器内以 **uid=999（ucm 用户，非 root）** 运行。Linux 服务器上两个挂载目录必须允许 uid 999 读写，否则启动即报 PermissionError（Windows/macOS 的 Docker Desktop bind mount 无此问题）。

---

## 1. 下载交付物

### 1.1 从 Release 页获取

打开 <https://github.com/ucm-system/ucm-accept/releases>，进入 v1.5.4，下载：

| 文件 | 用途 |
|---|---|
| `ucm-accept-1.5.4-amd64.tar.gz` | Docker 离线镜像（docker save 产物，`docker load` 导入） |
| `ucm-assets-1.5.4.tar.gz` | 离线资源包（tokenizer / 精度数据集缓存 / 多轮预设 / SHA256 清单） |
| `SHA256SUMS` | 全部交付物的 SHA256 清单 |

### 1.2 在服务器上用 wget/curl 下载

```bash
# 方式一：服务器可直连 GitHub
wget https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/ucm-accept-1.5.4-amd64.tar.gz
wget https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/ucm-assets-1.5.4.tar.gz
wget https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/SHA256SUMS

# 方式二：直连不稳时，用代理镜像 ghfast.top —— 在原 URL 前加前缀即可，其余不变
wget https://ghfast.top/https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/ucm-accept-1.5.4-amd64.tar.gz
wget https://ghfast.top/https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/ucm-assets-1.5.4.tar.gz
wget https://ghfast.top/https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/SHA256SUMS

# curl 等价写法
curl -L -O https://ghfast.top/https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/ucm-assets-1.5.4.tar.gz
```

> 安全提示：ghfast.top 为第三方公共加速代理，仅作下载提速用；**完整性一律以 SHA256 校验为准**，代理返回的文件必须通过 1.3 的校验才能使用。

### 1.3 SHA256 校验

```bash
# 两个交付物一起校验（从 SHA256SUMS 中过滤出对应行再校验）
grep -E 'ucm-accept-1\.5\.4-amd64\.tar\.gz|ucm-assets-1\.5\.4\.tar\.gz' SHA256SUMS | sha256sum -c -

# 或逐个算完对照 SHA256SUMS 中该行
sha256sum ucm-accept-1.5.4-amd64.tar.gz ucm-assets-1.5.4.tar.gz
```

预期输出两行 `OK`。**任何一行 FAILED 都不要继续**（多半是下载截断，处置见 FAQ 10.3）。

---

## 2. 安装镜像（docker load）

```bash
docker load -i ucm-accept-1.5.4-amd64.tar.gz
# => Loaded image: ghcr.io/ucm-system/ucm-accept:1.5.4-amd64

docker images
# 确认出现 ghcr.io/ucm-system/ucm-accept  1.5.4-amd64  约 876MB
```

> 实测提示：`docker load` 后的镜像 tag 是 **完整带 registry 前缀** 的 `ghcr.io/ucm-system/ucm-accept:1.5.4-amd64`，后续 `docker run` 请以 `docker images` 实际显示为准，不要照抄短名。

可选，确认工具版本（注意：**直接传 flags，不要加 `ucm-accept` 前缀**，原因见 FAQ 10.7）：

```bash
docker run --rm ghcr.io/ucm-system/ucm-accept:1.5.4-amd64 --version
# => ucm-accept 1.5.4
```

---

## 3. 启动 GUI 容器

### 3.1 准备目录（服务器侧）

```bash
sudo mkdir -p /data/ucm-assets /data/ucm-outputs

# 解压资源包：tar 包顶层就是 assets 根（manifest.json / tokenizers/ / datasets/ ...）
# 直接解压进挂载目录，不要多套一层目录
sudo tar -xzf ucm-assets-1.5.4.tar.gz -C /data/ucm-assets

# 允许容器内 uid=999 读写（Linux 必做；Docker Desktop 可跳过）
sudo chown -R 999:999 /data/ucm-assets /data/ucm-outputs
```

解压完成检查：`ls /data/ucm-assets` 应看到 `manifest.json`、`tokenizers/`、`datasets/`、`evalscope-cache/`、`modelscope-cache/`。同时确认 tokenizer 目录名（下一节要用）：

```bash
ls /data/ucm-assets/tokenizers/
```

> **（实测踩坑，必读）镜像默认 tokenizer 路径在资源包内不存在**：镜像内置配置默认 `perf.tokenizer_path=/opt/ucm-accept/assets/tokenizers/Qwen2.5-0.5B-Instruct`，而资源包内置的是一组模型 tokenizer 目录（v1.5.0 包实测为 16 个，**不含**该默认模型）。不注入 `UCM_TOKENIZER_PATH` 时 doctor 的 Tokenizer 项显示 `! 关注：路径不存在`，且 perf/agent 项无法正确计数 token。**必须用 `-e UCM_TOKENIZER_PATH=...` 指向包内实际存在的目录**（上表 `ls` 输出中的某一个），该注入手段文档此前未写，属实测验证的关键步骤。

### 3.2 启动命令

```bash
docker run -d --name ucm-accept-gui \
  -p 8080:8080 \
  -v /data/ucm-assets:/opt/ucm-accept/assets \
  -v /data/ucm-outputs:/data/outputs \
  -e UCM_BASE_URL=http://<被测服务IP>:<端口>/v1 \
  -e UCM_MODEL=<模型名> \
  -e UCM_TOKENIZER_PATH=/opt/ucm-accept/assets/tokenizers/<包内实际tokenizer目录名> \
  ghcr.io/ucm-system/ucm-accept:1.5.4-amd64 \
  --gui --host 0.0.0.0 --port 8080
```

参数说明：

| 参数 | 说明 |
|---|---|
| `-d --name ucm-accept-gui` | 后台运行，容器名便于后续 `docker logs` / `docker exec` |
| `-p 8080:8080` | 把容器 8080 映射到服务器 8080，供工作台浏览器访问 |
| `-v /data/ucm-assets:/opt/ucm-accept/assets` | **挂载即导入**资源包（见第 4 节）。**不要加 `:ro`**，原因见 FAQ 10.1 |
| `-v /data/ucm-outputs:/data/outputs` | 报告输出目录（镜像固定写 `/data/outputs`） |
| `-e UCM_BASE_URL` | 被测服务地址，**必须以 `/v1` 结尾**；写法见第 6 节（容器视角） |
| `-e UCM_MODEL` | 被测模型名，可用 `UCM_BASE_URL`+/models 的实际名称 |
| `-e UCM_TOKENIZER_PATH` | **必填（实测）**：指向包内实际存在的 tokenizer 目录 |
| `--gui --host 0.0.0.0 --port 8080` | 启动浏览器 GUI。`--host` 默认 `127.0.0.1`（远程浏览器连不上），必须显式 `0.0.0.0`；`--port` 默认随机端口，必须显式指定 |

其余常用可选参数：

```bash
  --add-host=host.docker.internal:host-gateway \   # 被测服务跑在宿主机且想用 host.docker.internal 时（Linux 必加，见第 6 节）
  --restart unless-stopped \                        # 服务器重启后自动拉起（可选）
  -e UCM_ASSETS_DIR=/opt/ucm-accept/assets-154 \    # 资源包挂到别的路径时用它指定（默认路径不用）
```

验证启动：

```bash
docker logs -f ucm-accept-gui     # 出现 GUI 监听 0.0.0.0:8080 即成功，Ctrl+C 退出跟随（容器不受影响）
docker ps                          # 确认 ucm-accept-gui Up、0.0.0.0:8080->8080/tcp
```

> Windows 服务器（Docker Desktop）注意：`-v` 用 `C:/...` 风格路径；Git Bash 下加 `MSYS_NO_PATHCONV=1` 前缀防止路径被改写（实测 ENV-1）。

### 3.3 从工作台浏览器访问

工作台浏览器打开：

```text
http://<服务器IP>:8080
```

看到「UCM 推理加速验收工具」首页即成功。服务地址与模型名已由 `UCM_BASE_URL` / `UCM_MODEL` 预填，页首点「检测连通」应显示绿色（失败排查见第 6 节与 FAQ 10.2）。

> 防火墙放行：服务器需对外放行 8080/tcp（firewalld：`firewall-cmd --add-port=8080/tcp --permanent && firewall-cmd --reload`；云主机另需安全组规则）。浏览器打不开时先在服务器本机 `curl -I http://127.0.0.1:8080` 区分是容器问题还是防火墙问题。

---

## 4. 导入资源包（挂载即导入）

资源包**无需任何导入命令**：解压目录挂载到 `/opt/ucm-accept/assets` 后，工具按固定顺序自动发现（环境变量 `UCM_ASSETS_DIR` → 配置 `app.assets_dir` → `/opt/ucm-accept/assets`），并逐文件校验 SHA256。

导入成功判据（第 5 节 doctor 输出）：

```text
│ 资产包清单 │ ✓ 通过 │ N 项资产 SHA256 校验通过 │      ← N≈600+，两行内容与包版本相关
│ 数据集缓存 │ ✓ 通过 │ EVALSCOPE_CACHE=... ；MODELSCOPE_CACHE=... │
```

补充说明：

- 同机并存多版本资源包时，可各自解压为 `/data/ucm-assets-154` 等，启动时用 `-e UCM_ASSETS_DIR=/opt/ucm-accept/assets-154` 指定（实测该变量在镜像内全线生效）。
- 若 doctor 报 `✗ 失败 哈希不一致`，说明包内容与 manifest 不符——最常见是下载截断，见 FAQ 10.3。

---

## 5. 检测配置（doctor 现场自检）

推荐在跑验收前、以及任何"换环境/换参数"之后，先做一次 CLI 自检（离线可用，最可靠）：

```bash
docker run --rm \
  -v /data/ucm-assets:/opt/ucm-accept/assets \
  -v /data/ucm-outputs:/data/outputs \
  -e UCM_TOKENIZER_PATH=/opt/ucm-accept/assets/tokenizers/<包内实际tokenizer目录名> \
  ghcr.io/ucm-system/ucm-accept:1.5.4-amd64 \
  --doctor --probe \
  --base-url http://<容器视角的被测服务地址>/v1 \
  --model <模型名>
```

判据表（对照实测输出）：

| 检查项 | 通过判据 | 不达标处置 |
|---|---|---|
| Tokenizer | **`✓` 且显示实际路径**——`UCM_TOKENIZER_PATH` 注入正确后，此项的 `! 关注` 应**消失**（消失判据） | 路径写错或目录不存在：`ls /data/ucm-assets/tokenizers/` 核对目录名；缺失时补 tokenizer（FAQ 10.1） |
| 资产包清单 | `✓ N 项资产 SHA256 校验通过` | 哈希不一致 → FAQ 10.3 |
| 数据集缓存 | `✓ EVALSCOPE_CACHE=...；MODELSCOPE_CACHE=...` | 显示 `! 无 evalscope-cache` 说明资源包不完整 |
| 服务连通（--probe） | `✓` 且消息中带被测模型名 | FAQ 10.2 |
| AgentX 依赖 | `✓ aiperf 已安装`（镜像内置，容器形态此项**应恒为 ✓**，实测确认） | 若显示未安装属镜像残缺，换镜像 |
| PDF 导出 | `! 关注：未安装 weasyprint / chromium` | **预期内、可接受**：镜像不内置 PDF 组件，HTML 报告不受影响；需要 PDF 时浏览器打开报告打印（FAQ 10.5） |
| 其余项（Python/配置/报告目录/GUI 依赖/EvalScope/多轮预设） | 全部 `✓` | 报告目录不可写 → 检查 uid 999 权限 |

整体结论行：全部就绪时应为「自检通过」，剩余需关注项**仅 PDF 一项**。若 Tokenizer 仍为 `! 关注`，先解决再继续（perf/agent 两项依赖它计 token）。GUI 侧的「检测连通」按钮只覆盖服务连通一项，完整自检以上述 CLI 为准。

> 实测提示：管道/无人值守下 doctor 表格说明列可能被截断（约 80 列宽），关键路径读不全时可用上面的判据表对照，或直接检查挂载目录与 `-e` 参数。

---

## 6. 连通性：host.docker.internal vs 服务器内网地址

被测服务地址是**容器视角**的地址（验收流量从容器发出），三种场景：

| 场景 | UCM_BASE_URL 写法 | 要点 |
|---|---|---|
| 被测服务在其他机器 | `http://<服务IP>:<端口>/v1` | 最简单，无特殊要求 |
| 被测服务在同一台服务器（宿主机） | **推荐 `http://<服务器内网IP>:<端口>/v1`** | 服务必须监听 `0.0.0.0` 而非 `127.0.0.1`（监听 127.0.0.1 时容器从网桥访问不到） |
| 同上，但想用固定域名 | `http://host.docker.internal:<端口>/v1` | **Docker Desktop（Win/macOS）内置可用；Linux 服务器必须**在 `docker run` 加 `--add-host=host.docker.internal:host-gateway`（Docker 20.10+），否则容器内解析失败 |

连通排查分两层测（详见 FAQ 10.2）：先在服务器宿主机 `curl http://<地址>/v1/models`，再从容器内测（第 5 节 doctor `--probe` 或 `docker exec` 探活）。两层结果对照才能定位是防火墙、监听地址还是容器路由问题。

### NO_PROXY 自动绕过（v1.5.4+）

现场服务器常设 `HTTP_PROXY/HTTPS_PROXY`，会把验收请求拦到代理导致 502/超时。v1.5.4 起（配置 `endpoint.no_proxy` 默认 `true`）：

- 验收请求与 EvalScope 子进程**自动把被测端点主机加入 NO_PROXY** 绕过代理，无需手工清理环境变量；
- 数据集在线下载仍走代理，不受影响（仅端点主机绕行）；
- 例外：被测服务必须经代理才可达时，在配置中置 `endpoint.no_proxy: false`；
- 兜底手段（旧版本同样适用）：`docker run ... -e HTTP_PROXY= -e HTTPS_PROXY= -e http_proxy= -e https_proxy=` 显式清空。

---

## 7. 测试配置（GUI 勾选与口径）

### 7.1 五项勾选（GUI 顶部「验收范围」）

默认只选 3 项（对应配置 `run.items: [perf, multiturn, accuracy]`）：

| 测试项 | 默认 | 说明 |
|---|---|---|
| 基础性能 perf | ✓ 勾选 | 两组压测口径（32K/64K 输入 × 并发 8/16/32） |
| 多轮对话 multiturn | ✓ 勾选 | 4 场景（ShareGPT 中/英 + SWE-smith 预构建 + Trie 轨迹回放） |
| 精度测试 accuracy | ✓ 勾选 | **默认全量**（不设 limit），4 数据集各跑 2 遍验证一致性 |
| SLA 自动调优 | ☐ **手动勾选启用** | EvalScope 原生 `--sla-auto-tune`；阈值默认 avg_ttft ≤ 30s、avg_tpot ≤ 50ms。**耗时可能远超预估**（FAQ 10.4），现场安排好窗口再勾 |
| Agent 场景（AgentX） | ☐ **手动勾选启用** | 256K 长会话压测，持续 15 分钟负载；要求服务 max_model_len ≥ 256K |

### 7.2 「测试配置」面板

- 默认口径均已预置（性能并发/请求/输入输出长度/命中率，SLA 阈值档位，精度数据集启停等），一般现场**不需要改**；
- 修改后可「保存到配置文件」（经 `--config` 复用）或「导出/导入」跨环境迁移；API Key 不落盘；
- 时间紧张时可在精度数据集上临时停选某项（如只跑数学 + 工具调用），但**正式验收口径以全量为准**。

---

## 8. 运行日志（双通道）

执行期间有两个等价观察通道，可同时用：

1. **GUI 日志面板**：执行页实时滚动 EvalScope 日志摘要与进度条。页面关掉**不影响**执行（测试在容器内继续跑，结果照常落盘；重开页面自动加载最新状态）。
2. **run.log（服务器侧）**：每次执行独立目录，路径规律 `<输出目录>/runs/<任务号>/run.log`：

```bash
tail -f /data/ucm-outputs/runs/$(cat /data/ucm-outputs/latest.txt | sed 's/.*runs\///')/run.log
# 简化：直接找最新
tail -f /data/ucm-outputs/runs/$(ls -t /data/ucm-outputs/runs | head -1)/run.log
```

`latest.txt` 始终指向最新一次 run 目录。`docker logs -f ucm-accept-gui` 可看容器级输出（GUI 生命周期与最终结论表）。

> 实测提示：**run.log 不含最终结论表**（结论表只打到容器 stdout）；结论请看 `summary.json` / `report.html` / GUI 报告区，数据不丢失。

---

## 9. 结果查看

每次执行的产物齐备于挂载目录（宿主机可直接取用）：

```text
/data/ucm-outputs/runs/<任务号>/
├── report.html        # 自包含单文件 HTML 报告（图表/命令/原始数据全内嵌，约 60KB）
├── report.json        # 机器可读完整报告（mode、5 项 item、结论与原因）
├── summary.json       # 结论速览
├── run.log            # 全程执行日志
├── items/*.json       # 各测试项明细
└── evalscope/...      # EvalScope 原始产物（benchmark_data.db、percentile、timeline 等）
```

三种查看方式：

1. **浏览器直接打开**：把 `report.html` 从挂载目录拷到工作台（scp/共享均可），双击用浏览器打开即可——报告零外部引用、CSS 内联、UTF-8 中文正常（实测逐项验证），无需任何服务支撑。
2. **GUI 内预览**：执行结束页「验收报告」区域实时预览；点「下载完整 HTML 报告」保存。
3. **最新结果定位**：`/data/ucm-outputs/latest.txt` 内容即最新任务号。

**PDF 导出**：容器镜像不内置 weasyprint/chromium（doctor 对应 `! 关注`），用工作台浏览器打开 `report.html` 后「打印 → 另存为 PDF」即可。

验收结论四种：通过 / 有条件通过 / 不通过 / 未完成；报告按实际勾选范围计算结论并标注。

---

## 10. FAQ（现场高频问题）

### 10.1 Tokenizer 缺失：三来源补充 + 放置目录 + assets 卷必须可写

**症状**：doctor `│ Tokenizer │ ! 关注 │ 路径不存在：/opt/ucm-accept/asset… │`（默认路径在包内不存在，实测必现；perf/agent 项无法正确计数 token）。

**放置目录**（三来源通用）：把 tokenizer 文件放入挂载目录下

```text
/data/ucm-assets/tokenizers/<模型名>/     ← 目录名 = 模型名
```

并在启动/自检时注入 `-e UCM_TOKENIZER_PATH=/opt/ucm-accept/assets/tokenizers/<模型名>`；GUI 重启后下拉自动刷新。

**所需文件清单**（HuggingFace/ModelScope 格式 tokenizer 目录，实际以下载到的为准）：

```text
config.json
tokenizer.json                  # fast tokenizer 本体（最关键）
tokenizer_config.json
special_tokens_map.json
vocab.json / merges.txt         # 慢速 tokenizer 两个来源文件（有 tokenizer.json 时通常不需要）
generation_config.json
chat_template.jinja             # 对话模板（新版模型常拆分为独立文件，缺失影响多轮场景）
```

**来源一：从其他服务器/机器拷贝**。任何一台跑过同款模型的机器（含推理服务所在机、vLLM 缓存目录 `~/.cache/huggingface/hub/models--*--*/snapshots/*/` 或 ModelScope 缓存）把上述文件整目录拷过来即可，**不需要联网**。

**来源二：ModelScope（国内网络友好）**。在任意联网机器执行后拷入：

```bash
pip install modelscope
modelscope download --model Qwen/<模型名> --local_dir ./<模型名>
```

**来源三：HuggingFace**：

```bash
pip install "huggingface_hub[cli]"
hf download <org>/<模型名> --local-dir ./<模型名>        # 老版命令为 huggingface-cli download
```

**重要约束（实测）：assets 卷必须可写，不要用 `:ro` 挂载**：

- agent 项运行时会向 `assets/evalscope-cache/agentx/weka/.../` 写入约 **544MB 派生缓存**（traces.jsonl 展开）及 `.lock` 文件，只读挂载会导致 agent 项失败；
- 因此 assets 目录除 7.2GB 资源包本体**额外预留 ≥ 600MB** 空间，且 uid 999 可写（第 3.1 节的 `chown 999:999` 同时覆盖此需求）；
- 补放 tokenizer 同样需要该目录可写。

**复查判据**：重新执行第 5 节 doctor，Tokenizer 行变 `✓` 且显示实际路径。

### 10.2 连不通排查（容器内 / 宿主分别测）

**第一步：宿主机（服务器）侧测**——排除服务本身问题：

```bash
curl -sS http://<服务IP>:<端口>/v1/models        # 应返回模型列表 JSON
```

**第二步：容器内测**——区分"宿主可达但容器不可达"：

```bash
# 方法 A（推荐，离线可用）：doctor 连通探针，即第 5 节命令
docker run --rm -v /data/ucm-assets:/opt/ucm-accept/assets \
  ghcr.io/ucm-system/ucm-accept:1.5.4-amd64 \
  --doctor --probe --base-url http://<容器视角地址>/v1 --model <模型名>

# 方法 B：进入正在运行的 GUI 容器裸探活
docker exec ucm-accept-gui python -c \
  "import urllib.request as u; print(u.urlopen('http://<容器视角地址>/v1/models', timeout=5).read()[:200])"
```

**两层结果对照定位表**：

| 宿主 curl | 容器内探活 | 结论与处置 |
|---|---|---|
| ✗ | — | 服务本身没起来 / 挂了；去服务侧排查 |
| ✓ | ✗ | 地址是容器视角写错。逐项核对：① 同机服务监听是否 `0.0.0.0`（监听 `127.0.0.1` 容器必连不通，改监听或改写内网 IP）；② 用了 `host.docker.internal` 但 Linux 未加 `--add-host=host.docker.internal:host-gateway` → `docker exec ucm-accept-gui python -c "import socket;print(socket.gethostbyname('host.docker.internal'))"` 验证解析，解析失败就改用服务器内网 IP；③ 服务器防火墙/iptables 是否拦容器网桥出站流量 |
| ✓ | ✓ | 工具配置问题：GUI 页确认地址以 `/v1` 结尾、模型名与 `/v1/models` 返回一致 |

**防火墙与其他**：

- 工作台打不开 8080 页面：服务器放行 8080/tcp（见 3.3 节），本机 `curl -I http://127.0.0.1:8080` 区分容器/防火墙；
- 有代理环境：v1.5.4+ 已自动把端点主机加入 NO_PROXY 绕行（第 6 节）；仍异常时兜底 `-e HTTP_PROXY= -e HTTPS_PROXY= -e http_proxy= -e https_proxy=` 清空代理，或配置 `endpoint.no_proxy: false`（服务必须经代理时）；
- API Key：服务启用鉴权时在 GUI「API Key」填入（不落盘）。

### 10.3 资源包导入哈希不一致（doctor 报 `✗ 失败 哈希不一致`）

**原因排查顺序**：

1. **下载截断（最常见）**：核对文件字节数与 Release 页标注是否一致；`sha256sum -c` 定位不一致的文件后**整文件重新下载**再校验，校验通过后再解压。注意对 tar.gz 做断点续传（`wget -c`）时，若中断发生在校验之前且源站不支持 Range，产物可能静默损坏——大文件建议一次性下完即校验。
2. **就地改动过包内文件**：任何对包内文件的修改（包括手工编辑 `dataset_infos.json` 之类的"修复"）都必然破坏 manifest SHA256 校验，doctor 会对每个被改文件报 `✗ 哈希不一致`（实测确认），属预期行为。生产修复必须走构建链重新出包，不要手工改包。
3. **解压不完整 / 磁盘满**：`du -sh /data/ucm-assets` 对照 Release 标注的解压后大小（约 7.2GB）。

**注意**：镜像与资源包版本要匹配（本文口径 v1.5.4 镜像 + v1.5.4 资源包）。用旧资源包配新镜像时，若 doctor 资产包清单通过但精度子集执行崩溃，见 10.6。

### 10.4 SLA 实测耗时远超预估

文档标注 SLA 约 8 分钟，但实测 auto_tune 为**全梯度扫描**：在 2→256 并发间自动搜索（实测扫了 13 个并发梯度 × 2 遍 = 26 次 EvalScope 运行），耗时 **71 分钟**（服务慢时更久）。进度条全程可见、无卡死，属正常行为而非挂起。

**处置建议**：

- 现场排期按"小时级"预留 SLA 窗口，不要按 8 分钟排；
- 时间紧张时先跑其余 4 项（SLA 本就默认不勾），SLA 单独安排；
- 可在「测试配置」中调低 SLA 目标并发上限（`sla.auto_tune.upper`，默认 256）减少梯度数，但**正式验收需声明口径**。

### 10.5 PDF 组件关注（可接受，不阻塞）

镜像不内置 weasyprint/chromium，doctor 的 PDF 导出项恒为 `! 关注`，**属预期**：HTML 报告完全不受影响，自包含可直接分发；需要 PDF 时在工作台浏览器打开 report.html 打印即可。除非验收方明确要求工具内一键 PDF，否则无需处理。

### 10.6 精度子集执行崩溃（旧资源包症状）

**症状**：accuracy 项中 gpqa_diamond（基础问答）或 general_fc（工具调用）每次运行退出码 1、评分 null，日志（`runs/<任务号>/evalscope/accuracy/<子集>/runN/evalscope.log`）出现：

```text
TypeError: Value.__init__() missing 1 required positional argument: 'dtype'
```

**原因**：资源包（≤v1.5.2）内数据集自带 legacy `dataset_infos.json` 缺 dtype 字段，被镜像内 datasets ≥4.x 解析即崩（盲测四层定位确认，v1.5.3 起构建链已修复）。

**处置**：升级到 **v1.5.3+ 资源包**（配合本文 v1.5.4 镜像）重新解压挂载。不要手工改包内文件（会触发 10.3 的哈希不一致，且手工补丁修不全——实测第一层 dtype 修复后还暴露第二层 splits 尺寸问题）。

**关联症状**：general_fc 评分阶段报 `ValueError: invalid literal for int() with base 10: 'false'` —— 为旧镜像内置 evalscope adapter 的布尔容错缺陷，v1.5.3 起构建期补丁已修；升级镜像即可。

### 10.7 容器 CLI 参数透传坑

容器入口脚本已自动拼好 `ucm-accept --config ... --outputs ...`，因此**直接传 flags**：

```bash
docker run --rm <挂载与-e同第5节> ghcr.io/ucm-system/ucm-accept:1.5.4-amd64 --doctor --probe   # ✓ 正确
docker run --rm <同上> ghcr.io/ucm-system/ucm-accept:1.5.4-amd64 ucm-accept --doctor            # ✗ 报错
# error: unrecognized arguments: ucm-accept
```

（`--version`/`--help` 因 argparse 提前退出"看起来正常"，不代表写法对。）

### 10.8 其他实测注意事项

- **多轮对话口径**：summary 的"完成率"是**会话级**，`success_turns` 是**轮级**，两者数值不同属正常（实测 12 会话/26 轮、完成率 100% 而 success_turns=12），不要误读为矛盾。
- **执行中断**：容器进程被杀（服务器重启等）→ 当前项标记"已取消"，已完成项与报告照常落盘；重新执行单项会覆盖该项结果并重算结论，其余项保留。宿主侧 `docker run` 前台外壳被杀**不影响**容器内任务（daemon 托管，实测验证）。
- **`--rm` 用法**：第 5 节的 doctor 自检容器用 `--rm` 退出即清理，不留残余；GUI 长驻容器不要加 `--rm`。
- **退出码参考**（脚本化验收）：doctor 失败退出码 1；`--items` 执行中有选中项失败退出码 2；全过为 0。

---

## 附：关键路径与变量速查

| 项 | 值 |
|---|---|
| 镜像 tag（docker load 后） | `ghcr.io/ucm-system/ucm-accept:1.5.4-amd64` |
| 资源包挂载点 | `/opt/ucm-accept/assets`（可用 `UCM_ASSETS_DIR` 改） |
| 输出目录 | `/data/outputs`（由镜像注入 `UCM_OUTPUTS`，挂载点自定义宿主路径） |
| 容器运行用户 | uid=999（ucm，非 root）→ 挂载目录需 999 可写 |
| 环境变量 | `UCM_BASE_URL` / `UCM_MODEL` / `UCM_TOKENIZER_PATH`（必读）/ `UCM_ASSETS_DIR`（可选） |
| 内置缓存环境 | `EVALSCOPE_CACHE=/opt/ucm-accept/assets/evalscope-cache`、`MODELSCOPE_CACHE=/opt/ucm-accept/assets/modelscope-cache` |
| GUI 命令 | `--gui --host 0.0.0.0 --port 8080`（host 默认 127.0.0.1、port 默认随机，容器内必须显式指定） |
| 代理绕过 | v1.5.4+ 端点主机自动加入 NO_PROXY（`endpoint.no_proxy` 默认 true） |
| host.docker.internal | Linux 需 `--add-host=host.docker.internal:host-gateway`；Docker Desktop 内置 |
| 磁盘预留 | ≥ 12GB（含 agent 项 544MB 派生缓存写入 assets） |

---

*草稿状态：基于 2026-12-09 纯容器盲测实测与仓库源码事实撰写；正式发布前需对照 v1.5.4 Release 实际文件清单（文件名/大小/SHA256SUMS 行）复核第 1 节示例。*
