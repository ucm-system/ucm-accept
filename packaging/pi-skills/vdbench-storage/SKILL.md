---
name: vdbench-storage
description: 使用内置 vdbench + OpenJDK 压测客户现网存储（NFS / Posix / 分布式存储 / 本地 NVMe），解析 summary.html 并定位存储慢的根因。
---

# Vdbench 存储性能压测与排障 Skill

容器内已预装 **OpenJDK** 与 **vdbench 50407**（`/opt/vdbench50407/vdbench`，含 amd64 与 arm64 原生 JNI 库），可直接用于压测挂载目录（如 `/mnt/fs1`、`/data/outputs`）并排查 UCM 外部缓存 / Posix 存储慢的问题。

## 快速执行方式
1. 通过内置工具直接调用：`run_vdbench`（自动生成 `.vdb` 配置并执行压测）、`analyze_vdbench_result`（解析已有配置与 `summary.html`）。
2. 或直接命令行执行：
```bash
/opt/vdbench50407/vdbench -f <workload.vdb> -o /data/outputs/diagnostics/vdbench/manual
```

## 常用 UCM 存储压测口径参考
- **快速摸底（30s）**：`mode=wr, elapsed=30, warmup=5, threads=32, xfersize=64k, width=64, file_size=8M, openflags=o_direct`
- **UCM KV Cache 大块吞吐口径**：`xfersize=64k` 或 `256k` / `1m`，`threads=64~128`，`width=4096`，`openflags=o_direct`（绕过 Page Cache 测真实后端落盘/读取能力）

## 为什么存储慢？常见根因定位矩阵
1. **高延迟（resp > 50ms）+ 低吞吐（< 200 MB/s）**：
   - 检查 `mount | grep <目录>`：NFS 是否缺 `nconnect=8`/`16`、`rsize=1048576,wsize=1048576`、`vers=3`/`4.1`；
   - 检查网卡速率与丢包：`ip -s link`、`ethtool <网卡>`、`ping` / `ss -tin`。
2. **低延迟（resp < 5ms）+ 低吞吐**：
   - 客户端并发未压满：增大 `threads`（32 → 128）、`width` 或 `xfersize`（64k → 256k/1m）。
3. **写快读慢或读快写慢**：
   - 确认是否开启了 `openflags=o_direct`（未开时读可能命中宿主机 Page Cache 虚高）；
   - 写慢常见于分布式存储同步多副本/纠删码开销或 SSD 写缓存耗尽。
4. **周期性掉速 / 最大延迟毛刺（max >> 5×avg）**：
   - 检查后端存储 GC/compaction、宿主机脏页回写或同机房其他业务抢占共享存储带宽。
