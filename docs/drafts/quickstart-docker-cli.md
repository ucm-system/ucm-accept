# 服务器 Docker 纯 CLI（非交互全流程）操作指南

> **适用版本**：ucm-accept 1.5.4 + ucm-assets-1.5.4 资源包（工具与资源包版本请配套使用）。
> **适用场景**：客户服务器（amd64）上只开放 SSH 终端、无浏览器桌面，通过 Docker 容器以纯命令行完成"下载 → 安装 → 导入资源包 → 自检 → 验收 → 取报告"全流程，全程无需进入交互菜单也可完成。
> **依据**：本文命令与参数以仓库交付事实为准（`Dockerfile`、`packaging/entrypoint.sh`、`packaging/config.offline.yaml`、`ucm_accept/resources/config.yaml`、`docs/offline-build.md`）；行为细节（doctor 判读、耗时量级、EOF/菜单表现）来自 Linux CLI 黑盒终测实录（v1.5.0–v1.5.3，含 Agent 项真实执行 488 请求、GLIBC 阻塞定位、`--items` 非交互、EOF/管道行为实测）。

---

## 0. 路线选择：为什么选 Docker

| 路线 | 命令 | 安装位置 | 适用 |
|---|---|---|---|
| **Docker（本文）** | `docker load -i ucm-accept-1.5.4-amd64.tar.gz` | 镜像内 `/opt/venv` + `/etc/ucm-accept/config.yaml` | 推荐：自带 Python/引擎/依赖，**与宿主 glibc、发行版无关**，麒麟/openEuler/老系统均一致 |
| deb（一句话对比） | `sudo dpkg -i ucm-accept_1.5.4_amd64.deb` | 宿主机 `/opt/ucm-accept`（PyInstaller）+ `/usr/bin/ucm-accept` + `/etc/ucm-accept/config.yaml` | 现场禁 Docker 时使用；引擎依赖宿主 glibc（v1.5.0 曾因构建机 glibc 2.42 高于 Ubuntu 24.04 的 2.39 导致全部测试项秒败，1.5.1 起构建钉在 ubuntu-22.04、glibc ≤ 2.35，覆盖 22.04/24.04）。容器路线不受此约束 |

> deb 路线细节不在本文展开；两条路线的 CLI 参数、配置文件格式、报告产物完全一致。

---

## 1. 下载（服务器 wget/curl 直下 + 代理镜像回退 + sha256 校验）

需要下载两个文件（Release 直链，按服务器架构选 amd64/arm64）：

| 文件 | 直链 |
|---|---|
| Docker 镜像导出包 | `https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/ucm-accept-1.5.4-amd64.tar.gz` |
| 离线资源包 | `https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/ucm-assets-1.5.4.tar.gz` |
| 校验文件 | 同目录下 `ucm-assets-1.5.4.tar.gz.sha256` 与 `SHA256SUMS` |

### 1.1 直连下载

```bash
mkdir -p /data/ucm/pkg && cd /data/ucm/pkg

# wget（-c 支持断点续传，大包中断后重跑即可续传）
wget -c https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/ucm-accept-1.5.4-amd64.tar.gz
wget -c https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/ucm-assets-1.5.4.tar.gz
wget https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/SHA256SUMS

# curl 等价写法（-L 跟随跳转；中断后续传用 curl -C - -O <url>）
curl -L -O https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/ucm-accept-1.5.4-amd64.tar.gz
```

若服务器配置了出网代理（`http_proxy`/`https_proxy` 环境变量），wget/curl 会自动走代理；仅当代理只放行白名单域名时用第 1.2 节回退。

### 1.2 代理镜像回退（GitHub 直连不通时）

GitHub 直连超时/被墙时，任选其一：

```bash
# 方式 A：GitHub 加速镜像（ghproxy 类站点，把完整直链拼在镜像前缀后）
# <GH 镜像前缀> 以现场可用为准，常见如 https://ghproxy.net 等
wget "https://<GH镜像前缀>/https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/ucm-assets-1.5.4.tar.gz"

# 方式 B：内网中转——在有外网的机器上下载后传回服务器
# （下载机）下载全部文件；scp 到服务器 /data/ucm/pkg/
scp ucm-accept-1.5.4-amd64.tar.gz ucm-assets-1.5.4.tar.gz SHA256SUMS user@server:/data/ucm/pkg/
```

