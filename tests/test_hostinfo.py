"""资源枚举测试（FR-02 / FR-04 / FR-05）：真实磁盘、网卡、挂载点的发现与过滤。"""

import builtins
import io
import unittest
from unittest import mock

from loadsim import hostinfo


def _fake_open(files):
    """返回一个替身 open：已知路径返回 StringIO，其余回退到真实 open。"""
    real_open = builtins.open

    def _open(path, *args, **kwargs):
        p = str(path).replace("\\", "/")
        if p in files:
            return io.StringIO(files[p])
        return real_open(path, *args, **kwargs)

    return _open


class HostInfoEnumTest(unittest.TestCase):
    def test_disk_of_mapping(self):
        disks = {"sda", "sdb", "nvme0n1", "mmcblk0"}
        self.assertEqual(hostinfo._disk_of("sda1", disks), "sda")
        self.assertEqual(hostinfo._disk_of("sdb3", disks), "sdb")
        self.assertEqual(hostinfo._disk_of("nvme0n1p1", disks), "nvme0n1")
        self.assertEqual(hostinfo._disk_of("mmcblk0p1", disks), "mmcblk0")
        # 整盘本身 / 未命中的分区
        self.assertEqual(hostinfo._disk_of("sda", disks), "sda")
        self.assertIsNone(hostinfo._disk_of("sdx9", disks))

    def test_list_disks_filters_virtual_and_partitions(self):
        content = (
            "   8       0 sda 1 2 3 4\n"
            "   8       1 sda1 1 2 3 4\n"
            "   8      16 sdb 1 2 3 4\n"
            "   7       0 loop0 1 2 3 4\n"
            "   1       0 ram0 1 2 3 4\n"
            " 259       0 nvme0n1 1 2 3 4\n"
            " 259       1 nvme0n1p1 1 2 3 4\n"
            " 253       0 dm-0 1 2 3 4\n"
            "   9       0 md0 1 2 3 4\n"
        )
        with mock.patch("builtins.open", side_effect=_fake_open({"/proc/diskstats": content})):
            disks = hostinfo.list_disks()
        self.assertIn("sda", disks)
        self.assertIn("sdb", disks)
        self.assertIn("nvme0n1", disks)
        # 虚拟设备与分区被排除
        self.assertNotIn("sda1", disks)
        self.assertNotIn("loop0", disks)
        self.assertNotIn("ram0", disks)
        self.assertNotIn("nvme0n1p1", disks)
        self.assertNotIn("dm-0", disks)
        self.assertNotIn("md0", disks)

    def test_mount_points_enumerates_real_disks(self):
        diskstats = (
            "   8       0 sda 1 2 3 4\n"
            "   8      16 sdb 1 2 3 4\n"
        )
        mounts = (
            "rootfs / rootfs rw 0 0\n"
            "LABEL=root /dev/sda1 / ext4 rw,relatime 0 0\n"
            "/dev/sda1 /data1 ext4 rw 0 0\n"
            "/dev/sdb1 /data2 xfs rw 0 0\n"
            "tmpfs /tmp tmpfs rw 0 0\n"
            "cgroup /sys/fs/cgroup cgroup rw 0 0\n"
        )
        files = {"/proc/diskstats": diskstats, "/proc/mounts": mounts}
        with mock.patch("builtins.open", side_effect=_fake_open(files)), \
                mock.patch.object(hostinfo.os.path, "isdir", return_value=True), \
                mock.patch.object(hostinfo.os, "access", return_value=True):
            mps = hostinfo.mount_points()
        self.assertEqual({m["mount"] for m in mps}, {"/data1", "/data2"})
        self.assertEqual({m["disk"] for m in mps}, {"sda", "sdb"})

    def test_mount_points_one_per_disk(self):
        diskstats = "   8       0 sda 1 2 3 4\n"
        mounts = (
            "/dev/sda1 /data1 ext4 rw 0 0\n"
            "/dev/sda2 /data2 ext4 rw 0 0\n"
        )
        files = {"/proc/diskstats": diskstats, "/proc/mounts": mounts}
        with mock.patch("builtins.open", side_effect=_fake_open(files)), \
                mock.patch.object(hostinfo.os.path, "isdir", return_value=True), \
                mock.patch.object(hostinfo.os, "access", return_value=True):
            mps = hostinfo.mount_points()
        # 同一磁盘只保留一个代表性挂载点
        self.assertEqual(len(mps), 1)
        self.assertEqual(mps[0]["disk"], "sda")

    def test_list_nics_excludes_virtual_and_reads_speed(self):
        speed_files = {
            "/sys/class/net/eth0/speed": "1000\n",
            "/sys/class/net/eth1/speed": "25000\n",
        }
        with mock.patch.object(
                hostinfo, "nic_addresses",
                return_value={"eth0": "10.0.0.1", "eth1": "10.0.1.1", "lo": "127.0.0.1"}):
            with mock.patch("builtins.open", side_effect=_fake_open(speed_files)):
                nics = hostinfo.list_nics()
        names = [n["name"] for n in nics]
        self.assertIn("eth0", names)
        self.assertIn("eth1", names)
        self.assertNotIn("lo", names)
        by_name = {n["name"]: n for n in nics}
        self.assertEqual(by_name["eth0"]["speed_mbps"], 1000.0)
        self.assertEqual(by_name["eth1"]["speed_mbps"], 25000.0)
        self.assertEqual(by_name["eth0"]["address"], "10.0.0.1")

    def test_list_nics_falls_back_speed_when_unreadable(self):
        with mock.patch.object(
                hostinfo, "nic_addresses", return_value={"eth0": "10.0.0.1"}):
            # 任何 speed 文件都读不到（宿主机上不存在，或权限不足）=> 回退到 1000 Mbps 保守估计
            with mock.patch("builtins.open", side_effect=OSError(2, "No such file or directory")):
                nics = hostinfo.list_nics()
        self.assertEqual(nics[0]["speed_mbps"], 1000.0)


if __name__ == "__main__":
    unittest.main()
