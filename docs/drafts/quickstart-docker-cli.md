# 服务器 Docker 纯 CLI 验收

## 总览

在只有 SSH 的服务器上，用 Docker 从下载镜像包开始，跑完一次 ucm-accept 验收并拿到报告。

> **先看这里（最短路径）**：下载并校验 → `docker load` 导入镜像 → 解压资源包（推荐同时只读挂载推理模型目录 `-v /data/models/<模型目录名>:/models/<模型目录名>:ro -e UCM_TOKENIZER_PATH=/models/<模型目录名>`）→ `--doctor --probe` 自检 → `--items perf,multiturn,sla,accuracy,agent` 执行验收 → 从 `/data/ucm/outputs/runs/<任务号>/` 取 `report.html`。
>
> 下面「最小命令序列」可整段复制执行；每一步的细节、参数与排查见后续章节和 FAQ。

| 项 | 内容 |
|---|---|
| 交付物 | `/data/ucm/outputs/runs/{run_id}/report.html`、`report.json`、`summary.json`，以及按需导出的 `outputs/{run_id}-bundle.zip` |
| 前置条件 | 可 SSH 登录的 Linux 服务器，已装 Docker；被测服务地址与模型名；服务器能访问 GitHub，或有可用的中转手段 |
| 内存要求 | **完整五项（尤其高并发压测与 AgentX 256K）建议可用内存 ≥12GB（推荐 16GB）**。AgentX 256K 实测峰值约 12.4GB，7GB 内存会 OOM。内存不足时不要跑高并发（并发 ≥32）与 AgentX，只跑低并发 perf / 多轮 / 精度小样本，或设置 `agent.force_smoke: true` 跑 smoke |
| 预计耗时 | 装环境 + 自检 + 链路冒烟：10 分钟以内。全五项真实验收：2 小时以上，其中 SLA 一项超过 60 分钟。排期按半天计 |

步骤一览：

| 步骤 | 做什么 |
|---|---|
| 第一步 | 下载镜像包、资源包、校验清单，校验 sha256 |
| 第二步 | `docker load` 导入镜像，创建挂载目录并授权 uid 999 |
| 第三步 | 解压或菜单导入资源包，挂进容器 |
| 第四步 | 跑 `--doctor --probe` 自检 |
| 第五步 | 配置服务地址、模型名、代理绕过 |
| 第六步 | 选定测试项，导出并回灌配置 |
| 第七步 | 执行验收，tee 留存控制台日志 |
| 第八步 | 导出 HTML 报告，打包归档，历史对比 |

路线选择：

| 路线 | 一句话命令 | 装在哪 | 什么时候用 |
|---|---|---|---|
| Docker（本指南） | `docker load -i ucm-accept-{{VERSION}}-amd64.tar.gz` | 镜像内 `/opt/venv` + `/etc/ucm-accept/config.yaml` | 默认选它：Python、引擎、依赖全在镜像里，与宿主机的 glibc 和发行版无关，麒麟、openEuler、老系统表现一致 |
| deb（仅对比） | `sudo dpkg -i ucm-accept_{{VERSION}}_amd64.deb` | 宿主机 `/opt/ucm-accept`（PyInstaller）+ `/usr/bin/ucm-accept` + `/etc/ucm-accept/config.yaml` | 现场禁 Docker 时才用；引擎依赖宿主机的 glibc |

deb 路线受 glibc 约束：早期版本的构建机 glibc 为 2.42，高于 Ubuntu 24.04 的 2.39，安装后所有测试项立即失败。现构建钉在 ubuntu-22.04、glibc ≤ 2.35，覆盖 22.04 与 24.04。容器路线不受此约束，现场能上 Docker 就用 Docker。

两条路线的 CLI 参数、配置文件格式、报告产物一致，换路线不用重学。

### 最小命令序列

```bash
# 0) 下载与校验
mkdir -p /data/ucm/pkg && cd /data/ucm/pkg
wget -c https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-accept-{{VERSION}}-amd64.tar.gz
wget -c https://github.com/ucm-system/ucm-accept/releases/download/v{{ASSETS_VERSION}}/ucm-assets-{{ASSETS_VERSION}}.tar.xz
wget https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/SHA256SUMS
grep -E "ucm-accept-{{VERSION}}-amd64\.tar\.gz|ucm-assets-{{ASSETS_VERSION}}\.tar\.xz" SHA256SUMS | sha256sum -c -

# 1) 装镜像 + 解资源包 + 授权
docker load -i ucm-accept-{{VERSION}}-amd64.tar.gz
mkdir -p /data/ucm/assets /data/ucm/outputs
tar -xJf ucm-assets-{{ASSETS_VERSION}}.tar.xz -C /data/ucm/assets
sudo chown -R 999:999 /data/ucm

# 2) 自检（被测服务地址按现场替换；服务在宿主机上就加 --add-host）
#    推荐加上这两行，把推理服务的模型目录只读挂进来当 tokenizer：
#    -v /data/models/<模型目录名>:/models/<模型目录名>:ro \
#    -e UCM_TOKENIZER_PATH=/models/<模型目录名> \
docker run --rm \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  --add-host=host.docker.internal:host-gateway \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  -e UCM_MODEL=Qwen2.5-0.5B-Instruct \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --doctor --probe

# 3) 链路冒烟（可选，1 秒级）
docker run --rm -v /data/ucm:/data \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --mock --fast --items perf,multiturn

# 4) 全五项真实验收（把 <模型目录名> 换成推理服务实际模型目录）
docker run --rm \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  -v /data/models/<模型目录名>:/models/<模型目录名>:ro \
  --add-host=host.docker.internal:host-gateway \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  -e UCM_MODEL=Qwen2.5-0.5B-Instruct \
  -e UCM_TOKENIZER_PATH=/models/<模型目录名> \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --items perf,multiturn,sla,accuracy,agent \
  --report /data/report-final.html 2>&1 | tee /data/ucm/accept-console.log

# 5) 常用进阶命令（按需选用）
#    - 快速冒烟（2 分钟验证链路）：加 --smoke
#    - 打包完整归档 zip：加 --bundle /data/outputs/bundle.zip
#    - 补跑失败项并合并：--items accuracy --rerun-from <旧任务号>
#    - 非交互对比两份报告：--compare <任务号A>,<任务号B> --report /data/compare.html
#    - PD 分离多节点缓存命中率：--metrics-endpoints 10.0.0.1:8000,10.0.0.2:8000
# 6) 取结果：/data/ucm/outputs/runs/{run_id}/{report.html,report.json,summary.json} 与 /data/ucm/report-final.html
```

