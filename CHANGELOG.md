# Changelog

## 2.0.0 — 2026-12-31

### Added

- **内置现网离线 AI 排障与闭环验收 Harness（`ucm_accept/harness/`）**：
  - 分层轻量纯 Python Agent 架构（`types.py` / `tools.py` / `context.py` / `loop.py` / `vdbench.py`），直接复用现网 OpenAI 兼容推理服务（或独立辅助模型端点），无外网可用。
  - **12 项内置工具**：网络连通与 `/metrics` 拨测（`check_network_connectivity`）、存储挂载与权限检查（`check_storage_mounts`）、现场自检（`run_doctor`）、运行日志过滤（`read_recent_logs`）、白名单只读脱敏读文件（`read_file`）、受控导出诊断报告（`export_diag_note`）、**闭环验收配置/执行/报告分析**（`configure_acceptance`、`run_acceptance_test`、`read_acceptance_report` — 同端点自动阻塞防压测干扰）、**vdbench 存储压测与慢盘根因分析**（`run_vdbench`、`analyze_vdbench_result`），以及**默认关闭、可手动开启的 `run_bash`**（内置超时与高危破坏指令拦截）。
  - **无 Tool Calling 自动降级与视觉降级**：推理服务未开 `--enable-auto-tool-choice` 时自动退化为「本地采集网络 + 存储 + 日志快照 → 单轮诊断」；纯文本模型收到截图时给出清晰提示。
- **Web GUI 宽屏排障工作台 + 流式打字机 + 代码高亮**：
  - 右下角「AI 排障助手」悬浮入口与日志栏「AI 诊断日志」快捷入口，支持宽屏（`1040px`）/ 左边缘拖拽调宽 / 一键全屏；
  - 左侧「会话 / ⚙ 设置」双栏（多会话磁盘持久化、模型独立配置、连通与工具支持检测、内置工具逐项勾选、默认关闭的 Bash 开关）；
  - 原生 OpenAI SSE 流式 `ChatClient.chat_stream()` + 60fps 平滑打字机渲染、离线 Markdown 表格与代码语法高亮（一键复制）、Ctrl+V / 拖拽截图粘贴。
- **CLI 排障助手（`rich` 增强）**：
  - 新增 `--assistant`、`--ask`、`--image`、`--assistant-url/--assistant-model/--assistant-api-key`、`--allow-bash` 与交互菜单 `[H]`；
  - 支持 `/help`、`/new`、`/reset`、`/doctor`、`/probe`、`/tools`、`/bash on|off`、`/image`、`/export`、`/exit`，检测到 `rich` 时自动启用流式 Markdown 与表格美化。
- **Docker 多架构镜像内置 `pi` / `pi-web` + OpenJDK 17 + `vdbench 50407` + 现网排障工具箱**：
  - 默认 `WITH_PI=1` 与 `WITH_VDBENCH=1`（支持 `--build-arg` 置 `0` 构建精简版），原生支持 `linux/amd64` 与 `linux/arm64`（ARM64 自动源码编译 `vdbench` `aarch64.so`）；
  - 预置 `ucm-troubleshoot` 与 `vdbench-storage` 两个排障 Skill；`--with-pi` / `UCM_ENABLE_PI=1` 按需后台拉起 `pi-web`（默认 `8081`）；
  - 内置 `curl`、`wget`、`ping`、`dig`、`traceroute`、`nc`、`socat`、`nmap`、`tcpdump`、`ssh`/`sshpass`、`redis-cli`、`psql`、`sqlite3`、`htop`、`strace`、`jq`、`tmux` 等常用排障工具及常用 Python 运维库。
- **文档与 GitHub Pages 同步升级**：更新 `README.md`、三形态 Pages 指南草稿与 `scripts/capture_gui.py`（新增 `assistant` 自动截图）。

## 1.7.2 — 2026-12-31

### Fixed

- **多轮明细表状态列与 CI 门禁修复**：在多轮对话全量明细表中保留「状态」列，全量 233 项单测与 Release 门禁通过。
- **GitHub Pages 截图脚本与文档全面同步**：同步 `capture_gui.py` 按钮选择器（`#btn-probe` / `打包 ZIP`）与共享临时输出目录；全面更新 `README.md`、三形态指南及首页 GUI/报告预览截图至 v1.7 新版等高分栏工作台。

## 1.7.1 — 2026-12-31

### Added

- **多轮对话全量指标与明细表补齐**：`run_multiturn()` 完整提取 EvalScope `benchmark_summary.json` / `benchmark_percentile.json` 的输出吞吐（tok/s）、RPS、TTFT avg/P90/P99、TPOT avg/P90/P99、总延迟 P90/P99 与平均输入/输出 tokens（stdout 无表格时自动回退读输出目录 JSON）；单场景与多场景统一渲染完整明细表。
- **验收报告可视化升级**：顶部新增吸顶章节快捷导航条（打印自动隐藏），指标卡片增加色条与等宽排版，表格增加斑马纹、悬停高亮，基础性能表新增 RPS 列与吞吐热力占比条；全部 5 个测试章节统一展示 UCM 分层缓存堆叠条、Connector 明细表、MemCache/Mooncake 存储层表与多节点逐端点明细。
- **对比报告核心加速收益与 Delta 列**：双结果对比时顶部新增「核心加速收益卡片」（峰值吞吐、TTFT avg、TPOT avg、多轮吞吐），基础性能与多轮对话对比表自动追加「变化（A vs B）」红绿徽标列，并补齐多轮吞吐/TTFT/TPOT 对比行。

## 1.7.0 — 2026-12-31

### Changed

- **基础性能、多轮对话、Agent 场景取消阈值判定（跑完即通过）**：`perf`、`multiturn`、`agent` 三项正常执行完成即判 `PASSED`（吞吐、时延、成功率、每会话请求数、是否降级 smoke 仍如实写入摘要与报告），仅保留 SLA 自动调优与精度一致性两项的验收阈值判定。
- **Metrics 端点填写示例优化**：GUI「Metrics 端点」输入框补充清晰格式示例（`如 10.0.0.1:8000, http://10.0.0.2:8000/metrics`）与悬停说明，方便 PD 分离多 P 节点与存储节点配置。

## 1.6.6 — 2026-12-31

### Added

