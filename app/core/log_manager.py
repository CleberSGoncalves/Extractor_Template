"""Gerenciador central de logs em tempo real (arquivo rotativo + buffer + WebSocket broadcast)."""
from __future__ import annotations

import asyncio
import json
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional


class LogManager:
    """Registra eventos do sistema em memória, em arquivo diário e envia para listeners em tempo real."""

    def __init__(self, logs_dir: Path, max_memory: int = 1500):
        self._logs_dir = Path(logs_dir)
        self._logs_dir.mkdir(parents=True, exist_ok=True)
        self._buffer: Deque[Dict[str, Any]] = deque(maxlen=max_memory)
        self._lock = threading.RLock()
        self._seq = 0
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def bind_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def add_listener(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            if callback in self._listeners:
                self._listeners.remove(callback)

    def log(
        self,
        message: str,
        level: str = "INFO",
        module: str = "SYSTEM",
        user: str = "",
        details: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        now = datetime.now()
        with self._lock:
            self._seq += 1
            entry = {
                "id": self._seq,
                "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
                "time": now.strftime("%H:%M:%S"),
                "level": level.upper(),
                "module": module.upper(),
                "user": user or "sistema",
                "message": str(message),
                "details": details or {},
            }
            self._buffer.append(entry)
            self._write_to_file(now, entry)
            listeners = list(self._listeners)

        for cb in listeners:
            try:
                cb(entry)
            except Exception:
                pass
        return entry

    def _write_to_file(self, now: datetime, entry: Dict[str, Any]) -> None:
        try:
            log_file = self._logs_dir / f"extractor_{now.strftime('%Y-%m-%d')}.log"
            line = (
                f"[{entry['timestamp']}] [{entry['level']:<7}] "
                f"[{entry['module']:<8}] ({entry['user']}) {entry['message']}"
            )
            if entry["details"]:
                line += f" | {json.dumps(entry['details'], ensure_ascii=False)}"
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass

    def get_recent(
        self,
        limit: int = 300,
        level: Optional[str] = None,
        module: Optional[str] = None,
        search: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self._buffer)
        if level and level.upper() != "ALL":
            lvl = level.upper()
            items = [i for i in items if i["level"] == lvl]
        if module and module.upper() != "ALL":
            mod = module.upper()
            items = [i for i in items if i["module"] == mod]
        if search:
            q = search.lower().strip()
            items = [
                i
                for i in items
                if q in i["message"].lower()
                or q in i["module"].lower()
                or q in i["user"].lower()
            ]
        return items[-max(1, min(limit, 1500)) :]

    def clear_memory(self) -> None:
        with self._lock:
            self._buffer.clear()

    def export_text(self) -> str:
        with self._lock:
            lines = []
            for e in self._buffer:
                extra = f" | {json.dumps(e['details'], ensure_ascii=False)}" if e["details"] else ""
                lines.append(
                    f"[{e['timestamp']}] [{e['level']:<7}] [{e['module']:<8}] ({e['user']}) {e['message']}{extra}"
                )
            return "\n".join(lines)
