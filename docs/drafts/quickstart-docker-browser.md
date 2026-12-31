# 服务器容器部署 + 浏览器访问验收操作指南

## 总览

在服务器上用一个 Docker 容器把 GUI 跑起来，在工作台浏览器里把整个验收点完。服务器不装桌面，不在服务器上开浏览器。

> **先看这里（最短路径）**
> 1. 下载并校验三个交付物（镜像 tar.gz、资源包 tar.xz、SHA256SUMS）。
> 2. 解压资源包，`docker load` 导入镜像，起容器；**推荐同时把推理服务的模型目录只读挂进容器**（`-v /data/models/<模型目录名>:/models/<模型目录名>:ro -e UCM_TOKENIZER_PATH=/models/<模型目录名>`）。
> 3. 浏览器打开 `http://<服务器IP>:8080` → 填地址/模型名 → 「检测连通」→「验收项目」开关选范围 →「执行勾选的验收测试」→ 看进度、导出报告。
>
> 每一步下面都有截图和可直接复制的命令；遇到报错直接翻 FAQ。

| 项目 | 要求 |
|---|---|
| 交付物 | `ucm-accept-{{VERSION}}-amd64.tar.gz`（Docker 离线镜像，`docker save` 的产物，用 `docker load` 导进服务器）、`ucm-assets-{{ASSETS_VERSION}}.tar.xz`（离线资源包：tokenizer、精度数据集缓存、多轮预设、SHA256 清单）、`SHA256SUMS`（全部交付物的 SHA256 清单） |
| 服务器 | Linux x86_64，Docker Engine 20.10+。要在容器里用 `host.docker.internal` 就必须 20.10+，见第六步 |
| 内存 | **完整五项（尤其高并发压测与 AgentX 256K）建议服务器可用内存 ≥12GB（推荐 16GB）**；AgentX 256K 重建数据集实测峰值约 12.4GB，7GB 内存会 OOM。内存不足时不要跑高并发（并发 ≥32）与 AgentX，只跑低并发 perf / 多轮 / 精度小样本，或启用 `agent.force_smoke: true` 跑 smoke |
| 磁盘 | 至少留 12GB：镜像 tar 约 900MB、导入后的镜像约 876MB、资源包 tar.xz 约 0.6–1GB（1.6.0 实测 641MiB）、解压后约 7.2GB、agent 项还会往资源包里写约 600MB 派生缓存，再加上报告输出 |
| 网络 | 服务器能连到被测推理服务；能访问 GitHub Release，直连不稳就挂 ghfast.top 代理镜像 |
| 工作台 | 任意浏览器，能访问服务器的 8080 端口 |
| 挂载目录权限 | 容器里跑的不是 root，是 uid=999 的 ucm 用户。离线资源包支持**只读挂载（`:ro`）**，仅 `/data/outputs` 需要 uid 999 可写（`chown -R 999:999 /data/ucm-outputs`）。用 Docker Desktop（Windows/macOS）时 bind mount 没有这个限制 |
| 预计耗时 | 准备阶段是下载和解压两个大文件（资源包解压后约 7.2GB），起容器是一条命令。执行时长取决于勾了几项：SLA 那一项实测跑了 71 分钟，排期不按文档里写的 8 分钟算 |

> **内存不足时的操作建议**：在低内存服务器或 Windows 工作机上，先只勾选低并发 perf（例如并发 8/16，不要选 32 以上）和精度小样本；**不要勾选 AgentX 与 SLA 高并发**。工具会在 AgentX 执行前自动检查可用内存，低于 12GB 时给出可读提示并拒绝标准 256K 运行；也可在配置里设置 `agent.force_smoke: true` 只跑 smoke 冒烟，并按可用内存自动调低 `WEKA_PARALLEL_WORKERS`。

连接关系：

```text
工作台（浏览器） ──HTTP──▶ 服务器（Docker 宿主机）
                            ├─ ucm-accept GUI 容器（8080 端口）
                            │    ├─ /opt/ucm-accept/assets  ← 挂载离线资源包（解压后的目录）
                            │    └─ /data/outputs           ← 挂载报告输出目录
                            └─ 被测推理服务（vLLM/SGLang，OpenAI 兼容 /v1）
```

步骤一览：

| 步骤 | 做什么 |
|---|---|
| 第一步 | 把交付物下到服务器，校验 SHA256 |
| 第二步 | 用 `docker load` 把镜像导进 Docker，确认版本 |
| 第三步 | 建目录、解压资源包、给权限；**推荐把推理服务的模型目录只读挂进容器当 tokenizer**，起 GUI 容器，从工作台浏览器打开 |
| 第四步 | 确认挂载的资源包已生效 |
| 第五步 | 跑一次 doctor 自检 |
| 第六步 | 按容器视角写对服务地址 |
| 第七步 | 在浏览器里确认验收项目与测试口径 |
| 第八步 | 开跑，盯 GUI 日志和 run.log |

## 第一步：把交付物下到服务器

下载三个交付物，并在服务器上校验 SHA256。

### 1.1 Release 页上要下三个文件

打开 https://github.com/ucm-system/ucm-accept/releases ，进 {{VERSION}} 那个 Release，下载：

| 文件 | 干什么用 |
|---|---|
| `ucm-accept-{{VERSION}}-amd64.tar.gz` | Docker 离线镜像（`docker save` 的产物，用 `docker load` 导进服务器） |
| `ucm-assets-{{ASSETS_VERSION}}.tar.xz` | 离线资源包：tokenizer、精度数据集缓存、多轮预设、SHA256 清单 |
| `SHA256SUMS` | 全部交付物的 SHA256 清单 |

