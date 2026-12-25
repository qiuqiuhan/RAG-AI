"""跨电脑 SSH 只读文档共享。

两台电脑都装本软件时：

1. 被访问方在「远程文档 → 本机共享」里选一个文件夹并开启共享，软件会在本机
   内嵌一个**只读**的 SSH/SFTP 服务（账号密码在界面里配置）。
2. 访问方在「远程文档 → 其他电脑」里添加对方 IP、端口、用户名和密码，即可
   通过 SFTP 浏览共享文件夹、在线查看文档，或把文档复制进本机知识库。

安全边界：
- SFTP 只放行白名单内的文档扩展名，拒绝写入、创建、删除、重命名和改属性；
- 所有路径都经过规范化并解析真实路径，禁止 `..`、符号链接逃逸到共享目录之外；
- 远端主机指纹首次连接时记录（TOFU），之后变化会中止连接并提示用户确认；
- 访问方只打开只读连接，不提供任何远端写操作。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import posixpath
import secrets
import socket
import stat
import threading
import time
from datetime import datetime
from pathlib import Path

from src.config import DATA_DIR
from src import ingest, preview

logger = logging.getLogger("myrag.remote")

REMOTE_DIR = DATA_DIR / "remote"
HOST_KEY_PATH = REMOTE_DIR / "ssh_host_key"
SHARE_CONFIG_PATH = REMOTE_DIR / "share.json"
HOSTS_PATH = REMOTE_DIR / "hosts.json"
SECRET_PATH = REMOTE_DIR / "secret.key"

# 允许在线查看 / 复制的文档格式，与 document_loader 支持的格式保持一致
ALLOWED_SUFFIXES = {
    ".pdf",
    ".docx",
    ".docm",
    ".doc",
    ".pptx",
    ".pptm",
    ".ppt",
    ".md",
    ".markdown",
    ".txt",
    ".csv",
    ".xlsx",
    ".xlsm",
    ".xls",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
}

MAX_FILE_BYTES = 25 * 1024 * 1024
_CONNECT_TIMEOUT = 8

_lock = threading.RLock()
_active_transports: set = set()
_server_sock: socket.socket | None = None
_server_stop: threading.Event | None = None
_server_thread: threading.Thread | None = None
_running_port = 0
_last_error = ""


class RemoteError(RuntimeError):
    """可直接展示给用户的远程访问错误。"""


def _paramiko():
    try:
        import paramiko
    except ImportError as exc:  # pragma: no cover - 依赖缺失时给出可操作提示
        raise RemoteError(
            "缺少 SSH 组件 paramiko，请在项目虚拟环境中执行："
            ".\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt"
        ) from exc
    # 客户端正常断开时 paramiko.transport 会以 ERROR 级别刷一条 10054，
    # 属于预期行为；这里压掉噪音，真正的问题由我们自己的日志记录。
    logging.getLogger("paramiko.transport").setLevel(logging.CRITICAL)
    return paramiko


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ensure_dir() -> None:
    REMOTE_DIR.mkdir(parents=True, exist_ok=True)


def _write_json(path: Path, data) -> None:
    _ensure_dir()
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _fernet():
    from cryptography.fernet import Fernet

    _ensure_dir()
    if not SECRET_PATH.exists():
        SECRET_PATH.write_bytes(Fernet.generate_key())
        try:
            os.chmod(SECRET_PATH, 0o600)
        except OSError:
            pass
    return Fernet(SECRET_PATH.read_bytes())


def _encrypt(text: str) -> str:
    return _fernet().encrypt(text.encode("utf-8")).decode("ascii")


def _decrypt(token: str) -> str:
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except Exception:
        return ""


def _fingerprint_of(key) -> str:
    return hashlib.sha256(key.asbytes()).hexdigest()


def _human_size(size: int) -> str:
    value = float(size or 0)
    if value >= 1024 * 1024:
        return f"{value / 1024 / 1024:.1f} MB"
    if value >= 1024:
        return f"{value / 1024:.1f} KB"
    return f"{int(value)} B"


# ---------------------------------------------------------------------------
# 远端主机配置（访问方）
# ---------------------------------------------------------------------------


def _load_hosts() -> list[dict]:
    data = _read_json(HOSTS_PATH, [])
    return data if isinstance(data, list) else []


def _save_hosts(items: list[dict]) -> None:
    _write_json(HOSTS_PATH, items)


def _host_public(item: dict) -> dict:
    return {
        "id": item.get("id") or "",
        "name": item.get("name") or item.get("host") or "未命名电脑",
        "host": item.get("host") or "",
        "port": int(item.get("port") or 2222),
        "username": item.get("username") or "",
        "has_password": bool(item.get("password_enc")),
        "fingerprint": item.get("fingerprint") or "",
        "created_at": item.get("created_at") or "",
        "updated_at": item.get("updated_at") or "",
    }


def list_hosts() -> list[dict]:
    return [_host_public(item) for item in _load_hosts()]


def _find_host(host_id: str) -> dict:
    for item in _load_hosts():
        if item.get("id") == host_id:
            return item
    raise RemoteError("找不到这台电脑，可能已被删除。")


def save_host(payload: dict) -> dict:
    """新增或编辑一台远端电脑。密码用本机密钥加密保存，接口只返回掩码信息。"""
    if not isinstance(payload, dict):
        raise ValueError("请求格式不正确。")

    hosts = _load_hosts()
    host_id = str(payload.get("id") or "").strip()
    index = next((i for i, h in enumerate(hosts) if h.get("id") == host_id), -1)
    existing = hosts[index] if index >= 0 else None

    raw_host = str(payload.get("host") or (existing or {}).get("host") or "").strip()
    if raw_host.lower().startswith("ssh://"):
        raw_host = raw_host[6:]
    if "/" in raw_host:
        raw_host = raw_host.split("/", 1)[0]

    embedded_port = None
    if raw_host.startswith("[") and "]:" in raw_host:
        host_part, port_part = raw_host.rsplit("]:", 1)
        raw_host = host_part.lstrip("[")
        if port_part.isdigit():
            embedded_port = int(port_part)
    elif raw_host.count(":") == 1:
        host_part, port_part = raw_host.rsplit(":", 1)
        if port_part.isdigit():
            raw_host, embedded_port = host_part, int(port_part)

    raw_host = raw_host.strip().strip("[]")
    if not raw_host or any(ch.isspace() for ch in raw_host):
        raise ValueError("请填写对方电脑的 IP 地址或主机名（例如 192.168.1.20）。")

    if embedded_port is not None:
        port = embedded_port
    else:
        try:
            port = int(payload.get("port") if payload.get("port") not in (None, "") else (existing or {}).get("port") or 2222)
        except (TypeError, ValueError) as exc:
            raise ValueError("端口必须是数字。") from exc
    if not (1 <= port <= 65535):
        raise ValueError("端口需在 1–65535 之间。")

    username = str(payload.get("username") if "username" in payload else (existing or {}).get("username") or "").strip()
    if not username or any(ch.isspace() for ch in username):
        raise ValueError("请填写对方电脑「本机共享」里设置的用户名（不能包含空格）。")

    password = payload.get("password")
    if password is not None:
        password = str(password)
    if password:
        password_enc = _encrypt(password)
    elif existing and existing.get("password_enc"):
        password_enc = existing["password_enc"]
    else:
        raise ValueError("请填写对方电脑「本机共享」里显示的密码。")

    name = str(payload.get("name") if "name" in payload else (existing or {}).get("name") or "").strip()
    if not name:
        name = f"{username}@{raw_host}"

    now = _now()
    same_endpoint = (
        existing is not None
        and existing.get("host") == raw_host
        and int(existing.get("port") or 0) == port
    )
    item = {
        "id": existing.get("id") if existing else f"rm-{secrets.token_hex(4)}",
        "name": name[:60],
        "host": raw_host,
        "port": port,
        "username": username[:64],
        "password_enc": password_enc,
        "fingerprint": (existing.get("fingerprint") or "") if same_endpoint else "",
        "created_at": (existing or {}).get("created_at") or now,
        "updated_at": now,
    }
    if existing:
        hosts[index] = item
    else:
        hosts.append(item)
    _save_hosts(hosts)
    return _host_public(item)


def delete_host(host_id: str) -> None:
    hosts = _load_hosts()
    kept = [h for h in hosts if h.get("id") != host_id]
    if len(kept) == len(hosts):
        raise RemoteError("找不到这台电脑，可能已被删除。")
    _save_hosts(kept)


def _update_fingerprint(host_id: str, fingerprint: str) -> None:
    hosts = _load_hosts()
    changed = False
    for item in hosts:
        if item.get("id") == host_id and not item.get("fingerprint"):
            item["fingerprint"] = fingerprint
            item["updated_at"] = _now()
            changed = True
            break
    if changed:
        _save_hosts(hosts)


# ---------------------------------------------------------------------------
# 访问方：SSH 连接与只读浏览 / 查看 / 复制
# ---------------------------------------------------------------------------


def _ssh_connect(host_cfg: dict):
    pk = _paramiko()
    host = host_cfg.get("host") or ""
    port = int(host_cfg.get("port") or 2222)
    password = _decrypt(host_cfg.get("password_enc") or "")
    if not password:
        raise RemoteError("本机保存的密码无法解密，请编辑这台电脑重新填写密码。")

    ssh = pk.SSHClient()
    ssh.set_missing_host_key_policy(pk.AutoAddPolicy())
    try:
        ssh.connect(
            hostname=host,
            port=port,
            username=host_cfg.get("username") or "",
            password=password,
            timeout=_CONNECT_TIMEOUT,
            banner_timeout=_CONNECT_TIMEOUT,
            auth_timeout=_CONNECT_TIMEOUT,
            look_for_keys=False,
            allow_agent=False,
        )
    except pk.AuthenticationException as exc:
        ssh.close()
        raise RemoteError("连接失败：用户名或密码不正确，请核对对方电脑「本机共享」里的账号密码。") from exc
    except pk.BadHostKeyException as exc:
        ssh.close()
        raise RemoteError("连接失败：远端主机密钥不匹配。") from exc
    except (socket.timeout, TimeoutError) as exc:
        ssh.close()
        raise RemoteError(
            f"连接 {host}:{port} 超时：请确认对方电脑已开启本软件的「本机共享」，"
            "两台电脑网络互通，且对方防火墙允许该端口入站。"
        ) from exc
    except pk.SSHException as exc:
        ssh.close()
        msg = str(exc) or "SSH 握手失败"
        raise RemoteError(f"连接失败：{msg}。请确认对方已开启本机共享，端口与用户名密码一致。") from exc
    except OSError as exc:
        ssh.close()
        raise RemoteError(
            f"无法连接到 {host}:{port}：{exc}。请检查 IP、端口、对方软件是否运行以及防火墙设置。"
        ) from exc

    transport = ssh.get_transport()
    remote_key = transport.get_remote_server_key() if transport else None
    if remote_key is not None:
        fp = _fingerprint_of(remote_key)
        saved = host_cfg.get("fingerprint") or ""
        if saved and saved != fp:
            ssh.close()
            raise RemoteError(
                "远端主机指纹与首次连接时不一致，已中止连接以防中间人攻击。"
                "若确认对方重装过系统或更换了软件数据，请删除这台电脑后重新添加。"
            )
        if not saved:
            _update_fingerprint(host_cfg["id"], fp)
            host_cfg["fingerprint"] = fp
    return ssh


def _open_sftp(host_cfg: dict):
    ssh = _ssh_connect(host_cfg)
    try:
        sftp = ssh.open_sftp()
    except Exception as exc:
        ssh.close()
        raise RemoteError(f"已连上对方电脑，但无法打开只读文件通道：{exc}") from exc
    return ssh, sftp


def _close_quietly(*objs) -> None:
    for obj in objs:
        if obj is None:
            continue
        try:
            obj.close()
        except Exception:
            pass


def _norm_remote_path(path: str | None) -> str:
    raw = str(path or "/").replace("\\", "/").strip()
    if "\x00" in raw:
        raise RemoteError("路径不合法。")
    if not raw:
        raw = "/"
    return posixpath.normpath("/" + raw.lstrip("/"))


def remote_list(host_id: str, path: str = "/") -> dict:
    host = _find_host(host_id)
    clean = _norm_remote_path(path)
    ssh, sftp = _open_sftp(host)
    try:
        try:
            st = sftp.stat(clean)
        except FileNotFoundError as exc:
            raise RemoteError("远端文件夹不存在，可能已被移出共享目录。") from exc
        except PermissionError as exc:
            raise RemoteError("对方拒绝访问该文件夹。") from exc
        if not stat.S_ISDIR(st.st_mode or 0):
            raise RemoteError("目标不是文件夹。")
        try:
            attrs = sftp.listdir_attr(clean)
        except PermissionError as exc:
            raise RemoteError("对方拒绝访问该文件夹。") from exc
        entries: list[dict] = []
        for attr in attrs:
            name = attr.filename
            if not name or name in (".", "..") or name.startswith("."):
                continue
            full = posixpath.join(clean, name)
            mode = attr.st_mode or 0
            if stat.S_ISDIR(mode):
                entries.append(
                    {
                        "name": name,
                        "path": full,
                        "is_dir": True,
                        "size": 0,
                        "mtime": int(attr.st_mtime or 0),
                        "type": "folder",
                    }
                )
            elif stat.S_ISREG(mode) and Path(name).suffix.lower() in ALLOWED_SUFFIXES:
                entries.append(
                    {
                        "name": name,
                        "path": full,
                        "is_dir": False,
                        "size": int(attr.st_size or 0),
                        "mtime": int(attr.st_mtime or 0),
                        "type": ingest.doc_type(name),
                    }
                )
        entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
        parent = posixpath.dirname(clean) or "/"
        return {
            "host": {
                "id": host["id"],
                "name": host.get("name") or host.get("host"),
                "host": host.get("host"),
                "port": int(host.get("port") or 2222),
            },
            "path": clean,
            "parent": None if clean == "/" else parent,
            "entries": entries,
        }
    except RemoteError:
        raise
    except (OSError, IOError) as exc:
        raise RemoteError(f"读取远端目录失败：{exc}") from exc
    finally:
        _close_quietly(sftp, ssh)


def _download_remote(host_id: str, path: str) -> tuple[dict, str, bytes]:
    host = _find_host(host_id)
    clean = _norm_remote_path(path)
    filename = posixpath.basename(clean)
    if not filename or Path(filename).suffix.lower() not in ALLOWED_SUFFIXES:
        raise RemoteError("该文件类型不支持在线查看或复制（仅支持常见文档、表格与图片）。")
    ssh, sftp = _open_sftp(host)
    try:
        try:
            st = sftp.stat(clean)
        except FileNotFoundError as exc:
            raise RemoteError(f"远端文件「{filename}」不存在，可能已被移动或移出共享目录。") from exc
        except PermissionError as exc:
            raise RemoteError("对方拒绝读取该文件。") from exc
        if not stat.S_ISREG(st.st_mode or 0):
            raise RemoteError("目标不是文件。")
        size = int(st.st_size or 0)
        if size > MAX_FILE_BYTES:
            raise RemoteError(f"文件大小 {_human_size(size)} 超过 {_human_size(MAX_FILE_BYTES)} 上限，暂不支持查看或复制。")
        try:
            with sftp.open(clean, "rb") as handle:
                raw = handle.read(MAX_FILE_BYTES + 1)
        except PermissionError as exc:
            raise RemoteError("对方拒绝读取该文件。") from exc
        if len(raw) > MAX_FILE_BYTES:
            raise RemoteError(f"文件超过 {_human_size(MAX_FILE_BYTES)} 上限，暂不支持查看或复制。")
        return host, filename, bytes(raw)
    except RemoteError:
        raise
    except (OSError, IOError) as exc:
        raise RemoteError(f"读取远端文件失败：{exc}") from exc
    finally:
        _close_quietly(sftp, ssh)


def remote_content(host_id: str, path: str) -> dict:
    host, filename, raw = _download_remote(host_id, path)
    clean = _norm_remote_path(path)
    remote_meta = {
        "host_id": host["id"],
        "host_name": host.get("name") or host.get("host"),
        "host": host.get("host"),
        "port": int(host.get("port") or 2222),
        "path": clean,
    }
    doc = {
        "id": f"remote:{host['id']}:{clean}",
        "name": filename,
        "type": ingest.doc_type(filename),
        "size": _human_size(len(raw)),
        "size_bytes": len(raw),
        "chunks": 0,
        "pages": 0,
        "indexed_at": "",
        "parsed": {},
        "remote": remote_meta,
    }
    try:
        payload = preview.build_content_payload(doc, filename, raw)
    except preview.PreviewError as exc:
        raise RemoteError(str(exc)) from exc
    payload["document"]["remote"] = remote_meta
    payload["remote"] = remote_meta
    return payload


def _unique_local_name(name: str, digest: str, existing: list[dict], host_name: str) -> str:
    """同名但内容不同的远端文档另起名字，避免覆盖本机已有文档。"""
    same = [d for d in existing if d.get("name") == name]
    if not same:
        return name
    if any(str(d.get("hash") or "") == digest for d in same):
        return name  # 内容一致， ingest 会按重复跳过
    stem = Path(name).stem
    suffix = Path(name).suffix
    safe_host = (host_name or "远程").replace("/", "-").replace("\\", "-")[:24]
    base = f"{stem}（来自 {safe_host}）"
    taken = {str(d.get("name") or "") for d in existing}
    candidate = base + suffix
    index = 2
    while candidate in taken:
        candidate = f"{base} ({index}){suffix}"
        index += 1
    return candidate


def remote_copy(host_id: str, path: str, kb_id: str | None = None) -> dict:
    """把远端文档复制进本机知识库；只读取远端，不会触碰远端文件。"""
    host, filename, raw = _download_remote(host_id, path)
    digest = hashlib.sha256(raw).hexdigest()
    target_kb = kb_id or ingest.kb.active_kb_id()
    existing = ingest.list_documents(target_kb)
    local_name = _unique_local_name(filename, digest, existing, host.get("name") or host.get("host") or "")
    try:
        result = ingest.ingest_bytes(local_name, raw, kb_id=target_kb)
    except Exception as exc:
        raise RemoteError(f"复制到本机失败：{exc}") from exc
    result["source"] = {
        "host_id": host["id"],
        "host_name": host.get("name") or host.get("host"),
        "host": host.get("host"),
        "path": _norm_remote_path(path),
        "copied_as": result.get("name") or local_name,
    }
    return result


def test_connection(host_id: str) -> dict:
    host = _find_host(host_id)
    started = time.perf_counter()
    ssh, sftp = _open_sftp(host)
    try:
        try:
            sftp.stat("/")
            attrs = sftp.listdir_attr("/")
        except PermissionError as exc:
            raise RemoteError("已连上对方电脑，但共享根目录拒绝访问。") from exc
        files = 0
        folders = 0
        for attr in attrs:
            name = attr.filename
            if not name or name in (".", "..") or name.startswith("."):
                continue
            mode = attr.st_mode or 0
            if stat.S_ISDIR(mode):
                folders += 1
            elif stat.S_ISREG(mode) and Path(name).suffix.lower() in ALLOWED_SUFFIXES:
                files += 1
        latency = int((time.perf_counter() - started) * 1000)
        latest = _find_host(host_id)
        return {
            "ok": True,
            "latency_ms": latency,
            "files": files,
            "folders": folders,
            "host": _host_public(latest),
        }
    except RemoteError:
        raise
    except (OSError, IOError) as exc:
        raise RemoteError(f"已连上对方电脑，但读取共享目录失败：{exc}") from exc
    finally:
        _close_quietly(sftp, ssh)


# ---------------------------------------------------------------------------
# 被访问方：内嵌只读 SSH / SFTP 服务
# ---------------------------------------------------------------------------


def _default_share() -> dict:
    return {
        "enabled": False,
        "folder": "",
        "port": 2222,
        "username": "myrag",
        "password": "",
    }


def _load_share() -> dict:
    cfg = _default_share()
    data = _read_json(SHARE_CONFIG_PATH, {})
    if isinstance(data, dict):
        cfg.update({k: data.get(k) for k in cfg if k in data})
    try:
        cfg["port"] = int(cfg.get("port") or 2222)
    except (TypeError, ValueError):
        cfg["port"] = 2222
    cfg["enabled"] = bool(cfg.get("enabled"))
    return cfg


def _usable_lan_ip(ip: str) -> bool:
    """排除回环、链路本地和 Clash/TUN 常用的 198.18.0.0/15 虚拟网段。"""
    if not ip:
        return False
    blocked = ("127.", "169.254.", "198.18.", "198.19.")
    return not ip.startswith(blocked)


def _local_addresses() -> list[str]:
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if _usable_lan_ip(ip):
                ips.add(ip)
    except OSError:
        pass
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("10.255.255.255", 1))
            ip = probe.getsockname()[0]
            if _usable_lan_ip(ip):
                ips.add(ip)
        finally:
            probe.close()
    except OSError:
        pass
    ordered = sorted(ips, key=lambda x: (not x.startswith("192.168."), not x.startswith("10."), x))
    return ordered or ["127.0.0.1"]


def ensure_host_key():
    pk = _paramiko()
    _ensure_dir()
    if HOST_KEY_PATH.exists():
        try:
            return pk.RSAKey(filename=str(HOST_KEY_PATH))
        except Exception:
            logger.warning("SSH 主机密钥损坏，重新生成：%s", HOST_KEY_PATH)
    key = pk.RSAKey.generate(2048)
    key.write_private_key_file(str(HOST_KEY_PATH))
    try:
        os.chmod(HOST_KEY_PATH, 0o600)
    except OSError:
        pass
    return key


def _share_fingerprint() -> str:
    if not HOST_KEY_PATH.exists():
        return ""
    try:
        key = _paramiko().RSAKey(filename=str(HOST_KEY_PATH))
        return _fingerprint_of(key)
    except Exception:
        return ""


def is_running() -> bool:
    with _lock:
        return bool(_server_sock is not None and _server_thread is not None and _server_thread.is_alive())


def get_share_settings() -> dict:
    cfg = _load_share()
    with _lock:
        running = bool(_server_sock is not None and _server_thread is not None and _server_thread.is_alive())
        err = _last_error
        running_port = _running_port
    cfg.update(
        {
            "running": running,
            "running_port": running_port if running else 0,
            "error": err,
            "readonly": True,
            "hostname": socket.gethostname(),
            "addresses": _local_addresses(),
            "fingerprint": _share_fingerprint(),
            "allowed_extensions": sorted(ALLOWED_SUFFIXES),
            "max_file_mb": int(MAX_FILE_BYTES // 1024 // 1024),
        }
    )
    return cfg


def _make_ssh_server(pk, cfg: dict):
    """按当前 paramiko 动态创建 ServerInterface 子类，避免顶层强制依赖。"""
    class ShareSSHServer(pk.ServerInterface):
        def __init__(self):
            super().__init__()
            self.authed = False
            self.username = ""

        def get_allowed_auths(self, username):
            return "password"

        def check_auth_password(self, username, password):
            ok_user = hmac.compare_digest(str(username or ""), str(cfg.get("username") or ""))
            ok_pass = hmac.compare_digest(str(password or ""), str(cfg.get("password") or ""))
            if ok_user and ok_pass:
                self.authed = True
                self.username = username
                logger.info("SSH 只读共享登录成功：%s", username)
                return pk.AUTH_SUCCESSFUL
            logger.warning("SSH 只读共享登录失败：username=%s", username)
            return pk.AUTH_FAILED

        def check_channel_request(self, kind, chanid):
            if kind == "session":
                return pk.OPEN_SUCCEEDED
            return pk.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    return ShareSSHServer()


def _make_sftp_interface(pk, root: Path):
    """只读 SFTP 接口：所有写操作返回 PERMISSION_DENIED，路径限制在 root 内。"""
    root = root.resolve()

    class ReadOnlySFTP(pk.SFTPServerInterface):
        def __init__(self, server, *largs, **kwargs):
            super().__init__(server, *largs, **kwargs)
            self.root = root

        def _resolve(self, path):
            raw = str(path or "/").replace("\\", "/")
            if "\x00" in raw:
                return "", None
            norm = posixpath.normpath("/" + raw.lstrip("/"))
            rel = norm.lstrip("/")
            candidate = (self.root / rel).resolve() if rel else self.root
            try:
                candidate.relative_to(self.root)
            except ValueError:
                return norm, None
            return norm, candidate

        @staticmethod
        def _allowed_file(path: Path) -> bool:
            return path.is_file() and path.suffix.lower() in ALLOWED_SUFFIXES

        def _visible_dir(self, path: Path) -> bool:
            try:
                return path.is_dir()
            except OSError:
                return False

        def list_folder(self, path):
            _, real = self._resolve(path)
            if real is None:
                return pk.SFTP_PERMISSION_DENIED
            if not self._visible_dir(real):
                return pk.SFTP_NO_SUCH_FILE
            entries = []
            try:
                with os.scandir(real) as scan:
                    for entry in scan:
                        name = entry.name
                        if not name or name.startswith("."):
                            continue
                        try:
                            if entry.is_symlink():
                                target = Path(entry.path).resolve()
                                try:
                                    target.relative_to(self.root)
                                except ValueError:
                                    continue
                                if target.is_dir():
                                    st = target.stat()
                                elif self._allowed_file(target):
                                    st = target.stat()
                                else:
                                    continue
                            elif entry.is_dir(follow_symlinks=False):
                                st = entry.stat(follow_symlinks=False)
                            else:
                                if not self._allowed_file(Path(entry.path)):
                                    continue
                                st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        attr = pk.SFTPAttributes.from_stat(st)
                        attr.filename = name
                        entries.append(attr)
            except OSError as exc:
                return pk.SFTPServer.convert_errno(exc.errno)
            return entries

        def stat(self, path):
            norm, real = self._resolve(path)
            if real is None:
                return pk.SFTP_PERMISSION_DENIED
            try:
                if real.is_dir():
                    pass
                elif not self._allowed_file(real):
                    return pk.SFTP_NO_SUCH_FILE
                attr = pk.SFTPAttributes.from_stat(real.stat())
                attr.filename = posixpath.basename(norm)
                return attr
            except FileNotFoundError:
                return pk.SFTP_NO_SUCH_FILE
            except OSError as exc:
                return pk.SFTPServer.convert_errno(exc.errno)

        def lstat(self, path):
            return self.stat(path)

        def open(self, path, flags, attr):
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                return pk.SFTP_PERMISSION_DENIED
            _, real = self._resolve(path)
            if real is None:
                return pk.SFTP_PERMISSION_DENIED
            if not real.exists():
                return pk.SFTP_NO_SUCH_FILE
            if not self._allowed_file(real):
                return pk.SFTP_PERMISSION_DENIED
            try:
                handle = pk.SFTPHandle(flags)
                handle.filename = str(real)
                handle.readfile = open(real, "rb")
                return handle
            except OSError as exc:
                return pk.SFTPServer.convert_errno(exc.errno)

        # ---------- 以下写操作一律拒绝：远端文件只读 ----------
        def remove(self, path):
            return pk.SFTP_PERMISSION_DENIED

        def rename(self, oldpath, newpath):
            return pk.SFTP_PERMISSION_DENIED

        def posix_rename(self, oldpath, newpath):
            return pk.SFTP_PERMISSION_DENIED

        def mkdir(self, path, attr):
            return pk.SFTP_PERMISSION_DENIED

        def rmdir(self, path):
            return pk.SFTP_PERMISSION_DENIED

        def chattr(self, path, attr):
            return pk.SFTP_PERMISSION_DENIED

        def setstat(self, path, attr):
            return pk.SFTP_PERMISSION_DENIED

        def symlink(self, target_path, path):
            return pk.SFTP_PERMISSION_DENIED

        def readlink(self, path):
            return pk.SFTP_PERMISSION_DENIED

        def canonicalize(self, path):
            norm, real = self._resolve(path)
            if real is None:
                return pk.SFTP_PERMISSION_DENIED
            return norm

    return ReadOnlySFTP


def _serve_ssh_client(client: socket.socket, addr, cfg: dict, host_key, sftp_class) -> None:
    pk = _paramiko()
    transport = None
    try:
        client.settimeout(15)
        transport = pk.Transport(client)
        transport.add_server_key(host_key)
        transport.set_subsystem_handler("sftp", pk.SFTPServer, sftp_class)
        server = _make_ssh_server(pk, cfg)
        transport.start_server(server=server)
        try:
            client.settimeout(None)
        except OSError:
            pass
        with _lock:
            _active_transports.add(transport)
        started = time.time()
        while transport.is_active():
            if not server.authed and time.time() - started > 25:
                break
            time.sleep(0.3)
    except Exception as exc:
        logger.debug("SSH 共享连接结束（%s）：%s", addr, exc)
    finally:
        if transport is not None:
            with _lock:
                _active_transports.discard(transport)
            try:
                transport.close()
            except Exception:
                pass
        _close_quietly(client)


def _accept_loop(sock: socket.socket, stop_evt: threading.Event, cfg: dict, host_key, sftp_class) -> None:
    pk = _paramiko()
    while not stop_evt.is_set():
        try:
            client, addr = sock.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        threading.Thread(
            target=_serve_ssh_client,
            args=(client, addr, cfg, host_key, sftp_class),
            name="myrag-ssh-client",
            daemon=True,
        ).start()


def _stop_locked() -> None:
    global _server_sock, _server_stop, _server_thread, _running_port
    if _server_stop is not None:
        _server_stop.set()
    if _server_sock is not None:
        _close_quietly(_server_sock)
    for transport in list(_active_transports):
        _close_quietly(transport)
    _active_transports.clear()
    thread = _server_thread
    _server_sock = None
    _server_stop = None
    _server_thread = None
    _running_port = 0
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=1.5)


def _start_locked(cfg: dict) -> None:
    global _server_sock, _server_stop, _server_thread, _running_port, _last_error
    _stop_locked()
    pk = _paramiko()
    host_key = ensure_host_key()
    root = Path(cfg.get("folder") or "").resolve()
    if not root.is_dir():
        raise ValueError("共享文件夹不存在，请重新选择。")
    port = int(cfg.get("port") or 2222)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("0.0.0.0", port))
        sock.listen(64)
        sock.settimeout(0.5)
    except OSError as exc:
        _close_quietly(sock)
        raise ValueError(f"无法监听端口 {port}：{exc}。请换一个端口，或关闭占用该端口的程序。") from exc
    stop_evt = threading.Event()
    sftp_class = _make_sftp_interface(pk, root)
    thread = threading.Thread(
        target=_accept_loop,
        args=(sock, stop_evt, dict(cfg), host_key, sftp_class),
        name="myrag-ssh-share",
        daemon=True,
    )
    _server_sock = sock
    _server_stop = stop_evt
    _server_thread = thread
    _running_port = port
    _last_error = ""
    thread.start()


def start_server(cfg: dict) -> None:
    with _lock:
        _start_locked(cfg)


def stop_server() -> None:
    with _lock:
        _stop_locked()


def save_share_settings(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("请求格式不正确。")
    with _lock:
        global _last_error
        old = _load_share()
        old_running = bool(old.get("enabled") and old.get("folder"))

        raw_folder = str(payload.get("folder") if "folder" in payload else old.get("folder") or "").strip().strip('"').strip("'")
        folder_path = None
        if raw_folder:
            folder_path = Path(os.path.expandvars(os.path.expanduser(raw_folder))).resolve()
        enabled = bool(payload.get("enabled", old.get("enabled")))

        try:
            port = int(payload.get("port") if payload.get("port") not in (None, "") else old.get("port") or 2222)
        except (TypeError, ValueError) as exc:
            raise ValueError("端口必须是数字。") from exc
        if not (1024 <= port <= 65535):
            raise ValueError("SSH 端口需在 1024–65535 之间（1024 以下需要管理员权限）。")

        username = str(payload.get("username") if "username" in payload else old.get("username") or "myrag").strip()
        if not username or any(ch.isspace() for ch in username):
            raise ValueError("用户名不能为空，也不能包含空格。")
        if len(username) > 64:
            raise ValueError("用户名不能超过 64 个字符。")

        password = payload.get("password") if "password" in payload else old.get("password")
        password = str(password or "")
        if enabled:
            if folder_path is None or not folder_path.is_dir():
                raise ValueError("请先填写一个真实存在的文件夹路径作为共享目录。")
            if not password:
                password = secrets.token_urlsafe(6)
            elif len(password) < 4:
                raise ValueError("共享密码至少 4 位。")
        elif password and len(password) < 4:
            raise ValueError("共享密码至少 4 位。")

        new_cfg = {
            "enabled": enabled,
            "folder": str(folder_path) if folder_path else "",
            "port": port,
            "username": username,
            "password": password,
        }
        if enabled:
            try:
                _start_locked(new_cfg)
            except Exception:
                # 启动失败时尽量把原来正在运行的共享恢复，避免界面显示已开启但实际不可用
                if old_running:
                    try:
                        _start_locked(old)
                    except Exception:
                        _last_error = "原共享服务恢复失败，请检查端口和共享目录。"
                else:
                    _last_error = "SSH 只读共享启动失败。"
                raise
        else:
            _stop_locked()
            _last_error = ""
        _write_json(SHARE_CONFIG_PATH, new_cfg)
        return get_share_settings()


def auto_start() -> bool:
    """API 启动时自动拉起上次已开启的本机只读共享。"""
    global _last_error
    cfg = _load_share()
    if not cfg.get("enabled"):
        return False
    folder = Path(cfg.get("folder") or "")
    if not folder.is_dir():
        with _lock:
            _last_error = "共享文件夹不存在或已被移动，已暂停 SSH 共享，请重新设置。"
        logger.warning("SSH 只读共享未启动：共享目录不存在 %s", folder)
        return False
    try:
        start_server(cfg)
        logger.info("SSH 只读共享已启动：0.0.0.0:%s -> %s", cfg["port"], folder)
        return True
    except Exception as exc:
        with _lock:
            _last_error = str(exc)
        logger.warning("SSH 只读共享启动失败：%s", exc)
        return False