# 服务器跑 Docker + 浏览器远程验收：现场操作指南

这份给"机器在机房、你在工位"这种现场用：服务器上起一个 Docker 容器把 GUI 跑起来，你在自己电脑的浏览器里把整个验收点完。服务器不用装桌面，也不用在服务器上开浏览器。

准备阶段就是下载和解压两个大文件（资源包解压后约 7.2GB），起容器是一条命令的事。真正跑验收要多久看你勾了几项——SLA 那一项我们实测跑了 71 分钟，排期千万别按文档里写的 8 分钟算。

整套东西的连接关系是这样的：

```text
工作台（浏览器） ──HTTP──▶ 服务器（Docker 宿主机）
                            ├─ ucm-accept GUI 容器（8080 端口）
                            │    ├─ /opt/ucm-accept/assets  ← 挂载离线资源包（解压后的目录）
                            │    └─ /data/outputs           ← 挂载报告输出目录
                            └─ 被测推理服务（vLLM/SGLang，OpenAI 兼容 /v1）
```

## 开始之前先备齐

| 要准备的东西 | 要求 |
|---|---|
| 服务器 | Linux x86_64，Docker Engine 20.10+（想在容器里用 `host.docker.internal` 就必须 20.10+，见第六步） |
| 磁盘 | 至少留 12GB：镜像 tar 约 900MB、导入后的镜像约 876MB、资源包 tar 约 2GB、解压后约 7.2GB、agent 项还会往资源包里写约 600MB 派生缓存（实测），再加上报告输出 |
| 网络 | 服务器能连到被测推理服务；能访问 GitHub Release（直连不稳就挂 ghfast.top 代理镜像） |
| 工作台 | 任意浏览器，能访问服务器的 8080 端口 |

> 权限这条得先说（实测）：容器里跑的不是 root，是 uid=999 的 ucm 用户。Linux 上你挂进去的两个目录必须让 999 能读写，否则容器一启动就抛 PermissionError。用 Docker Desktop（Windows/macOS）时 bind mount 没这个坑。

## 第一步：把交付物下到服务器

### 1.1 Release 页上要下三个文件

打开 <https://github.com/ucm-system/ucm-accept/releases>，进 {{VERSION}} 那个 Release，下载：

| 文件 | 干什么用 |
|---|---|
| `ucm-accept-{{VERSION}}-amd64.tar.gz` | Docker 离线镜像（`docker save` 的产物，用 `docker load` 导进服务器） |
| `ucm-assets-{{VERSION}}.tar.gz` | 离线资源包：tokenizer、精度数据集缓存、多轮预设、SHA256 清单 |
| `SHA256SUMS` | 全部交付物的 SHA256 清单 |

文件名以 Release 页上实际显示的为准，别照抄我这里的。

### 1.2 在服务器上下载

能直连 GitHub 就这么下：

```bash
wget https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-accept-{{VERSION}}-amd64.tar.gz
wget https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-assets-{{VERSION}}.tar.gz
wget https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/SHA256SUMS
```

直连老是断，就在原 URL 前面加 `https://ghfast.top/` 这个前缀，其余一个字都不用改：

```bash
wget https://ghfast.top/https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-accept-{{VERSION}}-amd64.tar.gz
wget https://ghfast.top/https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-assets-{{VERSION}}.tar.gz
wget https://ghfast.top/https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/SHA256SUMS

# 习惯 curl 的话，等价写法
curl -L -O https://ghfast.top/https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-assets-{{VERSION}}.tar.gz
```

> ghfast.top 是第三方公共加速代理，只帮你把下载提速。文件对不对一律看 SHA256——走代理下的文件也一样得过 1.3 的校验才能用。

### 1.3 校验 SHA256

两个交付物一起校验，从 `SHA256SUMS` 里挑出对应行再喂给 `sha256sum`：

```bash
grep -E 'ucm-accept-{{VERSION}}-amd64\.tar\.gz|ucm-assets-{{VERSION}}\.tar\.gz' SHA256SUMS | sha256sum -c -
```

或者自己算一遍，再跟清单里那一行对：

```bash
sha256sum ucm-accept-{{VERSION}}-amd64.tar.gz ucm-assets-{{VERSION}}.tar.gz
```

看到两行 `OK` 才往下走。只要有一行 `FAILED` 就先停手——多半是下载截断了，处理办法见 Q3。