文件名以 Release 页上实际显示的为准。

### 1.2 在服务器上下载

能直连 GitHub 就这么下：

```bash
wget https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-accept-{{VERSION}}-amd64.tar.gz
wget https://github.com/ucm-system/ucm-accept/releases/download/v{{ASSETS_VERSION}}/ucm-assets-{{ASSETS_VERSION}}.tar.xz
wget https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/SHA256SUMS
```

直连老是断，就在原 URL 前面加 `https://ghfast.top/` 这个前缀，其余一个字都不用改：

```bash
wget https://ghfast.top/https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/ucm-accept-{{VERSION}}-amd64.tar.gz
wget https://ghfast.top/https://github.com/ucm-system/ucm-accept/releases/download/v{{ASSETS_VERSION}}/ucm-assets-{{ASSETS_VERSION}}.tar.xz
wget https://ghfast.top/https://github.com/ucm-system/ucm-accept/releases/download/v{{VERSION}}/SHA256SUMS

# 习惯 curl 的话，等价写法
curl -L -O https://ghfast.top/https://github.com/ucm-system/ucm-accept/releases/download/v{{ASSETS_VERSION}}/ucm-assets-{{ASSETS_VERSION}}.tar.xz
```

ghfast.top 是第三方公共加速代理，只帮你把下载提速。文件对不对一律看 SHA256，走代理下的文件也一样得过 1.3 的校验才能用。

### 1.3 校验 SHA256

两个交付物一起校验，从 `SHA256SUMS` 里挑出对应行再喂给 `sha256sum`：

```bash
grep -E 'ucm-accept-{{VERSION}}-amd64\.tar\.gz|ucm-assets-{{ASSETS_VERSION}}\.tar\.xz' SHA256SUMS | sha256sum -c -
```

或者自己算一遍，再跟清单里那一行对：

```bash
sha256sum ucm-accept-{{VERSION}}-amd64.tar.gz ucm-assets-{{ASSETS_VERSION}}.tar.xz
```

看到两行 `OK` 才往下走。只要有一行 `FAILED` 就先停手，多半是下载截断了，处理办法见 Q3。

## 第二步：把镜像导进 Docker

把离线镜像导入服务器的 Docker，并确认导入的版本。

### 2.1 docker load

```bash
docker load -i ucm-accept-{{VERSION}}-amd64.tar.gz
# => Loaded image: ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64

docker images
# 确认有 ghcr.io/ucm-system/ucm-accept  {{VERSION}}-amd64  约 876MB
```

镜像名是 `ghcr.io/ucm-system/ucm-accept:{{VERSION}}`，但 `docker load` 之后的 tag 会带完整的 registry 前缀，尾部还有 `-amd64` 后缀。后面 `docker run` 就照 `docker images` 里实际显示的那一串写，不凭记忆写短名。

### 2.2 确认版本

```bash
docker run --rm ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --version
# => ucm-accept {{VERSION}}
```

这里直接传 flags，镜像名后面不要再写一遍 `ucm-accept`，原因见 Q7。

## 第三步：解压资源包并起 GUI 容器

在服务器上建挂载目录、解压资源包、给 uid 999 权限，起 GUI 容器，再从工作台浏览器打开。

### 3.1 建目录、解压、给权限

```bash
sudo mkdir -p /data/ucm-assets /data/ucm-outputs

# tar 包的顶层就是 assets 根（manifest.json / tokenizers/ / datasets/ ...），直接解进挂载目录，别多套一层
sudo tar -xJf ucm-assets-{{ASSETS_VERSION}}.tar.xz -C /data/ucm-assets

# 容器里是 uid 999，Linux 上这一步不能省
sudo chown -R 999:999 /data/ucm-assets /data/ucm-outputs
```

解完先看一眼目录对不对：

```bash
ls /data/ucm-assets
# 应该看到 manifest.json  tokenizers/  datasets/  evalscope-cache/  modelscope-cache/

ls /data/ucm-assets/tokenizers/
# 这一条的输出记一下：模型目录不可挂载时，从此处选内置 tokenizer 兜底（见 3.2）
```

### 3.2 指定 tokenizer 路径（推荐直接挂载推理服务的模型目录）

**推荐做法：把推理服务正在使用的模型目录只读挂进验收容器，直接当 tokenizer。** 推理服务的模型目录（vLLM `--model` / SGLang `--model-path` 指向的路径）通常已带与线上完全一致的 tokenizer 文件；直接用它，token 计数口径和对话模板与服务端一致，也不依赖资源包是否覆盖了该模型。

先在服务器上找到推理服务使用的模型目录：

```bash
# vLLM / SGLang 启动命令里的 --model / --model-path 就是模型目录
ps -ef | grep -E "vllm|sglang" | grep -E -- "--model|--model-path"

# 如果是容器化推理服务，在宿主机上查挂载路径
docker inspect <推理服务容器名>
# 在输出 JSON 的 Mounts 段里看 Source（宿主机路径）与 Destination（容器内路径）
```

启动验收容器时把这个目录挂进去（只读即可），并用 `UCM_TOKENIZER_PATH` 指向容器内路径，例如：

```bash
-v /data/models/Qwen2.5-0.5B-Instruct:/models/Qwen2.5-0.5B-Instruct:ro
-e UCM_TOKENIZER_PATH=/models/Qwen2.5-0.5B-Instruct
```

