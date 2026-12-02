"""Every module logger is set to UC_LOG_LEVEL at startup."""

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from driver import LOGGER_NAMES

SOURCE_DIR = Path(__file__).resolve().parent.parent


def test_logger_names_cover_all_module_loggers():
    expected = {"unfurled"}
    for path in SOURCE_DIR.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "logging.getLogger(__name__)" in text:
            expected.add(path.stem)
        expected.update(
            re.findall(r'^_LOG = logging\.getLogger\("(\w+)"\)', text, re.M)
        )
    assert set(LOGGER_NAMES) == expected