> 资源包体积约 7–8 GiB。超过 2 GiB 时 Release 会自动分卷（文件名为 `ucm-assets-…tar.gz.part-00`、`part-01`…）——**若现场拿到的是分卷，先合并再校验**：
> ```bash
> cat ucm-assets-1.5.4.tar.gz.part-* > ucm-assets-1.5.4.tar.gz
> ```

### 1.3 sha256 校验

```bash
cd /data/ucm/pkg
grep -E 'ucm-accept-1\.5\.4-amd64\.tar\.gz|ucm-assets-1\.5\.4\.tar\.gz' SHA256SUMS | sha256sum -c -
```

两条都输出 `OK` 即通过。用 `grep` 先过滤再校验是因为 `SHA256SUMS` 覆盖 Release 全部 17+ 个产物（deb/rpm/wheelhouse 等），现场通常只下载其中两三个，直接 `sha256sum -c SHA256SUMS` 会对未下载文件报 `FAILED open or read` 并以退出码 1 结束（实测踩过，属预期，不是文件损坏）。单文件也可对照 `.sha256`：

```bash
sha256sum -c ucm-assets-1.5.4.tar.gz.sha256
```

校验失败 = 下载不完整或损坏，删除重下（大文件建议始终用 `wget -c` 续传而不是重头来）。

---

## 2. 安装与运行模式

### 2.1 导入镜像

```bash
docker load -i /data/ucm/pkg/ucm-accept-1.5.4-amd64.tar.gz
docker images | grep ucm-accept        # 得到镜像名 ucm-accept:1.5.4
docker run --rm ucm-accept:1.5.4 --version   # 输出 ucm-accept 1.5.4
```

### 2.2 准备宿主机目录与权限

容器内以 `ucm` 用户（uid 999）运行，挂载目录需预先授权，否则报告目录不可写：

```bash
mkdir -p /data/ucm/assets /data/ucm/outputs
sudo chown -R 999:999 /data/ucm        # 或 chmod -R a+rwX /data/ucm
```

### 2.3 两种运行模式（entrypoint 行为说明）

容器入口脚本（`packaging/entrypoint.sh`）固定执行：

```sh
exec ucm-accept --config "$UCM_CONFIG" --outputs "$UCM_OUTPUTS" "$@"
```

即**镜像名后面追加的所有参数都原样传给 `ucm-accept`**（默认 `UCM_CONFIG=/etc/ucm-accept/config.yaml`、`UCM_OUTPUTS=/data/outputs`，均已由镜像 ENV 注入）。由此得到两种用法：

**模式 A：交互菜单（加 `-it`，镜像名后不传参数）**

```bash
docker run --rm -it \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  ucm-accept:1.5.4
```

进入主菜单：`[1]–[5]` 跑单项/组合（1=性能 2=多轮 3=SLA 4=精度 5=Agent）、`[A]` 执行所选范围、`[T]` 选择范围、`[C]` 每项测试配置、`[S]` 服务/模型/Tokenizer、`[P]` 资产包导入与校验、`[R]` 最近报告、`[L]` 历史对比、`[E]` 导出 HTML/PDF/打包、`[D]` 环境自检、`[G]` GUI、`[Q]` 退出。

> 实测行为（v1.5.1 起）：stdin 输入耗尽（EOF/管道）时菜单**优雅退出**并提示"stdin 已结束（管道/重定向），交互菜单退出。用 --items 非交互执行或重新打开终端"，退出码 0——不会再像早期版本那样无限挂死。

**模式 B：非交互命令（本文主线，纯 CLI 脚本化）**

```bash
docker run --rm \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  ucm-accept:1.5.4 --doctor --probe          # 任意 CLI 参数追加在镜像名后
```

常用非交互参数速查：

| 参数 | 说明 |
|---|---|
| `--doctor [--probe]` | 现场自检（`--probe` 同时探测服务连通） |
| `--items perf,multiturn,sla,accuracy,agent` | 指定测试项（逗号分隔，可用名称/编号/区间，如 `1,3-5`） |
| `--item perf` | 只跑单项 |
| `--all` | 按配置 `run.items` 范围执行 |
| `--base-url` / `--model` / `--api-key` | 覆盖服务地址 / 模型 / Key（优先级高于环境变量与配置文件） |
| `--config /path/my.yaml` | 使用自定义配置文件 |
| `--save-config /path/my.yaml` | 导出当前生效配置后退出 |
| `--outputs /data/outputs` | 报告输出根目录 |
| `--report /path/x.html` | 本次 HTML 报告另存 |
| `--mock --fast` | 模拟引擎虚跑（链路验证，报告标注"模拟"，不产生真实流量） |
| `--version` | 版本号 |