说明：

- 模型目录只读挂载完全够用：如果目录里没有 `chat_template`（DeepSeek-V4 等 checkpoint 本身不带），工具会在运行目录自动生成同族官方模板的 tokenizer 覆盖副本，**不会修改只读模型目录**；
- Kimi-K3 / K3.1-Pro / K2.7-Code 的模型目录自带 `tokenization_kimi.py`、`tiktoken.model` 等辅助文件，直接挂载即可加载，无需手动补齐；
- 如果推理服务的模型目录在别的机器 / 拿不到，再用资源包内置 tokenizer 兜底：`ls /data/ucm-assets/tokenizers/` 挑一个最接近的目录，`-e UCM_TOKENIZER_PATH=/opt/ucm-accept/assets/tokenizers/<目录名>`；资源包里没有对应模型时按 Q1 补一个。

### 3.3 docker run 起容器

把下面这条里的尖括号换成你的实际值：

```bash
docker run -d --name ucm-accept-gui \
  -p 8080:8080 \
  -v /data/ucm-assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm-outputs:/data/outputs \
  -v /data/models/<模型目录名>:/models/<模型目录名>:ro \
  -e UCM_BASE_URL=http://<被测服务IP>:<端口>/v1 \
  -e UCM_MODEL=<模型名> \
  -e UCM_TOKENIZER_PATH=/models/<模型目录名> \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 \
  --gui --host 0.0.0.0 --port 8080
```

每个参数在干什么：

| 参数 | 说明 |
|---|---|
| `-d --name ucm-accept-gui` | 后台跑，起了名字后面 `docker logs` / `docker exec` 都好找 |
| `-p 8080:8080` | 把容器的 8080 映射到服务器 8080，你的浏览器就是连这个口 |
| `-v /data/ucm-assets:/opt/ucm-accept/assets:ro` | 挂载即导入资源包（见第四步）；支持只读挂载 `:ro`，不会修改宿主机资产目录 |
| `-v /data/ucm-outputs:/data/outputs` | 报告输出目录，镜像固定写 `/data/outputs`（镜像注入 `UCM_OUTPUTS`），宿主机那一侧的路径自己定 |
| `-v /data/models/<模型目录名>:/models/<模型目录名>:ro` | **推荐**：把推理服务使用的模型目录只读挂进来当 tokenizer（见 3.2）；模型目录不可用时删掉这行，改用资源包内置 tokenizer |
| `-e UCM_BASE_URL` | 被测服务地址，必须以 `/v1` 结尾；容器视角怎么写见第六步 |
| `-e UCM_MODEL` | 被测模型名，填 `UCM_BASE_URL` 后面加 `/models` 能查到的那个实际名称 |
| `-e UCM_TOKENIZER_PATH` | 推荐指向挂载进来的模型目录 `/models/<模型目录名>`；模型目录不可用时指向包内 `/opt/ucm-accept/assets/tokenizers/<目录名>` |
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

服务器是 Windows（Docker Desktop）的话：`-v` 用 `C:/...` 这种写法；在 Git Bash 里敲命令，前面加 `MSYS_NO_PATHCONV=1`，不然路径会被改写。

### 3.4 从你的工作台浏览器打开

浏览器里敲：

```text
http://<服务器IP>:8080
```

看到「UCM 推理加速验收工具」首页就算通了。服务地址和模型名已经由 `UCM_BASE_URL` / `UCM_MODEL` 填好了，不用再敲一遍。

<!--FIG:home-->

页首点一下「检测连通」，状态行变绿就说明地址、模型名都对得上。

<!--FIG:probe-->

变红或者转圈不出来，按第六步和 Q2 排查。

浏览器打不开页面，多半是防火墙没放行。服务器上放行 8080/tcp：firewalld 是 `firewall-cmd --add-port=8080/tcp --permanent && firewall-cmd --reload`；云主机还要在控制台加安全组规则。分不清是容器的问题还是防火墙的问题，就先在服务器本机 `curl -I http://127.0.0.1:8080`，本机能通、外面不通，就是防火墙。

## 第四步：确认挂载的资源包已生效

这一步没有命令。解压目录挂到 `/opt/ucm-accept/assets` 之后，工具会按固定顺序自己去找（环境变量 `UCM_ASSETS_DIR` → 配置里的 `app.assets_dir` → 默认的 `/opt/ucm-accept/assets`），找到就逐个文件校验 SHA256。

镜像内置的缓存环境变量是 `EVALSCOPE_CACHE=/opt/ucm-accept/assets/evalscope-cache`、`MODELSCOPE_CACHE=/opt/ucm-accept/assets/modelscope-cache`。

第五步 doctor 的输出里应该有这两行：

```text
│ 资产包清单 │ ✓ 通过 │ N 项资产 SHA256 校验通过 │
│ 数据集缓存 │ ✓ 通过 │ EVALSCOPE_CACHE=... ；MODELSCOPE_CACHE=... │
```

N 大概六百多，确切数字跟着包版本走，两行的具体内容也跟版本有关。

浏览器这边也能看：左侧操作面板直接平铺了「离线资产包」区域（无需点齿轮展开），状态行即显示校验结果和内置 tokenizer 数量。

<!--FIG:assets-status-->

同一个面板里还能直接填 tar.xz / tar.gz 的路径，让工具自己解压加校验。这套方案是挂载，所以这一步不用点，知道有这个入口就行。

