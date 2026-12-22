"""The text of a PDF from outside, with limits on pages, text, time and memory."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from typing import List, Tuple

MAX_PAGES = 200
MAX_CHARS = 5_000_000
MAX_SECONDS = 30.0
MAX_MEMORY = 512 * 1024 * 1024
_CHILD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pdf_child.py")
_EXIT_MEMORY = 70
_one_at_a_time = threading.Semaphore(1)


class UnreadablePdf(ValueError):
    pass


def pdf_text(content: bytes) -> Tuple[str, List[int]]:
    """The text, and the numbers of pages without any (a scanned page, or one that could not be read)."""
    command = [sys.executable, "-I", _CHILD, str(MAX_PAGES), str(MAX_CHARS), str(MAX_MEMORY)]
    with _one_at_a_time:
        try:
            done = subprocess.run(command, input=content, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  timeout=MAX_SECONDS, check=False)
        except subprocess.TimeoutExpired:
            raise UnreadablePdf(f"reading this PDF took more than {MAX_SECONDS:g} seconds; it was stopped") from None
        except OSError as exc:
            raise UnreadablePdf(f"the PDF reader could not be started ({type(exc).__name__})") from None
    if done.returncode == _EXIT_MEMORY:
        raise UnreadablePdf(f"reading this PDF needs more than {MAX_MEMORY // 1024 ** 2} MB of memory; it was stopped")
    try:
        answer = json.loads(done.stdout)
    except ValueError:
        raise UnreadablePdf("this PDF could not be read") from None
    if "text" in answer:
        return answer["text"], answer["empty"]
    raise UnreadablePdf({
        "password": "this PDF is protected by a password",
        "pages": f"this PDF has {answer.get('pages')} pages; at most {MAX_PAGES} are read",
        "text": f"this PDF holds more than {MAX_CHARS} characters of text",
    }.get(answer.get("error"), f"this PDF is damaged or not a PDF ({answer.get('detail')})"))