> 把常用参数写成宿主机脚本（如 `/data/ucm/run.sh`），内含完整 `docker run` 命令，现场只改环境变量即可复跑。

### 2.4 deb 路线（一句话）

`sudo dpkg -i ucm-accept_1.5.4_amd64.deb` 安装到宿主机（`/opt/ucm-accept` + `/usr/bin/ucm-accept`），资源包解压到 `/opt/ucm-accept/assets` 或 `export UCM_ASSETS_DIR=<路径>`，其余 CLI 用法与容器完全相同——但请对照第 0 节的 glibc 差异决定是否使用。

---

## 3. 导入资源包（两种方式）+ sha256 校验

资源包内容：tokenizers（v1.5.3 实测 17 个）、精度数据集缓存、多轮预设、ModelScope 缓存等（约 6–8 GiB、600+ 文件）。

**方式 A（推荐，非交互）：解压后挂载即用**

```bash
mkdir -p /data/ucm/assets && tar -xzf /data/ucm/pkg/ucm-assets-1.5.4.tar.gz -C /data/ucm/assets
# 实测量级：875–892 个文件，约 1–2 分钟解压完成
```

挂载点二选一：

```bash
# A1：挂到镜像约定路径 /opt/ucm-accept/assets（覆盖镜像内置骨架，只读挂载即可）
docker run --rm -v /data/ucm/assets:/opt/ucm-accept/assets:ro … ucm-accept:1.5.4 --doctor

# A2：挂到任意路径并用 UCM_ASSETS_DIR 指定（优先级最高）
docker run --rm -v /data/ucm/assets:/assets:ro -e UCM_ASSETS_DIR=/assets … ucm-accept:1.5.4 --doctor
```

发现优先级：`UCM_ASSETS_DIR` > `app.assets_dir`（配置项）> exe 同级 `assets/` > `/opt/ucm-accept/assets` > 包内置骨架。

**方式 B（交互）：菜单 [P] 导入**（资源包 tar.gz/分卷还在、不想手动解压时）

进入交互菜单 → `[P]` 资产包导入与校验 → `[1]` 输入资源包路径（**必须是容器内可见路径**，即挂载进来的，如 `/data/pkg/ucm-assets-1.5.4.tar.gz`）→ 自动执行"合并分卷 → 解压 → 按 manifest.json 逐文件 SHA256 校验"，进度条实时可见，完成后输出内容摘要（tokenizer/数据集缓存/多轮预设文件数、总大小）并提示 `持久化方式：export UCM_ASSETS_DIR=<解压目录>`。

> 容器注意：`[P]` 导入的解压目录在容器内。要把结果跨 `docker run` 保留，解压目标必须落在挂载卷上（如把 `/data/ucm` 以可写方式挂载后导入到 `/data/ucm/assets`），或下次改用方式 A。`[P]` → `[2]` 可随时刷新状态与复验；`[P]` → `[3]` 在内置 tokenizer 列表中选择（1–16 全量列出、越界拒绝、q 取消，v1.5.1 起实测行为正确）。

**sha256 校验**：下载阶段整包校验见 1.3 节；导入后工具会按包内 `manifest.json` **逐文件复验**（v1.5.3 资源包实测 612 项全部通过），doctor 显示"资产包清单 ✓ N 项 SHA256 校验通过"。任何一项不一致都会列出问题明细——通常意味着包被改动或解压损坏，恢复原始内容后重导。

---

## 4. 检测配置：`--doctor` 输出判读

```bash
docker run --rm \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  ucm-accept:1.5.4 --doctor --probe
```

典型输出（对照判读）：