<!--FIG:assets-import-->

容器里那个交互菜单也有个 `[P]`，对着同一个挂载点再跑一次导入并校验。挂载已经生效了，同样不用做。

<!--FIG:docker-import-->

补充两点：

- 一台机器上想同时放好几版资源包，就各自解到 `/data/ucm-assets-alt` 这样的目录，起容器时用 `-e UCM_ASSETS_DIR=/opt/ucm-accept/assets-alt` 指过去，这个变量在镜像里全线生效。
- doctor 要是报 `✗ 失败 哈希不一致`，说明包里的内容跟 manifest 对不上，最常见的是下载截断，处理见 Q3。

## 第五步：跑一次 doctor 自检

开跑之前、以及任何一次换环境、换参数之后，都先自检一遍。这条命令离线可用，是最靠谱的判断依据：

```bash
docker run --rm \
  -v /data/ucm-assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm-outputs:/data/outputs \
  -v /data/models/<模型目录名>:/models/<模型目录名>:ro \
  -e UCM_TOKENIZER_PATH=/models/<模型目录名> \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 \
  --doctor --probe \
  --base-url http://<容器视角的被测服务地址>/v1 \
  --model <模型名>
```

<!--FIG:doctor-->

> 上图为文档构建环境的 mock 自检示例（未安装 aiperf，所以 AgentX 依赖显示「关注」）；容器镜像内置 EvalScope 与 aiperf，现场实际输出中这两项应为 ✓，通常只剩 PDF 一项「关注」。

### 5.1 逐项怎么读

| 检查项 | 通过判据 | 不达标怎么办 |
|---|---|---|
| Tokenizer | `✓` 并且显示实际路径（推荐是挂载进来的 `/models/<模型目录名>`）。`UCM_TOKENIZER_PATH` 注入对了之后，这一项的 `! 关注` 就该消失 | 路径写错或者目录不存在：优先检查模型目录挂载路径（见 3.2）；改用资源包内置时 `ls /data/ucm-assets/tokenizers/` 核对目录名 |
| 资产包清单 | `✓ N 项资产 SHA256 校验通过` | 哈希不一致 → Q3 |
| 数据集缓存 | `✓ EVALSCOPE_CACHE=...；MODELSCOPE_CACHE=...` | 显示 `! 无 evalscope-cache` 说明资源包不完整 |
| 服务连通（`--probe`） | `✓`，而且消息里带被测模型名 | Q2 |
| AgentX 依赖 | `✓ aiperf 已安装`。镜像内置，容器形态下这一项应该永远是 `✓` | 显示未安装就是镜像残缺，换镜像 |
| PDF 导出 | `! 关注：未安装 weasyprint / chromium` | 这是预期内的，可以接受：镜像不内置 PDF 组件，HTML 报告不受影响；真要 PDF 就用浏览器打开报告打印（Q5） |
| 其余项（Python / 配置 / 报告目录 / GUI 依赖 / EvalScope / 多轮预设） | 全部 `✓` | 报告目录不可写 → 回去检查 uid 999 的权限 |

整体结论那行应该是「自检通过」，剩下的关注项只该有 PDF 一个。Tokenizer 还挂着 `! 关注` 就先别往下走，perf 和 agent 两项都靠它数 token。

GUI 上那个「检测连通」按钮只管服务连通这一项，完整自检以上面这条 CLI 为准。

管道或无人值守的时候，doctor 表格的说明/建议列超过最大宽度会以 `…` 截断，关键路径可能读不全。这时候就对着上面这张表看，或者直接去挂载目录和 `-e` 参数上核对。

## 第六步：按容器视角写服务地址

被测服务地址是容器视角的地址，验收流量是从容器里发出去的，不是从你的浏览器发出去的。三种现场分别这么写：

| 现场情况 | `UCM_BASE_URL` 写法 | 要点 |
|---|---|---|
| 被测服务在另一台机器上 | `http://<服务IP>:<端口>/v1` | 最省事，没别的要求 |
| 被测服务就在这台服务器上 | 推荐 `http://<服务器内网IP>:<端口>/v1` | 服务必须监听 `0.0.0.0`，只监听 `127.0.0.1` 的话容器从网桥上根本访问不到 |
| 同上，但你想用固定域名 | `http://host.docker.internal:<端口>/v1` | Docker Desktop（Win/macOS）内置可用；Linux 服务器必须在 `docker run` 里加 `--add-host=host.docker.internal:host-gateway`（Docker 20.10+），不加容器里解析不了这个域名 |

排查连通要分两层测（细节在 Q2）：先在服务器宿主机上 `curl http://<地址>/v1/models`，再从容器里测（第五步的 doctor `--probe`，或者 `docker exec` 探活）。两层的结果摆一起，才能判断是防火墙、监听地址还是容器路由的问题。

### 6.1 代理自动绕行

现场服务器常常配了 `HTTP_PROXY` / `HTTPS_PROXY`，验收请求被拦到代理上去，就是 502 或者超时。

新版本起（配置 `endpoint.no_proxy` 默认 `true`）：

- 验收请求和 EvalScope 子进程会自动把被测端点的主机加进 NO_PROXY 绕过去，不用手工清环境变量；
- 数据集在线下载照旧走代理，不受影响（只有端点主机绕行）；
- 例外情况：被测服务必须经代理才连得上，那就把配置里的 `endpoint.no_proxy` 置成 `false`；
- 兜底手段（旧版本同样管用）：`docker run ... -e HTTP_PROXY= -e HTTPS_PROXY= -e http_proxy= -e https_proxy=` 显式清空。

