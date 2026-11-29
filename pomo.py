#!/usr/bin/env python3
import argparse, json, os, random, shlex, shutil, socket, subprocess, sys, time, select, termios, tty
from pathlib import Path

WORK_SOURCES = [
    ("show", "spotify:show:17fbhE2k4xVcyHyMXXejnc"),
    ("playlist", "spotify:playlist:1BC7DsARF1AbyFwyfGl0ay"),
    ("playlist", "spotify:playlist:6e1377pNLU3Y90IOV0E2g"),
]
BASE = Path(os.environ.get("XDG_RUNTIME_DIR", f"/tmp/pomo-{os.getuid()}"))
STATE = BASE / "pomo.json"
SOCK = BASE / "pomo.sock"


def notify(title, body):
    if shutil.which("notify-send"):
        try:
            subprocess.run(["notify-send", title, body], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


def playerctl(*args):
    if not shutil.which("playerctl"):
        return False
    try:
        return subprocess.run(["playerctl", "--player=spotify", *args], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def play_music():
    kind, uri = random.choice(WORK_SOURCES)
    playerctl("open", uri)
    playerctl("shuffle", "On")
    if kind == "playlist":
        playerctl("loop", "Playlist")
    playerctl("play")
    return kind, uri


def read_state():
    try: return json.loads(STATE.read_text())
    except (OSError, json.JSONDecodeError): return {"phase": "stopped"}


def write_state(s):
    try:
        BASE.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(s, indent=2) + "\n")
        tmp.replace(STATE)
    except OSError:
        pass


def snapshot(s):
    remaining = max(0, s.get("deadline", time.time()) - time.time()) if s.get("phase") != "paused" else s.get("remaining", 0)
    out = dict(s)
    out["remaining_seconds"] = int(remaining + 0.999)
    out["remaining_mmss"] = f"{int(remaining)//60:02d}:{int(remaining)%60:02d}"
    return out


def daemon(work, rest, add_seconds, add_command):
    BASE.mkdir(parents=True, exist_ok=True)
    try: SOCK.unlink()
    except FileNotFoundError: pass
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(SOCK)); os.chmod(SOCK, 0o600); server.listen(8); server.settimeout(0.25)
    s = {"phase":"work", "work_minutes":work, "rest_minutes":rest, "deadline":time.time()+work*60, "remaining":work*60, "session":1, "add_seconds":add_seconds, "add_command":add_command, "source":None}
    kind, uri = play_music(); s["source"] = {"type":kind,"uri":uri}
    write_state(s); notify("Pomodoro: focus", f"Work session started ({work} minutes)")
    try:
        while True:
            try:
                conn, _ = server.accept()
                with conn:
                    command = json.loads(conn.recv(8192).decode() or "{}")
                    reply = handle(command, s)
                    conn.sendall(json.dumps(reply).encode())
                if reply.get("quit"): break
                s = read_state()
            except socket.timeout: pass
            except (OSError, ValueError, TypeError):
                continue
            if s["phase"] in ("work", "rest") and time.time() >= s.get("deadline", 0):
                if s["phase"] == "work":
                    s.update(phase="rest", deadline=time.time()+rest*60, remaining=rest*60)
                    playerctl("pause"); notify("Pomodoro: break", f"Rest for {rest} minutes")
                else:
                    s.update(phase="work", deadline=time.time()+work*60, remaining=work*60, session=s.get("session",0)+1)
                    kind, uri = play_music(); s["source"]={"type":kind,"uri":uri}
                    notify("Pomodoro: focus", f"Work session {s['session']} ({work} minutes)")
                write_state(s)
    finally:
        server.close()
        try: SOCK.unlink()
        except FileNotFoundError: pass