```text
Python ✓ 3.11.x            │ 配置 ✓ /etc/ucm-accept/config.yaml │ 报告目录 ✓ /data/outputs（可写）
EvalScope ✓ 打包内置 1.15.0 │ GUI 依赖 ✓ │ 资产包 ✓ /opt/ucm-accept/assets
资产包清单 ✓ 612 项 SHA256 校验通过 │ 数据集缓存 ✓ │ 多轮预设 ✓ 4 场景
服务连通 ✓ Qwen2.5-0.5B-Instruct │ AgentX 依赖 ✓ aiperf 已安装 │ PDF 导出 !（未装 weasyprint/chromium）
Tokenizer ✓ /opt/ucm-accept/assets/tokenizers/Qwen2.5-0.5B-Instruct
```

**判读规则**：

| 标记 | 含义 | 处理 |
|---|---|---|
| ✓ | 通过 | — |
| ! 关注 | 不影响主流程的可选依赖/提示 | **以下两类可接受**：① `PDF 导出 !`——容器内未装 weasyprint/chromium，仅影响 PDF 导出，HTML 报告不受影响；② `Tokenizer !`（模板默认路径不存在或未配置时）——显式传 `UCM_TOKENIZER_PATH` 或配置 `perf.tokenizer_path` 后变 ✓ |
| ✗ 失败 | 必须修复 | `服务连通`（第 5 节排查）、`资产包`（第 3 节重导）、`报告目录`（挂载目录权限 chown 999:999） |

其他说明：`AgentX 依赖`（aiperf）在容器镜像内已内置，应为 ✓；deb 路线若显示 `EvalScope 未找到/未内置`，可用 `ucm-accept-offline-tooling-1.5.4-amd64.tar.gz`（Release 附带）补齐或改用容器路线。`--probe` 可选：不带时只查环境不连服务；正式验收前建议带 `--probe`。

---

## 5. 连通性配置（三种方式 + NO_PROXY 自动绕过 + host.docker.internal）

### 5.1 三种配置方式（优先级从高到低）

```bash
# 方式 1：命令行覆盖（优先级最高，临时验证首选）
ucm-accept:1.5.4 --doctor --probe --base-url http://192.168.1.100:8801/v1

# 方式 2：环境变量（离线模板支持 ${UCM_BASE_URL:-默认值} 展开）
docker run --rm -e UCM_BASE_URL=http://192.168.1.100:8801/v1 … ucm-accept:1.5.4 --doctor --probe
#   同族变量：UCM_MODEL（模型名）、UCM_TOKENIZER_PATH（tokenizer 路径）、UCM_OUTPUTS（输出目录）

# 方式 3：配置文件 /etc/ucm-accept/config.yaml（容器内置的是离线模板，其中
#   base_url: ${UCM_BASE_URL:-http://127.0.0.1:8801/v1}）
#   持久化做法：宿主机准备一份编辑好的配置，挂载覆盖容器内文件
docker run --rm -v /data/ucm/config.yaml:/etc/ucm-accept/config.yaml:ro … ucm-accept:1.5.4 --doctor --probe
#   或整体替换：-e UCM_CONFIG=/conf/my.yaml -v /data/ucm/my.yaml:/conf/my.yaml:ro
```

命令行未传时，doctor 会显示当前生效的配置来源（`/etc/ucm-accept/config.yaml` 或显式 `--config` 路径），v1.5.1 起该文件真实生效（1.5.0 曾完全不读取，实测定位后修复）。

### 5.2 被测服务在宿主机上：host.docker.internal

容器内 `127.0.0.1` 指**容器自己**，不是宿主机——被测服务跑在宿主机时必须用宿主机地址：

```bash
docker run --rm -it \
  --add-host=host.docker.internal:host-gateway \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  ucm-accept:1.5.4 --doctor --probe
```

被测服务在其他服务器上则直接用其 IP（容器默认 bridge 网络可出网访问内网地址）。被测服务本身也容器化时，可与验收容器同网络（`--network`）后用容器名/服务名互联。

### 5.3 NO_PROXY 自动绕过（v1.5.4+ 新增）

现场服务器常见的 `HTTP_PROXY` 环境变量会拦截验收请求导致 502/504。v1.5.4 起工具默认 `endpoint.no_proxy: true`：**自动把验收端点主机（及 localhost/127.0.0.1 等）加入 NO_PROXY 绕过系统代理**，数据集在线下载仍正常走代理（仅端点主机被绕过，在线预热不受影响）。实测：Windows 侧注入 `http_proxy=127.0.0.1:7890` 的环境下，工具对 127.0.0.1 端点直连、服务连通检测不受代理影响。