- **左右等高分栏工作台与可视化 5 步引导（Web GUI）**：
  - 左侧全量平铺操作与设置（移除隐藏的 `⚙` 齿轮抽屉与重复报告署名表单），右侧默认加宽且与左侧严格等高展示实时状态/进度与执行日志；运行态自动隐藏静态结论卡减少重复信息，底部全宽展示验收报告与结果对比；
  - 顶部新增 5 步实时引导步骤条与下一步高亮 CTA；新增 **「全量验收」** 预设（与「快速冒烟」「标准验收」并排，实时展示预计总耗时与内存提醒）；
  - 报告工具栏新增 **「编辑交付信息」**（`POST /api/runs/{run_id}/meta`）支持验收后补填客户/硬件/UCM 版本并即时重渲染报告；「导出 PDF」离线自动回退浏览器打印 PDF；报告页尾新增「09 现场交付确认」客户/交付方签字栏。
- **多源 / 分层 / 存储层 Metrics 采集与报告可视化（参考 Argus `aisbench-prefix` v0.4.3）**：
  - 同端口自动识别 **`ucm:*` 分层命中率**（Connector HBM / UCM / 未命中，以及 Cache / Posix / YuanRong DRAM & SSD 拆分）；
  - 在 `metrics_endpoints` 中填入 **MemCache MetaService / Mooncake master** 端点时自动采集 Get Key 级存储层命中率（MemCache 自动优先聚合序列防 per-rank 双倍计数）；
  - `config.yaml` 支持可选 `endpoint.custom_metrics`（`counter` / `gauge` / `ratio`）与 Bearer Token 透传；报告自动渲染 UCM 分层堆叠占比条、存储层表、多节点逐端点明细，多结果对比页同步汇总。
- **日志体验升级**：
  - 前端日志展示上限由 `1,000` 行提升至 **`8,000` 行**（后端内存环形缓冲 `20,000` 行，下载直读完整 `run.log`）；
  - 新增显式「自动跟随最新」开关与「↓ 回到最新日志」悬浮按钮、按测试项/日志级别/关键词实时筛选、全屏模式右上角醒目 `✕ 退出全屏 (ESC)` 按钮与遮罩点击退出、非 HTTPS 内网剪贴板复制回退；移除多余的日志折叠按钮。
- **现场自检补盲与 SOP 手册**：
  - `--doctor` 新增磁盘剩余空间预检、可用内存预检、模型 `max_model_len` 与压测输入长度匹配校验、系统代理状态检查；资产包解压前新增 2 倍磁盘空间预检；
  - 新增一线交付手册 `docs/field-sop.md`（出差前物料清单、现场节奏、故障排查决策树与指标解读）。
- **GitHub Pages 站点体验升级与离线指南导出**：
  - 站点新增版本号与资产包版本徽标、顶部关键词搜索、每段命令一键复制按钮、截图点击放大（Lightbox）、跨 Tab 深链接、移动端宽表滚动与打印样式；
  - 自动构建 base64 内嵌图片的 **`ucm-accept-guide-offline.html` 离线单文件指南**供无外网机房下载。

### Fixed

- **性能 0% 成功率解析失真**：严格区分 `Success Requests` 缺失与真实 `0`，不再把全量失败（0% 成功率）静默改写为 100% 成功；`PerfPoint.success_rate` 在 `requests == 0` 时返回 `0.0`。
- **`tokenizer.py` 软链写回只读/校验资产包**：`_patch_null_template` 写前先断开软链再写本地副本，避免破坏资产包 SHA256 或在 Docker `:ro` 下静默失效。
- **补跑合并沿用项产物缺失**：`--rerun-from` / GUI「补跑失败项」合并时同步硬链/复制沿用项的 `evalscope/<key>` 与 `items/<key>.json`，修复报告断链与归档 ZIP 缺失原始数据；`'canceled'` 状态纳入补跑范围，停止任务增加二次确认。
- **AgentX traces 离线识别与导入后即时刷新**：`find_sdk_snapshot` / `find_agentx_traces` 兼容平铺目录、嵌套目录、`hub/datasets/` 与 `evalscope-cache/agentx/` 多种离线布局；资产包导入完成后即时刷新 AgentX 下拉框标签。
- **GUI 日志重复追加、API Key 静默清空与安全加固**：修复 `/api/log` 空闲轮询 `offset == len(lines)` 全量重复返回 Bug；暴露 `has_api_key` 防止探测/执行清空预置密钥；统一 `_safe_run_dir` 防路径穿越，`/api/report/bundle` 改为临时文件流式返回防 OOM，修复 `innerHTML` XSS；修复「快速冒烟」预设未关闭 SLA 与未改 Agent 时长的问题。
- **引擎稳定性与报告排版**：子进程主进程退出后 3 秒宽限防孙进程占管道挂死、尾部环形日志防丢摘要、修正多轮外层超时与精度单请求超时语义、`write_text_atomic` 唯一临时名防 Windows 并发冲突；修复 PDF 跨页空白、打印自动展开复现命令、对比图纵轴从 0 起步与图例换行；`AcceptanceReport.from_dict` 补读 `version`。
- **Pages 与文档纠偏**：引入 `{{ASSETS_VERSION}}`（读取 `packaging/assets-manifest.json`）修复 v1.6.5+ 指南资产包下载 404；临时 `guide-pack/` 与 mock 输出移出 `site/` 不再上线；统一 `:ro` 挂载说明与中断恢复文档，修复 `<org>/<repo>` 占位符与 `docs/offline-build.md` 断裂代码块。

## 1.6.5 — 2026-12-30

### Added

- **逐项 / 逐组 / 逐轮 HBM 与外部缓存命中率统计（`ucm_accept/metrics.py`）**：
  - 自动识别推理服务 `/metrics` 后端类型（vLLM / SGLang / GPT-Zero，支持 PD 分离多节点 `endpoint.metrics_endpoints` / `--metrics-endpoints`）；
  - 在每一项测试、性能每个并发点、多轮每个场景以及**精度测试的每一轮、每一个数据集**前后分别抓取增量差分，完整展示在 HTML 验收报告与多结果对比页中。
- **AgentX 1M (`full`) 与 `256k` 变体按上下文长度自动选择**：`agent.dataset_variant` 支持 `auto`（≤256K 选 `256k`、>256K 选 `full` 1M 全量）/ `256k` / `full`（别名 `1m`），GUI 与 CLI 均支持选择，资产包清单明确声明双变体。
- **CLI 与 GUI 功能全面对齐**：
  - 非交互新增 `--smoke`（快速冒烟预设）、`--compare RUN1,RUN2...`（多报告对比）、`--bundle [PATH]`（zip 打包归档）、`--agent-variant`、`--force-smoke`、`--metrics-endpoints`、`--no-metrics`、`--verify-ssl`、`--use-proxy`、`--company`/`--operator`/`--hardware`/`--inference-engine`/`--ucm-version`；修复 `--item --rerun-from` 合并；
  - 交互菜单补齐多组压测增删改（`[C]->[1]`）、恢复标准默认（`[C]->[R]`）、保存 YAML（`[C]->[W]`）、服务/指标/环境署名与即时探活（`[S]`）、Agent 完整参数（`[C]->[5]`）、历史补跑合并（`[M]`）及任意历史报告导出（`[E]`）。
