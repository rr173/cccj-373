"""http.server 适配器：把 Api 暴露成真正的 HTTP 服务。

用法：
    python3 -m case_export.server [--port 8080] [--data-dir ./case-export-data]

状态持久化（均为临时文件 + os.replace 原子写入，重启后自动恢复）：
    <data-dir>/placement_state.json          安置/名额/调换
    <data-dir>/settlement_state.json        报销结算
    <data-dir>/case_corrections_state.json   个案合并/拆回纠错记录
--data-dir 传空字符串则退回纯内存模式。
"""

from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, urlsplit

from .api import Api
from .placement import PlacementService
from .settlement import SettlementService


def make_handler(api: Api):
    class Handler(BaseHTTPRequestHandler):
        def _dispatch(self, method: str):
            parts = urlsplit(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw) if raw else None
            except json.JSONDecodeError:
                body = None
            headers = {k: v for k, v in self.headers.items()}
            status, payload = api.handle(
                method,
                parts.path,
                body=body,
                headers=headers,
                query=dict(parse_qsl(parts.query)),
            )
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_PUT(self):
            self._dispatch("PUT")

        def do_DELETE(self):
            self._dispatch("DELETE")

        def log_message(self, *args):  # 静默
            pass

    return Handler


def main():
    parser = argparse.ArgumentParser(description="case export service")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--data-dir", default="./case-export-data",
                        help="调换/安置状态的持久化目录"
                             "（默认 ./case-export-data；传空字符串则纯内存运行）")
    args = parser.parse_args()
    data_dir = args.data_dir or None
    placement = PlacementService(data_dir=data_dir)
    settlement = SettlementService(placement=placement, data_dir=data_dir)
    api = Api(placement_service=placement, settlement_service=settlement)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(api))
    where = data_dir or "(in-memory)"
    print(f"case-export-service listening on 127.0.0.1:{args.port} "
          f"(state dir: {where}; placement_state.json + settlement_state.json "
          f"+ case_corrections_state.json)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