仅当**被测服务本身必须经代理可达**时，在配置中关闭：`endpoint.no_proxy: false`。

### 5.4 模型名对照

`UCM_MODEL` / `endpoint.model` 必须与被测服务实际加载的模型名一致（即 `curl http://<服务>/v1/models` 返回的 id；vLLM 场景即 `--served-model-name` 参数值）。不一致时 perf/精度请求会被服务端以模型不存在拒绝。

---

## 6. 测试配置

### 6.1 显式指定全 5 项（SLA/AgentX 默认不在范围内）

配置默认 `run.items: [perf, multiturn, accuracy]`——**SLA 与 AgentX 默认不选**，`--all` 只会跑默认三项。验收全五项必须显式：

```bash
ucm-accept:1.5.4 --items perf,multiturn,sla,accuracy,agent   # 名称写法
ucm-accept:1.5.4 --items 1,2,3,4,5                            # 编号写法（1=perf 2=multiturn 3=sla 4=accuracy 5=agent）
ucm-accept:1.5.4 --items perf,accuracy                        # 子集；区间写法如 1,3-5
```

执行顺序固定为 perf → multiturn → sla → accuracy → agent，单项失败不中断其余项，结束给出总体结论与逐项原因、耗时。**退出码 0 表示流程执行完毕（结论是否通过要看报告）；引擎级失败（如早期 GLIBC 不兼容）退出码非 0（实测为 3）。**

### 6.2 自定义配置文件：save-config 导出 → 编辑 → 回灌

```bash
# 1) 导出当前生效配置（含环境变量展开后的实际值；API Key 不落盘）
docker run --rm -v /data/ucm:/data -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  ucm-accept:1.5.4 --save-config /data/my.yaml

# 2) 宿主机编辑 /data/ucm/my.yaml（改并发梯度、多轮场景、精度数据集开关、SLA 阈值等）

# 3) 回灌使用
docker run --rm -v /data/ucm:/data ucm-accept:1.5.4 --config /data/my.yaml --items perf,multiturn,sla,accuracy,agent
```

常用编辑点（对应 `ucm_accept/resources/config.yaml` 注释口径）：

| 段 | 字段 | 说明 |
|---|---|---|
| `perf.groups` | `parallel/number/input/output/prefix_ratio` | 多组并发梯度，每组独立执行 EvalScope perf 后聚合为一张性能曲线 |
| `multiturn.scenario` | `share_gpt_zh / share_gpt_en / swe_smith / trie` | 四个预设场景（资源包导入后全部可用） |
| `sla.thresholds` | `avg_ttft_s / avg_tpot_ms / p99_ttft_s / p99_tpot_ms` | 达标阈值，留空档位不参与判定；`sla.auto_tune.lower/upper` 可裁剪调优区间 |
| `accuracy.datasets` | 各项 `enabled: false` | 时间不足时临时剔除某项数据集 |
| `endpoint` | `base_url/model/no_proxy/timeout_s` | 服务地址、模型名、代理绕过开关 |

### 6.3 精度不设 limit（全量口径）

`accuracy` 段**不配置 limit 时每个数据集全量跑、默认 2 轮**（验证 KVCache 落盘一致性，两轮得分应一致，`stability_threshold` 判稳）。需要抽样提速时才在对应数据集条目或 `accuracy` 段单独加 `limit`（如现场演示场景）。正式验收建议保持全量不抽样。

### 6.4 耗时预算（真实引擎实测参考）

| 项 | 实测量级 | 说明 |
|---|---|---|
| perf | 20 秒（单梯度 smoke）～ 17 分 40 秒（2 组 6 梯度 32K/64K） | 随梯度数与请求量线性增长 |
| multiturn | 秒级～ 1 分钟（12 组会话 26 轮） | share_gpt_zh 实测 48.79 秒 |
| accuracy | 18–25 分钟（4 数据集 ×2 轮全量） | 逐数据集失败不阻断其余数据集 |
| agent | 约 17 分 38 秒（AgentX 900 秒档，488 请求 0 错误） | 真实 aiperf 压测 |
| SLA auto_tune | **> 60 分钟**（21 个真实档位 × 每档 3–7 分钟，二分收敛） | 见第 10 节已知限制 |

建议先跑 `--items perf,multiturn`（分钟级）确认链路，再排全量；链路冒烟可用 `--mock --fast`（1 秒级虚跑，不产生真实流量）。