## 第二步：把镜像导进 Docker

### 2.1 docker load

```bash
docker load -i ucm-accept-{{VERSION}}-amd64.tar.gz
# => Loaded image: ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64

docker images
# 确认有 ghcr.io/ucm-system/ucm-accept  {{VERSION}}-amd64  约 876MB
```

镜像名是 `ghcr.io/ucm-system/ucm-accept:{{VERSION}}`，但 `docker load` 之后的 tag 会带完整的 registry 前缀，尾部还有 `-amd64` 后缀（实测）。后面 `docker run` 就照 `docker images` 里实际显示的那一串写，别凭记忆写短名。

### 2.2 顺手确认一下版本

```bash
docker run --rm ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --version
# => ucm-accept {{VERSION}}
```

注意这里直接传 flags，镜像名后面不要再写一遍 `ucm-accept`，为什么这么讲究见 Q7。

## 第三步：起 GUI 容器

### 3.1 建目录、解压、给权限

```bash
sudo mkdir -p /data/ucm-assets /data/ucm-outputs

# tar 包的顶层就是 assets 根（manifest.json / tokenizers/ / datasets/ ...），直接解进挂载目录，别多套一层
sudo tar -xzf ucm-assets-{{VERSION}}.tar.gz -C /data/ucm-assets

# 容器里是 uid 999，Linux 上这一步不能省
sudo chown -R 999:999 /data/ucm-assets /data/ucm-outputs
```

解完先看一眼目录对不对：

```bash
ls /data/ucm-assets
# 应该看到 manifest.json  tokenizers/  datasets/  evalscope-cache/  modelscope-cache/

ls /data/ucm-assets/tokenizers/
# 这一条的输出记一下，下一步要用
```

### 3.2 tokenizer 路径：这里最容易翻车

镜像内置配置默认把 tokenizer 指向 `/opt/ucm-accept/assets/tokenizers/Qwen2.5-0.5B-Instruct`，而资源包里放的是另外一组模型的 tokenizer 目录——我们盲测的那个包里是 16 个，不含这个默认模型。

不处理的话你会看到：doctor 的 Tokenizer 那一行是 `! 关注：路径不存在`，而且 perf、agent 两项的 token 计数全都不对（实测必现）。

怎么办：起容器时用 `-e UCM_TOKENIZER_PATH=...` 指到包内真实存在的一个目录，就是上一条 `ls` 输出里的某一个。资源包里实在没有你要的模型 tokenizer，就按 Q1 的三个来源补一个。

### 3.3 docker run 起容器

把下面这条里的尖括号换成你的实际值：

```bash
docker run -d --name ucm-accept-gui \
  -p 8080:8080 \
  -v /data/ucm-assets:/opt/ucm-accept/assets \
  -v /data/ucm-outputs:/data/outputs \
  -e UCM_BASE_URL=http://<被测服务IP>:<端口>/v1 \
  -e UCM_MODEL=<模型名> \
  -e UCM_TOKENIZER_PATH=/opt/ucm-accept/assets/tokenizers/<包内实际tokenizer目录名> \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 \
  --gui --host 0.0.0.0 --port 8080
```

每个参数在干什么：

| 参数 | 说明 |
|---|---|
| `-d --name ucm-accept-gui` | 后台跑，起了名字后面 `docker logs` / `docker exec` 都好找 |
| `-p 8080:8080` | 把容器的 8080 映射到服务器 8080，你的浏览器就是连这个口 |
| `-v /data/ucm-assets:/opt/ucm-accept/assets` | **挂载即导入**资源包（见第四步）。**千万别加 `:ro`**，原因见 Q1 |
| `-v /data/ucm-outputs:/data/outputs` | 报告输出目录（镜像固定写 `/data/outputs`） |
| `-e UCM_BASE_URL` | 被测服务地址，**必须以 `/v1` 结尾**；容器视角怎么写见第六步 |
| `-e UCM_MODEL` | 被测模型名，填 `UCM_BASE_URL` 后面加 `/models` 能查到的那个实际名称 |
| `-e UCM_TOKENIZER_PATH` | **必填（实测）**：指向包内真实存在的 tokenizer 目录 |
| `--gui --host 0.0.0.0 --port 8080` | 起浏览器 GUI。`--host` 默认是 `127.0.0.1`，远程浏览器连不上，必须显式写 `0.0.0.0`；`--port` 默认是随机端口，也必须显式指定 |