## 第一步：把镜像包和资源包下到服务器

下载镜像导出包、离线资源包和校验清单。Release 直链按服务器架构选 amd64 或 arm64。

| 文件 | 直链 |
|---|---|
| Docker 镜像导出包 | `https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-accept-{{VERSION}}-amd64.tar.gz` |
| 离线资源包 | `https://github.com/ucm-system/ucm-accept/releases/download/v{{ASSETS_VERSION}}/ucm-assets-{{ASSETS_VERSION}}.tar.xz` |
| 校验文件 | 同一目录下的 `ucm-assets-{{ASSETS_VERSION}}.tar.xz.sha256` 和 `SHA256SUMS` |

### 直连下载

```bash
mkdir -p /data/ucm/pkg && cd /data/ucm/pkg

# wget 的 -c 是断点续传，大包断了重跑同一条命令就接着下
wget -c https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-accept-{{VERSION}}-amd64.tar.gz
wget -c https://github.com/ucm-system/ucm-accept/releases/download/v{{ASSETS_VERSION}}/ucm-assets-{{ASSETS_VERSION}}.tar.xz
wget https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/SHA256SUMS

# curl：-L 跟着跳转走，中断后续传用 curl -C - -O {url}
curl -L -O https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-accept-{{VERSION}}-amd64.tar.gz
```

服务器配了出网代理（`http_proxy` / `https_proxy` 环境变量）时，wget 和 curl 自动走代理。代理只放行白名单域名、GitHub 拉不动时，用下面的方式。

### GitHub 连不上

```bash
# 方式 A：GitHub 加速镜像（ghproxy 类站点，把完整直链拼在镜像前缀后面）
# {GH镜像前缀} 以现场能用的为准，常见如 https://ghproxy.net
wget "https://{GH镜像前缀}/https://github.com/ucm-system/ucm-accept/releases/download/v{{ASSETS_VERSION}}/ucm-assets-{{ASSETS_VERSION}}.tar.xz"

# 方式 B：内网中转，找一台有外网的机器下好，再传回服务器
scp ucm-accept-{{VERSION}}-amd64.tar.gz ucm-assets-{{ASSETS_VERSION}}.tar.xz SHA256SUMS user@server:/data/ucm/pkg/
```

### 分卷先合并

资源包采用 xz 压缩（`tar.xz`），下载约 1 GiB，解压后约 7–8 GiB。资源包若超过 2 GiB，Release 会自动分卷，文件名形如 `ucm-assets-{{ASSETS_VERSION}}.tar.xz.part-00`、`part-01`。先合并，再校验。

```bash
cat ucm-assets-{{ASSETS_VERSION}}.tar.xz.part-* > ucm-assets-{{ASSETS_VERSION}}.tar.xz
```

### 校验 sha256

```bash
cd /data/ucm/pkg
grep -E "ucm-accept-{{VERSION}}-amd64\.tar\.gz|ucm-assets-{{ASSETS_VERSION}}\.tar\.xz" SHA256SUMS | sha256sum -c -
```

两条都输出 `OK` 才继续。

`SHA256SUMS` 覆盖 Release 的全部 17 个以上产物，含 deb、rpm、wheelhouse，现场通常只下其中两三个。直接 `sha256sum -c SHA256SUMS` 会对着没下载的文件报 `FAILED open or read`，以退出码 1 结束。这是预期行为，不代表文件损坏。

只有一个文件时，用它自己的校验文件：

```bash
sha256sum -c ucm-assets-{{ASSETS_VERSION}}.tar.xz.sha256
```

校验失败即下载不完整或损坏，删除重下。大文件用 `wget -c` 续传。

## 第二步：导入镜像并授权目录

导入镜像包，确认镜像名和入口脚本可用。

```bash
docker load -i /data/ucm/pkg/ucm-accept-{{VERSION}}-amd64.tar.gz
docker images | grep ucm-accept        # 看清楚镜像名，后面所有命令都用它
docker run --rm ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --version   # 打出 ucm-accept {{VERSION}} 就对了
```