- **精度一致性分级阈值放宽**：默认一致性阈值放宽至 `3.0 pp`（`excellent_threshold: 0.01` / `stability_threshold: 0.03` / `fail_threshold: 0.05`），分级展示「优秀（<1.0pp）/ 良好（1.0–3.0pp）/ 关注（3.0–5.0pp）/ 超差（>5.0pp）」，仅偏差超过 `5.0 pp` 才判超差不通过。
- **CI 离线资源包直链复用**：`packaging/assets-manifest.json` 增加 `assets_version` 锚定版本，数据集未变更时 `release.yml` 直接链接复用历史 Release 资源包（零下载、零重复上传，发布耗时从 60+ 分钟降至秒级）；`assets.yml` 改为手动触发；`Dockerfile` 改用 `COPY --chown` 消除 `/opt/venv` 镜像层重复（减重约 413 MB）。

### Fixed

- **只读挂载（`:ro`）与 100% 离线加载修复**：
  - 精度测试优先定位资产包内 `datasets/accuracy/<name>/` 物化镜像（及 `ACCURACY_REPO_IDS` 快照映射），布置到运行目录临时可写区（Linux 零拷贝符号链接、跳过 `dataset_infos.json`、为 `general_fc` 自动补 `default_test.jsonl`），并将 `--dataset-dir` 与 `HF_DATASETS_CACHE` 指向运行期可写缓存、跑完自动清理，彻底解决 Docker `-v assets:/opt/ucm-accept/assets:ro` 报 `Errno 30 Read-only file system` / `PermissionError` 以及打包 zip 膨胀问题；
  - 多轮 ShareGPT 场景自动解析资产包内 `swift--sharegpt` 离线 JSONL 传入 `--dataset-path`，零网络秒级加载。
- **报告自动刷新与多轮精度展示**：修复任务结束后前端报告未自动刷新的竞态；精度报告支持任意轮数（不再硬编码仅显示前两轮）；修复部分数据集失败时一致性卡片误标「需关注」的问题。
- **进度条倒退与表格行吞没**：收紧 `parse_tqdm_progress()` 避免将 EvalScope 汇总表行尾 `100.0%|` 误判为 `0%` 进度条，并强制单步进度单调递增。
- **pages 截图链路 fail fast**：`capture_gui.py` 验收结论轮询 300s 耗尽后不再静默继续（此前任务被启动前弹窗拦截时会拖到对比面板才报无关的 `select_option` 超时），改为在根因处显式报错并附当前 verdict 文本。
- **Release 发布兼容组织级只读 GITHUB_TOKEN 策略**：publish 步骤改用 `RELEASE_TOKEN` secret（缺省回退 `github.token`），避免组织禁用 workflow 写 contents 后发布 403 `Resource not accessible by integration`。
- **GUI 响应速度与排版打磨**：`/api/assets/status`、`/api/doctor` 及 CLI `[P]` 菜单默认采用毫秒级快速体积校验（6.4 GiB 资产包从 15s+ 降至 <30ms），导入与 CLI `--doctor` 保持全量 SHA256；修复 SLA 达标卡片颜色被图表循环覆盖、单点 SVG X 轴刻度重复、报告概览行号不统一、长路径中文断词及按钮换行等细节。

## 1.6.4 — 2026-12-29

### Added

- **精度测试并发数参数（`accuracy.eval_batch_size`）**：默认值 `16`，透传给
  `evalscope eval --eval-batch-size`（EvalScope 原生默认为 `1` 串行），显著缩短精度验收耗时；
  GUI 精度面板与 CLI 配置菜单均支持调整。
- **实机启动前预检**：实机模式运行前自动探测服务连通性与模型名匹配，并拦截未安装 `aiperf` 时的
  AgentX 启动；`--doctor --probe` 与 `/api/probe` 在启用 `general_fc` 时轻量探测工具调用能力并给出
  非阻断告警；`doctor` 新增 AgentX traces 与精度离线快照检查。
- **一键预设与执行前确认摘要**：GUI 与 CLI 均新增「快速冒烟（2 分钟）」预设（小上下文 / 抽样 5 条 /
  Agent smoke），启动前展示摘要确认，避免误配参数长时间空跑。
- **AgentX 内置数据集选择器与 smoke 开关**：将原无作用的自由文本框改为 `auto / 256k / full` 变体
  选择器（标注资产包是否内置）+ 可选自定义 traces 路径 + 「强制降级 smoke」复选框。
- **分卷末尾缺卷校验**：`assetpack.merge_parts()` 支持 `.part-XX-of-YY` 命名及 `<merged>.parts`
  元信息文件，无 `.sha256` 也能发现末尾缺卷；复用已有合并文件前先校验大小与 SHA256。
- **`.gitattributes` 行尾固化**：内置数据集 / chat 模板 / shell 脚本固定 LF，避免 Windows 检出后
  触发 SHA256 校验不一致。

### Fixed

- **Tokenizer 必填拦截与 Windows 绝对路径识别**：勾选 `perf / multiturn / sla / agent` 时强制要求
  配置 Tokenizer（前后端、`config.validate()`、`doctor`、SLA 引擎全链路拦截），并修复 Windows 盘符
  绝对路径（如 `D:\...`）被误判为模型 ID 的问题。
- **GUI 配置校验与并发竞态**：`_apply_payload()` 改为增量克隆应用并统一调用 `config.validate()`；
  加锁修复并发双击 `/api/run` 的 TOCTOU 竞态（稳定返回 `200 / 409`）；越界/负数/非法字符串直接返回
  中文 400 错误而非静默截断；启动失败改用页面内固定错误条。
- **运行时与对比报告 Bug**：修复 SLA `run_sla_native()` 调用不存在的 `point.meets()` 导致的
  `AttributeError`；修复 `compare.py` 中 TTFT 单位未除以 1000、`0%` 成功率显示为 `—` 及 SLA 结论
  读取不存在字段；GUI PDF 导出统一复用 `report.export_pdf()`；修复 `report_meta` 回显与防覆盖、
  `multiturn` 默认轮次被篡改、`accuracy.limit` 清空无效、`cli` 多组压测被抹掉及 `--sla-mode verify`
  死选项；`chat.py` 模型名不匹配时返回 `connected=False` 并兼容字符串 `max_model_len`。