还有几个常用的可选项，按需加到上面那条命令里：

```bash
  --add-host=host.docker.internal:host-gateway \   # 被测服务就在宿主机上、又想用 host.docker.internal 时，Linux 必须加（见第六步）
  --restart unless-stopped \                        # 服务器重启后自己拉起来
  -e UCM_ASSETS_DIR=/opt/ucm-accept/assets-alt     # 资源包挂到别的路径时用它指过去（默认路径不用）
```

起完确认一下：

```bash
docker logs -f ucm-accept-gui
# 看到 GUI 监听 0.0.0.0:8080 就是成功了，Ctrl+C 退出跟随，容器不受影响

docker ps
# ucm-accept-gui 是 Up，端口写着 0.0.0.0:8080->8080/tcp
```

> 服务器是 Windows（Docker Desktop）的话：`-v` 用 `C:/...` 这种写法；在 Git Bash 里敲命令，前面加 `MSYS_NO_PATHCONV=1`，不然路径会被改写（实测）。

### 3.4 从你的工作台浏览器打开

浏览器里敲：

```text
http://<服务器IP>:8080
```

看到「UCM 推理加速验收工具」首页就算通了。服务地址和模型名已经由 `UCM_BASE_URL` / `UCM_MODEL` 填好了，你不用再敲一遍。

<!--FIG:home-->

页首点一下「检测连通」，状态行变绿就说明地址、模型名都对得上。

<!--FIG:probe-->

变红或者转圈不出来，别慌，按第六步和 Q2 排查。

> 浏览器打不开页面，多半是防火墙没放行。服务器上放行 8080/tcp：firewalld 是 `firewall-cmd --add-port=8080/tcp --permanent && firewall-cmd --reload`；云主机还要在控制台加安全组规则。分不清是容器的问题还是防火墙的问题，就先在服务器本机 `curl -I http://127.0.0.1:8080`——本机能通、外面不通，就是防火墙。

## 第四步：资源包不用导入，挂载上去就生效

这一步没有命令。解压目录挂到 `/opt/ucm-accept/assets` 之后，工具会按固定顺序自己去找（环境变量 `UCM_ASSETS_DIR` → 配置里的 `app.assets_dir` → 默认的 `/opt/ucm-accept/assets`），找到就逐个文件校验 SHA256。

怎么确认它真生效了？第五步 doctor 的输出里应该有这两行：

```text
│ 资产包清单 │ ✓ 通过 │ N 项资产 SHA256 校验通过 │
│ 数据集缓存 │ ✓ 通过 │ EVALSCOPE_CACHE=... ；MODELSCOPE_CACHE=... │
```

N 大概六百多，确切数字跟着包版本走，两行的具体内容也跟版本有关。

浏览器这边也能看：点右上角的齿轮，「离线资产包」面板里就是校验结果和内置 tokenizer 列表。

<!--FIG:assets-status-->

同一个面板里还能直接填 tar.gz 的路径，让工具自己解压加校验。我们这套是挂载，所以这一步你不用点，知道有这个入口就行。

<!--FIG:assets-import-->

容器里那个交互菜单也有个 `[P]`，对着同一个挂载点再跑一次导入并校验——挂载已经生效了，同样不用做。

<!--FIG:docker-import-->

两个补充：

- 一台机器上想同时放好几版资源包，就各自解到 `/data/ucm-assets-alt` 这样的目录，起容器时用 `-e UCM_ASSETS_DIR=/opt/ucm-accept/assets-alt` 指过去（实测这个变量在镜像里全线生效）。
- doctor 要是报 `✗ 失败 哈希不一致`，说明包里的内容跟 manifest 对不上，最常见的是下载截断，处理见 Q3。

## 第五步：先跑一次 doctor 自检

开跑之前、以及任何一次"换环境、换参数"之后，都先自检一遍。这条命令离线可用，是最靠谱的判断依据：

```bash
docker run --rm \
  -v /data/ucm-assets:/opt/ucm-accept/assets \
  -v /data/ucm-outputs:/data/outputs \
  -e UCM_TOKENIZER_PATH=/opt/ucm-accept/assets/tokenizers/<包内实际tokenizer目录名> \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 \
  --doctor --probe \
  --base-url http://<容器视角的被测服务地址>/v1 \
  --model <模型名>
```

