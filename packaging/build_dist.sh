#!/usr/bin/env bash
# 制作可分发的离线安装包
#
#   ./packaging/build_dist.sh                 # 按当前机器架构打标签
#   ARCH_OVERRIDE=aarch64 ./packaging/build_dist.sh
#
# 输出（默认 dist/）：
#   loadsim-<版本>.tar.gz            通用包（RPM 构建的 Source0）
#   loadsim-<版本>-<架构>.tar.gz     带架构标签的交付包
#   *.sha256                         校验值
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
OUT="${OUT_DIR:-$ROOT/dist}"

VER="$(sed -n 's/^__version__[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$ROOT/loadsim/__init__.py" | head -1)"
[ -n "$VER" ] || { echo "无法从 loadsim/__init__.py 读取版本号" >&2; exit 1; }

ARCH="${ARCH_OVERRIDE:-$(uname -m)}"
case "$ARCH" in
  x86_64|amd64) ARCH="x86_64" ;;
  aarch64|arm64) ARCH="aarch64" ;;
esac

NAME="loadsim-$VER"
mkdir -p "$OUT"
rm -rf "$OUT/$NAME"
rm -f "$OUT"/loadsim-*.tar.gz "$OUT"/*.sha256

echo "[loadsim] 版本 $VER，架构 $ARCH，输出目录 $OUT"
mkdir -p "$OUT/$NAME"
cp -R "$ROOT"/loadsim "$ROOT"/bin "$ROOT"/examples "$ROOT"/scripts "$ROOT"/systemd \
      "$ROOT"/tools "$ROOT"/config "$ROOT"/packaging "$ROOT"/tests \
      "$ROOT"/README.md "$ROOT"/install.sh "$ROOT"/uninstall.sh "$OUT/$NAME"/

find "$OUT/$NAME" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
find "$OUT/$NAME" -name '*.pyc' -delete 2>/dev/null || true
rm -rf "$OUT/$NAME/samples"
chmod +x "$OUT/$NAME/install.sh" "$OUT/$NAME/uninstall.sh" "$OUT/$NAME"/scripts/*.sh 2>/dev/null || true

# 纳入已生成的交付文档（需求/安装部署/操作使用说明书）
if [ -d "$ROOT/dist/docs" ]; then
  mkdir -p "$OUT/$NAME/docs"
  cp -R "$ROOT/dist/docs/." "$OUT/$NAME/docs/" 2>/dev/null || true
  echo "[loadsim] 已纳入交付文档到 $NAME/docs"
fi

tar -czf "$OUT/$NAME.tar.gz" -C "$OUT" "$NAME"
cp "$OUT/$NAME.tar.gz" "$OUT/$NAME-$ARCH.tar.gz"

( cd "$OUT" && sha256sum "$NAME.tar.gz" > "$NAME.tar.gz.sha256" )
( cd "$OUT" && sha256sum "$NAME-$ARCH.tar.gz" > "$NAME-$ARCH.tar.gz.sha256" )

echo "[loadsim] 完成："
ls -lh "$OUT"/*.tar.gz "$OUT"/*.sha256 | sed 's/^/  /'
