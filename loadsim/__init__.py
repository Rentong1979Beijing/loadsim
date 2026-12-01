"""loadsim - 服务器业务负载模拟与性能记录测试软件.

单机部署：loadsimd 守护进程 + loadsim CLI + Web UI。
仅依赖 Python 3.8+ 标准库，可在 Intel x86_64 与 ARM64（华为鲲鹏 920 / 飞腾）
Linux 服务器上离线部署；架构差异由 loadsim.hostinfo 统一收敛。
"""

__version__ = "1.10.0"
SCHEMA_VERSION = 2
CONFIG_SCHEMA_VERSION = "1.0"