第三条打出版本号，说明镜像和入口脚本正常。这一步过不去不要往下走。

### 目录和权限（uid 999）

容器里跑的是 `ucm` 用户，uid 999，不是 root。挂载目录不提前授权，报告目录写不进去。

```bash
mkdir -p /data/ucm/assets /data/ucm/outputs
sudo chown -R 999:999 /data/ucm        # 或者 chmod -R a+rwX /data/ucm
```

### 容器入口做了什么

镜像的入口脚本 `packaging/entrypoint.sh` 只有一行，固定执行：

```sh
exec ucm-accept --config "$UCM_CONFIG" --outputs "$UCM_OUTPUTS" "$@"
```

镜像名后面跟的所有参数原样交给 `ucm-accept`。`UCM_CONFIG` 默认 `/etc/ucm-accept/config.yaml`，`UCM_OUTPUTS` 默认 `/data/outputs`，镜像 ENV 已注入。由此有两种用法。

### 模式 A：交互菜单

加 `-it`，镜像名后面不传参数。

```bash
docker run --rm -it \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64
```

<!--FIG:docker-cli-->

进去是主菜单：`[1]`–`[5]` 跑单项或组合（1=性能 2=多轮 3=SLA 4=精度 5=Agent）、`[A]` 执行所选范围、`[T]` 选范围、`[C]` 每项测试配置、`[S]` 服务/模型/Tokenizer、`[P]` 资产包导入与校验、`[R]` 最近报告、`[L]` 历史对比、`[E]` 导出 HTML/PDF/打包、`[D]` 环境自检、`[G]` GUI、`[Q]` 退出。

stdin 耗尽（EOF、管道、`< /dev/null`）时菜单退出并返回退出码 0，退出文案见 FAQ。

### 模式 B：非交互命令

本指南主线，脚本化靠它。任意 CLI 参数追加在镜像名后面。

```bash
docker run --rm \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --doctor --probe
```

常用非交互参数：

| 参数 | 作用 |
|---|---|
| `--doctor [--probe]` | 现场自检；加 `--probe` 同时探测服务连通 |
| `--items perf,multiturn,sla,accuracy,agent` | 指定测试项，逗号分隔；也接受编号和区间，如 `1,3-5` |
| `--item perf` | 只跑一项 |
| `--all` | 按配置里的 `run.items` 范围跑 |
| `--base-url` / `--model` / `--api-key` | 覆盖服务地址 / 模型 / Key，优先级高于环境变量和配置文件 |
| `--config /path/my.yaml` | 换一份配置文件 |
| `--save-config /path/my.yaml` | 导出当前生效的配置后退出 |
| `--outputs /data/outputs` | 报告输出根目录 |
| `--report /path/x.html` | 本次的 HTML 报告另存一份 |
| `--mock --fast` | 模拟引擎虚跑一遍，验证链路；报告标“模拟”，不产生真实流量 |
| `--version` | 版本号 |

现场要反复跑时，把完整的 `docker run` 写成宿主机脚本（如 `/data/ucm/run.sh`），下次只改脚本里的环境变量即可复跑。

## 第三步：把资源包挂进容器

资源包为 xz 压缩（下载约 0.6–1 GiB，1.6.0 实测 641 MiB），解压后约 6–8 GiB，含 tokenizers（17 个）、精度数据集缓存、多轮预设、ModelScope 缓存，共 600 个以上文件。

### 方式 A：解压加挂载

全程非交互。

```bash
mkdir -p /data/ucm/assets && tar -xJf /data/ucm/pkg/ucm-assets-{{ASSETS_VERSION}}.tar.xz -C /data/ucm/assets
```

解出 600 多个文件，耗时 1–2 分钟（视磁盘而定）。

挂载点二选一：

```bash
# A1：挂到镜像约定路径 /opt/ucm-accept/assets（盖掉镜像内置骨架，只读挂载就够）
docker run --rm -v /data/ucm/assets:/opt/ucm-accept/assets:ro … ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --doctor

# A2：挂到任意路径，再用 UCM_ASSETS_DIR 指过去（优先级最高）
docker run --rm -v /data/ucm/assets:/assets:ro -e UCM_ASSETS_DIR=/assets … ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --doctor
```

工具找资源包的顺序固定：`UCM_ASSETS_DIR` > 配置项 `app.assets_dir` > exe 同级 `assets/` > `/opt/ucm-accept/assets` > 包内置骨架。保证其中一个指对位置即可。

### 方式 B：菜单 `[P]` 导入

tar.xz 还在、不想手动解压时用。进交互菜单 → `[P]` 资产包导入与校验 → `[1]` 输入资源包路径。这个路径必须是容器里可见的路径，即挂载进来的路径，如 `/data/pkg/ucm-assets-{{ASSETS_VERSION}}.tar.xz`。随后工具依次做三件事：合并分卷 → 解压 → 按 `manifest.json` 逐文件做 SHA256 校验。进度条实时可见，跑完打印内容摘要（tokenizer、数据集缓存、多轮预设各有多少文件、总大小），并提示 `持久化方式：export UCM_ASSETS_DIR={解压目录}`。

<!--FIG:docker-import-->

`[P]` 解压出来的目录在容器里。要跨 `docker run` 保留，解压目标必须落在挂载卷上，例如把 `/data/ucm` 以可写方式挂进来，再导入到 `/data/ucm/assets`。否则新容器里没有该目录，改用方式 A。

