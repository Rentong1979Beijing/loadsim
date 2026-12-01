#!/usr/bin/env bash
# 构建 noarch RPM（openEuler / Kylin V10 / CentOS / RHEL）
#
#   ./packaging/build_rpm.sh
#
# 产物：dist/RPMS/noarch/loadsim-<版本>-1.<dist>.noarch.rpm
# 说明：程序为纯 Python，noarch 包在 x86_64 与 aarch64（鲲鹏 920）上通用。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
OUT="${OUT_DIR:-$ROOT/dist}"

command -v rpmbuild >/dev/null 2>&1 || {
  echo "未找到 rpmbuild，请先安装：yum install -y rpm-build rpmdevtools" >&2
  exit 1
}

"$HERE/build_dist.sh"

TOP="$(mktemp -d /tmp/loadsim-rpmbuild.XXXXXX)"
trap 'rm -rf "$TOP"' EXIT
mkdir -p "$TOP"/{BUILD,RPMS,SOURCES,SPECS,SRPMS}

cp "$OUT"/loadsim-*.tar.gz "$TOP/SOURCES/" 2>/dev/null || true
# 仅保留符合 Source0 命名的通用包，避免同名冲突
ls "$TOP/SOURCES" | grep -E 'loadsim-[0-9.]+\.tar\.gz$' >/dev/null || {
  echo "未找到 loadsim-<版本>.tar.gz，请检查 build_dist.sh 输出" >&2
  exit 1
}

rpmbuild -bb "$ROOT/packaging/loadsim.spec" \
  --define "_topdir $TOP" \
  --define "_sourcedir $TOP/SOURCES" \
  --define "debug_package %{nil}"

echo "[loadsim] RPM 构建完成："
find "$TOP/RPMS" -name '*.rpm' -exec ls -lh {} \; | sed 's/^/  /'
mkdir -p "$OUT/RPMS"
find "$TOP/RPMS" -name '*.rpm' -exec cp {} "$OUT/RPMS/" \;
ls -lh "$OUT/RPMS"/*.rpm | sed 's/^/  /'