## 1.6.3 — 2026-12-22

### Fixed

- **AgentX 阶段进度跳变**：Warmup 结束时的 `Processing Records 0/N` 被误判为最终汇总阶段，
  映射到 94% 后被全局单调取大锁死，导致整个 Profiling 采样阶段停在 94%。现改为按阶段状态机
  推进：Warmup 的 `Processing Records` 归入预热收尾（18%–20%），仅当压测采样已过半/结束后的
  `Processing Records` 才进入最终汇总（94%–99%）；旧阶段晚到的进度条忽略，阶段切换时立即
  刷新步骤文案。

## 1.6.2 — 2026-12-22

### Fixed

- **AgentX 进度显示**：AgentX 的数据集重建阶段（`WekaTraceLoader: reconstructed X/Y`）与
  AIPerf `--ui simple` 的进度条格式（`Profiling: 23% |...|` / `Processing Records: 12/34 |...|`）
  此前未被进度解析识别，界面长时间停在 0% 且进度条行会刷普通日志。现按阶段映射到项内进度
  （数据集重建 0–15%、预热 15–20%、压测采样 20–90%、收尾 90–94%、汇总记录 94–99%，完成后
  100%），并在步骤文案显示中文阶段与实际百分比/请求数；Profiling 到 100% 不再提前显示整项完成。

## 1.6.1 — 2026-12-22

### Changed

- **文档/UI 与发布产物对齐（补齐 1.6.0 tag 之后的修复）**：
  - GUI 报告展示「客户/公司名称」与「测试执行人」字段（此前 ⚙ 面板可填写但报告不显示）；
  - 导入离线资源包后页面顶部 tokenizer 区域自动切换到「使用内置模型」并选中匹配项；
  - 三份操作指南对齐当前 GUI 实际控件名（「验收项目」开关/每项「配置」/「执行勾选的验收测试」/「查看任务」），
    每形态顶部增加「先看这里（最短路径）」；修正 Docker CLI 镜像 tag（`-amd64`）、Windows zip 文件名、
    容器内 `--report` 路径、资源包体积/文件数与 tokenizer 数量等文档错误；
  - Release 工作流新增资源包复用：资源清单/下载脚本/模板未变化时直接复用上一版本 `ucm-assets-*.tar.xz`
    （校验 SHA256 后改名），纯 GUI/文档补丁版本无需重复 60 分钟下载压缩资源包；
  - **修复 wheel/Docker 安装包漏打 `resources/web/index.html`**：`pyproject.toml` package-data 补齐
    `resources/web/*.html`，并在 CI/Release 的 wheel 安装校验与 Docker 镜像校验中增加静态页存在性检查，
    避免 pip/容器形态下浏览器 GUI 启动报 500。

## 1.6.0 — 2026-12-21

### Fixed

- **内置 tokenizer 缺 chat_template（issue #8）**：17 个内置 tokenizer 中 DeepSeek-V4-Flash / V4-Pro
  上游本身不带模板，Kimi-K3 / K3.1-Pro / K2.7-Code 还缺 `tokenization_kimi.py`、`tiktoken.model`
  等自定义 tokenizer 辅助文件。`scripts/fetch_datasets.py` 构建时自动补同族官方模板并下载 Kimi
  辅助文件；运行时对自定义 tokenizer 缺模板也会在运行目录生成兜底覆盖（不修改只读资产包）。
- **资源包改用 xz 压缩**：`ucm-assets-*.tar.xz`（`XZ_OPT="-T0 -6"`），体积较 gzip 进一步缩小
  （v1.5.9 gzip 包 1.42GB 未超 2GB）；导入端自动识别 `.tar.xz` / `.tar.gz` 并单遍流式解压。
- **GUI 验收进度可见（issue #9）**：新增结构化进度（`/api/progress`、`/api/state.progress`）、
  前端进度面板（当前测试项/步骤/总进度条/逐项状态卡片）、日志测试项前缀与着色；解析
  EvalScope tqdm 心跳日志持续更新百分比（心跳间隔降到 10s），修正多场景多轮 overall 回跳。
- **Agent 报告完整指标与原始产物链接（issue #10）**：解析并展示 `agentx_summary.json` 全部指标块
  （延迟分位、TTFT/ITL、吞吐、token 统计、错误摘要）；`/api/runs/{run_id}/files/...` 安全提供
  原始产物，报告注入 `<base>` 后 GUI 内链接不再 404；报告区支持切换历史 run；上下文显示
  `654,848 (640K)` 格式。
- **AgentX 内存预检与 OOM 处理（issue #11）**：执行前检测可用内存（Linux/cgroup/Windows），
  低于 12GB 默认拒绝标准 256K 并给出可读提示；按可用内存自动设置 `WEKA_PARALLEL_WORKERS`
  （低内存串行重建）；检测到 OOM 迹象后主动终止挂起子进程并给出明确失败原因。
- **文档**：三份操作指南显著标注 Windows/低内存执行机的 12GB 内存要求与低内存时的测试范围；
  站点首屏调整为「服务器容器部署 + 浏览器访问」；新增进度面板、Agent 配置、历史任务截图。

## 1.5.9 — 2026-12-10

### Fixed

- **多轮对话绕过 tokenizer 回落（v1.5.8 复验时发现）**：1.5.8 给 perf / SLA / Agent 加了
  「配置路径不存在就回落到资产包内置 tokenizer」，但多轮那条路径直接读配置值、没走
  `_tokenizer()`，旧式写死路径的配置下多轮仍然起不来。已改为统一走 `_tokenizer()`，
  并补了一条回归测试（多轮参数必须拿到回落后的 tokenizer）。
  容器实测：旧式写死路径 + 资源包挂在非默认位置 → 告警并改用内置 tokenizer，多轮通过。


## 1.5.8 — 2026-12-09

### Fixed

