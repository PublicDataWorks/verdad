# Tiny local stand-in for the Supabase API gateway: /rest/v1/* -> PostgREST on :3001.
import http.server
import urllib.request

UP = "http://127.0.0.1:3001"


class H(http.server.BaseHTTPRequestHandler):
    def _go(self):
        path = self.path
        if not path.startswith("/rest/v1"):
            self.send_response(404)
            self.end_headers()
            return
        n = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(n) if n else None
        req = urllib.request.Request(UP + path[len("/rest/v1") :] or "/", data=body, method=self.command)
        for k, v in self.headers.items():
            if k.lower() not in ("host", "content-length", "connection", "accept-encoding"):
                req.add_header(k, v)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            r = opener.open(req, timeout=60)
            code, hdrs, data = r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            code, hdrs, data = e.code, e.headers, e.read()
        self.send_response(code)
        for k, v in hdrs.items():
            if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                self.send_header(k, v)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PATCH = do_DELETE = do_PUT = do_HEAD = _go

    def log_message(self, *a):
        pass


http.server.ThreadingHTTPServer(("127.0.0.1", 54321), H).serve_forever()