<!--FIG:doctor-->

### 5.1 逐项怎么读

| 检查项 | 通过判据 | 不达标怎么办 |
|---|---|---|
| Tokenizer | **`✓` 并且显示实际路径**。`UCM_TOKENIZER_PATH` 注入对了之后，这一项的 `! 关注` 就该消失 | 路径写错或者目录不存在：`ls /data/ucm-assets/tokenizers/` 核对目录名；包里实在没有就补一个（Q1） |
| 资产包清单 | `✓ N 项资产 SHA256 校验通过` | 哈希不一致 → Q3 |
| 数据集缓存 | `✓ EVALSCOPE_CACHE=...；MODELSCOPE_CACHE=...` | 显示 `! 无 evalscope-cache` 说明资源包不完整 |
| 服务连通（`--probe`） | `✓`，而且消息里带被测模型名 | Q2 |
| AgentX 依赖 | `✓ aiperf 已安装`。镜像内置，容器形态下这一项**应该永远是 ✓**（实测确认） | 显示未安装就是镜像残缺，换镜像 |
| PDF 导出 | `! 关注：未安装 weasyprint / chromium` | **这是预期内的，可以接受**：镜像不内置 PDF 组件，HTML 报告不受影响；真要 PDF 就用浏览器打开报告打印（Q5） |
| 其余项（Python / 配置 / 报告目录 / GUI 依赖 / EvalScope / 多轮预设） | 全部 `✓` | 报告目录不可写 → 回去检查 uid 999 的权限 |

整体结论那行应该是「自检通过」，剩下的关注项**只该有 PDF 一个**。Tokenizer 还挂着 `! 关注` 就先别往下走——perf 和 agent 两项都靠它数 token。

顺带一句：GUI 上那个「检测连通」按钮只管服务连通这一项，完整自检以上面这条 CLI 为准。

> 管道或无人值守的时候，doctor 表格的说明列可能被截断（大约 80 列宽），关键路径读不全。这时候就对着上面这张表看，或者直接去挂载目录和 `-e` 参数上核对（实测）。

## 第六步：服务地址怎么写

被测服务地址是**容器视角**的地址——验收流量是从容器里发出去的，不是从你的浏览器发出去的。三种现场分别这么写：

| 现场情况 | `UCM_BASE_URL` 写法 | 要点 |
|---|---|---|
| 被测服务在另一台机器上 | `http://<服务IP>:<端口>/v1` | 最省事，没别的要求 |
| 被测服务就在这台服务器上 | **推荐 `http://<服务器内网IP>:<端口>/v1`** | 服务必须监听 `0.0.0.0`，只监听 `127.0.0.1` 的话容器从网桥上根本访问不到 |
| 同上，但你想用固定域名 | `http://host.docker.internal:<端口>/v1` | **Docker Desktop（Win/macOS）内置可用；Linux 服务器必须**在 `docker run` 里加 `--add-host=host.docker.internal:host-gateway`（Docker 20.10+），不加容器里解析不了这个域名 |

排查连通要分两层测（细节在 Q2）：先在服务器宿主机上 `curl http://<地址>/v1/models`，再从容器里测（第五步的 doctor `--probe`，或者 `docker exec` 探活）。两层的结果摆一起，才能判断是防火墙、监听地址还是容器路由的问题。

### 6.1 代理会捣乱，新版本起自动绕开

现场服务器常常配了 `HTTP_PROXY` / `HTTPS_PROXY`，验收请求被拦到代理上去，就是 502 或者超时。

新版本起（配置 `endpoint.no_proxy` 默认 `true`）：

- 验收请求和 EvalScope 子进程会**自动把被测端点的主机加进 NO_PROXY** 绕过去，不用你手工清环境变量；
- 数据集在线下载照旧走代理，不受影响（只有端点主机绕行）；
- 例外情况：被测服务必须经代理才连得上，那就把配置里的 `endpoint.no_proxy` 置成 `false`；
- 兜底手段（旧版本同样管用）：`docker run ... -e HTTP_PROXY= -e HTTPS_PROXY= -e http_proxy= -e https_proxy=` 显式清空。

## 第七步：在浏览器里勾范围、配口径

### 7.1 五项默认只勾了三项