## 第七步：在浏览器里确认验收项目与测试口径

在 GUI 里确认「验收项目」的开关与测试口径，再开跑。

### 7.1 五项默认只勾了三项

「验收项目」区列出这五项，每项右侧的开关决定是否纳入本次执行；默认打开三个（对应配置 `run.items: [perf, multiturn, accuracy]`）：

| 测试项 | 默认 | 说明 |
|---|---|---|
| 基础性能 perf | ✓ 已勾 | 两组压测口径：32K / 64K 输入 × 并发 8 / 16 / 32 |
| 多轮对话 multiturn | ✓ 已勾 | 4 个场景：ShareGPT 中文 + 英文、SWE-smith 预构建、Trie 轨迹回放 |
| 精度测试 accuracy | ✓ 已勾 | 默认全量（不设 limit），4 个数据集各跑 2 遍验证一致性 |
| SLA 自动调优 | ☐ 要手动勾 | EvalScope 原生的 `--sla-auto-tune`；阈值默认 avg_ttft ≤ 30s、avg_tpot ≤ 50ms。耗时可能远超预估（Q4），排好窗口再勾 |
| Agent 场景（AgentX） | ☐ 要手动勾 | 256K 长会话压测，持续 15 分钟负载；要求服务 `max_model_len` ≥ 256K。**需要执行机可用内存 ≥12GB（推荐 16GB）；内存不足时不要运行该项，或启用 `agent.force_smoke: true` 跑 smoke** |

### 7.2 各项「配置」与口径

每项都有默认参数，不改也能跑：验收项目顶部提供 **「快速冒烟」「标准验收」「全量验收」** 三档一键预设，也可点某项右侧的「配置」微调参数（性能并发/输入输出/命中率、SLA 阈值档位、精度数据集启停等）。现场一般直接选预设即可。

<!--FIG:item-config-->

真要改的话：

- 改完可以点左侧设置面板底部的「保存配置」持久化，下次用 `--config` 直接复用；环境间迁移直接拷贝这份 YAML 即可；交付署名与硬件环境可在验收后点报告工具栏「编辑交付信息」即时补填并重渲染；
- API Key 不落盘，填了只在这次会话里有效；
- 时间实在紧张，可以临时停选某个精度数据集（比如只跑数学 + 工具调用），但正式验收的口径以全量为准，报告里也会照实标出来；
- 内存有限时：降低并发梯度（不要超过 32），不要勾选 AgentX；Agent 面板内也会直接提示内存要求。

<!--FIG:agent-config-->

## 第八步：开跑，盯 GUI 日志和 run.log

点了执行之后有两个通道可以看进度，两个等价，可以一起开着。

<!--FIG:progress-->

<!--FIG:running-->

1. GUI 进度面板与日志面板：执行页顶部显示当前测试项（第几项 / 共几项）、当前步骤（第几组 · 并发多少、精度第几轮 · 哪个数据集等）、总进度条与百分比、已用时，并用卡片逐项显示「待执行 / 进行中 / 通过 / 关注 / 未通过」；长压测子进程运行期间进度会按 EvalScope 心跳日志持续刷新。日志区实时滚动 EvalScope 的日志摘要，每行带 `[perf]` / `[multiturn]` / `[sla]` / `[accuracy]` / `[agent]` 前缀。页面关掉不影响执行，测试在容器里继续跑，结果照常落盘，重开页面会自动加载最新状态。
2. 服务器上的 run.log：每次执行一个独立目录，路径规律是 `<输出目录>/runs/<任务号>/run.log`。

```bash
tail -f /data/ucm-outputs/runs/$(cat /data/ucm-outputs/latest.txt | sed 's/.*runs\///')/run.log
# 简化版：直接找最新的那个
tail -f /data/ucm-outputs/runs/$(ls -t /data/ucm-outputs/runs | head -1)/run.log
```

`latest.txt` 永远指向最新一次 run 的目录。`docker logs -f ucm-accept-gui` 看的是容器级输出，GUI 的生命周期和最终的结论表都在这儿。

<!--FIG:docker-run-->

结论表只在容器 stdout 上，run.log 里是没有的。结论看 `summary.json`、`report.html` 或者 GUI 的报告区，数据一点没丢。

## 结果

每次执行的东西全在宿主机挂载目录里，直接拿：

```text
/data/ucm-outputs/runs/<任务号>/
├── report.html        # 自包含单文件 HTML 报告（图表/命令/原始数据全内嵌，约 60KB）
├── report.json        # 机器可读的完整报告（mode、5 项 item、结论与原因）
├── summary.json       # 结论速览
├── run.log            # 全程执行日志
├── items/*.json       # 各测试项明细
└── evalscope/...      # EvalScope 原始产物（benchmark_data.db、percentile、timeline 等）
```

验收结论一共四种：通过 / 有条件通过 / 不通过 / 未完成。报告按你实际勾的范围算结论，并在报告里标出来（**基础性能、多轮对话、Agent 三项不设验收阈值，跑完即通过**；仅 SLA 自动调优与精度一致性参与达标判定）。

### 读报告

浏览器直接打开。把 `report.html` 从挂载目录拷到你的工作台（scp、共享盘都行），双击打开就行。报告零外部引用、CSS 内联、UTF-8 中文正常，不需要任何服务撑着。

<!--FIG:result-->

