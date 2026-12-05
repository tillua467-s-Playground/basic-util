#!/usr/bin/env python3
"""
Start the apps in this repo with one command.

  python run.py                 start both  (mplayer :8000, gallery :8100)
  python run.py gallery         only the gallery
  python run.py mplayer         only the music player
  python run.py --host 0.0.0.0  reachable from your phone / LAN
  python run.py --open          also open the browser tabs
  python run.py --gallery-port 9000 --mplayer-port 9001

Ctrl+C stops everything.
"""
import argparse, subprocess, sys, threading, time, webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APPS = {
    "mplayer": {"dir": "mplayer", "script": "server.py", "port": 8000, "color": "\033[36m"},
    "gallery": {"dir": "gallery", "script": "gallery_server.py", "port": 8100, "color": "\033[35m"},
}
RESET = "\033[0m"


def pump(name, color, proc):
    for line in proc.stdout:
        print(f"{color}[{name}]{RESET} {line.rstrip()}", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("apps", nargs="*", help="mplayer and/or gallery (default: both)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--open", action="store_true", help="open each app in the browser")
    for n, a in APPS.items():
        ap.add_argument(f"--{n}-port", type=int, default=a["port"])
    args = ap.parse_args()

    chosen = args.apps or list(APPS)
    bad = [a for a in chosen if a not in APPS]
    if bad:
        ap.error(f"unknown app: {', '.join(bad)} (choose from: {', '.join(APPS)})")

    procs = {}
    for n in dict.fromkeys(chosen):
        a = APPS[n]
        script = ROOT / a["dir"] / a["script"]
        if not script.exists():
            print(f"[run] {script} not found, skipping {n}")
            continue
        port = getattr(args, f"{n}_port")
        cmd = [sys.executable, "-u", str(script), "--host", args.host, "--port", str(port), "--no-browser"]
        p = subprocess.Popen(cmd, cwd=script.parent, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        procs[n] = (p, port)
        threading.Thread(target=pump, args=(n, a["color"], p), daemon=True).start()

    if not procs:
        sys.exit("Nothing to start.")
    shown = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    time.sleep(1.2)
    print("\n  Running:")
    for n, (p, port) in procs.items():
        print(f"    {n:<8} http://{shown}:{port}" + ("" if p.poll() is None else "   (exited, see log above)"))
    print("  Ctrl+C to stop.\n", flush=True)
    if args.open:
        for n, (p, port) in procs.items():
            if p.poll() is None:
                webbrowser.open(f"http://{shown}:{port}")

    try:
        while procs:
            for n, (p, _) in list(procs.items()):
                if p.poll() is not None:
                    print(f"[run] {n} stopped (exit code {p.returncode})")
                    del procs[n]
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n[run] stopping…")
    finally:
        for p, _ in procs.values():
            p.terminate()
        for p, _ in procs.values():
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    main()