另有两个功能：`[P]` → `[2]` 刷新状态并重新校验；`[P]` → `[3]` 从内置 tokenizer 列表里挑，1–17 全量列出，输入越界会被拒绝，`q` 取消。

### 推荐：直接挂载推理服务使用的模型目录作为 tokenizer

推理服务（vLLM / SGLang）加载的模型目录里通常自带与线上完全一致的 tokenizer 和对话模板。**服务器部署验收时推荐直接把这个模型目录只读挂进容器，用 `UCM_TOKENIZER_PATH` 指过去**，token 计数口径最准确，也不依赖资源包是否覆盖该模型：

```bash
# 找推理服务使用的模型目录（vLLM --model / SGLang --model-path）
ps -ef | grep -E "vllm|sglang" | grep -E -- "--model|--model-path"
# 容器化推理服务则查宿主机挂载路径
docker inspect <推理服务容器名>
# 在输出 JSON 的 Mounts 段里看 Source（宿主机路径）与 Destination（容器内路径）

# 启动验收容器时加两行
docker run --rm \
  -v /data/models/Qwen2.5-0.5B-Instruct:/models/Qwen2.5-0.5B-Instruct:ro \
  -e UCM_TOKENIZER_PATH=/models/Qwen2.5-0.5B-Instruct \
  ... ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --items perf,multiturn,sla,accuracy,agent
```

- 模型目录缺 `chat_template`（DeepSeek-V4 等 checkpoint 本身不带）时，工具会在运行目录自动生成同族官方模板的覆盖副本，**不修改只读模型目录**；
- Kimi-K3 / K3.1-Pro / K2.7-Code 模型目录自带 `tokenization_kimi.py`、`tiktoken.model` 等辅助文件，直接挂载即可；
- 模型目录不可挂载时再用资源包内置 tokenizer 兜底（`ls /data/ucm/assets/tokenizers/` 选目录，设 `UCM_TOKENIZER_PATH=/opt/ucm-accept/assets/tokenizers/<目录名>`）。

### 导入后的逐文件校验

下载阶段的整包校验在第一步。导入之后，工具按包内的 `manifest.json` 逐文件再验一遍，全部通过后 doctor 显示“资产包清单 ✓ N 项 SHA256 校验通过”。

任何一项对不上，工具会列出问题明细。这说明包被改动过或解压损坏，恢复原始内容后重新导入。

## 第四步：跑 `--doctor` 自检

跑正式验收前，以及每次换环境换参数后，先自检一遍。

```bash
docker run --rm \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --doctor --probe
```

<!--FIG:doctor-->

典型输出（prettytable 对齐表格，节选）：

```text
| EvalScope  | ✓ 通过 | 1.15.0（打包内置）                     |
| 资产包     | ✓ 通过 | /opt/ucm-accept/assets                 |
| 资产包清单 | ✓ 通过 | N 项资产 SHA256 校验通过               |
| 数据集缓存 | ✓ 通过 | EVALSCOPE_CACHE=...                    |
| Tokenizer  | ✓ 通过 | /models/<模型目录名>（推荐挂载模型目录）|
| 多轮预设   | ✓ 通过 | 4 个场景数据可用                       |
| AgentX 依赖| ✓ 通过 | aiperf 已安装                          |
| PDF 导出   | ! 关注 | 未安装 weasyprint / chromium           |
```

三种标记的读法：

| 标记 | 意思 | 处理 |
|---|---|---|
| ✓ | 通过 | 无需处理 |
| ! 关注 | 可选依赖或提示，不挡主流程 | 两类可接受：`PDF 导出 !`，容器里没装 weasyprint/chromium，只影响导 PDF，HTML 报告不受影响；`Tokenizer !`，模板默认路径不存在或未配置，显式传 `UCM_TOKENIZER_PATH` 或配 `perf.tokenizer_path` 后变为 ✓ |
| ✗ 失败 | 必须修 | `服务连通` 见 FAQ 的连通排查；`资产包` 重新导一次资源包；`报告目录` 检查挂载目录权限，`chown 999:999` |

`AgentX 依赖`（aiperf）由镜像自带，容器里恒为 ✓。deb 路线若显示 `EvalScope 未找到/未内置`，用 Release 附带的 `ucm-accept-offline-tooling-{{VERSION}}-amd64.tar.gz` 补齐，或改用容器路线。`--probe` 可选：不带只查环境不连服务，正式验收前带上。

## 第五步：配置服务地址

三种配法，覆盖顺序为命令行 > 环境变量 > 配置文件。

```bash
# 方式 1：命令行覆盖（优先级最高，临时验证首选）
docker run --rm … ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --doctor --probe --base-url http://192.168.1.100:8801/v1

# 方式 2：环境变量（离线模板支持 ${UCM_BASE_URL:-默认值} 这种展开）
docker run --rm -e UCM_BASE_URL=http://192.168.1.100:8801/v1 … ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --doctor --probe
#   同族变量：UCM_MODEL（模型名）、UCM_TOKENIZER_PATH（tokenizer 路径）、UCM_OUTPUTS（输出目录）

# 方式 3：配置文件 /etc/ucm-accept/config.yaml（容器内置的是离线模板，
#   里面写着 base_url: ${UCM_BASE_URL:-http://127.0.0.1:8801/v1}）
#   持久化：宿主机备一份改好的配置，挂进去盖掉容器里的
docker run --rm -v /data/ucm/config.yaml:/etc/ucm-accept/config.yaml:ro … ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --doctor --probe
#   或者整体换掉：-e UCM_CONFIG=/conf/my.yaml -v /data/ucm/my.yaml:/conf/my.yaml:ro
```

