"""Canon orchestrator (Layer 2 entry point).

`distill_uncanonized` progressively canonicalizes the uncanonized residue —
OWNED artists via content overlap (`content.canonicalize_pending`) and TRACKLESS
phantoms via genre overlap (`phantom.canonize_phantom_similars`) — in one pass.

It is a behavior-preserving COMPOSITION of the existing per-purpose runners, not
a reimplementation: each runner keeps its own watermark/idempotence. Genre
materialization is wired where a group is written (discography mints phantom
albums and the content canon gives an owned album its group →
`genres.materialize_album_genres`; dump reload → `refresh_album_mb_genres`),
so the pass itself does not re-run a genre sweep.
"""
import logging

logger = logging.getLogger(__name__)


def distill_uncanonized(limit: int = None, dry_run: bool = False) -> dict:
    """Run the canon pipeline over the uncanonized set. Returns per-layer stats.

    `limit` caps each layer's batch. `dry_run` previews the phantom layer only
    (content canon auto-applies — MB-optional + idempotent — and has no dry-run)."""
    from canon.content import canonicalize_pending
    from canon.phantom import canonize_phantom_similars

    out: dict = {}
    if dry_run:
        out["content"] = {"skipped": "dry_run (content canon has no preview mode)"}
        out["phantom"] = canonize_phantom_similars(limit=limit, dry_run=True)
        return out

    # A timer is neither an explicit scan nor the node's start: an album still
    # arriving by its own files' words (their declared positions not all here,
    # canon.content.arriving_albums) is not taken as it is here. It is decided
    # when its files are all here, at the person's next explicit scan, or at
    # the start's, where it is not asked yet as it stands
    # (content._ask_the_arriving) — a watched mount queues an explicit scan at every start
    # (library_watch); on a mount with no events files come in only by a scan
    # someone asked for, whose canon takes the album (but a burst cut short,
    # or a canon owed when the process stopped: then the person's next scan).
    # Taken here whatever its artist's watermark, such albums made every pass
    # a full batch and the DB steps came back every two minutes
    # (BACKGROUND-COST-1 E7).
    out["content"] = canonicalize_pending(limit=limit, take_arriving=False)
    # phantom canon resolves each phantom to an MBID or discards it — downstream
    # works only with canonized artists, so uncanonizable phantoms are not kept.
    out["phantom"] = canonize_phantom_similars(limit=limit, dry_run=False)
    # Credit heads of minted tracklists the listener has engaged with — the
    # anchor the mint withholds until then (fan-out is bounded by listening).
    from canon.phantom import canonize_engaged_credit_heads
    out["credit_heads"] = canonize_engaged_credit_heads(limit=limit)
    # the name tiers' lifecycle: upgrade MBIDs a name gave (name_exact, the
    # phantom canon's) whose content has since caught up to the re-verifiable
    # tier (cheap, idempotent).
    from canon.content import promote_name_anchors
    out["promoted"] = promote_name_anchors()
    return out
