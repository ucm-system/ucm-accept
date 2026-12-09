# 服务器上纯命令行跑完一次验收（只有 SSH + Docker）

客户机器只给了你一个 SSH 窗口，没有桌面、没有浏览器——这篇就是照这个现场写的：从下载开始，一直到把报告拿回手里，全程在终端里敲。

先把时间说在前面：装环境 + 自检 + 链路冒烟，十分钟以内能完；真跑全五项要两个多小时，其中 SLA 一项就吃掉一小时以上。排期按半天算，别答应客户"五分钟出结果"。

## 先想清楚：为什么走 Docker

| 路线 | 一句话命令 | 装在哪 | 什么时候用 |
|---|---|---|---|
| **Docker（这篇走的）** | `docker load -i ucm-accept-{{VERSION}}-amd64.tar.gz` | 镜像内 `/opt/venv` + `/etc/ucm-accept/config.yaml` | 默认选它：Python、引擎、依赖全在镜像里，**跟宿主机的 glibc 和发行版没关系**，麒麟、openEuler、老系统表现都一样 |
| deb（只作对比） | `sudo dpkg -i ucm-accept_{{VERSION}}_amd64.deb` | 宿主机 `/opt/ucm-accept`（PyInstaller）+ `/usr/bin/ucm-accept` + `/etc/ucm-accept/config.yaml` | 现场禁 Docker 时才用；引擎要吃宿主机的 glibc |

deb 路线那个 glibc 坑是真的踩过：早期版本构建机的 glibc 是 2.42，比 Ubuntu 24.04 的 2.39 高，装上去**所有测试项秒败**。后来构建钉在 ubuntu-22.04、glibc ≤ 2.35，22.04 和 24.04 都能覆盖。容器路线不受这个约束，所以能上 Docker 就上 Docker。

两条路线的 CLI 参数、配置文件格式、报告产物完全一致，换路线不用重学。

## 第一步：把两个包下到服务器上

要下三样东西：镜像包、资源包、校验清单。Release 直链，按服务器架构选 amd64 或 arm64。

| 文件 | 直链 |
|---|---|
| Docker 镜像导出包 | `https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-accept-{{VERSION}}-amd64.tar.gz` |
| 离线资源包 | `https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-assets-{{VERSION}}.tar.gz` |
| 校验文件 | 同一目录下的 `ucm-assets-{{VERSION}}.tar.gz.sha256` 和 `SHA256SUMS` |

### 直连下载

```bash
mkdir -p /data/ucm/pkg && cd /data/ucm/pkg

# wget 的 -c 是断点续传，大包断了重跑同一条命令就接着下
wget -c https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-accept-{{VERSION}}-amd64.tar.gz
wget -c https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-assets-{{VERSION}}.tar.gz
wget https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/SHA256SUMS

# 习惯 curl 的话：-L 跟着跳转走，中断后续传用 curl -C - -O <url>
curl -L -O https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-accept-{{VERSION}}-amd64.tar.gz
```

服务器上配了出网代理（`http_proxy` / `https_proxy` 环境变量）的话，wget 和 curl 会自己走代理，不用你管。只有当代理只放行白名单域名、GitHub 拉不动时，才看下面这招。

### GitHub 连不上怎么办

```bash
# 方式 A：GitHub 加速镜像（ghproxy 类站点，把完整直链拼在镜像前缀后面）
# <GH镜像前缀> 以现场能用的为准，常见如 https://ghproxy.net
wget "https://<GH镜像前缀>/https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-assets-{{VERSION}}.tar.gz"

# 方式 B：内网中转——找一台有外网的机器下好，再传回服务器
scp ucm-accept-{{VERSION}}-amd64.tar.gz ucm-assets-{{VERSION}}.tar.gz SHA256SUMS user@server:/data/ucm/pkg/
```

### 拿到的是分卷？先合并

资源包大概 7–8 GiB。超过 2 GiB 时 Release 会自动分卷，文件名长成 `ucm-assets-…tar.gz.part-00`、`part-01` 这样。**看到分卷先合并，再校验**：

```bash
cat ucm-assets-{{VERSION}}.tar.gz.part-* > ucm-assets-{{VERSION}}.tar.gz
```

### 校验 sha256

```bash
cd /data/ucm/pkg
grep -E "ucm-accept-{{VERSION}}-amd64\.tar\.gz|ucm-assets-{{VERSION}}\.tar\.gz" SHA256SUMS | sha256sum -c -
```

