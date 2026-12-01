# loadsim RPM 打包规范（openEuler / Kylin V10 / CentOS / RHEL 通用）
#
# 构建：rpmbuild -bb packaging/loadsim.spec \
#         --define "_sourcedir $PWD/dist" --define "_topdir /tmp/rpmbuild"
# 或直接执行： packaging/build_rpm.sh
#
# 程序为纯 Python（仅标准库），因此 BuildArch: noarch，
# 同一个 noarch 包可同时安装到 x86_64 与 aarch64（华为鲲鹏 920）服务器。

Name:           loadsim
Version:        1.9.13
Release:        1%{?dist}
Summary:        服务器业务负载模拟与性能记录测试软件
License:        Proprietary
URL:            http://0.0.0.0:8088/
Source0:        %{name}-%{version}.tar.gz
BuildArch:      noarch

Requires:       python3 >= 3.8
Requires(post): systemd
Requires(preun): systemd
Requires(postun): systemd
BuildRequires:  systemd-rpm-macros

%description
loadsim 在单台服务器上按场景配置产生计算、内存、IO、网络四类业务负载，
按开环固定速率注入负载、按单调时钟记录业务单元级性能明细与延迟分布，
并支持多段对比分析与 CSV / XLSX / DOCX 导出。仅依赖 Python 3.8+ 标准库，
支持 x86_64 与 aarch64（华为鲲鹏 920）平台离线部署。

%prep
%setup -q

%build
# 纯 Python，无编译步骤

%install
rm -rf %{buildroot}
install -d %{buildroot}/usr/lib/loadsim
install -d %{buildroot}/usr/bin
install -d %{buildroot}/etc/loadsim
install -d %{buildroot}/var/lib/loadsim/exports
install -d %{buildroot}/var/lib/loadsim/iotest
install -d %{buildroot}/var/log/loadsim
install -d %{buildroot}%{_unitdir}
install -d %{buildroot}/usr/share/doc/loadsim

cp -R loadsim %{buildroot}/usr/lib/loadsim/loadsim
find %{buildroot}/usr/lib/loadsim -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true

install -m 0755 bin/loadsim  %{buildroot}/usr/bin/loadsim
install -m 0755 bin/loadsimd %{buildroot}/usr/bin/loadsimd
install -m 0644 config/loadsim.yaml %{buildroot}/etc/loadsim/loadsim.yaml
install -m 0644 systemd/loadsimd.service %{buildroot}%{_unitdir}/loadsimd.service
install -m 0644 README.md %{buildroot}/usr/share/doc/loadsim/README.md
cp -R examples %{buildroot}/usr/share/doc/loadsim/examples
install -m 0755 scripts/tune_kunpeng.sh %{buildroot}/usr/share/doc/loadsim/tune_kunpeng.sh

%pre
getent group loadsim >/dev/null || groupadd -r loadsim
getent passwd loadsim >/dev/null || useradd -r -g loadsim -d /var/lib/loadsim -s /sbin/nologin loadsim
exit 0

%post
%systemd_post loadsimd.service
# 首次安装生成 Web 登录口令（写入 /var/lib/loadsim/auth.json 与 /etc/loadsim/admin-password）
if [ ! -f /var/lib/loadsim/auth.json ]; then
  /usr/bin/loadsim passwd >/dev/null 2>&1 || true
  if [ -f /var/lib/loadsim/admin-password ]; then
    cp -f /var/lib/loadsim/admin-password /etc/loadsim/admin-password
    chmod 0600 /etc/loadsim/admin-password
  fi
fi
chown -R loadsim:loadsim /var/lib/loadsim /var/log/loadsim 2>/dev/null || true
# 生成 HTTPS 自签名证书（消除浏览器“连接不安全”提示；openssl 缺失时跳过）
if command -v openssl >/dev/null 2>&1; then
  /usr/bin/loadsim tls init >/dev/null 2>&1 || true
  chown -R loadsim:loadsim /var/lib/loadsim/tls 2>/dev/null || true
