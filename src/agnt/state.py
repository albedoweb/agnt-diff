import json
import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path


class State:
    def __init__(self, run_dir: Path, run_id: str, event_log):
        self.run_dir = run_dir
        self.run_id = run_id
        self.event_log = event_log
        self.state_path = run_dir / "state.json"
        self._data: dict[str, dict] = {"slots": {}}
        self._load()

    def _load(self):
        if self.state_path.exists():
            with open(self.state_path, "r") as f:
                self._data = json.load(f)

    def _save(self):
        os.makedirs(str(self.run_dir), exist_ok=True)
        with open(self.state_path, "w") as f:
            json.dump(self._data, f, indent=2, ensure_ascii=False)

    def get(self, slot: str):
        slot_data = self._data.get("slots", {}).get(slot)
        if slot_data:
            return slot_data.get("value")
        return None

    def set(self, slot: str, value: str, step_id: str):
        value_hash = "sha256:" + hashlib.sha256(value.encode()).hexdigest()
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        self._data.setdefault("slots", {})[slot] = {
            "value": value,
            "hash": value_hash,
            "ts": ts,
            "step_id": step_id,
        }
        self._save()
        self.event_log.emit(
            "state_written",
            step_id=step_id,
            slot=slot,
            value_hash=value_hash,
        )