GUI 里预览。执行结束页的「验收报告」区域会自动加载本次报告，点「导出 HTML」/「导出 JSON」保存；顶部「查看任务」下拉可切换到输出目录里的任意历史任务（例如之前单独跑过的 Agent），切换后预览与导出都对应所选任务。

<!--FIG:report-history-->

<!--FIG:report-->

报告里的「原始数据与复核」链接（`ucm_agent.json`、`agentx_summary.json`、`profile_export_aiperf.csv` 等）在 GUI 内点击即可直接打开；Agent 报告会展示 `agentx_summary.json` 的完整指标表（延迟分位、TTFT/ITL、吞吐、token 统计与错误摘要），可用上下文同时显示原始数值与 K 格式。

报告工具栏集成了 **「打包 ZIP」「结果对比」「编辑交付信息」「导出 HTML」「导出 PDF（离线自动切换浏览器打印）」「JSON」**，点「打包 ZIP」即可把报告和 EvalScope 原始产物打成一个 zip 带走，比一个个 scp 省事。

<!--FIG:bundle-->

定位最新结果。`/data/ucm-outputs/latest.txt` 里写的就是最新任务号。容器里也能看：菜单按 `[R]` 直接读同一份输出目录里的最近报告。

<!--FIG:docker-report-->

### 导出 PDF

镜像里没有 weasyprint 和 chromium（doctor 对应那项是 `! 关注`），所以工具内没有一键 PDF。想要 PDF 就用工作台浏览器打开 `report.html`，然后「打印 → 另存为 PDF」。

### 对比两次结果

同目录下的多次验收是可以并排比的，加速后和原生基线各跑一次，把结果放一起看，指标、曲线和逐项结论都在一页上。

GUI 里点「结果对比」→「+ 添加结果」，每行选一个结果来源、起个好认的标签（比如「加速后」「原生基线」），再点「生成对比报告」，浏览器会新开一个标签页。

<!--FIG:compare-select-->

<!--FIG:compare-report-->

只要两次验收的输出目录是同一个，面板里就都能选到。你在浏览器里跑的，和在容器里用命令行跑的，结果是互通的。

## FAQ

### Q1 tokenizer 缺失

现象：doctor 里是 `│ Tokenizer │ ! 关注 │ 路径不存在：/opt/ucm-accept/asset… │`。默认路径在资源包里根本不存在，必现，后果是 perf 和 agent 两项的 token 计数不对。

处理（首选，最准确）：不要往资源包里补，直接把推理服务使用的模型目录挂进容器当 tokenizer，步骤见 3.2：`-v /data/models/<模型目录名>:/models/<模型目录名>:ro -e UCM_TOKENIZER_PATH=/models/<模型目录名>`。模型目录缺 chat_template 时工具会自动在运行目录补同族模板，不修改只读挂载。

备选（模型目录拿不到时）：把 tokenizer 放进挂载目录下，目录名就写模型名（三个来源都一样）：

```text
/data/ucm-assets/tokenizers/<模型名>/     ← 目录名 = 模型名
```

然后启动和自检时注入 `-e UCM_TOKENIZER_PATH=/opt/ucm-accept/assets/tokenizers/<模型名>`；GUI 重启后下拉列表会自动刷新。

需要哪些文件（HuggingFace / ModelScope 那种 tokenizer 目录，实际以下载到的为准）：

```text
config.json
tokenizer.json                  # fast tokenizer 本体，最关键的就是它
tokenizer_config.json
special_tokens_map.json
vocab.json / merges.txt         # 慢速 tokenizer 的两个来源文件，有 tokenizer.json 时通常用不上
generation_config.json
chat_template.jinja             # 对话模板，新版模型常拆成独立文件；缺失时工具会自动补充同族官方模板
```

> **chat_template 与 Kimi 辅助文件**：当前资源包已为内置 tokenizer 补齐 `chat_template`（部分模型上游本身不带模板，构建时已按同族官方模板补好；运行时若自定义 tokenizer 缺模板，工具也会在运行目录自动兜底，不修改只读资产包）。Kimi-K3 / K3.1-Pro / K2.7-Code 使用自定义 TikTokenTokenizer，除 `tokenizer_config.json` 外还需 `tokenization_kimi.py`、`tiktoken.model`；K3 系还需 `encoding_k3.py`，K2.7-Code 需 `tool_declaration_ts.py`，从模型仓库下载时请一并拷贝。

来源一，从别的机器拷。任何跑过同款模型的机器都行：推理服务那台、vLLM 的缓存目录 `~/.cache/huggingface/hub/models--*--*/snapshots/*/`、ModelScope 缓存，把整个目录拷过来就完事，不用联网。

来源二，ModelScope（国内网络友好）。在任意能上网的机器上跑完再拷进来：

```bash
pip install modelscope
modelscope download --model Qwen/<模型名> --local_dir ./<模型名>
```

来源三，HuggingFace：

```bash
pip install "huggingface_hub[cli]"
hf download <org>/<模型名> --local-dir ./<模型名>        # 老版本命令是 huggingface-cli download
```

一条硬约束：assets 卷必须可写，别用 `:ro` 挂载。

- agent 项跑起来会往 `assets/evalscope-cache/agentx/weka/.../` 里写大约 544MB 的派生缓存（traces.jsonl 展开）和 `.lock` 文件，只读挂载会让 agent 项直接失败；
- assets 目录除了 7.2GB 的资源包本体，额外再留 ≥ 600MB 空间，并且 uid 999 可写（3.1 里那条 `chown 999:999` 顺手就覆盖了）；
- 补 tokenizer 同样要这个目录可写。

