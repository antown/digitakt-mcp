"""Receive continuously until a matching .stop file appears next to the log."""

import datetime
import os
import time
from pathlib import Path

import mido

from .midi import PORT, ToolError, input_port, unique
from .nrpn import CC_HINTS, Decoder


def listen(root: Path) -> None:
    log = root / f"{time.time_ns()}.log"
    stop = log.with_suffix(".stop")
    with log.open("x", buffering=1) as stream:
        (root / "active").write_text(log.name)

        def out(*args):
            print(datetime.datetime.now().isoformat(timespec="milliseconds"), *args, file=stream)

        out("starting", os.getpid())
        while not stop.exists():
            try:
                with input_port(unique(mido.get_input_names())) as port:
                    out("connected", PORT)
                    decoder = Decoder()
                    count = 0
                    start = time.monotonic()
                    while not stop.exists():
                        for msg in port.iter_pending():
                            event = decoder.feed(msg)
                            if event:
                                out("NRPN", event)
                            if msg.type == "clock":
                                count += 1
                            elif msg.type == "control_change":
                                pan = f"pan={msg.value - 64}" if msg.control == 10 else ""
                                out("ch", msg.channel + 1, "CC", msg.control, msg.value, pan, CC_HINTS.get(msg.control))
                        if time.monotonic() - start >= 5:
                            out("ticks", count)
                            count = 0
                            start = time.monotonic()
                            if PORT not in mido.get_input_names():
                                break
                        time.sleep(0.005)
            except (ToolError, OSError, RuntimeError) as exc:
                out(str(exc))
                time.sleep(2)
        out("stopped")