两条都输出 `OK` 才继续往下。

为什么要先 `grep` 过滤一遍？因为 `SHA256SUMS` 覆盖了 Release 的全部 17+ 个产物（deb、rpm、wheelhouse 都在里面），现场通常只下其中两三个。直接 `sha256sum -c SHA256SUMS` 会对着没下载的文件报 `FAILED open or read`，然后以退出码 1 收场——这个报错我们踩过，属于预期行为，**不是文件坏了**。

只有一个文件的话，也可以拿它自己的校验文件对：

```bash
sha256sum -c ucm-assets-{{VERSION}}.tar.gz.sha256
```

真校验失败就是下载不完整或者损坏，删掉重下。大文件建议一直用 `wget -c` 续传，别每次都从头来。

## 第二步：导入镜像，把目录和权限准备好

### docker load

```bash
docker load -i /data/ucm/pkg/ucm-accept-{{VERSION}}-amd64.tar.gz
docker images | grep ucm-accept        # 看清楚镜像名，后面所有命令都用它
docker run --rm ghcr.io/ucm-system/ucm-accept:{{VERSION}} --version   # 打出 ucm-accept {{VERSION}} 就对了
```

第三条能打出版本号，说明镜像和入口脚本都正常。这一步过不去就别往下走了。

### 目录和权限（uid 999）

容器里跑的是 `ucm` 用户，uid 999，不是 root。挂载目录不提前授权，报告目录就写不进去。

```bash
mkdir -p /data/ucm/assets /data/ucm/outputs
sudo chown -R 999:999 /data/ucm        # 或者 chmod -R a+rwX /data/ucm
```

### 容器入口到底做了什么

镜像的入口脚本（`packaging/entrypoint.sh`）就一行，固定执行：

```sh
exec ucm-accept --config "$UCM_CONFIG" --outputs "$UCM_OUTPUTS" "$@"
```

意思是：**镜像名后面跟的所有参数，原样交给 `ucm-accept`**。`UCM_CONFIG` 默认 `/etc/ucm-accept/config.yaml`，`UCM_OUTPUTS` 默认 `/data/outputs`，镜像的 ENV 已经注入了，你不用管。由此就两种用法。

### 模式 A：进交互菜单（加 `-it`，镜像名后面不传参数）

```bash
docker run --rm -it \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}
```

<!--FIG:docker-cli-->

进去就是主菜单：`[1]`–`[5]` 跑单项或组合（1=性能 2=多轮 3=SLA 4=精度 5=Agent）、`[A]` 执行所选范围、`[T]` 选范围、`[C]` 每项测试配置、`[S]` 服务/模型/Tokenizer、`[P]` 资产包导入与校验、`[R]` 最近报告、`[L]` 历史对比、`[E]` 导出 HTML/PDF/打包、`[D]` 环境自检、`[G]` GUI、`[Q]` 退出。

菜单是可以用管道喂的：stdin 耗尽（EOF、管道、`< /dev/null`）时它**优雅退出**，会打印"stdin 已结束（管道/重定向），交互菜单退出。用 --items 非交互执行或重新打开终端"，退出码 0。早期版本会在这里无限挂死，现在不会了。

### 模式 B：非交互命令（这篇的主线，脚本化就靠它）

```bash
docker run --rm \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}} --doctor --probe          # 任意 CLI 参数都追加在镜像名后面
```

常用的非交互参数，基本就这些：

| 参数 | 干什么 |
|---|---|
| `--doctor [--probe]` | 现场自检；加 `--probe` 会顺手探测服务连通 |
| `--items perf,multiturn,sla,accuracy,agent` | 指定测试项，逗号分隔；也接受编号和区间，比如 `1,3-5` |
| `--item perf` | 只跑一项 |
| `--all` | 按配置里的 `run.items` 范围跑 |
| `--base-url` / `--model` / `--api-key` | 覆盖服务地址 / 模型 / Key，优先级高于环境变量和配置文件 |
| `--config /path/my.yaml` | 换一份配置文件 |
| `--save-config /path/my.yaml` | 把当前生效的配置导出来就退出 |
| `--outputs /data/outputs` | 报告输出根目录 |
| `--report /path/x.html` | 本次的 HTML 报告另存一份 |
| `--mock --fast` | 模拟引擎虚跑一遍，验证链路用；报告上会标"模拟"，不产生真实流量 |
| `--version` | 版本号 |