---

## 7. 运行日志

**实时控制台输出**：非交互执行时进度直接打到 stdout——`▶ <阶段>` 开始、`[xx.x%]` 进度行、`✓/!/✗` 单步结果、结束时输出逐项结论与耗时。建议始终 tee 留档：

```bash
docker run --rm -v /data/ucm:/data … ucm-accept:1.5.4 --items perf,multiturn,sla,accuracy,agent \
  2>&1 | tee /data/ucm/console-$(date +%Y%m%d_%H%M%S).log
```

**落盘目录结构**（`-v /data/ucm:/data` 后，宿主机 `/data/ucm/outputs/` 即容器 `/data/outputs/`）：

```text
outputs/
├── runs/<run_id>/                 # run_id = 年月日_时分秒_4位随机，如 20261209_100019_2272
│   ├── run.log                    # 本次执行完整日志（含每条引擎命令与输出）
│   ├── report.html                # 自包含 HTML 报告
│   ├── report.json                # 机器可读报告（逐项指标、明细、命令记录）
│   ├── summary.json               # 汇总/进度（增量落盘，中断的 run 也可读出已完成项）
│   ├── items/<item>.json          # 逐项明细
│   ├── logs/<item>.traceback.txt  # 失败项异常堆栈
│   └── evalscope/…                # EvalScope 原始产物（perf 曲线、aiperf 导出、评分文件等）
├── compare-<时间戳>.html          # 历史对比报告（菜单 [L] 生成）
└── <run_id>-bundle.zip            # 打包导出（菜单 [E]→3 生成）
```

排障时最有用的是 `runs/<run_id>/evalscope/**/evalscope.log`（引擎级报错原文）与 `logs/*.traceback.txt`（工具级堆栈）——实测 GLIBC 阻塞、精度数据格式错误都是在 evalscope.log 中定位到根因的。

---

## 8. 结果查看与导出

| 需求 | 做法 |
|---|---|
| 看报告 | 宿主机直接打开 `/data/ucm/outputs/runs/<run_id>/report.html`——**自包含单文件**（中文样式、内嵌 SVG 图表、无外网依赖、mock 运行会带"模拟"标注），拷回办公机浏览器即可打开 |
| 非交互另存 | 命令行加 `--report /data/ucm/report-final.html`（路径需在挂载卷内） |
| 交互另存 | 菜单 `[E]` → `[1]` HTML 另存（可输路径，有合理默认） |
| 打包归档 | 菜单 `[E]` → `[3]` 打包 zip：固定生成 `outputs/<run_id>-bundle.zip`（报告 + 原始数据，不询问路径）；非交互场景直接在宿主机 `tar czf` 对应 run 目录等价 |
| 历史对比 | 菜单 `[L]` → 选 2–5 份历史（如 `1,2,3`）→ 生成 `outputs/compare-<时间戳>.html`，多轮调优前后对比常用 |
| 回看最近报告 | 菜单 `[R]` |
| PDF | `--pdf` 或菜单 `[E]`→`[2]`——容器内不可用，见第 10 节 |

---

## 9. FAQ（高频问题）

### 9.1 tokenizer 缺失：三个来源与放置位置

**现象**：doctor 显示 `Tokenizer ! 路径不存在` 或 `Tokenizer ! 使用模型 ID`；perf 项无法正确计 token。

**放置位置（统一）**：`<assets>/tokenizers/<模型名>/`，目录名与被测模型同名（如 `<assets>/tokenizers/Qwen2.5-0.5B-Instruct/`）。配置里 `perf.tokenizer_path` 也可以只写模型名，工具会在资产包 `tokenizers/` 下自动补全路径；写完整 hub ID（`Qwen/Qwen2.5-…`）也按名称尝试解析。

**三个来源**：

1. **资源包自带**（首选，零联网）：v1.5.3 资源包实测内置 17 个 tokenizer（含 Qwen2.5-0.5B-Instruct，v1.5.1 起补入默认被测模型）。交互菜单 `[P]`→`[3]` 可从列表按编号选择（v1.5.1 起全量列出、越界拒绝）。
2. **ModelScope 下载**（有网构建机/现场可出网时）：
   ```bash
   pip install modelscope   # 仅下载机需要
   modelscope download --model Qwen/Qwen2.5-0.5B-Instruct \
     --local_dir <assets>/tokenizers/Qwen2.5-0.5B-Instruct
   ```
