import sys
from datetime import datetime
sys.path.insert(0, "dash")
import update as u
u.now = lambda: datetime(2026, 12, 31, 14, 20, tzinfo=u.ET)
S = {"ses": {}, "drawn": {}}
u.lean(S)
print([e[:3] for e in S["ses"]["2026-12-31"]], S["lean"]["v"])