现场要反复跑的话，把完整的 `docker run` 写成宿主机脚本（比如 `/data/ucm/run.sh`），下次只改脚本里的环境变量就能复跑，不用每次重敲一长串。

### 现场禁 Docker 的话（deb 一句话）

`sudo dpkg -i ucm-accept_{{VERSION}}_amd64.deb` 装到宿主机（`/opt/ucm-accept` + `/usr/bin/ucm-accept`），资源包解到 `/opt/ucm-accept/assets` 或者 `export UCM_ASSETS_DIR=<路径>`，其余 CLI 用法跟容器一模一样。但动手前先回头看一眼开头那个 glibc 差异。

## 第三步：把资源包挂进去

资源包里是 tokenizers（实测 17 个）、精度数据集缓存、多轮预设、ModelScope 缓存这些，加起来约 6–8 GiB、600+ 文件。

### 方式 A：解压 + 挂载（推荐，全程非交互）

```bash
mkdir -p /data/ucm/assets && tar -xzf /data/ucm/pkg/ucm-assets-{{VERSION}}.tar.gz -C /data/ucm/assets
```

实测解出来 875–892 个文件，一两分钟完事。

挂载点二选一：

```bash
# A1：挂到镜像约定路径 /opt/ucm-accept/assets（盖掉镜像内置骨架，只读挂载就够）
docker run --rm -v /data/ucm/assets:/opt/ucm-accept/assets:ro … ghcr.io/ucm-system/ucm-accept:{{VERSION}} --doctor

# A2：挂到任意路径，再用 UCM_ASSETS_DIR 指过去（优先级最高）
docker run --rm -v /data/ucm/assets:/assets:ro -e UCM_ASSETS_DIR=/assets … ghcr.io/ucm-system/ucm-accept:{{VERSION}} --doctor
```

工具找资源包的顺序是固定的：`UCM_ASSETS_DIR` > 配置项 `app.assets_dir` > exe 同级 `assets/` > `/opt/ucm-accept/assets` > 包内置骨架。所以你只要保证其中一个指对了地方就行。

### 方式 B：菜单 `[P]` 导入（tar.gz 还在、懒得手动解压时）

进交互菜单 → `[P]` 资产包导入与校验 → `[1]` 输入资源包路径。**这个路径必须是容器里看得见的路径**，也就是挂载进来的，比如 `/data/pkg/ucm-assets-{{VERSION}}.tar.gz`。接下来它自己干三件事：合并分卷 → 解压 → 按 `manifest.json` 逐文件做 SHA256 校验。进度条实时可见，跑完会打印内容摘要（tokenizer、数据集缓存、多轮预设各有多少文件、总大小），并提示 `持久化方式：export UCM_ASSETS_DIR=<解压目录>`。

<!--FIG:docker-import-->

容器里有个坑要提前知道：`[P]` 解压出来的目录是在容器里的。想让它跨 `docker run` 留下来，解压目标就必须落在挂载卷上——比如把 `/data/ucm` 以可写方式挂进来，再导入到 `/data/ucm/assets`；不然下次开新容器就没了，那就老实改用方式 A。

另外两个顺手的功能：`[P]` → `[2]` 随时刷新状态、重新校验；`[P]` → `[3]` 从内置 tokenizer 列表里挑（1–16 全量列出，输越界会被拒绝，`q` 取消）。

### 导入之后还有一次逐文件校验

下载阶段的整包校验是第一步那节的事；导入之后，工具会按包内的 `manifest.json` **逐文件再验一遍**，实测 612 项全部通过，doctor 里会显示"资产包清单 ✓ N 项 SHA256 校验通过"。

任何一项对不上，它会把问题明细列出来。这通常说明包被人动过或者解压坏了，把原始内容恢复回去再导一次。

## 第四步：`--doctor` 自检

跑正式验收之前、以及每次换环境换参数之后，都先自检一遍：

```bash
docker run --rm \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}} --doctor --probe
```

<!--FIG:doctor-->

典型输出长这样，对着看：