3. **HuggingFace 下载**（ModelScope 不可达时）：
   ```bash
   pip install -U "huggingface_hub[cli]"   # 仅下载机需要
   huggingface-cli download Qwen/Qwen2.5-0.5B-Instruct \
     --local-dir <assets>/tokenizers/Qwen2.5-0.5B-Instruct
   ```

**应包含的文件清单**：`tokenizer.json`（或 `vocab.json` + `merges.txt` / `spiece.model`）、`tokenizer_config.json`、`config.json`、`special_tokens_map.json`；**新惯例注意**：chat template 常拆分为独立文件 `chat_template.jinja`，务必一并放入（缺失会导致对话模板渲染失败）。

**确认**：重新跑 `--doctor`，`Tokenizer ✓ <解析后路径>` 即生效。资产包内没有被测模型 tokenizer 时，可选语义最接近的同族模型（实测 Qwen2.5-0.5B 用包内 Qwen3-0.6B 亦可完成 token 计量，但优先放准确版本）。

### 9.2 服务连不通：排查顺序表

按顺序执行，每步都有明确的"通过/不通过"判据：

| 步骤 | 命令 | 通过判据 | 不通过的常见原因 |
|---|---|---|---|
| ① 容器内探服务 | `docker run --rm ucm-accept:1.5.4`（进菜单 `[D]`）或直接 `docker exec` 后 `curl -s http://<host>:<port>/v1/models` | 返回模型 id 列表 | 服务未起 / 地址端口错 / 模型服务只绑了 127.0.0.1 而容器从另一网络访问 |
| ② 自检探测 | `--doctor --probe` | `服务连通 ✓ <模型名>` | 见 ③④⑤ |
| ③ 模型名对照 | `curl …/v1/models` 返回的 id 与 `UCM_MODEL` 逐一核对 | 完全一致（含大小写） | vLLM `--served-model-name` 与配置不一致 |
| ④ 代理干扰 | v1.5.4+ 默认 `endpoint.no_proxy: true` 已自动绕过；确认现场没有强制透明代理 | 服务连通 ✓ | 被测服务必须经代理可达时设 `endpoint.no_proxy: false` |
| ⑤ 网络与防火墙 | 宿主机 `curl` 同地址对比；容器内用 `host.docker.internal`（`--add-host=host.docker.internal:host-gateway`）重试 | 宿主机通、容器通 | 防火墙仅放行了宿主回环；服务绑定 127.0.0.1 需改为 0.0.0.0；端口未对容器网络开放 |

补充：`服务连通 ✗ /models 返回 HTTP 502` 在配置了系统代理的老环境中最常见（验收请求被代理拦截），升级到 v1.5.4+ 或按 ④ 处理。

### 9.3 accuracy 的 gpqa_diamond / general_fc 数据格式报错 → v1.5.4 资源包已修复

**历史现象**（按资源包版本演进，实测定位）：

| 资源包版本 | 报错 | 根因 |
|---|---|---|
| 1.5.0–1.5.1 | `Value.__init__() missing 1 required positional argument: 'dtype'` | 数据集仓库自带 legacy `dataset_infos.json`（Value 特征无 dtype）被 datasets ≥ 4.x 解析崩溃 |
| 1.5.2–1.5.3 | `NonMatchingSplitsSizesError`（expected train 0 条 vs recorded 198 条） | 修复只补了 dtype，splits 统计仍是骨架（计数量为 0），与实际样本数核对必崩 |
| **1.5.4** | **无（已修复）** | 资源包组装时递归移除 legacy splits 段 + 补齐 dtype，两层数据缺陷一并解决 |

**处理**：换用 **ucm-assets-1.5.4 资源包**（工具与资源包版本配套）。gsm8k / longbench_v2 在 1.5.1+ 各版本均正常出分。修复后若个别数据集仍失败，看 `runs/<run_id>/evalscope/**/evalscope.log` 中的报错原文；逐数据集失败**不阻断**其余数据集，报告会明确列出"精度测试未完成：<数据集名>"。

### 9.4 EOF / 管道行为：非交互一律用 `--items`