命令行没传时，doctor 会显示当前生效的配置来源（`/etc/ucm-accept/config.yaml` 或显式给的 `--config` 路径）。配置文件真实生效；早期版本完全不读配置文件，该问题已修复。

### 服务在宿主机上

容器里的 `127.0.0.1` 指容器自己，不是宿主机。被测服务跑在宿主机上时，地址换成宿主机视角的：

```bash
docker run --rm -it \
  --add-host=host.docker.internal:host-gateway \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --doctor --probe
```

被测服务在别的服务器上，直接写它的 IP，容器默认的 bridge 网络出内网没问题。被测服务自身也容器化时，用 `--network` 把两个容器放进同一网络，再用容器名/服务名互联。

### 代理绕过

现场服务器常设 `HTTP_PROXY`，验收请求被代理拦走表现为 502/504。当前版本默认 `endpoint.no_proxy: true`：工具自动把验收端点的主机（以及 localhost、127.0.0.1）加进 NO_PROXY 绕过系统代理，数据集的在线下载照旧走代理。在 Windows 侧注入 `http_proxy=127.0.0.1:7890` 的环境下，工具对 127.0.0.1 端点保持直连，服务连通检测不受代理干扰。

只有被测服务必须经过代理才可达时，在配置里写 `endpoint.no_proxy: false`。

### 模型名

`UCM_MODEL` / `endpoint.model` 要与被测服务实际加载的模型名完全一致，即 `curl http://{服务}/v1/models` 返回的那个 id，vLLM 场景是 `--served-model-name` 的值。对不上时，perf 和精度的请求会被服务端以“模型不存在”拒绝。

## 第六步：选定测试项并确认配置

配置默认 `run.items: [perf, multiturn, accuracy]`，SLA 和 AgentX 默认不选，`--all` 只跑默认三项。验收全五项要显式点名：

```bash
docker run --rm … ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --items perf,multiturn,sla,accuracy,agent   # 名称写法
docker run --rm … ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --items 1,2,3,4,5                            # 编号写法（1=perf 2=multiturn 3=sla 4=accuracy 5=agent）
docker run --rm … ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --items perf,accuracy                        # 只跑子集；区间写法如 1,3-5
```

执行顺序固定：perf → multiturn → sla → accuracy → agent。单项失败不打断后面几项，结束时给出总体结论、逐项原因和各自耗时。

### 导出、修改、回灌

```bash
# 1) 导出当前生效的配置（环境变量已展开成实际值；API Key 不落盘）
docker run --rm -v /data/ucm:/data -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --save-config /data/my.yaml

# 2) 在宿主机上编辑 /data/ucm/my.yaml（改并发梯度、多轮场景、精度数据集开关、SLA 阈值之类）

# 3) 回灌使用
docker run --rm -v /data/ucm:/data ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --config /data/my.yaml --items perf,multiturn,sla,accuracy,agent
```

常改字段：

| 段 | 字段 | 说明 |
|---|---|---|
| `perf.groups` | `parallel/number/input/output/prefix_ratio` | 多组并发梯度，每组各自跑一遍 EvalScope perf，最后聚合成一张性能曲线 |
| `multiturn.scenario` | `share_gpt_zh / share_gpt_en / swe_smith / trie` | 四个预设场景，资源包导入后全部可用 |
| `sla.thresholds` | `avg_ttft_s / avg_tpot_ms / p99_ttft_s / p99_tpot_ms` | 达标阈值，留空的档位不参与判定；`sla.auto_tune.lower/upper` 可裁剪调优区间 |
| `accuracy.datasets` | 各项 `enabled: false` | 时间不够时临时剔掉某个数据集 |
| `endpoint` | `base_url/model/no_proxy/timeout_s` | 服务地址、模型名、代理绕过开关、超时 |

### 精度默认全量

`accuracy` 段不配 limit 时，每个数据集全量跑、默认 2 轮。两轮用于验证 KVCache 落盘一致性，得分应一致，由 `stability_threshold` 判稳。只在抽样提速（如现场演示）时，在对应数据集条目或 `accuracy` 段单独加 `limit`。正式验收保持全量。

### 各项耗时

| 项 | 量级 | 说明 |
|---|---|---|
| perf | 20 秒（单梯度 smoke）至 17 分 40 秒（2 组 6 梯度、32K/64K） | 随梯度数和请求量线性涨 |
| multiturn | 秒级至 1 分钟（12 组会话 26 轮） | share_gpt_zh 为 48.79 秒 |
| accuracy | 18–25 分钟（4 数据集 × 2 轮全量） | 单个数据集失败不阻断其余数据集 |
| agent | 约 17 分 38 秒（AgentX 900 秒档，488 请求 0 错误） | 真实 aiperf 压测 |
| SLA auto_tune | 超过 60 分钟（21 个真实档位 × 每档 3–7 分钟，二分收敛） | 见 FAQ |

推荐顺序：先 `--items perf,multiturn` 跑一把（分钟级）确认链路通，再排全量。只验证链路时用 `--mock --fast`，一秒级虚跑，不产生真实流量。