```text
Python ✓ 3.11.x            │ 配置 ✓ /etc/ucm-accept/config.yaml │ 报告目录 ✓ /data/outputs（可写）
EvalScope ✓ 打包内置 1.15.0 │ GUI 依赖 ✓ │ 资产包 ✓ /opt/ucm-accept/assets
资产包清单 ✓ 612 项 SHA256 校验通过 │ 数据集缓存 ✓ │ 多轮预设 ✓ 4 场景
服务连通 ✓ Qwen2.5-0.5B-Instruct │ AgentX 依赖 ✓ aiperf 已安装 │ PDF 导出 !（未装 weasyprint/chromium）
Tokenizer ✓ /opt/ucm-accept/assets/tokenizers/Qwen2.5-0.5B-Instruct
```

三种标记怎么读：

| 标记 | 意思 | 怎么办 |
|---|---|---|
| ✓ | 通过 | 不用管 |
| ! 关注 | 可选依赖或提示，不挡主流程 | 有两类可以接受：① `PDF 导出 !`——容器里没装 weasyprint/chromium，只影响导 PDF，HTML 报告不受影响；② `Tokenizer !`——模板默认路径不存在或没配，显式传 `UCM_TOKENIZER_PATH` 或者配 `perf.tokenizer_path` 之后就变 ✓ |
| ✗ 失败 | 必须修 | `服务连通`（见后面连通排查）、`资产包`（重新导一次资源包）、`报告目录`（挂载目录权限，`chown 999:999`） |

还有几点：`AgentX 依赖`（aiperf）是镜像自带的，容器里应该恒为 ✓；deb 路线如果显示 `EvalScope 未找到/未内置`，可以用 Release 附带的 `ucm-accept-offline-tooling-{{VERSION}}-amd64.tar.gz` 补齐，或者干脆换容器路线。`--probe` 是可选的：不带只查环境不连服务，正式验收前建议带上。

## 第五步：把服务地址配对

### 三种配法，谁覆盖谁

```bash
# 方式 1：命令行覆盖（优先级最高，临时验证首选）
docker run --rm … ghcr.io/ucm-system/ucm-accept:{{VERSION}} --doctor --probe --base-url http://192.168.1.100:8801/v1

# 方式 2：环境变量（离线模板支持 ${UCM_BASE_URL:-默认值} 这种展开）
docker run --rm -e UCM_BASE_URL=http://192.168.1.100:8801/v1 … ghcr.io/ucm-system/ucm-accept:{{VERSION}} --doctor --probe
#   同族变量：UCM_MODEL（模型名）、UCM_TOKENIZER_PATH（tokenizer 路径）、UCM_OUTPUTS（输出目录）

# 方式 3：配置文件 /etc/ucm-accept/config.yaml（容器内置的是离线模板，
#   里面写着 base_url: ${UCM_BASE_URL:-http://127.0.0.1:8801/v1}）
#   想持久化：宿主机备一份改好的配置，挂进去盖掉容器里的
docker run --rm -v /data/ucm/config.yaml:/etc/ucm-accept/config.yaml:ro … ghcr.io/ucm-system/ucm-accept:{{VERSION}} --doctor --probe
#   或者整体换掉：-e UCM_CONFIG=/conf/my.yaml -v /data/ucm/my.yaml:/conf/my.yaml:ro
```

命令行没传的时候，doctor 会告诉你当前生效的配置是从哪来的（`/etc/ucm-accept/config.yaml` 还是你显式给的 `--config` 路径）。配置文件现在是真实生效的——早期版本曾经完全不读它，实测定位后已经修掉。

### 服务就跑在宿主机上：host.docker.internal

容器里的 `127.0.0.1` 指的是**容器自己**，不是宿主机。被测服务跑在宿主机上时，地址得换成宿主机视角的：

```bash
docker run --rm -it \
  --add-host=host.docker.internal:host-gateway \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}} --doctor --probe
```

被测服务在别的服务器上，直接写它的 IP 就行，容器默认的 bridge 网络出内网没问题。被测服务自己也容器化了，那就用 `--network` 把两个容器放进同一个网络，然后拿容器名/服务名互联。

### 代理把请求吃了：NO_PROXY 自动绕过

现场服务器常常设了 `HTTP_PROXY`，验收请求被代理拦走就是 502/504。当前版本默认 `endpoint.no_proxy: true`：**工具会自动把验收端点的主机（以及 localhost、127.0.0.1 这些）加进 NO_PROXY 绕过系统代理**，数据集的在线下载照旧走代理，不受影响。实测在 Windows 侧注入 `http_proxy=127.0.0.1:7890` 的环境下，工具对 127.0.0.1 端点还是直连，服务连通检测没被代理干扰。

