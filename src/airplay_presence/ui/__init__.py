import os

# Textual repaints on a timer of its own, 60 times a second, which holds back or
# drops visualizer frames. It only runs when something changed, so a higher limit
# costs nothing by itself. Textual reads this once, when it is first imported.
os.environ.setdefault("TEXTUAL_FPS", "240")

from .ringlog import LogLine, RingBufferHandler
from .webui import WebUIManager, make_ui_server

__all__ = ["LogLine", "RingBufferHandler", "WebUIManager", "make_ui_server"]
