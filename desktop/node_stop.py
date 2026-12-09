"""How long the node's stop may take, and what a person is told while it waits
(B-293, NODE-FIXES-4).

The backend's stop waits for its passes at their seam: a batch or a track
inside a model runs to its end, and the lifespan joins the passes' threads
before the models and the pool go. A thread still inside torch when the
interpreter finalizes aborts the process, so the join is the event the stop
ends on, never a timer. Where the models run on the CPU a seam is minutes —
one instrument track on a Pi takes 154–230 s and cannot be cut — and the
owner's word (2026-12-09) is to let the stop wait and say so: an update is
not urgent.

STOP_CEILING_S is therefore no part of the mechanism. It is the safety net
every stop path gives the backend before a kill: the compose files'
`stop_grace_period` (tests/test_host_agent.py holds each to it), the console's
and the host agent's waits on `docker compose`, and the launcher's wait on
its backend.

Standard library alone: scripts/setup.py and scripts/host_agent.py load this
file by path.
"""

# About 2.5 times the longest seam measured: a Pi's instrument track
STOP_CEILING_S = 600

# A wait on `docker compose` that stops the backend: its grace, then the
# kill's own seconds, before the call itself is given up
COMPOSE_STOP_TIMEOUT_S = STOP_CEILING_S + 60

# Said where the stop begins, only where the models run on the CPU (on an
# accelerator a seam is under a second); true when no pass runs too. Drafts
# for WORDS-SITTING (level C). The Web UI's restart says the clause
# (routers/settings: the hardware answer's `stop_wait`), the console and the
# host agent the whole line.
ANALYSIS_FINISHES_FIRST = ("If an analysis is running, it first finishes the track it is on: "
                           "this can take a few minutes on this machine.")
STOP_WAIT_WORDS = "Stopping. " + ANALYSIS_FINISHES_FIRST
