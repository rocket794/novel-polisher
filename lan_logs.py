"""LAN log sharing (1.3.8): send this PC's Novel Polisher logs to another PC on the home network, no internet.

Sender ("Send logs" button): zips the recent app and updater logs, the settings with secrets removed and version info.
No book text (no chapters, glossary, synopsis or review results). The zip goes by HTTP POST to the receiving PC.

Receiver ("Receive logs from other PCs", off by default): a small server on TCP port 5071 that only accepts computers on
the private home network (10.x, 172.16-31.x, 192.168.x, link-local, IPv6 private) and only uploads signed with the
pairing code both PCs share (HMAC-SHA256; the code itself is never sent). Uploads are saved to logs_inbox/ in the
Polisher folder (zip plus unpacked copy), and the page shows a toast. Discovery: the sender broadcasts a UDP question on
port 5072, receivers answer with their PC name; typing the PC name or IP works as a fallback.
Windows Firewall asks once on the receiving PC when the receiver starts the first time (allow on private networks).
"""
import hashlib
import hmac
import io
import ipaddress
import json
import os
import platform
import re
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import polisher as P

TCP_PORT = 5071
UDP_PORT = 5072
MAX_UPLOAD = 30 * 1024 * 1024
LOG_TAIL = 2 * 1024 * 1024
ASK = b"NOVELPOLISHER-LOGS?1"
ANSWER = b"NOVELPOLISHER-LOGS!1 "
CLOCK_SLACK = 24 * 3600
SECRET_KEY_RX = re.compile(r"token|secret|password|passwd|api[_-]?key|auth|cookie|credential|code", re.I)

STATE = {"receiving": False, "error": "", "events": [], "next_id": 1}
_SRV = {"http": None, "udp": None, "stop": None}
_LOCK = threading.RLock()
_FAILS = {}


# ---------------------------------------------------------------- settings
def settings_path():
    return Path(P.APP_DIR) / "lan_logs.json"


def load_settings():
    d = P.read_json(settings_path(), {}) or {}
    if not isinstance(d, dict):
        d = {}
    return {"receive": bool(d.get("receive")), "code": norm_code(d.get("code")), "send_to": str(d.get("send_to") or "")[:120]}


def save_settings(**kw):
    with _LOCK:
        d = load_settings()
        if "receive" in kw and kw["receive"] is not None:
            d["receive"] = bool(kw["receive"])
        if "code" in kw and kw["code"] is not None:
            d["code"] = norm_code(kw["code"])
        if "send_to" in kw and kw["send_to"] is not None:
            d["send_to"] = str(kw["send_to"]).strip()[:120]
        P.write_json(settings_path(), d)
        return d


def norm_code(c):
    return re.sub(r"[^A-Z0-9]", "", str(c or "").upper())[:16]


def new_code():
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(6))


def pc_name():
    return (os.environ.get("COMPUTERNAME") or socket.gethostname() or "PC")[:60]


def inbox_dir():
    return Path(P.APP_DIR) / "logs_inbox"


def app_version():
    try:
        return (Path(P.APP_DIR) / "VERSION").read_text(encoding="utf-8-sig").strip()
    except Exception:
        return "?"


def is_private(ip):
    try:
        a = ipaddress.ip_address(str(ip).split("%")[0])
    except ValueError:
        return False
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    return bool(a.is_private or a.is_loopback or a.is_link_local) and not a.is_multicast and not a.is_unspecified


def local_ips():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    try:                                      # the address used for the default route (no packet is sent)
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    return sorted(ip for ip in ips if is_private(ip) and not ip.startswith("127."))


def sign(code, ts, sender, body):
    msg = str(ts).encode() + b"\n" + sender.encode("utf-8") + b"\n" + hashlib.sha256(body).hexdigest().encode()
    return hmac.new(norm_code(code).encode(), msg, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------- receiver
def _safe(s):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(s or ""))[:60].strip("._") or "pc"