GUI 顶部「验收范围」里是这五项，默认勾三个（对应配置 `run.items: [perf, multiturn, accuracy]`）：

| 测试项 | 默认 | 说明 |
|---|---|---|
| 基础性能 perf | ✓ 已勾 | 两组压测口径：32K / 64K 输入 × 并发 8 / 16 / 32 |
| 多轮对话 multiturn | ✓ 已勾 | 4 个场景：ShareGPT 中文 + 英文、SWE-smith 预构建、Trie 轨迹回放 |
| 精度测试 accuracy | ✓ 已勾 | **默认全量**（不设 limit），4 个数据集各跑 2 遍验证一致性 |
| SLA 自动调优 | ☐ 要手动勾 | EvalScope 原生的 `--sla-auto-tune`；阈值默认 avg_ttft ≤ 30s、avg_tpot ≤ 50ms。**耗时可能远超预估**（Q4），排好窗口再勾 |
| Agent 场景（AgentX） | ☐ 要手动勾 | 256K 长会话压测，持续 15 分钟负载；要求服务 `max_model_len` ≥ 256K |

### 7.2 「测试配置」面板

默认口径都给你预置好了——性能那几项的并发、请求数、输入输出长度、命中率，SLA 的阈值档位，精度数据集的启停。现场一般不用改。

<!--FIG:item-config-->

真要改的话：

- 改完可以「保存到配置文件」，下次用 `--config` 直接复用；也能「导出 / 导入」把口径搬到另一套环境；
- API Key 不落盘，填了只在这次会话里有效；
- 时间实在紧张，可以临时停选某个精度数据集（比如只跑数学 + 工具调用），但**正式验收的口径以全量为准**，报告里也会照实标出来。

## 第八步：开跑，盯两个地方

点了执行之后有两个通道可以看进度，两个等价，可以一起开着。

<!--FIG:running-->

1. **GUI 日志面板**：执行页上实时滚动 EvalScope 的日志摘要和进度条。页面关掉**不影响**执行——测试在容器里继续跑，结果照常落盘，你重开页面会自动加载最新状态。
2. **服务器上的 run.log**：每次执行一个独立目录，路径规律是 `<输出目录>/runs/<任务号>/run.log`。

```bash
tail -f /data/ucm-outputs/runs/$(cat /data/ucm-outputs/latest.txt | sed 's/.*runs\///')/run.log
# 简化版：直接找最新的那个
tail -f /data/ucm-outputs/runs/$(ls -t /data/ucm-outputs/runs | head -1)/run.log
```

`latest.txt` 永远指向最新一次 run 的目录。`docker logs -f ucm-accept-gui` 看的是容器级输出——GUI 的生命周期和最终的结论表都在这儿。

<!--FIG:docker-run-->

> 结论表只在容器 stdout 上（就是上面这张图的样子），**run.log 里是没有的**（实测）。结论请看 `summary.json`、`report.html` 或者 GUI 的报告区，数据一点没丢。

## 第九步：看结论、拿报告

### 9.1 产物都在挂载目录里

每次执行的东西全在宿主机上，直接拿：

```text
/data/ucm-outputs/runs/<任务号>/
├── report.html        # 自包含单文件 HTML 报告（图表/命令/原始数据全内嵌，约 60KB）
├── report.json        # 机器可读的完整报告（mode、5 项 item、结论与原因）
├── summary.json       # 结论速览
├── run.log            # 全程执行日志
├── items/*.json       # 各测试项明细
└── evalscope/...      # EvalScope 原始产物（benchmark_data.db、percentile、timeline 等）
```

### 9.2 三种看法

**一、浏览器直接打开**。把 `report.html` 从挂载目录拷到你的工作台（scp、共享盘都行），双击打开就行——报告零外部引用、CSS 内联、UTF-8 中文正常（实测逐项验证过），不需要任何服务撑着。

<!--FIG:result-->

**二、GUI 里预览**。执行结束页的「验收报告」区域能实时预览，点「下载完整 HTML 报告」保存。

<!--FIG:report-->

报告区还有个「打包下载」，把报告和 EvalScope 原始产物打成一个 zip 带走，比一个个 scp 省事。

<!--FIG:bundle-->

**三、定位最新结果**。`/data/ucm-outputs/latest.txt` 里写的就是最新任务号。

