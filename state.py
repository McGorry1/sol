"""state.py — atomic JSON persistence for live positions."""
import json
import os
from pathlib import Path
from threading import Lock

_LOCK = Lock()


class State:
    def __init__(self, path: str = "state.json"):
        self.path = Path(path)
        self._data = self._read()

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {"tokens": {}, "meta": {}}

    def _write(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, indent=2))
        os.replace(tmp, self.path)

    @property
    def tokens(self) -> dict:
        return self._data["tokens"]

    def add(self, mint: str, **fields) -> None:
        with _LOCK:
            self._data["tokens"][mint] = {"mint": mint, **fields}
            self._write()

    def update(self, mint: str, **fields) -> None:
        with _LOCK:
            self._data["tokens"].setdefault(mint, {"mint": mint}).update(fields)
            self._write()

    def remove(self, mint: str) -> None:
        with _LOCK:
            self._data["tokens"].pop(mint, None)
            self._write()

    def get(self, mint: str) -> dict | None:
        return self._data["tokens"].get(mint)

    def all(self) -> list[dict]:
        return list(self._data["tokens"].values())