复查：再跑一次第五步的 doctor，Tokenizer 那行变成 `✓` 并且显示实际路径，就算好了。

### Q2 连不通

现象：GUI 的「检测连通」变红或转圈不出结果，doctor 的服务连通项不是 `✓`。

处理：宿主机和容器里各测一次。

1. 在服务器宿主机上测，排除服务本身的问题：

```bash
curl -sS http://<服务IP>:<端口>/v1/models        # 应该返回模型列表的 JSON
```

2. 从容器里测，区分宿主机能到、容器到不了：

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
| ✓ | ✗ | 地址是容器视角写错了。逐项核对：一、同机服务是不是监听 `0.0.0.0`（只听 `127.0.0.1` 容器必然连不上，要么改监听、要么改写内网 IP）；二、用了 `host.docker.internal` 但 Linux 上没加 `--add-host=host.docker.internal:host-gateway` → 用 `docker exec ucm-accept-gui python -c "import socket;print(socket.gethostbyname('host.docker.internal'))"` 验证解析，解析不了就换成服务器内网 IP；三、服务器防火墙 / iptables 是不是拦了容器网桥的出站流量 |
| ✓ | ✓ | 那就是工具配置的问题：GUI 页面里确认地址以 `/v1` 结尾，模型名跟 `/v1/models` 返回的完全一致 |

防火墙和其他：

- 工作台打不开 8080 页面：服务器放行 8080/tcp（见 3.4），本机 `curl -I http://127.0.0.1:8080` 区分是容器还是防火墙；
- 有代理的环境：新版本起已经自动把端点主机加进 NO_PROXY 绕行（见 6.1）；还不对劲就兜底清空 `-e HTTP_PROXY= -e HTTPS_PROXY= -e http_proxy= -e https_proxy=`，或者把 `endpoint.no_proxy` 置 `false`（服务必须走代理时）；
- API Key：服务开了鉴权就在 GUI 的「API Key」里填，不落盘。

### Q3 资源包哈希不一致

现象：doctor 报 `✗ 失败 哈希不一致`。

处理：按这个顺序查。

1. 下载截断（最常见）。先核对文件字节数跟 Release 页标的对不对得上；`sha256sum -c` 定位到不一致的文件后，整文件重新下载再校验，校验过了再解压。对 tar.xz 做断点续传（`wget -c`）时，如果中断发生在校验之前、源站又不支持 Range，产物可能静默损坏，大文件建议一次下完马上校验。
2. 就地改过包里的文件。任何对包内文件的修改（哪怕是手工编辑 `dataset_infos.json` 这种看起来像修复的操作）都会破坏 manifest 的 SHA256，doctor 会对每个被改的文件报 `✗ 哈希不一致`，这是预期行为。生产上的修复必须走构建链重新出包，别手工改包。
3. 解压不完整或者磁盘满了。`du -sh /data/ucm-assets` 对一下 Release 页标注的解压后大小（约 7.2GB）。

镜像和资源包要配同一个版本（就是 {{VERSION}} 那一套）。拿旧资源包配新镜像，可能出现 doctor 资产包清单过了、但精度子集一跑就崩的情况，见 Q6。

### Q4 SLA 实测耗时远超预估

现象：SLA 项跑起来远超文档预估。文档上写 SLA 大约 8 分钟，实测完全不是这么回事，耗时 71 分钟，服务慢的时候还会更久。进度条全程都在动，没有卡死，这是正常行为，不是挂住了。

原因：auto_tune 是全梯度扫描，在 2 到 256 并发之间自动搜，那次扫了 13 个并发梯度 × 2 遍，等于 26 次 EvalScope 运行。

处理：

- 现场排期按小时级给 SLA 留窗口，别按 8 分钟排；
- 时间紧就先跑其余 4 项（SLA 本来就默认不勾），SLA 单独找时间跑；
- 可以在「验收项目」的 SLA「配置」里把搜索并发上限调低（`sla.auto_tune.upper`，默认 256），梯度少了就快了，但正式验收得声明这个口径。

### Q5 PDF 组件那一项一直关注

现象：doctor 的 PDF 导出项恒为 `! 关注`。

原因：镜像不内置 weasyprint 和 chromium。

处理：这是预期的，HTML 报告完全不受影响，自包含、可以直接分发。需要 PDF 就在工作台浏览器里打开 report.html 打印。除非验收方明确要求工具内一键 PDF，否则不用管它。

### Q6 精度子集一跑就崩

现象：accuracy 项里 gpqa_diamond（基础问答）或者 general_fc（工具调用）每次运行退出码都是 1、评分是 null，日志（`runs/<任务号>/evalscope/accuracy/<子集>/runN/evalscope.log`）里有这么一行：

```text
TypeError: Value.__init__() missing 1 required positional argument: 'dtype'
```

原因：老资源包里数据集自带的 legacy `dataset_infos.json` 缺 `dtype` 字段，镜像里的 datasets ≥ 4.x 一解析就崩。这个问题定位经过四层排查，构建链里已经修了，{{VERSION}} 资源包不会踩。

处理：换成跟 {{VERSION}} 镜像配套的新资源包，重新解压挂载。别手工改包里的文件：一改就触发 Q3 的哈希不一致，而且手工补丁修不全，补上第一层 dtype 之后会冒出第二层 splits 尺寸的问题。

