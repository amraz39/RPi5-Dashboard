#!/usr/bin/env python3
"""Optional mTLS emergency reboot service. Configure before an outage."""
import ctypes
import http.server
import os
import ssl
import threading
import time

# Load libc and resolve the reboot function at startup, before a disk failure.
libc = ctypes.CDLL(None, use_errno=True)
kernel_reboot = libc.reboot
kernel_reboot.argtypes = [ctypes.c_int]
kernel_reboot.restype = ctypes.c_int
LINUX_REBOOT_CMD_RESTART = 0x01234567


def emergency_reboot():
    time.sleep(2)  # allow the acknowledgement to reach the client
    result = kernel_reboot(LINUX_REBOOT_CMD_RESTART)
    if result != 0:
        print('Emergency reboot failed, errno:', ctypes.get_errno(), flush=True)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != '/health':
            self.send_error(404)
            return
        self.send_response(204)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_POST(self):
        if self.path != '/reboot' or self.headers.get('Content-Length') != '0':
            self.send_error(404)
            return
        self.send_response(202)
        self.send_header('Content-Length', '0')
        self.end_headers()
        self.wfile.flush()
        threading.Thread(target=emergency_reboot, daemon=False).start()

    def log_message(self, fmt, *args):
        pass


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(4)
        try:
            return self.tls.wrap_socket(sock, server_side=True), address
        except BaseException:
            sock.close()
            raise


def main():
    bind = os.environ['RECOVERY_BIND']  # explicit VPN address, never default to 0.0.0.0
    port = int(os.environ.get('RECOVERY_PORT', '8767'))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(os.environ['RECOVERY_CERT'], os.environ['RECOVERY_KEY'])
    context.load_verify_locations(cafile=os.environ['RECOVERY_CLIENT_CA'])
    context.verify_mode = ssl.CERT_REQUIRED
    server = Server((bind, port), Handler)
    server.tls = context
    server.serve_forever()


if __name__ == '__main__':
    main()
