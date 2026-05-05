import json
import os
from datetime import datetime, timezone
from pathlib import Path


class EventLog:
    def __init__(self, run_dir: Path, run_id: str):
        self.run_dir = run_dir
        self.run_id = run_id
        self.events_path = run_dir / "events.jsonl"
        os.makedirs(str(run_dir), exist_ok=True)
        self._file = open(str(self.events_path), "a")

    def emit(self, event: str, **fields):
        payload = {
            "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "run_id": self.run_id,
            "event": event,
            **fields,
        }
        self._file.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._file.flush()

    def close(self):
        self._file.close()


def read_events(run_dir: Path) -> list[dict]:
    events_path = run_dir / "events.jsonl"
    if not events_path.exists():
        return []
    events = []
    with open(events_path, "r") as f:
        for line in f:
            line = line.strip()
            if line:
                events.append(json.loads(line))
    return events
