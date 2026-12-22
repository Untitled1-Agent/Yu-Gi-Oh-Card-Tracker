"""Reads the text of one PDF in a process of its own. Started by ``pdf.py``, never imported.

A PDF can be built to use endless time or memory. Here that ends this process, not the app.
Reads the file from standard input; answers with one JSON object.
"""

import io
import json
import os
import sys
import threading
import time

EXIT_MEMORY = 70


def _limit_memory(limit: int) -> None:
    try:
        import resource
    except ImportError:  # Windows: the time limit and pypdf's own limits remain
        return
    try:
        resource.setrlimit(resource.RLIMIT_AS, (limit * 2, limit * 2))  # address space; macOS ignores it
    except (ValueError, OSError):
        pass
    unit = 1 if sys.platform == "darwin" else 1024

    def watch() -> None:
        while True:
            if resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit > limit:
                os._exit(EXIT_MEMORY)
            time.sleep(0.02)

    threading.Thread(target=watch, daemon=True).start()


def main(max_pages: int, max_chars: int, max_memory: int) -> dict:
    _limit_memory(max_memory)
    import logging

    import pypdf

    logging.disable(logging.CRITICAL)
    try:
        reader = pypdf.PdfReader(io.BytesIO(sys.stdin.buffer.read()))
        if reader.is_encrypted and not reader.decrypt(""):
            return {"error": "password"}
        pages = len(reader.pages)
        if pages > max_pages:
            return {"error": "pages", "pages": pages}
        parts, size, empty = [], 0, []
        for number, page in enumerate(reader.pages, start=1):
            text = page.extract_text() or ""
            if not text.strip():
                empty.append(number)
            size += len(text)
            if size > max_chars:
                return {"error": "text"}
            parts.append(text)
        return {"text": "\n".join(parts), "empty": empty}
    except MemoryError:
        os._exit(EXIT_MEMORY)
    except Exception as exc:  # whatever a broken file makes pypdf raise
        return {"error": "broken", "detail": type(exc).__name__}


if __name__ == "__main__":
    answer = main(*(int(value) for value in sys.argv[1:4]))
    sys.stdout.buffer.write(json.dumps(answer).encode("ascii"))