容器里也能看：菜单按 `[R]` 直接读同一份输出目录里的最近报告。

<!--FIG:docker-report-->

### 9.3 PDF 导出

镜像里没有 weasyprint 和 chromium（doctor 对应那项是 `! 关注`），所以工具内没有一键 PDF。想要 PDF 就用工作台浏览器打开 `report.html`，然后「打印 → 另存为 PDF」。

验收结论一共四种：通过 / 有条件通过 / 不通过 / 未完成。报告按你实际勾的范围算结论，并在报告里标出来。

## 跑完两次？顺手做个对比

同目录下的多次验收是可以并排比的——加速后和原生基线各跑一次，把结果放一起看，指标、曲线和逐项结论都在一页上。

GUI 里点「结果对比」→「+ 添加结果」，每行选一个结果来源、起个好认的标签（比如「加速后」「原生基线」），再点「生成对比报告」，浏览器会新开一个标签页。

<!--FIG:compare-select-->

<!--FIG:compare-report-->

只要两次验收的输出目录是同一个，面板里就都能选到——你在浏览器里跑的，和在容器里用命令行跑的，结果是互通的。

## 现场 FAQ

### Q1 tokenizer 缺失：三个来源补一个，顺便记住 assets 必须可写

**症状**：doctor 里是 `│ Tokenizer │ ! 关注 │ 路径不存在：/opt/ucm-accept/asset… │`。默认路径在资源包里根本不存在（实测必现），后果是 perf 和 agent 两项的 token 计数不对。

**放哪儿**（三个来源都一样）：放进挂载目录下，目录名就写模型名。

```text
/data/ucm-assets/tokenizers/<模型名>/     ← 目录名 = 模型名
```

然后启动和自检时注入 `-e UCM_TOKENIZER_PATH=/opt/ucm-accept/assets/tokenizers/<模型名>`；GUI 重启后下拉列表会自动刷新。

**需要哪些文件**（HuggingFace / ModelScope 那种 tokenizer 目录，实际以下载到的为准）：

```text
config.json
tokenizer.json                  # fast tokenizer 本体，最关键的就是它
tokenizer_config.json
special_tokens_map.json
vocab.json / merges.txt         # 慢速 tokenizer 的两个来源文件，有 tokenizer.json 时通常用不上
generation_config.json
chat_template.jinja             # 对话模板，新版模型常拆成独立文件，缺了会影响多轮场景
```

**来源一：从别的机器拷**。任何跑过同款模型的机器都行——推理服务那台、vLLM 的缓存目录 `~/.cache/huggingface/hub/models--*--*/snapshots/*/`、ModelScope 缓存，把整个目录拷过来就完事，**不用联网**。

**来源二：ModelScope**（国内网络友好）。在任意能上网的机器上跑完再拷进来：

```bash
pip install modelscope
modelscope download --model Qwen/<模型名> --local_dir ./<模型名>
```

**来源三：HuggingFace**：

```bash
pip install "huggingface_hub[cli]"
hf download <org>/<模型名> --local-dir ./<模型名>        # 老版本命令是 huggingface-cli download
```

**一条硬约束（实测）：assets 卷必须可写，别用 `:ro` 挂载。**

- agent 项跑起来会往 `assets/evalscope-cache/agentx/weka/.../` 里写大约 **544MB 的派生缓存**（traces.jsonl 展开）和 `.lock` 文件，只读挂载会让 agent 项直接失败；
- 所以 assets 目录除了 7.2GB 的资源包本体，**额外再留 ≥ 600MB** 空间，并且 uid 999 可写（3.1 里那条 `chown 999:999` 顺手就覆盖了）；
- 补 tokenizer 同样要这个目录可写。

**复查**：再跑一次第五步的 doctor，Tokenizer 那行变成 `✓` 并且显示实际路径，就算好了。

### Q2 连不通：宿主机和容器里各测一次

**第一步，先在服务器宿主机上测**，排除服务本身的问题：

```bash
curl -sS http://<服务IP>:<端口>/v1/models        # 应该返回模型列表的 JSON
```

**第二步，再从容器里测**，区分"宿主机能到、容器到不了"：