## 第七步：执行验收并留存日志

非交互执行时进度直接打到 stdout：`▶ {阶段}` 表示开始、`[xx.x%]` 是进度行（长压测期间会按 EvalScope 心跳日志持续刷新百分比，不再长时间停在同一数值）、`✓/!/✗` 是单步结果，结束输出逐项结论和耗时。用 tee 留一份档：

```bash
docker run --rm -v /data/ucm:/data … ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --items perf,multiturn,sla,accuracy,agent \
  2>&1 | tee /data/ucm/console-$(date +%Y%m%d_%H%M%S).log
```

<!--FIG:docker-run-->

落盘结构（`-v /data/ucm:/data` 之后，宿主机的 `/data/ucm/outputs/` 就是容器里的 `/data/outputs/`）：

```text
outputs/
├── runs/{run_id}/                 # run_id = 年月日_时分秒_4位随机，如 20261209_100019_2272
│   ├── run.log                    # 本次执行完整日志（含每条引擎命令与输出）
│   ├── report.html                # 自包含 HTML 报告
│   ├── report.json                # 机器可读报告（逐项指标、明细、命令记录）
│   ├── summary.json               # 汇总/进度（增量落盘，中断的 run 也能读出已完成项）
│   ├── items/{item}.json          # 逐项明细
│   ├── logs/{item}.traceback.txt  # 失败项异常堆栈
│   └── evalscope/…                # EvalScope 原始产物（perf 曲线、aiperf 导出、评分文件等）
├── compare-{时间戳}.html          # 历史对比报告（菜单 [L] 生成）
└── {run_id}-bundle.zip            # 打包导出（菜单 [E]→3 生成）
```

排障先看两个文件：`runs/{run_id}/evalscope/**/evalscope.log` 是引擎级报错原文，`logs/*.traceback.txt` 是工具自己的堆栈。GLIBC 阻塞和精度数据格式错误这类问题的根因都在 `evalscope.log` 里定位。

## 第八步：导出报告

按需要选导出方式。

| 目标 | 做法 |
|---|---|
| 看报告 | 宿主机直接打开 `/data/ucm/outputs/runs/{run_id}/report.html`。自包含单文件：中文样式、内嵌 SVG 图表、不依赖外网，mock 跑出的报告带“模拟”标注。拷回办公机用浏览器打开 |
| 非交互另存 | 容器命令加 `--report /data/report-final.html`（容器内路径，对应宿主机 `/data/ucm/report-final.html`） |
| 交互另存 | 菜单 `[E]` → `[1]` HTML 另存，可输路径，不输有默认路径 |
| 打包归档 | 菜单 `[E]` → `[3]` 打包 zip，固定生成 `outputs/{run_id}-bundle.zip`（报告 + 原始数据，不问路径）。非交互场景在宿主机对 run 目录 `tar czf` 等价 |
| 历史对比 | 菜单 `[L]` → 选 2–5 份历史（如 `1,2,3`）→ 生成 `outputs/compare-{时间戳}.html`，用于调优前后对比 |
| 回看最近报告 | 菜单 `[R]` |
| 要 PDF | `--pdf` 或菜单 `[E]`→`[2]`，容器里不可用，见 FAQ |

<!--FIG:docker-report-->

## 结果

日志位置：

| 文件 | 内容 |
|---|---|
| `outputs/runs/{run_id}/run.log` | 本次执行完整日志，含每条引擎命令与输出 |
| `outputs/runs/{run_id}/evalscope/**/evalscope.log` | 引擎级报错原文，排障先看 |
| `outputs/runs/{run_id}/logs/{item}.traceback.txt` | 失败项的工具堆栈 |
| `/data/ucm/accept-console.log` | 宿主机侧 tee 下来的控制台输出 |

报告位置：`/data/ucm/outputs/runs/{run_id}/` 下的 `report.html`（自包含单文件）、`report.json`（逐项指标、明细、命令记录）、`summary.json`（汇总与进度，增量落盘，中断的 run 也能读出已完成项）、`items/{item}.json`（逐项明细）。用 `--report` 另存的一份落在指定路径。

导出方式：`--report {路径}`、`[E]`→`[1]` HTML 另存、`[E]`→`[3]` 打包 zip、`[L]` 历史对比、宿主机对 run 目录 `tar czf`。

退出码含义：

| 退出码 | 含义 |
|---|---|
| 0 | 流程执行完毕，结论是否通过看报告 |
| 非 0 | 引擎级失败，退出码为 3，例如 GLIBC 不兼容 |

## FAQ

### Q1：`sha256sum -c SHA256SUMS` 报 `FAILED open or read`，退出码 1

原因：`SHA256SUMS` 覆盖 Release 的全部 17 个以上产物，现场只下了其中两三个，没下载的文件被判为读取失败。这是预期行为，不是文件损坏。

处理：用 `grep` 过滤出已下载的文件再校验：

```bash
grep -E "ucm-accept-{{VERSION}}-amd64\.tar\.gz|ucm-assets-{{ASSETS_VERSION}}\.tar\.xz" SHA256SUMS | sha256sum -c -
```

### Q2：doctor 显示 `Tokenizer ! 路径不存在` 或 `Tokenizer ! 使用模型 ID`，perf 项无法正确计 token