关联症状：general_fc 评分阶段报 `ValueError: invalid literal for int() with base 10: 'false'`，那是旧镜像里 evalscope adapter 的布尔容错缺陷，构建期已经打了补丁，升级镜像就好。

### Q7 容器 CLI 参数透传

现象：镜像名后面又写了一遍 `ucm-accept` 时报错：

```bash
docker run --rm <挂载与-e同第五节> ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 --doctor --probe   # ✓ 对
docker run --rm <同上> ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 ucm-accept --doctor            # ✗ 报错
# error: unrecognized arguments: ucm-accept
```

原因：容器的入口脚本已经自动把 `ucm-accept --config ... --outputs ...` 拼好了，所以直接传 flags。

处理：镜像名后面直接跟 flags。别拿 `--version` / `--help` 来验证写法对不对，它们因为 argparse 提前退出，看起来正常，不代表写法正确。

<!--FIG:docker-cli-->

### Q8 其他几个容易误读的地方

多轮对话的两个数不一样。

- 现象：summary 里的完成率和 `success_turns` 数值不同，实测是 12 个会话 / 26 轮，完成率 100% 而 `success_turns=12`。
- 原因：完成率是会话级，`success_turns` 是轮级，数值本来就不同。
- 处理：不要当成矛盾，按各自口径读。

执行中断了。

- 现象：容器进程被杀（比如服务器重启）。
- 原因：当前项没跑完。
- 处理：当前项会标记成已取消，已经跑完的项和报告照常落盘到独立的新任务目录；恢复时在 GUI 报告工具栏点「补跑失败项」（或 CLI 使用 `--rerun-from <旧任务号> --items <失败项>`），会自动沿用原报告中已通过项及其原始产物并合并生成新报告。宿主侧 `docker run` 的前台外壳被杀不影响容器里的任务，daemon 托管着。

`--rm` 怎么用。

- 现象：不确定哪些容器该加 `--rm`。
- 原因：`--rm` 的容器退出即清理。
- 处理：第五步的 doctor 自检容器用 `--rm`，退出就清理干净；GUI 这种长驻容器不要加 `--rm`。

退出码（脚本化验收用）。

- 现象：脚本需要按退出码判断结果。
- 原因：不同失败类型对应不同退出码。
- 处理：doctor 失败是 1；`--items` 执行中有选中项失败是 2；全过是 0。

---

## 附录：现网 AI 排障助手与 `pi` / `pi-web` 容器工具箱

无外网客户机房遇到连不通、代理劫持、挂载权限或报错日志不好排查时，可直接复用现网被测 LLM（或单独配置辅助模型）进行离线诊断。

### 1. 浏览器内置「AI 排障助手」（默认即用）

- **默认入口**：页面右下角黑色悬浮按钮 **「AI 排障助手」**，或执行日志栏的 **「AI 诊断日志」**。
- **核心能力**：
  - 宽屏/全屏双栏工作台（支持左边缘拖拽调宽），SSE 流式打字机输出、离线 Markdown 表格与代码高亮、一键复制排查命令、支持 `Ctrl+V` / 拖拽报错截图；
  - 左侧 **「会话」** 自动持久化到 `/data/outputs/diagnostics/sessions/`，刷新不丢记录；
  - 左侧 **「⚙ 设置」** 可单独配置辅助模型并 **「检测连通与工具支持」**、按需勾选 6 项只读诊断工具（网络拨测、存储挂载、现场自检、日志读取、白名单只读文件、导出 Markdown 记录），以及手动开启默认关闭的 **「允许执行 Bash 命令」**（内置超时与高危指令拦截）。
- **兼容与防干扰**：验收压测运行中调用同一被测端点会自动提示防干扰；服务端未开 Tool Calling 时自动降级为「本地采集网络 + 存储 + 日志快照 → 单轮诊断」。

<!--FIG:assistant-->

### 2. 开启容器内置 `pi` / `pi-web` 深度排障工具箱

CI 构建的 Docker 镜像默认内置 `pi`、`pi-web`、UCM 排障 Skill，以及常用网络/存储/中间件排障工具（`curl`、`wget`、`ping`、`dig`、`traceroute`、`nc`、`socat`、`nmap`、`tcpdump`、`ssh`/`sshpass`、`redis-cli`、`psql`、`sqlite3`、`htop`、`strace`、`jq`、`tmux` 等）。

需要时在 `docker run` 加上 `--with-pi` 并映射 `8081` 端口：

```bash
docker run -d --name ucm-accept-gui \
  -p 8080:8080 -p 8081:8081 \
  --add-host=host.docker.internal:host-gateway \
  -v /data/ucm-assets:/opt/ucm-accept/assets:ro \
  -v /data/ucm-outputs:/data/outputs \
  -e UCM_BASE_URL=http://<容器视角的被测服务地址>/v1 \
  -e UCM_MODEL=<模型名> \
  ghcr.io/ucm-system/ucm-accept:{{VERSION}}-amd64 \
  --with-pi --gui --host 0.0.0.0 --port 8080
```

- 启动后访问 `http://<服务器IP>:8081`（或在 GUI 排障抽屉顶部点 **`pi-web ↗`**）；
- 也可直接用终端进入 `pi`：`docker exec -it ucm-accept-gui pi`；
- 不加 `--with-pi` 时容器默认静默不占 `8081` 端口；如需最小化纯 Python 镜像，自建时传 `--build-arg WITH_PI=0`。
