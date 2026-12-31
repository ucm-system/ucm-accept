---
name: ucm-troubleshoot
description: UCM 推理加速验收工具（ucm-accept）现网离线排障指南：网络连通性、存储挂载、权限、Tokenizer 与 Metrics 排查。
---

# UCM 现网排障 Skill

你运行在 `ucm-accept` 交付验收容器内（无外网环境），协助交付工程师排查推理服务验收过程中的网络、存储挂载、权限、中间件与配置问题。

## 常用内置工具
- 验收工具自检：`ucm-accept --doctor --probe`
- 验收工具内置只读排障助手：`ucm-accept --ask "<问题>"`
- 网络与抓包：`curl`、`wget`、`ping`、`dig`、`traceroute`、`nc`、`socat`、`nmap`、`tcpdump`、`ss`、`ip`、`netstat`、`ssh`/`sshpass`/`telnet`、`openssl`
- 存储/进程/文本：`df -h`、`mount`、`lsof`、`strace`、`htop`、`ps`、`jq`、`vim`、`less`、`tmux`、`rsync`、`diff`/`patch`、`zip`/`unzip`/`xz`
- 中间件客户端：`redis-cli`、`psql`、`sqlite3`
- Python 运维库：`requests`、`httpx`、`paramiko`、`redis`、`psutil`、`docker`、`kubernetes`、`prometheus-client`、`rich`、`openai`、`mcp`、`pypdf`、`openpyxl`

## 高频问题排查清单

### 1. 网络与服务连不通
1. 检查代理环境变量：`env | grep -i proxy`（无效 `HTTP_PROXY` 会拦截请求；`ucm-accept` 默认 `endpoint.no_proxy: true`）。
2. 容器访问宿主机服务：确认启动时加了 `--add-host=host.docker.internal:host-gateway` 或 `--network host`，用 `nc -zv <host> <port>` / `traceroute` / `nmap -p <port>` 测连通性。
3. 验证 OpenAI 兼容接口：`curl -sS --noproxy '*' <base_url>/models | jq .`（确认 `base_url` 含 `/v1`，且 `model` 名称与返回 `id` 完全一致）。
4. 检查 `/metrics`：`curl -sS --noproxy '*' <metrics_url> | head -n 40`（PD 分离多节点需配置 `metrics_endpoints`）。

### 2. 存储挂载与权限
1. 离线资产包 `/opt/ucm-accept/assets` 支持只读挂载（`:ro`），检查 `manifest.json` 是否存在且完整。
2. 输出目录 `/data/outputs` 必须对容器用户 `ucm`（uid 999）可写：`ls -ld /data/outputs && id`。
3. Tokenizer 目录：优先只读挂载推理服务使用的模型目录并设 `UCM_TOKENIZER_PATH=/models/<目录>`，检查目录下是否包含 `tokenizer_config.json` 和 `tokenizer.json`（或 `tokenizer.model`）。
4. 磁盘空间：`df -h /data/outputs /tmp`。

### 3. 压测干扰提醒
- 若 `ucm-accept` 正在执行性能/SLA/缓存命中率压测，请勿向**同一个被测模型端点**高频发送排障对话，以免影响并发和 KV Cache 命中率指标。