原因：资产包 `tokenizers/` 下没有与被测模型同名的目录，或 `perf.tokenizer_path` 未配置。

处理（首选，最准确）：直接挂载推理服务使用的模型目录，见第三步「推荐：直接挂载推理服务使用的模型目录作为 tokenizer」：`-v /data/models/<模型目录名>:/models/<模型目录名>:ro -e UCM_TOKENIZER_PATH=/models/<模型目录名>`。

备选：把 tokenizer 放到 `{assets}/tokenizers/{模型名}/`，目录名与被测模型同名，如 `{assets}/tokenizers/Qwen2.5-0.5B-Instruct/`。`perf.tokenizer_path` 只写模型名时，工具会在资产包的 `tokenizers/` 下自动补全路径；写完整 hub ID（`Qwen/Qwen2.5-…`）也会按名称解析。

来源一，资源包自带，零联网。资源包内置 17 个 tokenizer，含 Qwen2.5-0.5B-Instruct。交互菜单 `[P]`→`[3]` 可按编号从列表里选。

来源二，ModelScope 下载，构建机有网或现场能出网时：

```bash
pip install modelscope   # 只有下载机需要
modelscope download --model Qwen/Qwen2.5-0.5B-Instruct \
  --local_dir {assets}/tokenizers/Qwen2.5-0.5B-Instruct
```

来源三，HuggingFace 下载，ModelScope 够不着时：

```bash
pip install -U "huggingface_hub[cli]"   # 只有下载机需要
huggingface-cli download Qwen/Qwen2.5-0.5B-Instruct \
  --local-dir {assets}/tokenizers/Qwen2.5-0.5B-Instruct
```

目录里应包含 `tokenizer.json`（或 `vocab.json` + `merges.txt` / `spiece.model`）、`tokenizer_config.json`、`config.json`、`special_tokens_map.json`。chat template 现在常拆成独立文件 `chat_template.jinja`，建议一并放入；即使缺失，工具运行时也会自动补充同族官方模板（DeepSeek / GLM / Qwen / Kimi / MiniMax），不会因 apply_chat_template 失败。Kimi-K3 / K3.1-Pro / K2.7-Code 使用自定义 TikTokenTokenizer，还需一并拷贝 `tokenization_kimi.py`、`tiktoken.model`（K3 系加 `encoding_k3.py`，K2.7-Code 加 `tool_declaration_ts.py`）。

重跑 `--doctor`，看到 `Tokenizer ✓ {解析后路径}` 即生效。资产包里没有被测模型的 tokenizer 时，可用语义最接近的同族模型顶替：Qwen2.5-0.5B 用包内的 Qwen3-0.6B 也能完成 token 计量。条件允许时放准确版本。

### Q3：服务连不通

按顺序排查：

| 步骤 | 做什么 | 通过的样子 | 不通过的常见原因 |
|---|---|---|---|
| ① 容器内探服务 | `docker run --rm … ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64` 进菜单 `[D]`，或 `docker exec` 进去执行 `curl -s http://{host}:{port}/v1/models` | 返回模型 id 列表 | 服务没起 / 地址端口写错 / 服务只绑了 127.0.0.1 而容器从另一个网络访问 |
| ② 自检探测 | `--doctor --probe` | `服务连通 ✓ {模型名}` | 见 ③④⑤ |
| ③ 模型名对照 | 拿 `curl …/v1/models` 返回的 id 与 `UCM_MODEL` 逐字比对 | 完全一致，大小写也算 | vLLM 的 `--served-model-name` 与配置对不上 |
| ④ 代理干扰 | 默认 `endpoint.no_proxy: true` 已自动绕过；确认现场没有强制透明代理 | 服务连通 ✓ | 被测服务必须走代理才可达时，设 `endpoint.no_proxy: false` |
| ⑤ 网络与防火墙 | 宿主机 `curl` 同地址做对比；容器里换 `host.docker.internal`（配 `--add-host=host.docker.internal:host-gateway`）再试 | 宿主机通、容器也通 | 防火墙只放了宿主回环；服务绑 127.0.0.1 要改成 0.0.0.0；端口没对容器网络开放 |

`服务连通 ✗ /models 返回 HTTP 502` 在配了系统代理的老环境里最常见，原因是验收请求被代理拦走。升到当前版本，或按 ④ 处理。

### Q4：精度数据集报格式错（gpqa_diamond / general_fc）

原因：历史资源包的数据缺陷，工具与资源包版本不配套。

| 资源包 | 报错 | 根因 |
|---|---|---|
| 两代之前的老包 | `Value.__init__() missing 1 required positional argument: 'dtype'` | 数据集仓库自带 legacy `dataset_infos.json`（Value 特征没有 dtype），被 datasets ≥ 4.x 解析即崩 |
| 上一代包 | `NonMatchingSplitsSizesError`（expected train 0 条 vs recorded 198 条） | 只补了 dtype，splits 统计仍是骨架（计数为 0），与实际样本数核对必崩 |
| 当前 {{VERSION}} 资源包 | 无（已修复） | 组装时递归移除 legacy splits 段并补齐 dtype，两层数据缺陷一并解决 |

处理：换用 {{VERSION}} 资源包，工具和资源包版本配套。gsm8k 和 longbench_v2 在这些版本里正常出分。换了之后仍有个别数据集失败时，看 `runs/{run_id}/evalscope/**/evalscope.log` 的报错原文。单个数据集失败不会阻断其余数据集，报告里会写“精度测试未完成：{数据集名}”。

