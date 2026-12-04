"""SSH local forwarding for the desktop collector and its remote desktop viewer."""
import base64
import hashlib
import os
from pathlib import Path
import select
import socket
import socketserver
import tempfile
import threading

import paramiko


LOOPBACK = "127.0.0.1"
TIMEOUT = 10
_host_file_lock = threading.Lock()


class TunnelError(Exception):
    pass


def _fingerprint(key):
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


class _ConfirmHostKey(paramiko.MissingHostKeyPolicy):
    def __init__(self, path, confirm):
        self.path = path
        self.confirm = confirm

    def missing_host_key(self, client, hostname, key):
        if not self.confirm(hostname, key.get_name(), _fingerprint(key)):
            raise TunnelError("未信任该 SSH 服务器指纹，连接已取消")
        with _host_file_lock:
            hosts = paramiko.HostKeys()
            if self.path.exists():
                hosts.load(str(self.path))
                if hosts.lookup(hostname) and not hosts.check(hostname, key):
                    raise TunnelError("SSH 服务器指纹发生变化，请向服务器管理员核实")
            hosts.add(hostname, key.get_name(), key)
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(dir=self.path.parent)
            os.close(fd)
            try:
                hosts.save(name)
                os.replace(name, self.path)
            finally:
                Path(name).unlink(missing_ok=True)


class _ForwardHandler(socketserver.BaseRequestHandler):
    def handle(self):
        transport = self.server.transport
        try:
            with transport.open_channel("direct-tcpip", (LOOPBACK, self.server.remote_port),
                                        self.client_address, timeout=TIMEOUT) as channel:
                local = self.request
                local.settimeout(TIMEOUT)
                channel.settimeout(TIMEOUT)
                peers = {local: channel, channel: local}
                # A client may finish writing a request and still expect a full response.
                while peers and transport.is_active():
                    readable, _, _ = select.select(list(peers), [], [], 0.5)
                    for source in readable:
                        target = peers[source]
                        data = source.recv(65536)
                        if data:
                            target.sendall(data)
                        else:
                            target.shutdown(socket.SHUT_WR)
                            del peers[source]
        except (EOFError, OSError, ValueError, paramiko.SSHException):
            return  # Closing a viewer or stopping the tunnel also closes its TCP stream.


class _ForwardServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class SshTunnel:
    def __init__(self, known_hosts_path, confirm_host_key):
        self._known_hosts = Path(known_hosts_path)
        self._confirm = confirm_host_key
        self._lock = threading.Lock()
        self._client = None
        self._servers = []
        self.local_port = None
        self.vnc_local_port = None
        self.server_fingerprint = None

    def start(self, host, username, *, port=22, password=None, key_filename=None,
              local_port=18080, remote_port=8080, vnc_local_port=None, vnc_remote_port=6080):
        if not host or not username or not host.strip() or not username.strip():
            raise TunnelError("请填写 SSH 主机和用户名")
        if not all(1 <= p <= 65535 for p in (port, remote_port, vnc_remote_port)):
            raise TunnelError("服务器端口应为 1 到 65535")
        if not 0 <= local_port <= 65535 or vnc_local_port is not None and not 0 <= vnc_local_port <= 65535:
            raise TunnelError("本机端口应为 0 到 65535")
        client = paramiko.SSHClient()
        with self._lock:
            if self._client is not None:
                raise TunnelError("SSH 隧道已连接或正在连接")
            self._client = client
        try:
            if self._known_hosts.exists():
                client.load_host_keys(str(self._known_hosts))
            def confirm(host_label, algorithm, fingerprint):
                approved = self._confirm(host_label, algorithm, fingerprint)
                with self._lock:
                    return approved and self._client is client

            client.set_missing_host_key_policy(_ConfirmHostKey(self._known_hosts, confirm))
            # An encrypted key's passphrase must never be sent as an SSH login password.
            discover_keys = not (key_filename or password)
            client.connect(host.strip(), port=port, username=username.strip(),
                           key_filename=str(key_filename) if key_filename else None,
                           password=None if key_filename else password or None,
                           passphrase=password if key_filename else None,
                           look_for_keys=discover_keys, allow_agent=discover_keys,
                           timeout=TIMEOUT, auth_timeout=TIMEOUT, banner_timeout=TIMEOUT,
                           channel_timeout=TIMEOUT)
            transport = client.get_transport()
            with self._lock:
                if self._client is not client or not transport or not transport.is_active():
                    raise TunnelError("SSH 连接已断开")
                transport.set_keepalive(30)
                self.local_port = self._listen(transport, local_port, remote_port)
                if vnc_local_port is not None:
                    self.vnc_local_port = self._listen(transport, vnc_local_port, vnc_remote_port)
                self.server_fingerprint = _fingerprint(transport.get_remote_server_key())
        except Exception as exc:
            self._stop(client)
            if isinstance(exc, TunnelError):
                raise
            if isinstance(exc, paramiko.BadHostKeyException):
                message = "SSH 服务器指纹与已信任的记录不一致，请向服务器管理员核实"
            elif isinstance(exc, (paramiko.AuthenticationException, paramiko.PasswordRequiredException)):
                message = "SSH 登录失败，请检查用户名、密码或私钥口令"
            elif isinstance(exc, FileNotFoundError):
                message = "找不到 SSH 密钥文件，请检查路径"
            elif isinstance(exc, TimeoutError):
                message = "SSH 连接超时，请检查主机、端口和网络"
            else:
                message = "SSH 连接失败，请检查主机、端口、私钥及服务器 SSH 服务"
            raise TunnelError(message) from None

    def _listen(self, transport, local_port, remote_port):
        try:
            server = _ForwardServer((LOOPBACK, local_port), _ForwardHandler)
        except OSError:
            raise TunnelError(f"无法监听本机端口 {local_port}，请检查端口占用或选择其他端口") from None
        server.transport = transport
        server.remote_port = remote_port
        thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        try:
            thread.start()
        except RuntimeError:
            server.server_close()
            raise
        self._servers.append(server)
        return server.server_address[1]

    def is_active(self):
        with self._lock:
            transport = self._client.get_transport() if self._client else None
            return bool(self._servers and transport and transport.is_active())

    def _stop(self, client):
        with self._lock:
            if self._client is client:
                servers, self._servers = self._servers, []
                self._client = self.local_port = self.vnc_local_port = None
                self.server_fingerprint = None
            else:
                servers = []
        client.close()
        for server in servers:
            server.shutdown()
            server.server_close()

    def stop(self):
        with self._lock:
            client = self._client
        if client is not None:
            self._stop(client)