- **tokenizer 路径写死，资源包换个位置就起不来（v1.5.7 复验时发现）**：离线配置模板把
  `perf.tokenizer_path` 写死成 `/opt/ucm-accept/assets/tokenizers/...`；资源包按文档导到
  应用同级 `assets/` 或 `~/ucm-assets` 时该绝对路径不存在，工具会把死路径交给 EvalScope，
  perf / multiturn / agent 全部起不来。
  - 模板改为相对路径 `tokenizers/Qwen2.5-0.5B-Instruct`，按资产包实际位置解析
    （`UCM_TOKENIZER_PATH` 仍可覆盖）
  - 编排层新增回落：配置路径不存在时按被测模型名在资产包 `tokenizers/` 下找内置
    tokenizer 并告警；找不到才保留原值，报错仍指向配置本身

## 1.5.7 — 2026-12-09

### Fixed

- **AgentX 离线不可用（P0，v1.5.6 实测发现）**：资源包只随附 `full` 变体 traces，
  目标上下文 ≥128K 时工具却选 `256k` 变体、且不把本地 traces 传给 AgentX ——
  结果 AgentX 去 ModelScope 在线解析仓库，内网/离线必然失败；即便手工指到 `full`
  的 1.8 GB traces，aiperf 整文件加载在 16 GB 机器上直接 OOM。
  - 编排层自动定位资源包内 AgentX traces 快照并传 `--dataset-path`（离线直读，
    跳过 ModelScope 在线探测）；目标变体缺失时退回可用变体并明确告警
  - `AgentParams.variant` 支持显式指定变体，引擎不再只按目标上下文推导
  - 组包脚本 `scripts/fetch_datasets.py` 改为 `full` + `256k` 两个变体都拉
    （此前只拉 full，资源包里 256k 目录是空的）
  - 实测：256k traces（544 MB）+ 本地直读，离线（挂死代理）跑完 AgentX，
    17 分钟，AgentX 服务级成功率 100%

## 1.5.6 — 2026-12-09

### Fixed

- **no_proxy 直连一发真实请求就崩（P0）**：v1.5.5 把 `urlopen(..., context=...)` 的写法
  照搬成 `OpenerDirector.open(..., context=...)`，而 opener.open 并不接受 context 关键字
  ——结果是**所有真实 HTTP 请求（检测连通 / `--doctor --probe` / 对话）直接 TypeError**，
  浏览器与无代理环境同样中招。SSL 上下文改由 `HTTPSHandler` 传入；新增真正发请求的
  回归测试：环境挂着打不通的代理时 `no_proxy=true` 仍直连成功，`no_proxy=false` 对照被拦
- **GUI 精度项文案**：仍写着已下线的 BFCL-v3，改为 General-FunctionCalling

### Changed

- **文档站重写**：修掉行内渲染吞字（反向引用被写坏成裸控制字符）、表格整张丢失、
  占位符外泄；截图改为按步骤内嵌，新增「检测连通 / 现场自检 / 打包下载」三张真实截图；
  Docker 终端图改拉官方版本化镜像；三份操作指南按口语化重写、版本统一 `{{VERSION}}`；
  站点生成后自检（控制字符 / 占位符 / 断图任一出现即构建失败）

## 1.5.5 — 2026-12-09

### Added

- **验收端点自动绕过系统代理（no_proxy）**：现场 HTTP_PROXY 把验收请求拦去网关
  （504，用户实测）——ChatClient 改空 ProxyHandler 直连；evalscope 子进程把端点主机
  + localhost 注入 NO_PROXY（数据集在线下载仍走代理）；`endpoint.no_proxy: false` 可关
- **应用图标**：复刻网页 favicon 设计生成多尺寸 app.ico/app.png（Windows exe 图标 +
  Linux desktop + 生成脚本 `scripts/make_app_icon.py` 入库）

### Changed

- **资源包导入解压默认目录**：打包态默认应用同级 `assets/`（自动发现免配置，不可写
  回退 ~/ucm-assets）；源码态不变
- **日志行编码兜底**：evalscope 表格的 Unicode 制表符转 ASCII + GBK 无法编码的残留
  字符替换为 `?`——GBK 终端/查看器不再出现乱码（GUI 日志面板、CLI 控制台、run.log
  全路径生效）

### Fixed

- **GLIBC 阻塞（Linux 包）**：构建机钉 ubuntu-22.04（v1.5.1 起）
- **AgentX 冻结态崩溃**：launcher `-m <module>` 直通 + aiperf 收集进冻结包 +
  `AIPERF_SERVICE_WINDOWS_TCP_*` 高位端口窗（Address in use 规避）
- **精度 gpqa/general_fc**：资源包 dataset_infos.json 补 dtype + 递归移除 legacy
  splits 段（四层定位，容器盲测全程留证）

## 1.5.4 — 2026-12-08

（v1.5.4 = v1.5.3 + GLIBC/精度/AgentX 修复批；win 盲测修复批见 1.5.2 后续条目）

## 1.5.3 — 2026-12-08

### Fixed

- **general_fc 布尔容错（容器盲测第三层缺陷）**：数据集 GeneralFunctionCall-Test 的
  should_call_tool 字段为字符串 "True"/"False"，evalscope 1.15.0 adapter 直接 int()
  触发 ValueError。新增 `scripts/patch_evalscope_runtime.py` 构建期适配补丁（幂等），
  接入全部四个构建面（products.yml / release.yml / build_windows.ps1 / Dockerfile）
- **资源包 dataset_infos 补丁补齐第二层**：除 dtype 外同时移除 legacy splits 段
  （无计数量，datasets>=4.8 verify_splits 以 expected=0 对实际样本校验必崩）

### Fixed

- **gpqa_diamond / general_fc 精度崩溃真根因修复（v1.5.2 修复未生效，容器盲测定位）**：
  数据集仓库自带的 legacy `dataset_infos.json`（由老版 datasets 生成，Value 特征无
  dtype）被 datasets>=4.x 解析时触发 `Value.__init__ missing dtype`——容器实测
  datasets 4.8.4 + pyarrow 21.0.0 下必现；gsm8k/longbench 无 legacy 元数据故不受影响。
  修复：`fetch_datasets.py` 在资源包组装后递归给所有 dataset_infos.json 的 Value 特征
  补 `"dtype": "string"`（对所有 datasets 版本免疫）；本地以 datasets 4.8.4 +
  补丁后缓存实测 gpqa_diamond 加载出报告，崩溃消失

## 1.5.2 — 2026-12-08

### Fixed

