"""Small, offline project history summary for the author's note."""
from datetime import date
from pathlib import Path
import subprocess
import sys


# Date of the first public source revision (e2460d3), in its original time zone.
STARTED = date(2026, 10, 10)
SNAPSHOT_FILE = 'project-history.txt'


def project_age():
    return STARTED.isoformat(), max(0, (date.today() - STARTED).days)


def commit_snapshot():
    """Use only the date and count saved at build time on installed machines."""
    folder = Path(__file__).resolve().parent
    try:
        if getattr(sys, 'frozen', False):
            day, count = (folder / SNAPSHOT_FILE).read_text(encoding='ascii').split()
            return date.fromisoformat(day).isoformat(), int(count)
        root = folder.parent
        if not (root / '.git').exists():
            return None
        dates = subprocess.check_output(
            ['git', 'log', '--format=%cs', 'HEAD'], cwd=root, encoding='ascii',
            stderr=subprocess.DEVNULL, timeout=2,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        ).splitlines()
        # A shallow checkout must not turn a partial history into a project total.
        if dates and dates[-1] == STARTED.isoformat():
            return dates[0], len(dates)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None