只有一种情况要关掉它：被测服务**必须**经过代理才可达。那就在配置里写 `endpoint.no_proxy: false`。

### 模型名必须一字不差

`UCM_MODEL` / `endpoint.model` 要跟被测服务实际加载的模型名完全一致——也就是 `curl http://<服务>/v1/models` 返回的那个 id，vLLM 场景就是 `--served-model-name` 的值。对不上，perf 和精度的请求会被服务端以"模型不存在"直接拒掉。

## 第六步：决定跑哪几项

### 默认只有三项，全五项必须显式写

配置里默认是 `run.items: [perf, multiturn, accuracy]`，**SLA 和 AgentX 默认不选**，所以 `--all` 只会跑默认那三项。要验收全五项，得自己点名：

```bash
docker run --rm … ghcr.io/ucm-system/ucm-accept:{{VERSION}} --items perf,multiturn,sla,accuracy,agent   # 名称写法
docker run --rm … ghcr.io/ucm-system/ucm-accept:{{VERSION}} --items 1,2,3,4,5                            # 编号写法（1=perf 2=multiturn 3=sla 4=accuracy 5=agent）
docker run --rm … ghcr.io/ucm-system/ucm-accept:{{VERSION}} --items perf,accuracy                        # 只跑子集；区间写法如 1,3-5
```

执行顺序固定：perf → multiturn → sla → accuracy → agent。单项失败不会打断后面几项，结束时会给出总体结论、逐项原因和各自耗时。

退出码这么读：**0 表示流程执行完了**，结论通没通过要看报告；引擎级的失败（比如当年那个 GLIBC 不兼容）退出码非 0，实测是 3。

### 想改配置：导出 → 改 → 回灌

```bash
# 1) 导出当前生效的配置（环境变量已经展开成实际值；API Key 不落盘）
docker run --rm -v /data/ucm:/data -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}} --save-config /data/my.yaml

# 2) 在宿主机上编辑 /data/ucm/my.yaml（改并发梯度、多轮场景、精度数据集开关、SLA 阈值之类）

# 3) 回灌使用
docker run --rm -v /data/ucm:/data ghcr.io/ucm-system/ucm-accept:{{VERSION}} --config /data/my.yaml --items perf,multiturn,sla,accuracy,agent
```

常改的就这几处：

| 段 | 字段 | 说明 |
|---|---|---|
| `perf.groups` | `parallel/number/input/output/prefix_ratio` | 多组并发梯度，每组各自跑一遍 EvalScope perf，最后聚合成一张性能曲线 |
| `multiturn.scenario` | `share_gpt_zh / share_gpt_en / swe_smith / trie` | 四个预设场景，资源包导进来就全可用 |
| `sla.thresholds` | `avg_ttft_s / avg_tpot_ms / p99_ttft_s / p99_tpot_ms` | 达标阈值，留空的档位不参与判定；`sla.auto_tune.lower/upper` 可以裁剪调优区间 |
| `accuracy.datasets` | 各项 `enabled: false` | 时间不够时临时剔掉某个数据集 |
| `endpoint` | `base_url/model/no_proxy/timeout_s` | 服务地址、模型名、代理绕过开关、超时 |

### 精度默认全量，别手贱加 limit

`accuracy` 段**不配 limit 的时候，每个数据集都是全量跑、默认 2 轮**——两轮是为了验证 KVCache 落盘一致性，得分应该一样，由 `stability_threshold` 判稳。只有想抽样提速（比如现场演示）才在对应数据集条目或 `accuracy` 段单独加 `limit`。正式验收就保持全量不抽样。

### 耗时心里有数

| 项 | 实测量级 | 说明 |
|---|---|---|
| perf | 20 秒（单梯度 smoke）～ 17 分 40 秒（2 组 6 梯度、32K/64K） | 随梯度数和请求量线性涨 |
| multiturn | 秒级 ～ 1 分钟（12 组会话 26 轮） | share_gpt_zh 实测 48.79 秒 |
| accuracy | 18–25 分钟（4 数据集 × 2 轮全量） | 单个数据集失败不阻断其余数据集 |
| agent | 约 17 分 38 秒（AgentX 900 秒档，488 请求 0 错误） | 真实 aiperf 压测 |
| SLA auto_tune | **超过 60 分钟**（21 个真实档位 × 每档 3–7 分钟，二分收敛） | 见最后的已知限制 |

