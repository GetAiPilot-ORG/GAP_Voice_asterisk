import logging
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.logging_config import setup_logging


def test_setup_logging_includes_millisecond_timestamps(tmp_path, capsys):
    """Console and file log formatters both emit YYYY-MM-DD HH:MM:SS.mmm timestamps."""
    log_file = tmp_path / "app.log"
    setup_logging(log_level="INFO", log_file=str(log_file))

    logger = logging.getLogger("test.millisecond_logs")
    logger.info("hello millisecond world")

    # Flush handlers before reading file/stdout
    for h in logging.getLogger().handlers:
        h.flush()

    captured = capsys.readouterr().out
    file_text = log_file.read_text(encoding="utf-8")

    ts_pattern = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} \| INFO\s+\|", re.MULTILINE)
    assert ts_pattern.search(captured), f"Missing millisecond timestamp in console log: {captured!r}"
    assert ts_pattern.search(file_text), f"Missing millisecond timestamp in file log: {file_text!r}"