- 交互菜单在 stdin 输入耗尽（EOF、管道、`< /dev/null`、SSH 断开后的重定向）时**优雅退出**：打印"stdin 已结束（管道/重定向），交互菜单退出。用 --items 非交互执行或重新打开终端"，退出码 0（v1.5.1 起实测；早期版本曾在此无限挂死需 kill）。
- 因此**脚本化/无人值守场景不要向交互菜单灌输入**，一律用第 2.3 节模式 B：`ucm-accept --items …` / `--all` / `--doctor`。`--items` 支持名称、编号（1–5）、区间（`1,3-5`）、中文/英文逗号与空格分隔，解析失败会明确报"未知测试项/编号超出范围"。
- 非法菜单输入（如子菜单按错键）会被正确拒绝并重新提示（实测"无效选择，请输入 1-3 或 B"），不会误触发操作。

---

## 10. 已知限制

| 限制 | 说明与绕行 |
|---|---|
| **PDF 导出组件** | 容器内未安装 weasyprint / chromium，`--pdf` 与菜单 `[E]`→`[2]` 导出 PDF 会失败（报错本身清晰并给出替代方案）。HTML 报告自包含不受影响；需要 PDF 时用浏览器打开 report.html 后"打印 → 另存为 PDF" |
| **SLA auto_tune 耗时** | SLA 由 EvalScope 原生 `--sla-auto-tune` 全自动二分（lower 2 → upper 256），实测全程 **> 60 分钟**（21 个真实档位 × 每档 3–7 分钟），是六项中最耗时的一项。规划验收窗口时为 SLA 预留 ≥ 1.5 小时；时间紧张可在自定义配置里收窄 `sla.auto_tune.lower/upper`（如 64–256）或下调 `target.concurrency` |
| **Agent 256k traces 不在资源包内** | agent 项所需的 traces 仓库 `evalscope/cc-traces-weka-062126-256k`（569M）不在离线资源包内：**全新离线现场首次跑 agent 无法取数**。实测联网环境下首次运行会自动下载（约 2.5 分钟）落入 modelscope-cache，**此后缓存命中、可完全离线复跑**。处理：要么在可出网的窗口先跑一次 agent 预热缓存，要么把缓存目录提前放入资产包 `modelscope-cache/` |
| 镜像内 assets 为骨架 | 镜像内置 `/opt/ucm-accept/assets` 仅骨架（多轮预设等），完整 tokenizer/数据集必须按第 3 节挂载或导入资源包，否则 doctor 会提示资产包缺失、精度/多轮受限 |

---

## 附：从零到报告的最小命令序列（复制即用）

```bash
# 0) 下载与校验
mkdir -p /data/ucm/pkg && cd /data/ucm/pkg
wget -c https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/ucm-accept-1.5.4-amd64.tar.gz
wget -c https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/ucm-assets-1.5.4.tar.gz
wget https://github.com/ucm-system/ucm-accept/releases/download/v1.5.4/SHA256SUMS
grep -E 'ucm-accept-1\.5\.4-amd64\.tar\.gz|ucm-assets-1\.5\.4\.tar\.gz' SHA256SUMS | sha256sum -c -

# 1) 装镜像 + 解资源包 + 授权
docker load -i ucm-accept-1.5.4-amd64.tar.gz
mkdir -p /data/ucm/assets /data/ucm/outputs
tar -xzf ucm-assets-1.5.4.tar.gz -C /data/ucm/assets
sudo chown -R 999:999 /data/ucm

# 2) 自检（被测服务按现场地址替换；宿主机服务加 --add-host）
docker run --rm \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  --add-host=host.docker.internal:host-gateway \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  -e UCM_MODEL=Qwen2.5-0.5B-Instruct \
  ucm-accept:1.5.4 --doctor --probe

# 3) 链路冒烟（可选，1 秒级）
docker run --rm -v /data/ucm:/data \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  ucm-accept:1.5.4 --mock --fast --items perf,multiturn

# 4) 全五项真实验收
docker run --rm \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  --add-host=host.docker.internal:host-gateway \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  -e UCM_MODEL=Qwen2.5-0.5B-Instruct \
  ucm-accept:1.5.4 --items perf,multiturn,sla,accuracy,agent \
  --report /data/report-final.html 2>&1 | tee /data/ucm/accept-console.log

# 5) 取结果：/data/ucm/outputs/runs/<run_id>/{report.html,report.json,summary.json} 与 /data/ucm/report-final.html
```
