"""Exercise the SSH handshake and forwarded TCP traffic entirely on loopback."""
import base64
import hashlib
from pathlib import Path
import socket
import socketserver
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock

import paramiko

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ssh_tunnel import LOOPBACK, SshTunnel, TunnelError


class _Auth(paramiko.ServerInterface):
    def __init__(self, server):
        self.server = server
        self.channels = {}

    def check_auth_password(self, username, password):
        self.server.attempts.append(username)
        if username == "test-user" and password == "test-password":
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_auth_publickey(self, username, key):
        if username == "test-user" and key == self.server.user_key:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_direct_tcpip_request(self, chanid, origin, destination):
        self.channels[chanid] = destination
        return paramiko.OPEN_SUCCEEDED


class _SshPeer(socketserver.BaseRequestHandler):
    def handle(self):
        with paramiko.Transport(self.request) as transport:
            transport.add_server_key(self.server.key)
            auth = _Auth(self.server)
            try:
                transport.start_server(server=auth)
            except (EOFError, OSError):
                return  # A rejected fingerprint closes the socket before authentication.
            while transport.is_active():
                channel = transport.accept(0.1)
                if channel is None:
                    continue
                with channel:
                    channel.settimeout(3)
                    chunks = []
                    while chunk := channel.recv(65536):
                        chunks.append(chunk)
                    host, port = auth.channels[channel.get_id()]
                    channel.sendall(f"{host}:{port} ".encode() + b"".join(chunks))


class TunnelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server_key = paramiko.RSAKey.generate(2048)

    def setUp(self):
        server = socketserver.ThreadingTCPServer((LOOPBACK, 0), _SshPeer)
        server.daemon_threads = True
        server.key, server.user_key, server.attempts = self.server_key, None, []
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.known_hosts = Path(directory.name) / "ssh" / "known_hosts"
        self.confirm = Mock(return_value=True)
        self.tunnel = SshTunnel(self.known_hosts, self.confirm)
        self.addCleanup(self.tunnel.stop)
        self.server = server

    def connect(self, **kwargs):
        self.tunnel.start(LOOPBACK, "test-user", port=self.server.server_address[1],
                          password="test-password", local_port=0, **kwargs)

    def check_stream(self, local_port, remote_port):
        with socket.create_connection((LOOPBACK, local_port), timeout=3) as sock:
            sock.sendall(b"payload")
            sock.shutdown(socket.SHUT_WR)
            with sock.makefile("rb") as stream:
                self.assertEqual(stream.read(), f"127.0.0.1:{remote_port} payload".encode())

    def test_two_loopback_ports_and_reconnect_without_reprompt(self):
        self.connect(remote_port=18888, vnc_local_port=0)
        app, vnc = self.tunnel.local_port, self.tunnel.vnc_local_port
        self.assertTrue(self.tunnel.is_active())
        self.assertNotEqual(app, vnc)
        self.check_stream(app, 18888)
        self.check_stream(vnc, 6080)
        fingerprint = base64.b64encode(hashlib.sha256(self.server_key.asbytes()).digest()).decode().rstrip("=")
        self.assertEqual(self.tunnel.server_fingerprint, "SHA256:" + fingerprint)
        self.confirm.assert_called_once_with(f"[{LOOPBACK}]:{self.server.server_address[1]}",
                                             self.server_key.get_name(), "SHA256:" + fingerprint)
        self.assertNotIn("test-password", self.known_hosts.read_text())
        self.tunnel.stop()
        self.tunnel.stop()
        self.assertFalse(self.tunnel.is_active())
        self.assertIsNone(self.tunnel.local_port)
        self.assertIsNone(self.tunnel.server_fingerprint)
        for port in (app, vnc):
            with self.assertRaises(OSError):
                socket.create_connection((LOOPBACK, port), timeout=0.2)
        self.connect()
        self.confirm.assert_called_once()
        self.assertIsNone(self.tunnel.vnc_local_port)
        self.check_stream(self.tunnel.local_port, 8080)

    def test_reject_first_key_before_server_receives_password(self):
        self.confirm.return_value = False
        with self.assertRaisesRegex(TunnelError, "已取消"):
            self.connect()
        self.assertFalse(self.known_hosts.exists())
        self.assertEqual(self.server.attempts, [])

    def test_stopping_during_confirmation_discards_late_approval(self):
        def stop_then_approve(*args):
            self.tunnel.stop()
            return True
        self.confirm.side_effect = stop_then_approve
        with self.assertRaisesRegex(TunnelError, "已取消"):
            self.connect()
        self.assertFalse(self.known_hosts.exists())
        self.assertEqual(self.server.attempts, [])

    def test_encrypted_key_authentication_uses_passphrase_only_locally(self):
        private_file = self.known_hosts.parent.parent / "demo.pem"
        self.server.user_key = paramiko.RSAKey.generate(2048)
        self.server.user_key.write_private_key_file(str(private_file), password="local passphrase")
        self.tunnel.start(LOOPBACK, "test-user", port=self.server.server_address[1],
                          password="local passphrase", key_filename=private_file, local_port=0)
        self.check_stream(self.tunnel.local_port, 8080)
        self.assertEqual(self.server.attempts, [])

    def test_changed_key_rejected_before_authentication(self):
        self.connect()
        self.tunnel.stop()
        self.server.key = paramiko.RSAKey.generate(2048)
        with self.assertRaisesRegex(TunnelError, "指纹"):
            self.connect()
        self.assertEqual(self.server.attempts, ["test-user"])
        self.confirm.assert_called_once()

    def test_port_conflict_rolls_back_both_listeners_and_can_retry(self):
        with socket.socket() as occupied:
            occupied.bind((LOOPBACK, 0))
            occupied.listen()
            port = occupied.getsockname()[1]
            with self.assertRaisesRegex(TunnelError, str(port)):
                self.connect(vnc_local_port=port)
        self.assertFalse(self.tunnel.is_active())
        self.assertIsNone(self.tunnel.local_port)
        self.connect()
        self.check_stream(self.tunnel.local_port, 8080)