def _save_upload(sender, ip, body):
    d = inbox_dir()
    d.mkdir(parents=True, exist_ok=True)
    stem = "%s_%s" % (_safe(sender), time.strftime("%Y%m%d-%H%M%S"))
    (d / (stem + ".zip")).write_bytes(body)
    out = d / stem
    out.mkdir(exist_ok=True)
    n, total = 0, 0
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            parts = [_safe(p) for p in re.split(r"[\\/]+", info.filename) if p not in ("", ".", "..")]
            if not parts:
                continue
            total += info.file_size
            if total > 200 * 1024 * 1024:
                break
            dst = out.joinpath(*parts)
            dst.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as f:
                dst.write_bytes(f.read())
            n += 1
    with _LOCK:
        ev = {"id": STATE["next_id"], "at": time.strftime("%Y-%m-%d %H:%M:%S"), "from": sender, "ip": ip,
              "folder": "logs_inbox/" + stem, "files": n}
        STATE["next_id"] += 1
        STATE["events"].append(ev)
        del STATE["events"][:-30]
    print("[lan_logs] received logs from %s (%s): %s, %d files" % (sender, ip, ev["folder"], n))
    return ev


class _Handler(BaseHTTPRequestHandler):
    server_version = "NovelPolisherLogs/1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, status, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not is_private(self.client_address[0]):
            return self._send(403, {"ok": False, "error": "only computers on the home network may connect"})
        if self.path.startswith("/ping"):
            return self._send(200, {"ok": True, "app": "novel-polisher", "name": pc_name(), "version": app_version()})
        return self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        ip = self.client_address[0]
        if not is_private(ip):
            return self._send(403, {"ok": False, "error": "only computers on the home network may send logs"})
        if self.path.split("?")[0] != "/logs":
            return self._send(404, {"ok": False, "error": "not found"})
        now = time.time()
        fails = [t for t in _FAILS.get(ip, []) if now - t < 600]
        _FAILS[ip] = fails
        if len(fails) >= 10:
            return self._send(429, {"ok": False, "error": "too many wrong pairing codes; wait 10 minutes"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > MAX_UPLOAD:
            return self._send(413, {"ok": False, "error": "upload is empty or too big"})
        body, left = b"", n
        while left > 0:
            chunk = self.rfile.read(min(left, 1 << 20))
            if not chunk:
                break
            body += chunk
            left -= len(chunk)
        if len(body) != n:
            return self._send(400, {"ok": False, "error": "upload was cut off"})
        code = load_settings().get("code")
        if not code:
            return self._send(403, {"ok": False, "error": "the receiving PC has no pairing code set yet"})
        sender = urllib.parse.unquote(self.headers.get("X-NP-From") or "")[:60] or ip
        ts = self.headers.get("X-NP-Time") or "0"
        try:
            ok_time = abs(now - float(ts)) <= CLOCK_SLACK
        except ValueError:
            ok_time = False
        if not ok_time:
            return self._send(403, {"ok": False, "error": "the clocks of the two PCs differ by more than a day"})
        if not hmac.compare_digest(sign(code, ts, sender, body), str(self.headers.get("X-NP-Auth") or "")):
            fails.append(now)
            return self._send(403, {"ok": False, "error": "the pairing code does not match the one on the receiving PC"})
        if not zipfile.is_zipfile(io.BytesIO(body)):
            return self._send(400, {"ok": False, "error": "the upload is not a zip file"})
        try:
            ev = _save_upload(sender, ip, body)
        except Exception as e:
            return self._send(500, {"ok": False, "error": "could not save the logs on the receiving PC: %s" % e})
        return self._send(200, {"ok": True, "receiver": pc_name(), "folder": ev["folder"], "files": ev["files"]})


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"    # on Windows this would let two programs share the port


def _udp_loop(sock, stop):
    while not stop.is_set():
        try:
            data, addr = sock.recvfrom(512)
        except socket.timeout:
            continue
        except OSError:
            if stop.is_set():
                break
            time.sleep(0.5)
            continue
        if data.strip() == ASK and is_private(addr[0]):
            info = {"name": pc_name(), "port": TCP_PORT, "version": app_version()}
            try:
                sock.sendto(ANSWER + json.dumps(info).encode("utf-8"), addr)
            except OSError:
                pass
    try:
        sock.close()
    except OSError:
        pass


def start_receiver():
    with _LOCK:
        if _SRV["http"]:
            return True
        try:
            srv = _Server(("0.0.0.0", TCP_PORT), _Handler)
        except OSError as e:
            STATE.update(receiving=False, error="could not listen on port %d (%s); is another program using it?" % (TCP_PORT, e))
            return False
        threading.Thread(target=srv.serve_forever, name="lan-logs-http", daemon=True).start()
        _SRV["http"] = srv
        stop = threading.Event()
        _SRV["stop"] = stop
        err = ""
        try:
            u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            u.bind(("0.0.0.0", UDP_PORT))
            u.settimeout(1.0)
            threading.Thread(target=_udp_loop, args=(u, stop), name="lan-logs-udp", daemon=True).start()
            _SRV["udp"] = u
        except OSError as e:
            err = "search answers are off (UDP port %d: %s); the other PC can still type this PC's name or IP" % (UDP_PORT, e)
        STATE.update(receiving=True, error=err)
        print("[lan_logs] receiving logs on port %d" % TCP_PORT)
        return True


def stop_receiver():
    with _LOCK:
        srv, _SRV["http"] = _SRV["http"], None
        if _SRV["stop"]:
            _SRV["stop"].set()
        _SRV["udp"] = None
        STATE.update(receiving=False, error="")
    if srv:
        threading.Thread(target=lambda: (srv.shutdown(), srv.server_close()), daemon=True).start()


def start_if_enabled():
    try:
        if load_settings().get("receive"):
            start_receiver()
    except Exception as e:
        STATE["error"] = str(e)


def status(since=0):
    s = load_settings()
    with _LOCK:
        evs = [e for e in STATE["events"] if e["id"] > int(since or 0)]
        last = STATE["next_id"] - 1
    return {"settings": s, "receiving": STATE["receiving"], "error": STATE["error"], "pc_name": pc_name(),
            "ips": local_ips(), "port": TCP_PORT, "inbox": str(inbox_dir()), "events": evs, "last_event": last,
            "frozen": bool(getattr(sys, "frozen", False))}


# ---------------------------------------------------------------- sender
def discover(timeout=2.0):
    """UDP broadcast: receivers on the home network answer with their name. Returns [{name, ip, port, version}]."""
    mine = set(local_ips())
    targets = {"255.255.255.255"}
    for ip in mine:
        parts = ip.split(".")
        if len(parts) == 4:
            targets.add(".".join(parts[:3] + ["255"]))
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.settimeout(0.25)
    found = {}
    try:
        for t in targets:
            try:
                s.sendto(ASK, (t, UDP_PORT))
            except OSError:
                pass
        end = time.time() + timeout
        while time.time() < end:
            try:
                data, addr = s.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data.startswith(ANSWER) or not is_private(addr[0]):
                continue
            try:
                info = json.loads(data[len(ANSWER):].decode("utf-8"))
            except Exception:
                continue
            found[addr[0]] = {"name": str(info.get("name") or addr[0])[:60], "ip": addr[0],
                              "port": int(info.get("port") or TCP_PORT), "version": str(info.get("version") or ""),
                              "self": addr[0] in mine}
    finally:
        s.close()
    return sorted(found.values(), key=lambda x: (x["self"], x["name"].lower()))


def _tail(path, n=LOG_TAIL):
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - n))
        data = f.read()
    if size > n:
        data = b"[... only the last %d KB of this log ...]\n" % (n // 1024) + data
    return data


def _redact(o):
    if isinstance(o, dict):
        return {k: ("***removed***" if SECRET_KEY_RX.search(str(k)) else _redact(v)) for k, v in o.items()}
    if isinstance(o, list):
        return [_redact(v) for v in o]
    if isinstance(o, str):
        return re.sub(r"(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9]{20,})", "***removed***", o)
    return o


def _info():
    info = {"pc_name": pc_name(), "app_version": app_version(), "frozen_exe": bool(getattr(sys, "frozen", False)),
            "program": sys.executable, "folder": str(P.APP_DIR), "python": sys.version, "platform": platform.platform(),
            "time": time.strftime("%Y-%m-%d %H:%M:%S %z"), "listen_installed": False}
    try:
        import importlib.util
        info["listen_installed"] = importlib.util.find_spec("listen") is not None
    except Exception:
        pass
    try:
        info["job"] = {k: v for k, v in P.JOB.items() if isinstance(v, (str, int, float, bool, type(None)))}
    except Exception:
        pass
    try:
        import glossary_review as GR
        info["review"] = {k: v for k, v in GR.REVIEW.items() if isinstance(v, (str, int, float, bool, type(None)))}
    except Exception:
        pass
    try:
        import update_check as UC
        info["update"] = {k: v for k, v in UC.status().items() if isinstance(v, (str, int, float, bool, type(None)))}
    except Exception:
        pass
    url = "http://127.0.0.1:11434"
    try:
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        info["ollama_version"] = json.loads(op.open(url + "/api/version", timeout=2).read().decode()).get("version")
        tags = json.loads(op.open(url + "/api/tags", timeout=3).read().decode())
        info["ollama_models"] = [{"name": m.get("name"), "size": m.get("size")} for m in tags.get("models", [])]
    except Exception as e:
        info["ollama"] = "not reachable at %s (%s)" % (url, e)
    return info


def build_zip():
    """The zip that is sent: logs, settings without secrets, version info, glossary and review results, chapter
    status and error texts. No book text."""
    home = Path(P.APP_DIR)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        names = []
        for f in sorted(home.glob("*.log")) + sorted(home.glob("*.log.[0-9]")):
            try:
                z.writestr("logs/" + f.name, _tail(f))
                names.append(f.name)
            except Exception as e:
                z.writestr("logs/" + f.name + ".error.txt", str(e))
        for name in ("update_settings.json", "lan_logs.json"):
            f = home / name
            if f.exists():
                try:
                    z.writestr("settings/" + name, json.dumps(_redact(json.loads(f.read_text(encoding="utf-8-sig"))), indent=2))
                except Exception as e:
                    z.writestr("settings/" + name + ".error.txt", str(e))
        for name in ("VERSION", "version.json", "prompts.json"):
            f = home / name
            if f.exists() and f.stat().st_size < 2 * 1024 * 1024:
                z.writestr("app/" + name, f.read_bytes())
        books = []
        try:
            for d in sorted(Path(P.PROJECTS_DIR).iterdir()):
                pj = d / "project.json"
                if not pj.exists():
                    continue
                try:
                    p = json.loads(pj.read_text(encoding="utf-8-sig"))
                except Exception as e:
                    books.append({"folder": d.name, "error": str(e)})
                    continue
                chs = p.get("chapters") or []
                st = {}
                for c in chs:
                    k = str(c.get("status") if isinstance(c, dict) else "?")
                    st[k] = st.get(k, 0) + 1
                # 1.3.9: each chapter's number, status and error text (no titles or text), plus review and glossary
                per = []
                for ch in chs:
                    if not isinstance(ch, dict):
                        continue
                    e = {"num": ch.get("num"), "status": ch.get("status")}
                    for k in ("error", "sec", "polished_at"):
                        if ch.get(k) not in (None, ""):
                            e[k] = ch.get(k)
                    per.append(e)
                books.append({"folder": d.name, "chapters": len(chs), "chapter_status": st, "chapter_list": per,
                              "settings": _redact(p.get("settings") or {})})
                for name in ("glossary_review.json", "glossary.json"):
                    f = d / name
                    if f.exists() and f.stat().st_size < 20 * 1024 * 1024:
                        try:
                            z.writestr("projects/%s/%s" % (d.name, name), f.read_bytes())
                        except Exception as ex:
                            z.writestr("projects/%s/%s.error.txt" % (d.name, name), str(ex))
        except Exception as e:
            books.append({"error": str(e)})
        z.writestr("settings/books.json", json.dumps(books, indent=2))
        info = _info()
        info["logs_included"] = names
        z.writestr("info.json", json.dumps(_redact(info), indent=2, default=str))
        z.writestr("README.txt", "Novel Polisher logs from %s, %s. Logs, settings (secrets removed), version info, "
                                 "glossary, review results and chapter status; no book text.\n" % (pc_name(), time.strftime("%Y-%m-%d %H:%M")))
    return buf.getvalue()


def _resolve(target):
    host, port = str(target or "").strip(), TCP_PORT
    host = re.sub(r"^\\\\", "", host).strip("/")
    if host.count(":") == 1 and host.split(":")[1].isdigit():
        host, port = host.split(":")[0], int(host.split(":")[1])
    host = host.strip("[]")
    try:
        ipaddress.ip_address(host)
        return host, port
    except ValueError:
        pass
    infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    ips = [i[4][0] for i in infos]
    priv = [ip for ip in ips if is_private(ip)]
    if not priv:
        raise ValueError("%s is not on the home network (%s), so logs are not sent there" % (host, ", ".join(ips) or "no address"))
    return priv[0], port


def send(target, code=None):
    """Send the logs. Returns a dict with ok and a message for the user (never raises for network problems)."""
    s = load_settings()
    code = norm_code(code if code is not None else s.get("code"))
    target = str(target or s.get("send_to") or "").strip()
    if not target:
        return {"ok": False, "message": "Choose the receiving PC (Search network) or type its name or IP address."}
    if len(code) < 4:
        return {"ok": False, "message": "Type the pairing code shown on the receiving PC (at least 4 letters or digits)."}
    try:
        ip, port = _resolve(target)
    except socket.gaierror:
        return {"ok": False, "message": "Could not find a PC called \"%s\" on the network. Type its IP address instead "
                                        "(shown on that PC under Logs > Receive)." % target}
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    if not is_private(ip):
        return {"ok": False, "message": "%s is not a home-network address, so logs are not sent there." % ip}
    save_settings(code=code, send_to=target)
    try:
        body = build_zip()
    except Exception as e:
        return {"ok": False, "message": "Could not collect the logs: %s" % e}
    ts, sender = str(int(time.time())), pc_name()
    req = urllib.request.Request("http://%s:%d/logs" % (ip, port), data=body, method="POST", headers={
        "Content-Type": "application/zip", "X-NP-From": urllib.parse.quote(sender), "X-NP-Time": ts,
        "X-NP-Auth": sign(code, ts, sender, body)})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    where = target if target == ip else "%s (%s)" % (target, ip)
    try:
        r = opener.open(req, timeout=30)
        j = json.loads(r.read().decode("utf-8") or "{}")
        print("[lan_logs] sent %d KB of logs to %s" % (len(body) // 1024, where))
        return {"ok": True, "message": "Logs sent to %s (%d KB). They are saved there in %s." % (
            j.get("receiver") or where, max(1, len(body) // 1024), j.get("folder") or "logs_inbox")}
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read().decode("utf-8")).get("error")
        except Exception:
            err = ""
        return {"ok": False, "message": "%s refused the logs: %s." % (where, err or "HTTP %s" % e.code)}
    except urllib.error.URLError as e:
        r = e.reason
        if isinstance(r, ConnectionRefusedError):
            return {"ok": False, "message": "%s is on, but it is not receiving logs. On that PC open Novel Polisher, click "
                                            "Logs and tick \"Receive logs from other PCs\"." % where}
        if isinstance(r, (socket.timeout, TimeoutError)):
            return {"ok": False, "message": "No answer from %s. Is that PC on, with Novel Polisher open and receiving turned "
                                            "on? If Windows Firewall asked there, it must be allowed (private networks)." % where}
        return {"ok": False, "message": "Could not reach %s: %s" % (where, r)}
    except (socket.timeout, TimeoutError):
        return {"ok": False, "message": "No answer from %s in time. Check that Windows Firewall on that PC allows Novel "
                                        "Polisher on private networks." % where}
    except Exception as e:
        return {"ok": False, "message": "Sending failed: %s" % e}
