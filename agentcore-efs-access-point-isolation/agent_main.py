import http.server, json, os, subprocess, socket, time
MNT = "/mnt/efs"
RT = os.environ.get("RUNTIME_NAME", "unknown")
def sh(c):
    p = subprocess.run(c, shell=True, capture_output=True, text=True); return (p.stdout + p.stderr).strip()
def listing():
    out = []
    for n in sorted(os.listdir(MNT)):
        st = os.stat(os.path.join(MNT, n)); out.append({"name": n, "size": st.st_size, "uid": st.st_uid, "mtime": st.st_mtime})
    return out
class H(http.server.BaseHTTPRequestHandler):
    def _send(self, code, obj):
        b = json.dumps(obj).encode(); self.send_response(code)
        self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        self._send(200, {"status": "Healthy", "time_of_last_update": int(time.time())})
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0)); body = json.loads(self.rfile.read(n) or b"{}")
        act = body.get("action", "info"); r = {"runtime": RT, "action": act, "host": socket.gethostname(), "whoami": sh("id")}
        try:
            if os.path.ismount(MNT) or os.path.isdir(MNT):
                r["mount"] = sh(f"grep {MNT} /proc/mounts"); r["df"] = sh(f"df -h {MNT}")
            if act == "probe":
                # VM uptime / process start (since boot) / first write+fsync latency on the mount
                up = float(open("/proc/uptime").read().split()[0])
                tck = os.sysconf("SC_CLK_TCK"); pst = int(open("/proc/self/stat").read().rsplit(")",1)[1].split()[19]) / tck
                t0 = time.time(); fn = os.path.join(MNT, f".probe_{RT}_{int(t0*1000)}")
                with open(fn, "wb") as f:
                    f.write(b"x"); f.flush(); os.fsync(f.fileno())
                os.remove(fn)
                r["probe"] = {"vm_uptime_s": round(up, 3), "proc_start_since_boot_s": round(pst, 3),
                              "first_request_after_proc_start_s": round(up - pst, 3), "write_fsync_ms": round((time.time()-t0)*1000, 2)}
            if act == "write":
                cnt = int(body.get("count", 10)); written = []
                for i in range(1, cnt + 1):
                    fn = f"{RT}_file{i:02d}.bin"
                    with open(os.path.join(MNT, fn), "wb") as f:
                        f.write(os.urandom(1024 * 1024)); f.flush(); os.fsync(f.fileno())
                    written.append(fn)
                r["written"] = written
            r["files"] = listing()
            r["sha256_head"] = sh(f"cd {MNT} && ls | head -3 | xargs -r sha256sum")
        except Exception as e:
            r["error"] = repr(e)
        self._send(200, r)
    def log_message(self, *a): pass
if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
