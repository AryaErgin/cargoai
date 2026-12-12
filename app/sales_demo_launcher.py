"""Serve the isolated sales scene locally. Stop only the processes started by this launcher."""
import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
from time import monotonic, sleep
from urllib.error import URLError
from urllib.request import urlopen

from database.sales_demo import ROOT, prepare

API = "http://127.0.0.1:8100"
SITE = "http://localhost:3000"
OPERATOR = SITE + "/internal/sourcing"


def check_ports():
    for port in (3000, 8100):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                raise RuntimeError(f"Port {port} is already in use. Close the existing local server before starting the demo.") from None


def wait_for(urls, children, timeout=100):
    deadline = monotonic() + timeout
    for url in urls:
        while monotonic() < deadline:
            if any(p.poll() is not None for p in children):
                raise RuntimeError("A demo server exited during startup. Check the log files beside the demo database.")
            try:
                with urlopen(url, timeout=3) as response:
                    return_data = response.read()
                    if response.status == 200:
                        break
            except (URLError, TimeoutError):
                sleep(0.3)
        else:
            raise RuntimeError(f"Local server did not become ready at {url}")
    return return_data


def _stop(child):
    if child.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill.exe", "/PID", str(child.pid), "/T", "/F"], capture_output=True)
    else:
        os.killpg(child.pid, signal.SIGTERM)
    try:
        child.wait(timeout=8)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def serve(*, check=False):
    scene = prepare()
    next_cli = ROOT / "frontend" / "node_modules" / "next" / "dist" / "bin" / "next"
    node = shutil.which("node")
    if not node or not next_cli.is_file():
        raise RuntimeError("Install the frontend dependencies or run start-sales-demo.ps1 for setup.")
    check_ports()
    runtime = Path(scene["inputs"]).parent
    environment = {**os.environ, "DATABASE_URL": scene["database_url"], "CARGOAI_DEMO_TENANT_ID": scene["tenant_id"],
        "CARGOAI_LOCAL_DEMO": "1", "CARGOAI_LOCAL_INTERNAL_OPERATOR": "1", "CARGOAI_FRONTEND_ORIGIN": SITE,
        "OPENAI_API_KEY": "offline-test-placeholder", "OPENAI_BASE_URL": "http://127.0.0.1:1/v1",
        "NEXT_PUBLIC_API_BASE_URL": API, "NEXT_PUBLIC_SALES_DEMO": "1", "NEXT_TELEMETRY_DISABLED": "1"}
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    children = []
    try:
        for cwd, logfile, cmd in [
            (ROOT, "backend.log", [sys.executable, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1",
                                   "--port", "8100", "--no-proxy-headers", "--no-access-log"]),
            (ROOT / "frontend", "frontend.log", [node, str(next_cli), "dev", "--hostname", "127.0.0.1", "--port", "3000"])]:
            with (runtime / logfile).open("ab") as log:
                children.append(subprocess.Popen(cmd, cwd=cwd, env=environment, stdout=log, stderr=log, **options))
        comparison = json.loads(wait_for([API + "/internal/sourcing/quote-requests/" + scene["request_id"] + "/comparison"], children))
        html = wait_for([OPERATOR], children)
        if not comparison.get("rows") or b"Demo verisi" not in html:
            raise RuntimeError("The synthetic comparison or demo label is missing from the running application")
        print(f"Demo verisi | {scene['prepared_offers']} offers | {scene['sell_total']} {scene['currency']}\n"
              f"Door-to-door: {scene['door_to_door']['lane']} ({scene['door_to_door']['shipment_date']})\n"
              f"{OPERATOR}\nInputs: {scene['inputs']}", flush=True)
        if check:
            return
        print("Ctrl+C stops both local demo servers.", flush=True)
        while all(child.poll() is None for child in children):
            sleep(0.5)
        raise RuntimeError("A demo server exited. Check the local demo logs.")
    except KeyboardInterrupt:
        pass
    finally:
        for child in reversed(children):
            _stop(child)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Verify both servers then stop them")
    serve(check=parser.parse_args().check)