### Q5：脚本化或无人值守时菜单直接退出

原因：交互菜单在 stdin 耗尽（EOF、管道、`< /dev/null`、SSH 断开后的重定向）时退出，打印“stdin 已结束（管道/重定向），交互菜单退出。用 --items 非交互执行或重新打开终端”，退出码 0。早期版本在此处无限挂死，只能 kill。

处理：脚本化、无人值守场景不要向菜单传入输入，用模式 B：`--items …` / `--all` / `--doctor`。`--items` 支持名称、编号（1–5）、区间（`1,3-5`），中英文逗号和空格都认；解析失败会报“未知测试项/编号超出范围”。

菜单里按错键不会误触发，工具会拒绝并重新提示：“无效选择，请输入 1-3 或 B”。

### Q6：导 PDF 失败

原因：容器里没装 weasyprint / chromium，`--pdf` 和菜单 `[E]`→`[2]` 导 PDF 会失败，报错本身写明了原因和替代方案。HTML 报告自包含，不受影响。

处理：用浏览器打开 `report.html`，用打印功能另存为 PDF。

### Q7：SLA 一项跑超过 60 分钟

原因：SLA 是 EvalScope 原生 `--sla-auto-tune` 全自动二分（lower 2 → upper 256），共 21 个真实档位，每档 3–7 分钟，是五项里最耗时的。

处理：排验收窗口时给 SLA 留 1.5 小时以上。时间紧就在自定义配置里收窄 `sla.auto_tune.lower/upper`（如 64–256），或下调 `target.concurrency`。

### Q8：全新离线现场第一次跑 agent 取不到数

原因：agent 项需要的 traces 仓库 `evalscope/cc-traces-weka-062126-256k`（569M）不在离线资源包内。联网环境下首次运行会自动下载，约 2.5 分钟，落进 modelscope-cache，之后缓存命中即可完全离线复跑。

处理：在能出网的窗口先跑一次 agent 预热缓存，或把缓存目录提前放进资产包的 `modelscope-cache/`。

### Q9：doctor 提示资产包缺失，精度和多轮受限

原因：镜像内置的 `/opt/ucm-accept/assets` 只有骨架（多轮预设之类），完整的 tokenizer 和数据集必须挂载或导入资源包。

处理：按第三步解压并挂载资源包，或用菜单 `[P]` 导入。

### Q10：现场禁 Docker，只能装 deb

原因：deb 路线的引擎依赖宿主机 glibc。早期版本构建机 glibc 为 2.42，高于 Ubuntu 24.04 的 2.39，安装后所有测试项立即失败；现构建钉在 ubuntu-22.04、glibc ≤ 2.35。

处理：`sudo dpkg -i ucm-accept_{{VERSION}}_amd64.deb` 装到宿主机（`/opt/ucm-accept` + `/usr/bin/ucm-accept`），资源包解到 `/opt/ucm-accept/assets`，或 `export UCM_ASSETS_DIR={路径}`。其余 CLI 用法与容器一致。装之前核对宿主机的 glibc 版本。deb 路线若显示 `EvalScope 未找到/未内置`，用 `ucm-accept-offline-tooling-{{VERSION}}-amd64.tar.gz` 补齐。

---

## 附录：CLI 排障助手与容器内置 `pi` / `pi-web` 工具箱

### 1. 内置 CLI 排障助手（Python Harness）

- **交互菜单入口**：`ucm-accept` 菜单中按 **`[H]`** 进入 AI 排障助手；
- **命令行直达**：

```bash
# 交互式流式排障（支持 /doctor 一键巡检、/image <路径> 传图、/export 导出记录）
docker run --rm -it \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  --add-host=host.docker.internal:host-gateway \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 \
  --assistant --base-url http://host.docker.internal:8801/v1 --model <模型名>

# 单次提问并退出（可选 --allow-bash 允许执行受控 Shell 诊断命令，默认关闭）
docker run --rm \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  --add-host=host.docker.internal:host-gateway \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 \
  --ask "请检查网络连通性、/data/outputs 权限和挂载状态" \
  --base-url http://host.docker.internal:8801/v1 --model <模型名>
```

### 2. 容器内置 `pi` / `pi-web` 与常用诊断工具

CI 镜像默认内置 `pi`、`pi-web`、UCM 排障 Skill，以及网络/存储/中间件排障工具（`curl`、`wget`、`ping`、`dig`、`traceroute`、`nc`、`socat`、`nmap`、`tcpdump`、`ssh`/`sshpass`、`redis-cli`、`psql`、`sqlite3`、`htop`、`strace`、`jq`、`tmux` 等）：

```bash
# 直接以容器入口启动终端 Agent pi（自动读取 UCM_BASE_URL / UCM_MODEL 生成配置）
docker run --rm -it --network host \
  -v /data/ucm:/data \
  -e UCM_BASE_URL=http://127.0.0.1:8801/v1 \
  -e UCM_MODEL=<模型名> \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 pi

# 或单独启动 pi-web 浏览器工作台（端口 8081）
docker run --rm -it -p 8081:8081 \
  -v /data/ucm:/data \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  -e UCM_MODEL=<模型名> \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 pi-web --host 0.0.0.0 --port 8081
```