- **Windows 盲测修复批（20 项问题闭环）**：
  - **AgentX 秒崩**：引擎环境强制 PYTHONUTF8/PYTHONIOENCODING——aiperf 的 UTF-8 输出
    在 Windows cp936 控制台触发 UnicodeEncodeError 秒崩（错误信息随之变 U+FFFD 乱码）
  - **gpqa_diamond / general_fc 全崩（Value.__init__ missing dtype）**：初始修复方向
    （预热环境钉 pyarrow==21.0.0）经容器实测**未生效**——真实根因是数据集仓库自带的
    legacy dataset_infos.json（Value 无 dtype）被 datasets>=4.x 解析时崩溃，
    1.5.2 在 v1.5.3 修复（见下）
  - 报告版本字段写死 1.2.0 → 跟随包版本
  - 「打包下载」按钮改同页导航（window.open 被弹窗拦截静默吞掉）
  - 批量任务失败时总体进度收口到 100%（曾停在 81.6%）
  - GUI 首次勾选内置模型下拉不出现（状态未加载即切换）；/api/report 404 改 200 占位页
    （消除首屏 console 报错）；GUI 启动输出 flush（冻结 exe 缓冲导致无输出）；
    tokenizer 占位符平台化

## 1.5.1 — 2026-12-08

### Fixed

- **Linux 捆绑包 GLIBC 兼容性（盲测阻塞级）**：构建机 ubuntu-latest 的 glibc 高于
  Ubuntu 24.04 目标环境，内置引擎全部秒败。Linux 构建（deb/rpm/tar）钉到 ubuntu-22.04
  （glibc ≤2.35），向下覆盖 22.04/24.04
- **安装态配置不被读取**：deb/rpm 安装到 /etc/ucm-accept/config.yaml 后该文件完全无效——
  现在存在即作为默认配置源（深合并覆盖包内配置）
- **现场环境变量注入生效**：UCM_BASE_URL / UCM_MODEL / UCM_OUTPUTS / UCM_TOKENIZER_PATH
  在内置默认配置中接入（此前仅 offline 模板支持，内置配置为硬编码）
- **Tokenizer 菜单校验**：全量列出（不再截断 12 个导致隐藏项无法选择）；编号越界明确报错；
  q/quit/exit 取消；误输入不再被当作 hub id 静默接受
- **交互菜单 EOF 死循环**：stdin 关闭（管道/重定向）时优雅退出并提示 --items 非交互方式
- **run.items 逗号串归一化**：用户手写 `items: perf,multiturn` 不再按字符迭代
  （曾致菜单范围渲染成 "、p、e、r、f…"）
- **资源包补默认被测模型 tokenizer**：Qwen/Qwen2.5-0.5B-Instruct 加入预热清单
- **dataset_infos 补丁补齐 splits 层**：legacy 格式的 splits 段在配置层级（无
  dataset_infos 包裹）且无计数量——仅清顶层不够，datasets>=4.8 verify_splits 仍崩；
  补丁改为递归移除任意层级 splits 键（容器盲测复测定位，本地 4.8.4 崩溃路径
  双探针验证 gpqa/general_fc 均正常出报告）
- **资源包下载链接自适应**：Release 徽标/命令按「是否分卷」生成（--assets-parted），
  包体 <2GiB 时整包直下，不再指向不存在的 part-00（404）
- **Linux CLI 回测修复批（ubuntu-22.04 重建包）**：
  - frozen 包补收集 aiperf（此前缺失 → AgentX 项必败且 agentx 插件注册链断裂）
  - offline 配置模板 report_dir 默认 /data/outputs → ./outputs（未配置现场启动即
    PermissionError 崩溃；容器场景由 UCM_OUTPUTS 注入 /data/outputs）
  - doctor 文案去重（"打包内置（打包内置）"）

### Known Limitations

- PDF 导出依赖宿主机 chromium / weasyprint，deb/exe 包不内置；HTML 报告不受影响
- 内置引擎的 doctor 版本自检无法预判 GLIBC 兼容性（构建机已钉 22.04 规避）

## 1.5.0 — 2026-12-07

### Changed

- **精度「工具调用」项换为 EvalScope 原生 General-FunctionCalling（`general_fc`）**：
  BFCL-v3 依赖独立的 bfcl-eval 包（与 numpy/pyarrow 存在交叉版本约束，需 wheelhouse 现场补装），
  不符合验收工具「交付形态开箱即用、测试口径标准化」的要求。general_fc 为 EvalScope 内置
  适配器：零额外依赖、静态匹配不执行工具、无沙箱需求，数据集随资源包预热
  （`evalscope/GeneralFunctionCall-Test`）。
  随之：bfcl-eval 从构建/离线包全链路移除（products.yml / wheelhouse / bfcl-eval-deps.txt），
  「离线工具链」的 BFCL 补装场景消失，wheelhouse 仅剩 venv 手工部署用途
- **不设代码能力精度项**：考察过 humaneval / mbpp / live_code_bench，EvalScope 1.15 的代码
  执行栈只有 DOCKER / E2B 两种沙箱引擎（E2B 需云服务 API key），离线环境均不适用；
  代码维度由多轮 Trie 轨迹回放（agentic coding 类）与 AgentX 场景覆盖

### Changed（多轮场景收敛：6 → 4）

- **多轮场景收敛为 4 个**（`multiturn.scenarios`）：`share_gpt_zh` / `share_gpt_en`
  （内置场景，随包预热，口径：条数 12、轮次 2–5）+ `swe_smith`（改**预构建模式**：
  构建机运行 EvalScope 官方 `build_swe_smith_dataset.py`，DeepSeek-R1 tokenizer、首轮 16K /
  后续 4K tokens、轮次 8–20、条数 256、seed 42，产物随资源包直读 `--dataset-path`，
  现场零构建零联网，并移除 live 模式的上下文自适应首轮逻辑）+ `trie`（三个 trie 场景
  agentic_coding / code_qa / office_work **合并为一个**：三类 8K 轨迹等量交错合并、seed 42，
  经 `--dataset-path` 直读）。新增 `scripts/build_multiturn_assets.py`（构建机生成预构建
  资产，CI 资源包 job 已接线）；预构建文件缺失时报错并提示重新构建资产包；
  场景支持 `conversations` 级别覆盖（swe_smith 固定 256 条）

### Changed（默认测试口径调整）

- **perf 默认改两组压测口径**（`perf.groups`，每组独立执行逐组聚合）：
  ① 并发 [8,16,32] × 256 请求 × 32K 输入 × 512 输出 × 前缀命中 90%（128 种前缀）；
  ② 并发 [8,16,32] × 128 请求 × 64K 输入 × 512 输出 × 命中 90%（64 种前缀）；
  未配置 groups 时仍回退全局单组字段