def handle(c, s):
    cmd=c.get("cmd")
    if cmd == "status": return snapshot(s)
    if cmd == "start": return {"error":"Already running"}
    if cmd == "stop":
        s={"phase":"stopped"}; write_state(s); return {"ok":True,"quit":True}
    if cmd == "pause":
        if s["phase"] in ("work","rest"):
            s["remaining"]=max(0,s["deadline"]-time.time()); s["resume_phase"]=s["phase"]; s["phase"]="paused"; write_state(s)
        return {"ok":True}
    if cmd == "resume":
        if s["phase"] == "paused":
            s["deadline"]=time.time()+s.get("remaining",0); s["phase"]=s.get("resume_phase","work"); write_state(s)
        return {"ok":True}
    if cmd == "add":
        delta=int(c.get("seconds",s.get("add_seconds",300)))
        if s["phase"] == "paused": s["remaining"] += delta
        elif s["phase"] in ("work","rest"): s["deadline"] += delta
        write_state(s)
        hook=s.get("add_command")
        if hook:
            try: subprocess.Popen(shlex.split(hook), start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (OSError, ValueError): pass
        return {"ok":True,"added_seconds":delta}
    if cmd == "skip":
        if s["phase"] == "work":
            s.update(phase="rest",deadline=time.time()+s.get("rest_minutes",5)*60,remaining=s.get("rest_minutes",5)*60); playerctl("pause"); notify("Pomodoro: break","Work skipped; break started")
        elif s["phase"] == "rest":
            s.update(phase="work",deadline=time.time()+s.get("work_minutes",20)*60,remaining=s.get("work_minutes",20)*60,session=s.get("session",0)+1)
            kind,uri=play_music(); s["source"]={"type":kind,"uri":uri}; notify("Pomodoro: focus","Break skipped; work started")
        write_state(s); return {"ok":True}
    return {"error":"Unknown command"}


def send(cmd, **kwargs):
    if not SOCK.exists(): print("Pomodoro is not running. Start with: pomo start", file=sys.stderr); return 1
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as c:
            c.settimeout(3); c.connect(str(SOCK)); c.sendall(json.dumps({"cmd":cmd,**kwargs}).encode()); data=c.recv(8192)
        result=json.loads(data.decode());
        if result.get("error"): print(result["error"],file=sys.stderr); return 1
        if cmd=="status": print(json.dumps(result,indent=2))
        elif cmd=="stop": print("Stopped")
        else: print(result)
        return 0
    except (OSError, ValueError) as e: print(f"Cannot reach Pomodoro daemon: {e}",file=sys.stderr); return 1


def watch():
    fd = sys.stdin.fileno()
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    old_settings = termios.tcgetattr(fd) if interactive else None
    if interactive: tty.setcbreak(fd)
    try:
        while True:
            s = read_state()
            phase = s.get("phase", "stopped")
            remaining = snapshot(s).get("remaining_seconds", 0)
            phase_key = s.get("resume_phase", "work") if phase == "paused" else phase
            total = max(1, int(s.get(f"{phase_key}_minutes", 20 if phase_key == "work" else 5)) * 60)
            filled = min(30, int(30 * max(0, total - remaining) / total))
            bar = "#" * filled + "-" * (30 - filled)
            clock = f"{remaining // 60:02d}:{remaining % 60:02d}"
            screen = f"POMODORO | SESSION {s.get('session', 0)}\n\n[{phase.upper()}] {clock}\n[{bar}]\n\nSpace: pause/resume  [n] next track  +: add  [q] exit\n"
            sys.stdout.write("\033[2J\033[H" + screen); sys.stdout.flush()
            if interactive:
                ready, _, _ = select.select([fd], [], [], 1)
                if ready:
                    key = sys.stdin.read(1)
                    if key.lower() == "q": return 0
                    if key.lower() == "n":
                        playerctl("next")
                    else:
                        action = {" ": "pause" if phase in ("work", "rest") else "resume", "+": "add"}.get(key)
                        if action and phase != "stopped": send(action)
            else: time.sleep(1)
    except (KeyboardInterrupt, OSError):
        return 130
    finally:
        if interactive:
            try: termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
            except (OSError, termios.error): pass
        sys.stdout.write("\033[0m\n"); sys.stdout.flush()


def main():
    p=argparse.ArgumentParser(prog="pomo",description="Pomodoro timer with Spotify and AGS-readable JSON status")
    sub=p.add_subparsers(dest="action",required=True)
    st=sub.add_parser("start"); st.add_argument("--work",type=int,default=20,help="work minutes (default 20)"); st.add_argument("--rest",type=int,default=5,help="rest minutes (default 5)"); st.add_argument("--add-seconds",type=int,default=300,help="seconds per add command (default 300)"); st.add_argument("--add-command",help="optional shell-like command launched on each add, e.g. 'notify-send Added-time'")
    for name in ("status","pause","resume","skip","stop","watch"): sub.add_parser(name)
    for name in ("next", "skip-track"): sub.add_parser(name)
    ad=sub.add_parser("add"); ad.add_argument("minutes",nargs="?",type=float,help="minutes; omit to use configured shortcut amount")
    a=p.parse_args()
    if a.action=="next" or a.action=="skip-track": return 0 if playerctl("next") else 1
    if a.action=="watch": return watch()
    if a.action=="start":
        if a.work<=0 or a.rest<=0 or a.add_seconds<=0: p.error("durations must be positive")
        if SOCK.exists(): print("A Pomodoro daemon may already be running; use pomo status or pomo stop.",file=sys.stderr); return 1
        pid=os.fork()
        if pid: print(f"Started (PID {pid}); status file: {STATE}"); return 0
        os.setsid()
        with open(os.devnull,"rb") as inp, open(os.devnull,"ab") as out:
            os.dup2(inp.fileno(),0); os.dup2(out.fileno(),1); os.dup2(out.fileno(),2)
        daemon(a.work,a.rest,a.add_seconds,a.add_command); os._exit(0)
    if a.action=="add" and a.minutes is not None and a.minutes <= 0: p.error("added minutes must be positive")
    if a.action=="add": return send("add", **({"seconds":int(a.minutes*60)} if a.minutes is not None else {}))
    return send(a.action)

if __name__=="__main__":
    try: sys.exit(main())
    except KeyboardInterrupt: sys.exit(130)