```bash
# 方法 A（推荐，离线可用）：doctor 自带的连通探针，就是第五步那条命令
docker run --rm -v /data/ucm-assets:/opt/ucm-accept/assets \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 \
  --doctor --probe --base-url http://<容器视角地址>/v1 --model <模型名>

# 方法 B：进正在跑的 GUI 容器里裸探活
docker exec ucm-accept-gui python -c \
  "import urllib.request as u; print(u.urlopen('http://<容器视角地址>/v1/models', timeout=5).read()[:200])"
```

两层结果对着看：

| 宿主 curl | 容器内探活 | 说明什么、怎么办 |
|---|---|---|
| ✗ | — | 服务本身没起来或者挂了，去服务那边查 |
| ✓ | ✗ | 地址是容器视角写错了。逐项核对：① 同机服务是不是监听 `0.0.0.0`（只听 `127.0.0.1` 容器必然连不上，要么改监听、要么改写内网 IP）；② 用了 `host.docker.internal` 但 Linux 上没加 `--add-host=host.docker.internal:host-gateway` → 用 `docker exec ucm-accept-gui python -c "import socket;print(socket.gethostbyname('host.docker.internal'))"` 验证解析，解析不了就换成服务器内网 IP；③ 服务器防火墙 / iptables 是不是拦了容器网桥的出站流量 |
| ✓ | ✓ | 那就是工具配置的问题：GUI 页面里确认地址以 `/v1` 结尾，模型名跟 `/v1/models` 返回的完全一致 |

**防火墙和其他**：

- 工作台打不开 8080 页面：服务器放行 8080/tcp（见 3.4），本机 `curl -I http://127.0.0.1:8080` 区分是容器还是防火墙；
- 有代理的环境：新版本起已经自动把端点主机加进 NO_PROXY 绕行（见 6.1）；还不对劲就兜底清空 `-e HTTP_PROXY= -e HTTPS_PROXY= -e http_proxy= -e https_proxy=`，或者把 `endpoint.no_proxy` 置 `false`（服务必须走代理时）；
- API Key：服务开了鉴权就在 GUI 的「API Key」里填，不落盘。

### Q3 资源包哈希不一致（doctor 报 `✗ 失败 哈希不一致`）

按这个顺序查：

1. **下载截断（最常见）**。先核对文件字节数跟 Release 页标的对不对得上；`sha256sum -c` 定位到不一致的文件后，**整文件重新下载**再校验，校验过了再解压。注意对 tar.gz 做断点续传（`wget -c`）时，如果中断发生在校验之前、源站又不支持 Range，产物可能静默损坏——大文件建议一次下完马上校验。
2. **就地改过包里的文件**。任何对包内文件的修改（哪怕是手工编辑 `dataset_infos.json` 这种看起来像"修复"的操作）都会破坏 manifest 的 SHA256，doctor 会对每个被改的文件报 `✗ 哈希不一致`（实测确认），这是预期行为。生产上的修复必须走构建链重新出包，别手工改包。
3. **解压不完整或者磁盘满了**。`du -sh /data/ucm-assets` 对一下 Release 页标注的解压后大小（约 7.2GB）。

另外记住：镜像和资源包要配同一个版本（就是 {{VERSION}} 那一套）。拿旧资源包配新镜像，可能出现 doctor 资产包清单过了、但精度子集一跑就崩的情况，见 Q6。

### Q4 SLA 实测耗时远超预估

文档上写 SLA 大约 8 分钟，实测完全不是这么回事：auto_tune 是**全梯度扫描**，在 2 到 256 并发之间自动搜，我们那次扫了 13 个并发梯度 × 2 遍，等于 26 次 EvalScope 运行，耗时 **71 分钟**——服务慢的时候还会更久。

进度条全程都在动，没有卡死，这是正常行为，不是挂住了。

怎么办：

- 现场排期按"小时级"给 SLA 留窗口，别按 8 分钟排；
- 时间紧就先跑其余 4 项（SLA 本来就默认不勾），SLA 单独找时间跑；
- 可以在「测试配置」里把 SLA 目标并发上限调低（`sla.auto_tune.upper`，默认 256），梯度少了就快了，但**正式验收得声明这个口径**。

### Q5 PDF 组件那一项一直"关注"（可以接受，不阻塞）

镜像不内置 weasyprint 和 chromium，所以 doctor 的 PDF 导出项恒为 `! 关注`，**这是预期的**：HTML 报告完全不受影响，自包含、可以直接分发。需要 PDF 就在工作台浏览器里打开 report.html 打印。除非验收方明确要求工具内一键 PDF，否则不用管它。