- **默认执行范围收敛**：`run.items` 默认 `[perf, multiturn, accuracy]`——SLA 与 AgentX
  默认不选（现场按需在 GUI/CLI 勾选）；精度项默认全选、跑 2 遍（维持原口径）
- **多轮轮数不限制**：`multiturn.min_turns/max_turns` 默认 null——不再向 EvalScope 传
  `--min-turns/--max-turns`，随数据集实际轮次回放；GUI/CLI 支持留空表示不限

## 1.4.0 — 2026-12-07

### Fixed

- **打包版只使用内置 EvalScope，彻底不碰现场环境（issue #7）**：此前 Windows exe 版
  打包了 evalscope 库但引擎仍从 PATH 解析 `evalscope` CLI——现场装了旧版（如 1.8.0）时
  `perf --sla-auto-tune` 因不识别 `--prefix-count` 直接退出码 2。现在打包版一律走
  内置自举：`ucm-accept.exe --run-evalscope-cli ...` 直接调用构建时钉版（1.15.0）
  验证过的 EvalScope；`evalscope.executable` 在打包态被忽略，PATH 不参与解析，
  现场即使装了同版本也不用；产物缺内置 EvalScope 时硬失败并明示不回退，
  绝不串用现场环境。打包态下覆写命令若以裸 evalscope 开头，同样重路由到内置前缀。
  仅源码/开发模式才使用 `evalscope.executable` 指定的环境

### Changed

- **资源包导入体验重做**：导入全程阶段化进度上报（合并 xx% / 解压 N 文件 / SHA256 校验），
  CLI 实时打印，GUI 改为后台任务 + 轮询（`GET /api/assets/import/status`），导入大包
  期间页面可关闭重开自动接上进度，完成后展示内容概览（tokenizer / 数据集缓存 / 多轮预设
  数量、解压后大小、包生成时间）；重复导入同一 tar.gz 自动跳过解压秒级复用；
  分卷合并前置连续性校验（缺卷直接点名 `part-XX`），同级存在 `.sha256` 时合并后即对拍，
  不匹配清理半成品并提示重新下载
- **资源包 Release 说明按真实清单生成**：`gen_release_notes.py` 新增
  `--assets-manifest`（CI 随 asset-pack artifact 传出 `manifest.json`），内容速览表
  （tokenizer 模型数与名称、数据集缓存、解压后大小、生成时间）由包内清单生成，不再硬编码
  「16 个 tokenizer / 约 5GB」；PowerShell 合并命令改为按卷数自适应（`Sort-Object Name`
  遍历，不再限定 part-00+part-01）；补充兼容性说明（ucm-accept ≥ 1.2，manifest schema 1）、
  sha256 失败排查与常见问题
- **修复 tar 解压路径越界检查的前缀绕过**：原 `startswith(dest)` 校验会被
  `dest/out` 与压缩包内 `dest/outside.txt` 这类同前缀路径绕过，改用 `is_relative_to`
- **EvalScope 版本与来源透明化（不做拦截）**：引擎启动探测 `--version` 仅用于日志
  如实标注——每次验收启动打印实际版本与来源（如 `evalscope 1.15.0（打包内置）`）；
  源码模式的外部环境版本由使用者自管，工具不比较不拒绝。
  `unrecognized arguments` 类失败在报错中直接点名不被支持的 flag、当前版本与修复建议。
  `--doctor` 打包态改报「EvalScope（打包内置）」，不再误报 PATH 上的版本

## 1.3.2 — 2026-11-27

### Fixed

- **容器内现场补装开箱可用**：`/opt/venv` 归属 ucm 用户（此前归 root，容器默认用户
  `pip install` 撞权限）；BFCL 精度现场补装命令无需任何特权参数
- **bfcl-eval 依赖清单全量钉版本**（`packaging/bfcl-eval-deps.txt`，本地验证组合——
  `mistralai==1.7.0` 等）：此前未钉版本时新版 mistralai 无 `Mistral` 类导致 BFCL 评测
  ImportError；离线工具包（wheelhouse）随清单同步
- **代理环境防护文档**：宿主 `HTTP_PROXY` 会被容器继承并拦截验收请求（502/超时），
  README 明确容器运行时清除代理变量的方法

### Known Limitations

- BFCL 精度不在镜像/桌面产物内预装（上游 bfcl-eval 依赖链与 numpy/pyarrow 存在
  交叉版本约束），离线现场用离线工具包（wheelhouse）补装：见 Release 页 Docker 段说明

## 1.3.1 — 2026-11-27

### Fixed

- **产品与引擎能力同步**：所有交付形态（Docker / exe / deb / rpm / 离线 wheelhouse）的
  EvalScope 安装从 `[perf,service]` 统一升级为 `[perf,eval,bfcl,agentx]==1.15.0`——
  此前容器/桌面版跑真实精度（BFCL 缺 bfcl 包）与 AgentX（缺 aiperf）会失败
- **移除已弃用的 gradio**：`[service]` extra 与安装不再引入；doctor 的「GUI 依赖」
  检查改为 fastapi / uvicorn（GUI 已是 FastAPI 单页前端）
- Dockerfile 移除 INSTALL_AGENTX 开关（agentx 默认内置于镜像）

## 1.3.0 — 2026-11-27

### Added

- **纯离线验收全链路**（隔离网络 + 本地资产包实测五项通过）：多轮场景 `dataset_path` 本地直读、精度数据集 `--dataset-args` 的 `local_path` 本地镜像（打包时物化为普通数据目录）、AgentX `--dataset-path` 直读 traces 快照；`agent.force_smoke` 内存受限环境降级开关（WSL 15GB 实测 full 变体 393 traces 会 OOM）
- **CLI 交互菜单重构**（对齐 GUI 能力面）：执行/配置/结果/工具四区；`[G]` 打开浏览器 GUI（与 CLI 共用配置与输出目录）；每项测试配置（并发档位/场景多选/SLA 探测区间/精度 limit 默认全量/Agent 上下文）、Tokenizer 内置列表选择、资产包导入校验、历史结果对比（复用 GUI 同款渲染）、HTML/PDF/zip 导出
- **GUI 离线资产包导入**：齿轮面板「离线资产包」卡片——填 tar.gz / part-00 分卷 / 目录路径，自动合并分卷、解压、SHA256 校验、会话内生效并刷新内置 tokenizer 下拉；CLI/GUI 共用 `assetpack` 模块（Windows/Linux 行为一致）
- **发版流水线整合**：`build-products`（Windows x64/ARM64 + Linux amd64/ARM64 原生 PyInstaller + Docker 双架构推 GHCR + manifest 合并）；`release.yml` 升级——按 OS 徽标下载表（`gen_release_notes.py`）、离线资产包 job（含 AgentX traces）、超 2GiB 自动分卷、镜像命名空间随仓库 owner；evalscope 全链路钉 `==1.15.0`
- **资产包清单扩容**：16 个 tokenizer（DeepSeek-V4 系列 / GLM-5.x / Qwen3.x / Kimi-K 系列 / MiniMax-M 系列）；CLI `--tokenizer-repo` 支持逗号分隔多仓库

