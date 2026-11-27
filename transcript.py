"""读取本地合作方的演练记录。"""
import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


DATA = Path(__file__).resolve().parent / "data"


def load(root=DATA):
    """读取来源目录和按观测时间排列的业务来件。"""
    description = json.loads((root / "sources.json").read_text(encoding="utf-8"))
    with (root / "observations.jsonl").open(encoding="utf-8") as stream:
        records = [json.loads(line) for line in stream if line.strip()]
    return description, records


def handler(sources, records):
    class Feed(BaseHTTPRequestHandler):
        def reply(self, status, body):
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self):
            request = urlsplit(self.path)
            if request.path == "/sources":
                self.reply(200, sources)
                return
            if request.path != "/observations":
                self.reply(404, {"message": "未找到资料入口"})
                return
            query = parse_qs(request.query)
            source = query.get("source", [None])[0]
            if source is not None and source not in sources:
                self.reply(404, {"message": "未登记该来源"})
                return
            try:
                cutoff = int(query["through"][0]) if "through" in query else None
            except ValueError:
                self.reply(400, {"message": "观测截止时间应为整数"})
                return
            records_in_range = [
                row for row in records if (source is None or row["source"] == source)
                and (cutoff is None or row["observed"] <= cutoff)
            ]
            self.reply(200, records_in_range)

    return Feed


def serve(host, port, root=DATA):
    """启动本地只读资料端。"""
    sources, records = load(root)
    server = ThreadingHTTPServer((host, port), handler(sources, records))
    return server


def main():
    parser = argparse.ArgumentParser(description="本地合作方资料端")
    parser.add_argument("--port", default=8091, type=int, help="本机监听端口")
    args = parser.parse_args()
    with serve("127.0.0.1", args.port) as server:
        print(f"本地资料端口 {server.server_address[1]}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
