import json
import os
from pathlib import Path
import signal
import sqlite3
import sys
import time


state_path = Path(os.environ["FAKE_BB_STATE"])
state = json.loads(state_path.read_text())
args = sys.argv[1:]
record = {"args": args, "stdin": sys.stdin.read() if args[:2] == ["thread", "spawn"] else ""}
if database := os.environ.get("FAKE_BB_DATABASE"):
    with sqlite3.connect(database, timeout=1) as db:
        db.execute("BEGIN IMMEDIATE")
        record["effects"] = dict(db.execute("SELECT id, state FROM effects"))
        db.rollback()
with Path(os.environ["FAKE_BB_CALLS"]).open("a") as log:
    log.write(json.dumps(record) + "\n")
if args[-1] != "--json":
    raise SystemExit("--json obrigatório")

if args[:2] == ["machine", "list"]:
    if barrier_path := state.get("machine_barrier"):
        barrier = Path(barrier_path)
        (barrier / str(os.getpid())).touch()
        deadline = time.monotonic() + 5
        while len(list(barrier.iterdir())) < 2:
            if time.monotonic() > deadline:
                raise SystemExit("Segundo ciclo não chegou à consulta de máquinas")
            time.sleep(0.01)
    response = state["machines"]
elif args[:2] == ["thread", "list"]:
    response = [thread for thread in state["threads"]
                if "--include-archived" in args or not thread.get("archivedAt")]
elif args[:2] == ["thread", "spawn"]:
    behavior = state.get("spawn", {})
    if behavior.get("create", True):
        thread = {"id": f"thr_test_{len(state['threads']) + 1}", "title": args[args.index("--title") + 1]}
        state["threads"].append(thread)
        state_path.write_text(json.dumps(state))
    if behavior.get("kill_parent"):
        os.kill(os.getppid(), signal.SIGKILL)
    time.sleep(behavior.get("delay", 0))
    if "raw" in behavior:
        print(behavior["raw"])
        raise SystemExit(behavior.get("exit", 0))
    response = behavior.get("response", {"id": thread["id"]} if behavior.get("create", True) else {})
    print(json.dumps(response))
    raise SystemExit(behavior.get("exit", 0))
else:
    raise SystemExit(f"Comando inesperado: {args}")
print(json.dumps(response))