建议的顺序：先 `--items perf,multiturn` 跑一把（分钟级）确认链路通了，再排全量。想更快验证链路就用 `--mock --fast`，一秒级虚跑，不产生真实流量。

## 第七步：开跑，日志在哪

非交互执行时，进度直接打到 stdout：`▶ <阶段>` 表示开始、`[xx.x%]` 是进度行、`✓/!/✗` 是单步结果，结束时会输出逐项结论和耗时。建议一律 tee 一份留档：

```bash
docker run --rm -v /data/ucm:/data … ghcr.io/ucm-system/ucm-accept:{{VERSION}} --items perf,multiturn,sla,accuracy,agent \
  2>&1 | tee /data/ucm/console-$(date +%Y%m%d_%H%M%S).log
```

<!--FIG:docker-run-->

落盘的结构是这样（`-v /data/ucm:/data` 之后，宿主机的 `/data/ucm/outputs/` 就是容器里的 `/data/outputs/`）：

```text
outputs/
├── runs/<run_id>/                 # run_id = 年月日_时分秒_4位随机，如 20261209_100019_2272
│   ├── run.log                    # 本次执行完整日志（含每条引擎命令与输出）
│   ├── report.html                # 自包含 HTML 报告
│   ├── report.json                # 机器可读报告（逐项指标、明细、命令记录）
│   ├── summary.json               # 汇总/进度（增量落盘，中断的 run 也能读出已完成项）
│   ├── items/<item>.json          # 逐项明细
│   ├── logs/<item>.traceback.txt  # 失败项异常堆栈
│   └── evalscope/…                # EvalScope 原始产物（perf 曲线、aiperf 导出、评分文件等）
├── compare-<时间戳>.html          # 历史对比报告（菜单 [L] 生成）
└── <run_id>-bundle.zip            # 打包导出（菜单 [E]→3 生成）
```

排障时最值钱的两个文件：`runs/<run_id>/evalscope/**/evalscope.log` 是引擎级报错的原文，`logs/*.traceback.txt` 是工具自己的堆栈。当年那个 GLIBC 阻塞、还有精度数据格式错误，根因都是在 evalscope.log 里定位到的——所以先看它。

## 第八步：拿报告

| 你想干什么 | 怎么做 |
|---|---|
| 看报告 | 宿主机直接打开 `/data/ucm/outputs/runs/<run_id>/report.html`。它是**自包含单文件**：中文样式、内嵌 SVG 图表、不依赖外网，mock 跑出来的会带"模拟"标注。拷回办公机用浏览器打开就行 |
| 非交互另存 | 命令行加 `--report /data/ucm/report-final.html`，路径必须落在挂载卷里 |
| 交互另存 | 菜单 `[E]` → `[1]` HTML 另存，可以输路径，不输也有合理默认 |
| 打包归档 | 菜单 `[E]` → `[3]` 打包 zip，固定生成 `outputs/<run_id>-bundle.zip`（报告 + 原始数据，不问路径）。非交互场景直接在宿主机对着 run 目录 `tar czf` 是等价的 |
| 历史对比 | 菜单 `[L]` → 选 2–5 份历史（比如 `1,2,3`）→ 生成 `outputs/compare-<时间戳>.html`，调优前后对比常用 |
| 回看最近报告 | 菜单 `[R]` |
| 要 PDF | `--pdf` 或菜单 `[E]`→`[2]`，容器里不可用，见已知限制 |

<!--FIG:docker-report-->

## 现场最容易踩的坑

### tokenizer 找不到

**现象**：doctor 显示 `Tokenizer ! 路径不存在` 或者 `Tokenizer ! 使用模型 ID`，perf 项没法正确计 token。

**放哪**（三种来源统一）：`<assets>/tokenizers/<模型名>/`，目录名跟被测模型同名，比如 `<assets>/tokenizers/Qwen2.5-0.5B-Instruct/`。配置里的 `perf.tokenizer_path` 也可以只写模型名，工具会在资产包的 `tokenizers/` 下自动补全路径；写完整 hub ID（`Qwen/Qwen2.5-…`）也会按名称去解析。

**三个来源**：

**来源一：资源包自带**（首选，零联网）。资源包实测内置 17 个 tokenizer，含 Qwen2.5-0.5B-Instruct。交互菜单 `[P]`→`[3]` 可以按编号从列表里选。

