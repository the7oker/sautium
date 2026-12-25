"""What the offline databases take, in one place: the loaders' disk gates
(backend/mb_dump_load, lb_dump_load), the setup wizard, the installers' notes
and the Offline databases screen say the same numbers.

Measured 2026-12-25, in GB of 10^9 bytes, on a node that holds both: the
MusicBrainz dump of 2026-11-21, its archives of 2026-12-10, the ListenBrainz
dump of 2026-11-01. A release measures them again once that date is older than
three months (docs/RELEASING.md § Each release has the query). Standard library
only: the installers are built without the backend's packages.
"""

import math
from typing import NamedTuple, Optional

# Half a year of growth over what was measured: in the year before it the
# MusicBrainz tables grew by an eighth (tracks and recordings 12 %, releases
# and their groups 17 %)
GROWTH = 1.07


class Dump(NamedTuple):
    archive: float      # the download
    tables: float       # its tables with their indexes, loaded
    twice: float        # of them on the disk twice while an update replaces them
    working: float      # beside all that while it loads, and not growing with it
    catalogue: Optional[dict] = None    # what the whole of it holds, for a node that has none

    def needs(self, download: float, tables: float) -> int:
        """The free room a load asks for: `download` of its archive and
        `tables` are still to be written. Whole GB, up: the number the gate
        holds a load to is the one a person reads."""
        return math.ceil((download + tables) * GROWTH + self.working)

    def said(self) -> dict:
        """The numbers a person reads before he decides."""
        return {
            "archive_gb": round(self.archive, 1) if self.archive < 10 else round(self.archive),
            "kept_gb": round(self.tables),
            "needs_gb": self.needs(self.archive, self.tables),
            "update_gb": self.needs(self.archive, self.twice),
            "catalogue": self.catalogue,
        }


MUSICBRAINZ = Dump(
    archive=8.4,        # mbdump 7.84, mbdump-derived 0.54
    tables=26.0,        # 16.2 of rows, 9.9 of indexes
    # The largest table's rows (mb_track): a table's old rows stand until its
    # new ones have taken their place, one table at a time
    twice=6.9,
    # The link members parked until their table is in (stream_load's spool)
    # 2.6; the sort files of the largest index 1.2, and 0.8 to spare. The
    # log takes nothing: the tables are copied frozen (stream_load)
    working=4.6,
    catalogue={"albums": 4_659_347, "recordings": 41_044_428, "artists": 3_048_084},
)

LISTENBRAINZ = Dump(
    archive=24.9,
    tables=0.95,
    twice=0.95,         # both are built whole beside the old ones
    # The staging tables 6 (5.0 measured, 2026-09-20), the old tables while
    # the new are built 1, and 2 to spare
    working=9.0,
)
