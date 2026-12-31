#!/bin/sh
set -eu

CONFIG="${UCM_CONFIG:-/etc/ucm-accept/config.yaml}"
OUTPUTS="${UCM_OUTPUTS:-/data/outputs}"
PI_SKILLS_SRC="${UCM_PI_SKILLS_DIR:-/opt/ucm-accept/pi-skills}"

seed_pi_env() {
  PI_AGENT_DIR="${HOME:-/data}/.pi/agent"
  mkdir -p "$PI_AGENT_DIR/skills" 2>/dev/null || return 0
  if [ -d "$PI_SKILLS_SRC" ]; then
    for skill in "$PI_SKILLS_SRC"/*; do
      [ -d "$skill" ] || continue
      name="$(basename "$skill")"
      if [ ! -e "$PI_AGENT_DIR/skills/$name" ]; then
        cp -r "$skill" "$PI_AGENT_DIR/skills/$name" 2>/dev/null || true
      fi
    done
  fi
  # 若外部传入了 UCM_BASE_URL + UCM_MODEL，自动写入 pi 的 OpenAI 兼容 models.json（不覆盖用户已有配置）
  if [ -n "${UCM_BASE_URL:-}" ] && [ -n "${UCM_MODEL:-}" ] && [ ! -f "$PI_AGENT_DIR/models.json" ]; then
    python - "$PI_AGENT_DIR/models.json" <<'PY' 2>/dev/null || true
import json, os, sys
dest = sys.argv[1]
data = {
    "providers": {
        "ucm-local": {
            "baseUrl": os.environ["UCM_BASE_URL"],
            "apiKey": os.environ.get("UCM_API_KEY", "") or "EMPTY",
            "api": "openai-completions",
            "models": [{"id": os.environ["UCM_MODEL"]}],
        }
    }
}
with open(dest, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
PY
  fi
}

# 支持直接以容器入口启动 pi / pi-web（例如 docker run ... ucm-accept pi）
case "${1:-}" in
  pi|pi-web)
    seed_pi_env
    exec "$@"
    ;;
esac

# 解析可选的 --with-pi 标志（不透传给 ucm-accept）
ENABLE_PI="${UCM_ENABLE_PI:-0}"
PI_PORT="${UCM_PI_WEB_PORT:-8081}"
CLEAN_ARGS=""
for arg in "$@"; do
  if [ "$arg" = "--with-pi" ]; then
    ENABLE_PI="1"
  else
    # 使用位置参数重构，避免含空格参数被拆分
    CLEAN_ARGS="${CLEAN_ARGS}1"
  fi
done

# 用 POSIX 安全方式过滤 --with-pi
if [ "$ENABLE_PI" = "1" ] || [ "$ENABLE_PI" = "true" ] || [ "$ENABLE_PI" = "yes" ]; then
  export UCM_ENABLE_PI=1
  export UCM_PI_WEB_PORT="$PI_PORT"
  seed_pi_env
  if command -v pi-web >/dev/null 2>&1; then
    echo "启动 pi-web 排障工作台：http://0.0.0.0:${PI_PORT}" >&2
    PORT="$PI_PORT" HOST="0.0.0.0" pi-web --host 0.0.0.0 --port "$PI_PORT" >/tmp/pi-web.log 2>&1 &
  else
    echo "警告：当前镜像未包含 pi-web（WITH_PI=0），跳过启动。" >&2
  fi
fi

# 过滤掉 --with-pi 后执行 ucm-accept
set -- "$@"
NEW_COUNT=0
for arg in "$@"; do
  if [ "$arg" != "--with-pi" ]; then
    set -- "$@" "$arg"
    NEW_COUNT=$((NEW_COUNT + 1))
  fi
done
# 丢弃原始参数部分
ORIG_COUNT=$(($# - NEW_COUNT))
shift "$ORIG_COUNT"

exec ucm-accept --config "$CONFIG" --outputs "$OUTPUTS" "$@"
