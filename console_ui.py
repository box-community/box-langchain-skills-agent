"""Readable terminal output and a wait indicator while the agent runs."""

from __future__ import annotations

import contextlib
import sys
import textwrap
import threading
import time
from typing import Any, Iterator, Optional

_WIDTH = 76
_SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def line(char: str = "─", width: int = _WIDTH) -> None:
    print(char * width, flush=True)


def title(text: str) -> None:
    print(f"\n{text}", flush=True)
    line()


def subtitle(text: str, *, icon: str = "▸") -> None:
    print(f"\n  {icon}  {text}", flush=True)


def detail(text: str, indent: int = 4) -> None:
    pad = " " * indent
    for raw in text.splitlines() or [""]:
        for wrapped in textwrap.wrap(
            raw,
            width=_WIDTH - indent,
            break_long_words=True,
            break_on_hyphens=False,
        ):
            print(f"{pad}{wrapped}", flush=True)


def profile_loaded(employee_name: str, department: str, width: int = 60) -> None:
    sep = "=" * width
    print(f"\n{sep}", flush=True)
    print(f"📁 Employee packet resolved: {employee_name}", flush=True)
    print(f"   Department: {department}", flush=True)
    print(sep, flush=True)


def skill_loaded(skill_name: str, folder_ids: list[str], width: int = 60) -> None:
    sep = "=" * width
    print(f"\n{sep}", flush=True)
    print(f"⚡ Loading skill: {skill_name}", flush=True)
    print(f"   Folders: {folder_ids}", flush=True)
    print(sep, flush=True)


def final_report(body: str, width: int = 60) -> None:
    sep = "=" * width
    print(f"\n{sep}", flush=True)
    print("FINAL REPORT", flush=True)
    print(sep, flush=True)
    print(body, flush=True)
    print(flush=True)


def paragraph(text: str) -> None:
    print(flush=True)
    for wrapped in textwrap.wrap(
        text,
        width=_WIDTH,
        break_long_words=False,
        break_on_hyphens=False,
    ):
        print(wrapped, flush=True)
    print(flush=True)


@contextlib.contextmanager
def wait_spinner(
    message: str = "Working - Box and model calls may take a few minutes",
) -> Iterator[None]:
    stop = threading.Event()

    def _run() -> None:
        t0 = time.monotonic()
        i = 0
        while not stop.wait(0.12):
            ch = _SPIN[i % len(_SPIN)]
            sec = int(time.monotonic() - t0)
            sys.stderr.write(f"\r\x1b[2K{ch}  ⏳ {message}  ·  {sec}s\x1b[K")
            sys.stderr.flush()
            i += 1
        sys.stderr.write("\r\x1b[2K")
        sys.stderr.flush()

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    try:
        yield
    finally:
        stop.set()
        th.join(timeout=5.0)


def _summarize_message(tail: Any) -> None:
    tname = type(tail).__name__
    if tname == "HumanMessage":
        return
    if tname == "AIMessage":
        has_tools = bool(getattr(tail, "tool_calls", None))
        if has_tools:
            names = [tc.get("name", "?") for tc in (tail.tool_calls or [])]
            subtitle(f"Model -> calling: {', '.join(names)}", icon="🤖")
        else:
            subtitle("Model - final answer is in the FINAL REPORT block below", icon="✍️")
        return
    if tname == "ToolMessage":
        name = getattr(tail, "name", None) or "tool"
        raw = str(getattr(tail, "content", ""))
        snippet = raw[:200] + ("..." if len(raw) > 200 else "")
        subtitle(f"Tool finished: {name}", icon="🔧")
        if snippet.strip():
            detail(snippet)
        return
    subtitle(tname, icon="📌")


def stream_agent(agent: Any, payload: dict, config: Optional[dict] = None) -> dict:
    cfg = dict(config or {})
    last: dict = {}
    prev_len = 0
    step = 0
    with wait_spinner("Agent running - watch stdout for each step"):
        for state in agent.stream(payload, cfg, stream_mode="values"):
            last = state
            step += 1
            msgs = state.get("messages") or []
            if len(msgs) <= prev_len:
                continue
            new_msgs = msgs[prev_len:]
            prev_len = len(msgs)
            for tail in new_msgs:
                _summarize_message(tail)
    if step:
        subtitle(
            f"Run complete ({step} graph step{'s' if step != 1 else ''})",
            icon="✅",
        )
    return last
