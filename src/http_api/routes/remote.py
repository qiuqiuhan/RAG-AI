"""远程文档域路由：通过 SSH 只读查看 / 复制其他电脑共享文件夹里的文档。

对应「远程文档」页面：
- 访问方：/remote/hosts（主机配置）、/files（列目录）、/content（在线正文）、
  /copy（复制进本机当前知识库）、/test（测试连接）。
- 被访问方：/remote/share（查看 / 保存本机只读共享设置，仅管理员）。
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs

from src import access, oplog
from src import cache as qa_cache
from src import remote_share as remote


class RemoteRoutes:
    """Handler 的远程文档 Mixin。"""

    # ------------------------------------------------------------------ 工具方法

    @staticmethod
    def _remote_host_id(path: str) -> str:
        """从 /remote/hosts/<id>/... 里取出主机 id。"""
        parts = [p for p in str(path or "").split("/") if p]
        return parts[2] if len(parts) >= 3 else ""

    @staticmethod
    def _remote_query_path(parsed) -> str:
        values = parse_qs(parsed.query).get("path") or ["/"]
        return str(values[0] or "/")

    def _remote_send_error(self, exc: Exception, status: int = 502) -> None:
        self._send(status, {"error": str(exc)})

    # ------------------------------------------------------------------ 访问方

    def _r_get_remote_hosts(self, path, parsed) -> None:
        self._send(200, {"hosts": remote.list_hosts()})

    def _r_post_remote_hosts(self, path, parsed) -> None:
        """新增 / 编辑一台远端电脑（/remote/hosts），payload 带 id 即更新。"""
        try:
            payload = json.loads(self._body() or b"{}")
            host = remote.save_host(payload)
        except ValueError as exc:
            self._remote_send_error(exc, 400)
            return
        except remote.RemoteError as exc:
            self._remote_send_error(exc, 400)
            return
        oplog.log("remote_host_save", target=host["name"], user=self.user, ip=self._ip())
        self._send(200, {"host": host, "hosts": remote.list_hosts()})

    def _r_delete_remote_hosts_prefix(self, path, parsed) -> None:
        host_id = self._remote_host_id(path)
        try:
            remote.delete_host(host_id)
        except remote.RemoteError as exc:
            self._remote_send_error(exc, 404)
            return
        oplog.log("remote_host_delete", target=host_id, user=self.user, ip=self._ip())
        self._send(200, {"deleted": host_id, "hosts": remote.list_hosts()})

    def _r_post_remote_hosts_test(self, path, parsed) -> None:
        host_id = self._remote_host_id(path)
        try:
            result = remote.test_connection(host_id)
        except remote.RemoteError as exc:
            self._remote_send_error(exc, 502)
            return
        oplog.log(
            "remote_test",
            target=(result.get("host") or {}).get("name") or host_id,
            user=self.user,
            ip=self._ip(),
            detail=f"{result.get('files', 0)} 个文档",
        )
        self._send(200, result)

    def _r_get_remote_hosts_files(self, path, parsed) -> None:
        host_id = self._remote_host_id(path)
        relpath = self._remote_query_path(parsed)
        try:
            data = remote.remote_list(host_id, relpath)
        except remote.RemoteError as exc:
            self._remote_send_error(exc, 502)
            return
        self._send(200, data)

    def _r_get_remote_hosts_content(self, path, parsed) -> None:
        host_id = self._remote_host_id(path)
        relpath = self._remote_query_path(parsed)
        try:
            data = remote.remote_content(host_id, relpath)
        except remote.RemoteError as exc:
            self._remote_send_error(exc, 502)
            return
        self._send(200, data)

    def _r_post_remote_hosts_copy(self, path, parsed) -> None:
        host_id = self._remote_host_id(path)
        try:
            payload = json.loads(self._body() or b"{}")
        except ValueError as exc:
            self._remote_send_error(exc, 400)
            return
        relpath = str(payload.get("path") or "/")
        kb_id = self._current_kb()
        try:
            access.assert_write(kb_id, user=self.user)
            result = remote.remote_copy(host_id, relpath, kb_id=kb_id)
        except PermissionError as exc:
            self._remote_send_error(exc, 403)
            return
        except ValueError as exc:
            self._remote_send_error(exc, 400)
            return
        except remote.RemoteError as exc:
            self._remote_send_error(exc, 502)
            return
        qa_cache.invalidate(kb_id)
        source = result.get("source") or {}
        oplog.log(
            "remote_copy",
            target=result.get("name") or "",
            user=self.user,
            kb_id=kb_id,
            ip=self._ip(),
            detail=f"来自 {source.get('host_name') or host_id}",
        )
        self._send(200, result)

    # ------------------------------------------------------------------ 被访问方

    def _r_get_remote_share(self, path, parsed) -> None:
        if not self._require_admin():
            return
        self._send(200, remote.get_share_settings())

    def _r_post_remote_share(self, path, parsed) -> None:
        if not self._require_admin():
            return
        try:
            payload = json.loads(self._body() or b"{}")
            data = remote.save_share_settings(payload)
        except ValueError as exc:
            self._remote_send_error(exc, 400)
            return
        except remote.RemoteError as exc:
            self._remote_send_error(exc, 500)
            return
        oplog.log(
            "remote_share",
            target=data.get("folder") or "",
            user=self.user,
            ip=self._ip(),
            detail="已开启 SSH 只读共享" if data.get("running") else "已关闭 SSH 共享",
        )
        self._send(200, data)