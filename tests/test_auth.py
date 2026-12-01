"""认证与多用户管理测试（FR-13 / 局域网访问安全）。"""

import os
import tempfile
import time
import unittest

from loadsim.auth import (
    AuthManager,
    DEFAULT_ADMIN_PASSWORD,
    DEFAULT_ADMIN_USER,
    hash_password,
    verify_password,
)


class AuthTest(unittest.TestCase):
    def _manager(self, api_config=None, data_dir=None):
        if data_dir is None:
            data_dir = tempfile.mkdtemp()
        return AuthManager(api_config or {}, data_dir)

    def test_hash_roundtrip(self):
        h = hash_password("SomePass9")
        self.assertTrue(verify_password("SomePass9", h))
        self.assertFalse(verify_password("wrong", h))

    def test_builtin_default_account(self):
        am = self._manager({})
        self.assertEqual(am.mode, "password")
        self.assertIn(DEFAULT_ADMIN_USER, am.users)
        s = am.login(DEFAULT_ADMIN_USER, DEFAULT_ADMIN_PASSWORD)
        self.assertEqual(s.username, DEFAULT_ADMIN_USER)
        self.assertEqual(s.role, "admin")
        with self.assertRaises(Exception):
            am.login(DEFAULT_ADMIN_USER, "wrong")

    def test_config_users_seed(self):
        am = self._manager({"users": [
            {"username": "alice", "password_hash": hash_password("Alice99!"), "role": "admin"},
            {"username": "bob", "password_hash": hash_password("Bob99!"), "role": "viewer"},
        ]})
        self.assertEqual(am.list_users(), [
            {"username": "alice", "role": "admin"},
            {"username": "bob", "role": "viewer"},
        ])

    def test_add_and_remove_user(self):
        am = self._manager({"users": [
            {"username": "admin", "password_hash": hash_password("Admin99!"), "role": "admin"}]})
        am.add_user("carol", "Carol99!", "operator", actor="admin")
        self.assertIn("carol", am.users)
        self.assertEqual(am.role_of("carol"), "operator")
        # 重复用户
        with self.assertRaises(Exception):
            am.add_user("carol", "Carol99!", "operator", actor="admin")
        # 弱口令
        with self.assertRaises(Exception):
            am.add_user("weak", "123", "operator", actor="admin")
        am.remove_user("carol", actor="admin")
        self.assertNotIn("carol", am.users)

    def test_cannot_remove_last_admin(self):
        am = self._manager({"users": [
            {"username": "admin", "password_hash": hash_password("Admin99!"), "role": "admin"}]})
        with self.assertRaises(Exception):
            am.remove_user("admin", actor="admin")

    def test_change_password_requires_old(self):
        am = self._manager({"users": [
            {"username": "admin", "password_hash": hash_password("Admin99!"), "role": "admin"}]})
        am.change_password("admin", "Admin99!", "NewPass99!", actor="admin")
        self.assertTrue(verify_password("NewPass99!", am.users["admin"]["hash"]))
        with self.assertRaises(Exception):
            am.change_password("admin", "wrongold", "Another1!", actor="admin")

    def test_admin_can_reset_other(self):
        am = self._manager({"users": [
            {"username": "admin", "password_hash": hash_password("Admin99!"), "role": "admin"},
            {"username": "bob", "password_hash": hash_password("Bob99!"), "role": "operator"}]})
        new_pwd = am.reset_password(username="bob")
        self.assertTrue(verify_password(new_pwd, am.users["bob"]["hash"]))

    def test_login_rate_limit(self):
        am = self._manager({"users": [
            {"username": "admin", "password_hash": hash_password("Admin99!"), "role": "admin"}]})
        ip = "10.0.0.5"
        for _ in range(5):
            try:
                am.login("admin", "bad", client_ip=ip)
            except Exception:
                pass
        with self.assertRaises(Exception):
            am.login("admin", "bad", client_ip=ip)
        self.assertTrue(am._too_many(ip) > 0)

    def test_credentials_persisted(self):
        d = tempfile.mkdtemp()
        am = self._manager({}, d)
        am.add_user("dave", "Dave999!", "operator", actor="admin")
        del am
        am2 = self._manager({}, d)
        self.assertIn("dave", am2.users)
        self.assertTrue(verify_password("Dave999!", am2.users["dave"]["hash"]))

    def test_allow_ip(self):
        am = self._manager({"users": [{"username": "admin", "password_hash": hash_password("Admin99!")}],
                            "allowed_networks": ["192.168.0.0/16"]})
        self.assertTrue(am.allow_ip("192.168.1.5"))
        self.assertFalse(am.allow_ip("10.0.0.1"))


if __name__ == "__main__":
    unittest.main()