**来源二：ModelScope 下载**（构建机有网、或者现场能出网时）：

```bash
pip install modelscope   # 只有下载机需要
modelscope download --model Qwen/Qwen2.5-0.5B-Instruct \
  --local_dir <assets>/tokenizers/Qwen2.5-0.5B-Instruct
```

**来源三：HuggingFace 下载**（ModelScope 够不着时）：

```bash
pip install -U "huggingface_hub[cli]"   # 只有下载机需要
huggingface-cli download Qwen/Qwen2.5-0.5B-Instruct \
  --local-dir <assets>/tokenizers/Qwen2.5-0.5B-Instruct
```

**目录里该有的文件**：`tokenizer.json`（或者 `vocab.json` + `merges.txt` / `spiece.model`）、`tokenizer_config.json`、`config.json`、`special_tokens_map.json`。**新惯例要注意**：chat template 现在常拆成独立文件 `chat_template.jinja`，一定一起放进去，缺了对话模板渲染会失败。

**确认生效**：重跑一次 `--doctor`，看到 `Tokenizer ✓ <解析后路径>` 就对了。资产包里实在没有被测模型的 tokenizer，可以先拿语义最接近的同族模型顶一下——实测 Qwen2.5-0.5B 用包内的 Qwen3-0.6B 也能完成 token 计量，但能放准确版本还是放准确的。

### 服务连不通（按这个顺序查）

| 步骤 | 做什么 | 通过的样子 | 不通过常见原因 |
|---|---|---|---|
| ① 容器内探服务 | `docker run --rm … ghcr.io/ucm-system/ucm-accept:{{VERSION}}` 进菜单 `[D]`，或者 `docker exec` 进去 `curl -s http://<host>:<port>/v1/models` | 返回模型 id 列表 | 服务没起 / 地址端口写错 / 服务只绑了 127.0.0.1 而容器从另一个网络访问 |
| ② 自检探测 | `--doctor --probe` | `服务连通 ✓ <模型名>` | 见 ③④⑤ |
| ③ 模型名对照 | 拿 `curl …/v1/models` 返回的 id 跟 `UCM_MODEL` 逐字比 | 完全一致，大小写也算 | vLLM 的 `--served-model-name` 跟配置对不上 |
| ④ 代理干扰 | 当前版本默认 `endpoint.no_proxy: true` 已经自动绕过；确认现场没有强制透明代理 | 服务连通 ✓ | 被测服务必须走代理才可达时，设 `endpoint.no_proxy: false` |
| ⑤ 网络与防火墙 | 宿主机 `curl` 同地址做对比；容器里换 `host.docker.internal`（配 `--add-host=host.docker.internal:host-gateway`）再试 | 宿主机通、容器也通 | 防火墙只放了宿主回环；服务绑 127.0.0.1 要改成 0.0.0.0；端口没对容器网络开放 |

补一句：`服务连通 ✗ /models 返回 HTTP 502` 在配了系统代理的老环境里最常见，就是验收请求被代理拦了。升到当前版本，或者按 ④ 处理。

### 精度数据集报格式错（gpqa_diamond / general_fc）

老资源包踩过两代坑，实测定位得很清楚：

| 资源包 | 报错长什么样 | 根因 |
|---|---|---|
| 两代之前的老包 | `Value.__init__() missing 1 required positional argument: 'dtype'` | 数据集仓库自带 legacy `dataset_infos.json`（Value 特征没有 dtype），被 datasets ≥ 4.x 解析就崩 |
| 上一代包 | `NonMatchingSplitsSizesError`（expected train 0 条 vs recorded 198 条） | 当时只补了 dtype，splits 统计还是骨架（计数为 0），跟实际样本数核对必崩 |
| 当前 {{VERSION}} 资源包 | 无（已修复） | 组装时递归移除 legacy splits 段 + 补齐 dtype，两层数据缺陷一起解决 |

**处理**：换用 **{{VERSION}} 资源包**（工具和资源包版本要配套）。gsm8k 和 longbench_v2 在这些版本里都正常出分。换了之后如果还有个别数据集失败，去 `runs/<run_id>/evalscope/**/evalscope.log` 看报错原文；单个数据集失败**不会阻断**其余数据集，报告里会明确写"精度测试未完成：<数据集名>"。

