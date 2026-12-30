"""Yahoo 即時推送：一條連線接收所有標的的報價。只用標準函式庫。"""
import base64, json, os, socket, struct

HOST = "streamer.finance.yahoo.com"


def decode(b64):
    """解開一則報價（protobuf）。欄位：1 代號 2 價格 3 時間(ms) 7 時段(1=正常交易) 9 量 10 高 11 低 12 漲跌"""
    u, i, out = base64.b64decode(b64), 0, {}

    def varint():
        nonlocal i
        r = sh = 0
        while True:
            b = u[i]
            i += 1
            r |= (b & 127) << sh
            sh += 7
            if not b & 128:
                return r
    while i < len(u):
        k = varint()
        f, w = k >> 3, k & 7
        if w == 0:
            v = varint()
            out[f] = v if f in (6, 7) else (v >> 1) ^ -(v & 1)
        elif w == 5:
            out[f] = struct.unpack_from("<f", u, i)[0]
            i += 4
        elif w == 1:
            out[f] = struct.unpack_from("<d", u, i)[0]
            i += 8
        elif w == 2:
            n = varint()
            out[f] = u[i:i + n].decode("utf-8", "replace")
            i += n
        else:
            raise ValueError("無法解析的欄位")
    return out


class Stream:
    def __init__(self, ctx, symbols, host=HOST, port=443):
        self.symbols, self.buf = symbols, b""
        raw = socket.create_connection((host, port), 20)
        self.s = ctx.wrap_socket(raw, server_hostname=host) if ctx else raw
        self.s.settimeout(30)
        try:
            self._hello(host)
        except Exception:
            self.s.close()
            raise

    def _hello(self, host):
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((f"GET /?version=2 HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                        "Origin: https://finance.yahoo.com\r\nUser-Agent: Mozilla/5.0\r\n\r\n").encode())
        while b"\r\n\r\n" not in self.buf:
            self._more()
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0] + b" ":
            raise OSError("推送連線被拒：" + head.split(b"\r\n")[0].decode("latin1"))
        self.subscribe()

    def _more(self):
        d = self.s.recv(65536)
        if not d:
            raise OSError("推送連線中斷")
        self.buf += d

    def _take(self, n):
        while len(self.buf) < n:
            self._more()
        d, self.buf = self.buf[:n], self.buf[n:]
        return d

    def _send(self, op, data):
        mask, n = os.urandom(4), len(data)
        head = bytes([128 | op]) + (bytes([128 | n]) if n < 126 else bytes([254]) + struct.pack(">H", n))
        self.s.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def subscribe(self):
        self._send(1, json.dumps({"subscribe": self.symbols}).encode())

    def close(self):
        self.s.close()

    def read(self):
        """回傳下一則報價（dict）；其他控制訊息回傳 None。"""
        while len(self.buf) < 2:                     # 這裡逾時只代表暫時沒有報價
            self._more()
        try:
            return self._message()
        except TimeoutError:
            raise OSError("推送訊息收到一半中斷") from None

    def _message(self):
        data = b""
        while True:
            a, b = self._take(2)
            n = b & 127
            if n == 126:
                n = struct.unpack(">H", self._take(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._take(8))[0]
            if n > 1 << 20:
                raise OSError("推送訊息過大")
            body = self._take(n)
            code = a & 15
            if code == 8:
                raise OSError("推送連線被關閉")
            if code == 9:
                self._send(10, body)
                return None
            if code == 10:
                return None
            data += body
            if a & 128:
                break
        j = json.loads(data)
        return decode(j["message"]) if j.get("type") == "pricing" else None