### Fixed

- evalscope 触发式下载的静默失败：参数/校验错误显式报错（此前 `--work-dir`→`--outputs-dir`、`--api-url`→`--url`、缺 `--model` 等失败被吞，资产包长期缺多轮数据集）
- CI 组装阶段磁盘翻倍耗尽被 SIGTERM：`--move-caches`（同卷 rename）+ runner 磁盘预清理
- GitHub Release 单文件 2GiB 上限：超限自动 1900M 分卷，说明附 `cat` 合并命令
- Windows ARM64 打包：PowerShell 显式检查原生命令退出码（`$ErrorActionPreference` 不拦），避免 pip 失败后打出无引擎瘦包
- Gradio GUI 移除：单页 FastAPI 前端为唯一 GUI 形态（上游合并时保持）

## 1.2.0 — 2026-11-22

### Changed

- **README 全面重写为服务人员视角**：5 分钟上手（四形态安装照抄）、命令速查表、报错/结论对照表、离线使用简明步骤；开发者内容（EvalScope 对应、构建流水线、设计原则）收敛到附录

### Added

- **统一离线资产包（AssetHub）**：一次构建 `ucm-assets/`（tokenizers + datasets + evalscope-cache + SHA256 清单），所有交付形态共用——Docker 烤镜像/挂载、deb/rpm 固定路径、exe 同级 `assets/`、wheel 用 `UCM_ASSETS_DIR` 或 `app.assets_dir`；tokenizer 可只写模型名自动解析；数据集缓存自动注入 EvalScope 环境变量；`--doctor` 自动发现并逐文件校验清单；`prepare_assets.py --init` 生成包骨架
- **测试范围可配置**：新增 `run.items` 配置节；GUI 验收范围勾选框 +「执行所选测试项」按钮；CLI `--items perf,sla`（支持编号 `1,3-5`）、交互菜单多选输入与 `[T]` 范围编辑；报告结论按所选范围计算，部分执行时在报告中明确标注
- **测试配置中心（GUI）**：全部测试参数集中在一个「测试配置」面板（性能/SLA/多轮/精度/Agent/报告信息），改完即生效；支持保存到配置文件、导出、导入 YAML、恢复默认值；API Key 不落盘
- **精度数据集开关**：`accuracy.datasets.*.enabled`，现场可临时剔除单项数据集
- **CLI 配置落盘**：`--save-config` 保存当前生效配置，`--config` 复用
- **数据集注册表**：资产包 `datasets/registry.yaml` 纯配置声明新精度数据集/多轮场景（label/dataset/limit/enabled/description），GUI 数据集一览表（含描述、样本数、来源标注）自动更新；CI 增加资产包冒烟步骤
- **离线精度数据集直读**：资产包 `modelscope-cache` 经 `--dataset-dir` 传给 evalscope，命中本地缓存时不访问 hub；离线部署清单（libgomp 版本、chat_template.jinja、缓存目录属主、ModelScope 离线变量）固化至 docs/offline-build.md
- **prepare_assets**：跳过 ModelScope 缓存的 0 字节 `.lock` 文件（真实缓存目录校验误报）
- **离线精度全链路跑通**（真机 `--network=none` 容器验证）：`EVALSCOPE_CACHE`/`MODELSCOPE_CACHE` 强制指向资产包（覆盖镜像内置只读路径）；ModelScope SDK snapshot 自动布置到 evalscope 工作目录（LOCAL 分支完全离线）；datasets arrow 缓存移植方案与预热流程固化至 docs/offline-build.md
- **界面全面重设计**：统一设计系统（配色/阴影/圆角/动效）——渐变 Hero、彩色图标徽章与左侧主题色条、验收范围勾选芯片化、执行中卡片高亮扫光动画、状态徽章圆点化、终端风格日志、扁平化 Gradio 原生组件样式；更新 docs/gui-preview.png

### Changed

- CLI `--all` 语义：按 `run.items` 声明的范围执行（默认仍为全部五项）
- 报告概览新增「执行范围」；部分执行时结论口径为所选测试项
- 内置多轮预设转换为 OpenAI 消息数组格式（EvalScope 1.15 `custom_multi_turn` 实际要求；旧格式会导致 `produced no conversations`），文档注明资产包自定义多轮数据同格式

### Fixed（经 llama.cpp + Qwen2.5-0.5B 真机实测发现）

- `extract_score` 无法解析 EvalScope 1.15 报告——分数位于 `metrics[0].score` 数组内，walk 未递归 list 值；两遍精度全部解析失败
- 精度文本兜底正则误抓汇总表行内的 Num/Correct 等计数字段，改为取数据集行内最后一个百分比

## 1.1.0 — 2026-11-19

### Added

- Gradio GUI（浏览器、随机端口、无桌面自动降级为打印地址）
- 容器/堡垒机 CLI 菜单与 `--all` / `--item` 非交互模式
- 五项验收统一编排：基础性能、多轮对话、SLA、精度、Agent
- 统一自包含 HTML 报告：内嵌 SVG、原始命令、EvalScope 原生报告索引、打印/PDF
- 离线资产清单与现场自检 `--doctor`
- 标准打包流水线：wheel/sdist、Windows exe、Linux deb/rpm/portable tar、amd64/arm64 Docker 镜像与 multi-arch manifest
- 离线 wheelhouse（amd64/arm64）与干净环境安装验证

### Native EvalScope only

- 性能：`evalscope perf`
- 多轮：`evalscope perf --multi-turn --dataset custom_multi_turn`
- SLA：`evalscope perf --sla-auto-tune`（`p90_ttft` / `p90_tpot`）
- 精度：`evalscope eval`
- Agent：`evalscope perf --scenario agentx`

### Not included

- 多轮对话 transcript 回放（EvalScope 不提供，拒绝伪造）
- Agent 任务级完成率 / 工具调用成功率（AgentX 是服务级压测）
- 数据集与 tokenizer 本体（由离线构建机预热并按 `docs/offline-build.md` 固化）
