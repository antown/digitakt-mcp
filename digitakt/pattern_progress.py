"""Operation-local timing for PatternKit transfers. No port or console access."""

import re
from collections.abc import Callable
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from math import ceil
from time import monotonic

_listener: ContextVar[Callable[[dict], None] | None] = ContextVar("pattern_progress", default=None)
_TITLES = {
    "preview": "Предпросмотр",
    "check": "Проверка перед записью",
    "pcm": "Сверка звука",
    "write": "Запись и обратное чтение",
    "final": "Итоговая сверка",
}


@contextmanager
def listen(callback: Callable[[dict], None]):
    """Subscribe for this context only, including calls made via asyncio.to_thread."""
    token = _listener.set(callback)
    try:
        yield
    finally:
        _listener.reset(token)


@dataclass
class _Stage:
    stage: str
    total: int
    started: float
    done: int = 0
    label: str = ""
    ended: float | None = None

    def event(self) -> dict:
        elapsed = (self.ended if self.ended is not None else monotonic()) - self.started
        left = self.total - self.done
        eta = 0 if not left else ceil(elapsed * left / self.done) if self.done else None
        return {
            "stage": self.stage,
            "done": self.done,
            "total": self.total,
            "label": self.label,
            "elapsed_seconds": round(elapsed, 3),
            "eta_seconds": eta,
        }


class Progress:
    """Report one completed object per advance. ETA covers only its current stage."""

    def __init__(self):
        self._stages: list[_Stage] = []

    def start(self, stage: str, total: int) -> None:
        if stage not in _TITLES or type(total) is not int or total < 0:
            raise ValueError("Invalid transfer stage or object count.")
        now = monotonic()
        if self._stages and self._stages[-1].ended is None:
            self._stages[-1].ended = now
        current = _Stage(stage, total, now, ended=now if total == 0 else None)
        self._stages.append(current)
        self._notify(current)

    def advance(self, label: str) -> None:
        if not self._stages or self._stages[-1].ended is not None:
            raise ValueError("No current transfer stage.")
        current = self._stages[-1]
        current.done += 1
        current.label = label
        if current.done == current.total:
            current.ended = monotonic()
        self._notify(current)

    @staticmethod
    def _notify(current: _Stage) -> None:
        callback = _listener.get()
        if callback is not None:
            # A disconnected progress display must not interrupt a readback.
            with suppress(Exception):
                callback(current.event())

    def summary(self) -> list[dict]:
        return [stage.event() for stage in self._stages]


def _duration(seconds: float) -> str:
    minutes, seconds_left = divmod(ceil(seconds), 60)
    return f"{minutes} мин {seconds_left:02} с" if minutes else f"{seconds_left} с"


def format_event(event: dict) -> str:
    """Render a single line for stderr or a client progress notification."""
    stage = event["stage"]
    parts = [_TITLES[stage], f'{event["done"]}/{event["total"]}']
    if label := event["label"]:
        label = "".join(c if c.isprintable() else " " for c in label)
        if stage == "pcm":
            parts.append(f"VIEW RAM, сэмпл {label}")
        elif re.fullmatch(r"[A-H](?:0[1-9]|1[0-6])", label):
            parts.append(f"банк {label[0]}, паттерн {label}")
        else:
            parts.append(label)
    eta = event["eta_seconds"]
    if event["done"] == event["total"]:
        parts.append(f'этап завершён за {_duration(event["elapsed_seconds"])}')
    elif eta is None:
        parts.append("рассчитываю время")
    else:
        parts.append(f"до конца этапа около {_duration(eta)}")
    return " · ".join(parts)
