"""What the offline databases take, in one place: the loaders' disk gates
(backend/mb_dump_load, lb_dump_load), the setup wizard, the installers' notes
and the Offline databases screen say the same numbers.

Measured 2026-12-25, in GB of 10^9 bytes, on a node that holds both: the
MusicBrainz dump of 2026-11-21, its archives of 2026-12-10, the ListenBrainz
dump of 2026-11-01 (its package: 2026-12-27). A release measures them again
once that date is older than three months (docs/RELEASING.md § Each release has
the query). Standard library
only: the installers are built without the backend's packages.
"""

import math
from typing import NamedTuple, Optional, Tuple

# Half a year of growth over what was measured: in the year before it the
# MusicBrainz tables grew by an eighth (tracks and recordings 12 %, releases
# and their groups 17 %)
GROWTH = 1.07


def gb_asked(gb: float) -> int:
    """The room asked for as a person reads it: whole GB, up. With gb_free, so
    that no refusal names as free what it asks for."""
    return math.ceil(gb)


def gb_free(gb: float) -> float:
    """The room there is as a person reads it: a tenth of a GB, down."""
    return math.floor(gb * 10) / 10


class Dump(NamedTuple):
    archive: float      # the download
    tables: float       # its tables with their indexes, loaded
    twice: float        # of them on the disk twice while an update replaces them
    parked: float       # beside the archive while it loads, and not growing with it
    working: float      # the same in the database, `spare` with it
    spare: float        # for whatever else takes of the disk meanwhile: asked only before the load begins
    catalogue: Optional[dict] = None    # what the whole of it holds, for a node that has none

    def asks(self, tables: float) -> Tuple[float, float]:
        """What a load of `tables` writes in all: where its archive lies, and
        where the database is kept. The two are one disk's or two disks'
        (dump_common.disk_budget)."""
        return self.archive * GROWTH + self.parked, tables * GROWTH + self.working

    def needs(self, tables: float) -> int:
        """The free room it asks for where one disk takes all of it: the
        number the gate holds a load to is the one a person reads."""
        return gb_asked(sum(self.asks(tables)))

    def said(self) -> dict:
        """The numbers a person reads before he decides."""
        return {
            "archive_gb": round(self.archive, 1) if self.archive < 10 else round(self.archive),
            "kept_gb": round(self.tables),
            "needs_gb": self.needs(self.tables),
            "update_gb": self.needs(self.twice),
            "catalogue": self.catalogue,
        }


MUSICBRAINZ = Dump(
    archive=8.4,        # mbdump 7.84, mbdump-derived 0.54
    tables=26.0,        # 16.2 of rows, 9.9 of indexes
    # The largest table's rows (mb_track): a table's old rows stand until its
    # new ones have taken their place, one table at a time
    twice=6.9,
    # The link members until their table is in (stream_load's spool)
    parked=2.6,
    # The sort files of the largest index 1.2, and the spare. The log takes
    # nothing: the tables are copied frozen (stream_load)
    working=2.0,
    spare=0.8,
    catalogue={"albums": 4_659_347, "recordings": 41_044_428, "artists": 3_048_084},
)

LISTENBRAINZ = Dump(
    archive=0.17,       # the ready tables (desktop/lb_tables.json)
    tables=0.95,
    twice=0.95,         # both are built whole beside the old ones
    parked=0.0,
    # The log 1 (0.74 measured at a launcher's stock settings, 2026-12-27;
    # none under a compose file's wal_level=minimal), and the spare
    working=3.0,
    spare=2.0,
)