### 管道、无人值守：别往菜单里喂输入

交互菜单在 stdin 耗尽（EOF、管道、`< /dev/null`、SSH 断开后的重定向）时会**优雅退出**，打印"stdin 已结束（管道/重定向），交互菜单退出。用 --items 非交互执行或重新打开终端"，退出码 0。早期版本会在这里无限挂死，只能 kill。

所以脚本化、无人值守的场景一律别喂菜单，用模式 B：`--items …` / `--all` / `--doctor`。`--items` 支持名称、编号（1–5）、区间（`1,3-5`），中英文逗号和空格都认；解析失败会明确报"未知测试项/编号超出范围"。

菜单里按错键也不会误触发——它会拒绝并重新提示（实测是"无效选择，请输入 1-3 或 B"）。

## 已知限制（提前跟客户说清楚）

| 限制 | 说明和绕行 |
|---|---|
| **PDF 导出组件** | 容器里没装 weasyprint / chromium，`--pdf` 和菜单 `[E]`→`[2]` 导 PDF 会失败（报错本身写得很清楚，也给了替代方案）。HTML 报告自包含，不受影响；真要 PDF，就用浏览器打开 report.html 后"打印 → 另存为 PDF" |
| **SLA auto_tune 很慢** | SLA 是 EvalScope 原生 `--sla-auto-tune` 全自动二分（lower 2 → upper 256），实测全程**超过 60 分钟**（21 个真实档位 × 每档 3–7 分钟），是几项里最耗时的。排验收窗口时给 SLA 留 ≥ 1.5 小时；时间紧就在自定义配置里收窄 `sla.auto_tune.lower/upper`（比如 64–256）或者下调 `target.concurrency` |
| **Agent 256k traces 不在资源包里** | agent 项要的 traces 仓库 `evalscope/cc-traces-weka-062126-256k`（569M）不在离线资源包内：**全新离线现场第一次跑 agent 取不到数**。实测联网环境下首次运行会自动下载（约 2.5 分钟）落进 modelscope-cache，**之后缓存命中就能完全离线复跑**。所以要么在能出网的窗口先跑一次 agent 把缓存预热好，要么把缓存目录提前塞进资产包的 `modelscope-cache/` |
| 镜像里的 assets 只是骨架 | 镜像内置的 `/opt/ucm-accept/assets` 只有骨架（多轮预设之类），完整的 tokenizer 和数据集必须按前面说的挂载或导入资源包。否则 doctor 会提示资产包缺失，精度和多轮都受限 |

## 附：复制即用的最小命令序列

```bash
# 0) 下载与校验
mkdir -p /data/ucm/pkg && cd /data/ucm/pkg
wget -c https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-accept-{{VERSION}}-amd64.tar.gz
wget -c https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-assets-{{VERSION}}.tar.gz
wget https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/SHA256SUMS
grep -E "ucm-accept-{{VERSION}}-amd64\.tar\.gz|ucm-assets-{{VERSION}}\.tar\.gz" SHA256SUMS | sha256sum -c -

# 1) 装镜像 + 解资源包 + 授权
docker load -i ucm-accept-{{VERSION}}-amd64.tar.gz
mkdir -p /data/ucm/assets /data/ucm/outputs
tar -xzf ucm-assets-{{VERSION}}.tar.gz -C /data/ucm/assets
sudo chown -R 999:999 /data/ucm

# 2) 自检（被测服务地址按现场替换；服务在宿主机上就加 --add-host）
docker run --rm \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  --add-host=host.docker.internal:host-gateway \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  -e UCM_MODEL=Qwen2.5-0.5B-Instruct \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}} --doctor --probe

# 3) 链路冒烟（可选，1 秒级）
docker run --rm -v /data/ucm:/data \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}} --mock --fast --items perf,multiturn

# 4) 全五项真实验收
docker run --rm \
  -v /data/ucm/assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm:/data \
  --add-host=host.docker.internal:host-gateway \
  -e UCM_BASE_URL=http://host.docker.internal:8801/v1 \
  -e UCM_MODEL=Qwen2.5-0.5B-Instruct \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}} --items perf,multiturn,sla,accuracy,agent \
  --report /data/report-final.html 2>&1 | tee /data/ucm/accept-console.log

# 5) 取结果：/data/ucm/outputs/runs/<run_id>/{report.html,report.json,summary.json} 与 /data/ucm/report-final.html
```