### Q6 精度子集一跑就崩（旧资源包的症状）

**症状**：accuracy 项里 gpqa_diamond（基础问答）或者 general_fc（工具调用）每次运行退出码都是 1、评分是 null，日志（`runs/<任务号>/evalscope/accuracy/<子集>/runN/evalscope.log`）里有这么一行：

```text
TypeError: Value.__init__() missing 1 required positional argument: 'dtype'
```

**原因**：老资源包里数据集自带的 legacy `dataset_infos.json` 缺 `dtype` 字段，镜像里的 datasets ≥ 4.x 一解析就崩。这个问题我们从下往上查了四层才定位到，构建链里已经修了——你现在拿到的 {{VERSION}} 资源包不会踩。

**怎么办**：换成跟 {{VERSION}} 镜像配套的新资源包，重新解压挂载。**别手工改包里的文件**：一改就触发 Q3 的哈希不一致，而且手工补丁修不全——我们实测第一层 dtype 补上之后，又冒出第二层 splits 尺寸的问题。

**关联症状**：general_fc 评分阶段报 `ValueError: invalid literal for int() with base 10: 'false'`——那是旧镜像里 evalscope adapter 的布尔容错缺陷，构建期已经打了补丁，升级镜像就好。

### Q7 容器 CLI 参数透传的坑

容器的入口脚本已经自动把 `ucm-accept --config ... --outputs ...` 拼好了，所以你直接传 flags：

```bash
docker run --rm <挂载与-e同第五节> ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --doctor --probe   # ✓ 对
docker run --rm <同上> ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 ucm-accept --doctor            # ✗ 报错
# error: unrecognized arguments: ucm-accept
```

别拿 `--version` / `--help` 来验证写法对不对——它们因为 argparse 提前退出，看起来"正常"，其实不代表你写对了。

<!--FIG:docker-cli-->

### Q8 其他几个容易误读的地方

- **多轮对话的两个数不一样是正常的**：summary 里的"完成率"是**会话级**，`success_turns` 是**轮级**，数值本来就不同。我们那次实测是 12 个会话 / 26 轮，完成率 100% 而 `success_turns=12`，别当成矛盾。
- **执行中断了会怎样**：容器进程被杀（比如服务器重启），当前项会标记成"已取消"，已经跑完的项和报告照常落盘；重新执行单项会覆盖那一项的结果并重算结论，其余项保留。另外，宿主侧 `docker run` 的前台外壳被杀**不影响**容器里的任务——daemon 托管着，实测验证过。
- **`--rm` 怎么用**：第五步的 doctor 自检容器用 `--rm`，退出就清理干净；GUI 这种长驻容器不要加 `--rm`。
- **退出码**（脚本化验收用）：doctor 失败是 1；`--items` 执行中有选中项失败是 2；全过是 0。

## 最后：一页速查

| 项 | 值 |
|---|---|
| 镜像 tag（`docker load` 之后） | `ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64` |
| 资源包挂载点 | `/opt/ucm-accept/assets`（可以用 `UCM_ASSETS_DIR` 改） |
| 输出目录 | `/data/outputs`（镜像注入 `UCM_OUTPUTS`，宿主机那侧的路径你自己定） |
| 容器运行用户 | uid=999（ucm，不是 root）→ 挂载目录得让 999 可写 |
| 环境变量 | `UCM_BASE_URL` / `UCM_MODEL` / `UCM_TOKENIZER_PATH`（必读）/ `UCM_ASSETS_DIR`（可选） |
| 内置缓存环境 | `EVALSCOPE_CACHE=/opt/ucm-accept/assets/evalscope-cache`、`MODELSCOPE_CACHE=/opt/ucm-accept/assets/modelscope-cache` |
| GUI 命令 | `--gui --host 0.0.0.0 --port 8080`（host 默认 127.0.0.1、port 默认随机，容器里必须显式指定） |
| 代理绕过 | 新版本起端点主机自动加入 NO_PROXY（`endpoint.no_proxy` 默认 true） |
| host.docker.internal | Linux 要加 `--add-host=host.docker.internal:host-gateway`；Docker Desktop 内置 |
| 磁盘预留 | ≥ 12GB（含 agent 项往 assets 里写的 544MB 派生缓存） |