fi
# 放通防火墙端口（HTTP 8088 / HTTPS 8443），便于局域网内浏览器访问
if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld 2>/dev/null; then
  firewall-cmd --permanent --add-port=8088/tcp >/dev/null 2>&1 || true
  firewall-cmd --permanent --add-port=8443/tcp >/dev/null 2>&1 || true
  firewall-cmd --reload >/dev/null 2>&1 || true
fi
/usr/bin/loadsim doctor >/dev/null 2>&1 || true

%preun
%systemd_preun loadsimd.service

%postun
%systemd_postun_with_restart loadsimd.service

%files
%dir /usr/lib/loadsim
/usr/lib/loadsim/loadsim
/usr/bin/loadsim
/usr/bin/loadsimd
%config(noreplace) /etc/loadsim/loadsim.yaml
%{_unitdir}/loadsimd.service
/usr/share/doc/loadsim
%attr(0750,loadsim,loadsim) %dir /var/lib/loadsim
%attr(0750,loadsim,loadsim) %dir /var/lib/loadsim/exports
%attr(0750,loadsim,loadsim) %dir /var/lib/loadsim/iotest
%attr(0750,loadsim,loadsim) %dir /var/log/loadsim

%changelog
* Tue Oct 27 2026 项目开发组 <dev@example.com> - 1.9.3-1
- 设备平均利用率改为各类资源加权平均；实时曲线只显示实时值；运行实例去掉成功率；星期选项中文化

* Fri Oct 23 2026 项目开发组 <dev@example.com> - 1.9.2-1
- 网络业务单元改为单条 TCP 连接 10 万次请求-响应（每次 4 KiB、服务端原样回传），非阻塞 IO 流水线并发

* Fri Oct 23 2026 项目开发组 <dev@example.com> - 1.9.1-1
- 曲线按所选粒度显示一个完整周期并支持周期翻页
- 网络业务单元固定 1 GiB（千兆约 10 秒）

* Fri Oct 23 2026 项目开发组 <dev@example.com> - 1.9.0-1
- 曲线时间轴随粒度自适应，新增缩放与横向滚动滑块
- 网络业务单元块数按目标速率自适应，修复网络任务“已完成 0 个”

* Tue Oct 21 2026 项目开发组 <dev@example.com> - 1.8.0-1
- 业务单元按约 1 分钟业务量折算，运行实例给出各负载类型的实测量值
- 运行实例实时显示已完成业务单元数与平均耗时（毫秒），移除“已稳定任务”指标
- 支持删除历史测试任务，概览“最近运行记录”支持删除历史记录（运行中禁止删除）
- 实时曲线与资源利用率曲线支持鼠标悬浮取值浮窗
* Mon Oct 20 2026 项目开发组 <dev@example.com> - 1.3.0-1
- 内置账号 admin（安装时生成随机口令，写入 /etc/loadsim/admin-password），支持在配置与 Web 界面中新增/删除/重置用户
- 新增可视化测试向导：业务类型单选或混合（自定义占比）、平均利用率 5%~80% 滑杆、调度（立即/起止时段/按日按周循环）
- Web 界面新增用户管理页（管理员专用）
* Mon Oct 19 2026 项目开发组 <dev@example.com> - 1.2.0-1
- 新增局域网远程 Web 控制：默认监听 0.0.0.0、口令登录、会话与 CSRF 防护
- 安装脚本自动生成登录口令、放通防火墙端口并输出访问地址
* Mon Oct 19 2026 项目开发组 <dev@example.com> - 1.1.0-1
- 新增 aarch64（华为鲲鹏 920）平台适配：处理器画像、NUMA 感知绑核、
  计算业务单元自动标定、页对齐 IO、平台自检项
- 新增 noarch RPM 打包与鲲鹏调优脚本
* Thu Oct 15 2026 项目开发组 <dev@example.com> - 1.0.0-1
- 首次发布：计算/内存/IO/网络四类负载、闭环控制、SQLite 记录与三种格式导出
