"""
Command-line interface for Sautium.
"""

import logging
import logging.config
import sys
import time

import click
from sqlalchemy import text

from config import settings, LOGGING_CONFIG
from database import get_db_context, engine
from api_cooldown import cooling_down
from ensemble_instruments import present_instruments
from track_filter import get_filtered_track_ids, describe_filters, track_filter_options

logger = logging.getLogger(__name__)


@click.group()
def cli():
    """Sautium — a self-hosted music companion. Library scan, analysis and stats."""
    pass


def _resolve_filters(filter_kwargs: dict):
    """
    Resolve track filter options (track_filter_options' `filters`) into a
    list of track IDs.

    Returns None if no filters are active, or a list of matching track IDs.
    Prints filter info and early-exits with empty list if nothing matched.
    """
    filter_desc = describe_filters(**filter_kwargs)
    if not filter_desc:
        return None

    click.echo(f"🔍 Filters: {filter_desc}")
    with get_db_context() as db:
        track_ids = get_filtered_track_ids(db, **filter_kwargs)

    if track_ids is not None and len(track_ids) == 0:
        click.echo("⚠️  No tracks match the specified filters")
        return track_ids

    click.echo(f"📋 {len(track_ids)} tracks match filters")
    return track_ids


def _backend(method: str, path_and_query: str) -> dict:
    """A request to this node's running backend, signed with its API secret
    (auth_hmac): the scan is the backend's one queue (main.request_scan), so
    the CLI asks it rather than scanning beside it. The port is the
    backend's own (UVICORN_PORT, 8000 by default)."""
    import hashlib
    import json
    import os
    import secrets
    import urllib.error
    import urllib.request
    from auth_hmac import secret_path, sign
    secret = secret_path().read_text(encoding="ascii").strip().encode("ascii")
    ts, nonce = str(int(time.time())), secrets.token_hex(16)
    headers = {"X-Sautium-Ts": ts, "X-Sautium-Nonce": nonce,
               "X-Sautium-Body-Sha256": hashlib.sha256(b"").hexdigest(),
               "X-Sautium-Sig": sign(secret, method, path_and_query, ts, b"", nonce)}
    url = f"http://127.0.0.1:{os.getenv('UVICORN_PORT', '8000')}{path_and_query}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method=method, headers=headers),
                                    timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise click.ClickException(json.loads(e.read().decode("utf-8") or "{}").get("detail")
                                   or f"the backend answered {e.code}")
    except urllib.error.URLError as e:
        raise click.ClickException(f"the backend is not running here ({e.reason}): "
                                   "the scan is its job")


def _scan_done(act) -> dict:
    """`act()` (a request that starts or queues a job), then the scan
    queue's end: heard as `sautium_scan_done`, listened to before the
    request so an end that comes first is not missed. Returns the status."""
    import select
    from db_pool import get_conn
    with get_conn() as conn:
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute("LISTEN sautium_scan_done")
            act()
            while True:
                status = _backend("GET", "/scan/status")
                if not status["running"]:
                    return status
                select.select([conn], [], [])
                conn.poll()
                conn.notifies.clear()
        finally:
            with conn.cursor() as cur:
                cur.execute("UNLISTEN sautium_scan_done")
            conn.autocommit = False


@cli.command()
@click.option("--no-skip", is_flag=True, help="Read every file again, changed or not")
@click.option("--path", "-p", type=str, default=None,
              help="Scan one folder inside a folder of the library (its full path, e.g. '/media/sautium/4A21-0000/Music/Jazz')")
@click.option("--prune", is_flag=True, help="Remove DB records for files that no longer exist on disk (asks first)")
@click.option("--yes", is_flag=True, help="With --prune: remove without asking")
def scan(no_skip, path, prune, yes):
    """Scan the music library — through the running backend's one scan queue."""
    import urllib.parse
    click.echo(f"🎵 Starting library scan...")
    if path:
        click.echo(f"📂 Folder: {path}")
    if no_skip:
        click.echo(f"⚠️  Reading every file again")
    query = urllib.parse.urlencode({"skip_existing": str(not no_skip).lower(),
                                    "prune": str(prune).lower(),
                                    **({"scope": path} if path else {})})
    started = {}
    status = _scan_done(lambda: started.update(_backend("POST", f"/scan/start?{query}")))
    if started.get("queued"):
        click.echo("   (queued behind the scan that was running)")
    stats = status.get("result") or {}
    if stats.get("error"):
        click.echo(f"\n❌ {stats['error']}", err=True)
        sys.exit(1)
    click.echo("\n✅ Scan complete!")
    click.echo(f"📊 Statistics:")
    click.echo(f"   • Processed: {stats.get('processed', 0)} files")
    click.echo(f"   • Added: {stats.get('added', 0)} tracks")
    click.echo(f"   • Read again: {stats.get('reread', 0)} files")
    click.echo(f"   • Skipped: {stats.get('skipped', 0)} tracks")
    click.echo(f"   • Errors: {stats.get('errors', 0)} files")
    if stats.get("unread"):
        click.echo(f"   • Unread folders: {stats['unread']} (named in the log)")
    if not prune:
        return

    click.echo(f"\n🧹 Missing files")
    plan = stats.get("prune") or {}
    click.echo(f"   • Checked: {plan.get('checked', 0)} files")
    if plan.get("kept_unread"):
        click.echo(f"   • Kept: {plan['kept_unread']} files under folders that could not be read")
    if plan.get("away"):
        click.echo(f"   • Away: {plan['away']} album copies with none of their files found, "
                   "kept until removed in the Library")
    asked = status.get("prune_plan")
    if not asked:
        if plan.get("checked") and not plan.get("kept_unread") and not plan.get("away"):
            click.echo(f"   ✅ All files present on disk")
        return
    if asked["copies"]:
        click.echo(f"   • Found again elsewhere: {asked['copies']} album copies whose old entries go")
    click.echo(f"   • Missing: {asked['files']} files; removing them also deletes")
    click.echo(f"     {asked['tracks']} tracks with no analysis and no listens,")
    click.echo(f"     {asked['albums']} albums and {asked['artists']} artists that nothing else holds")
    if not yes and not click.confirm("   Remove them?", default=False):
        _backend("POST", f"/scan/prune?plan_id={asked['id']}&remove=false")
        click.echo("   Nothing removed")
        return
    status = _scan_done(lambda: _backend("POST", f"/scan/prune?plan_id={asked['id']}&remove=true"))
    removed = (status.get("result") or {}).get("prune") or {}
    if status.get("prune_plan"):
        click.echo("   The library changed since the plan; nothing removed — run it again")
        return
    if not removed.get("pruned"):
        click.echo(f"   {status.get('progress')}")
        return
    click.echo(f"   • Pruned: {removed['pruned']} missing files")
    click.echo(f"   • Orphan tracks removed: {removed['orphan_tracks']}")
    click.echo(f"   • Orphan album variants removed: {removed['orphan_variants']}")
    click.echo(f"   • Orphan albums removed: {removed['orphan_albums']}")
    click.echo(f"   • Orphan artists removed: {removed['orphan_artists']}")
    if removed.get("relinked"):
        click.echo(f"   • Analysis re-linked: {removed['relinked']} files")


@cli.command("sonic-pass")
@click.option("--limit", "-l", type=int, default=None, help="Limit number of tracks to process (for testing)")
@click.option("--batch-size", "-b", type=int, default=None, help="Override batch size (default from config)")
@click.option("--newest-first", is_flag=True, help="Process newest tracks first (by file modification date)")
@click.option("--max-duration", "-d", type=int, default=None, help="Maximum duration in seconds (e.g., 1800 for 30 minutes)")
@click.option("--worker-id", type=int, default=None, help="Worker index (0-based) for parallel processing")
@click.option("--worker-count", type=int, default=None, help="Total number of workers for parallel processing")
@click.option("--force", is_flag=True, help="Re-analyse every analysis-source track regardless of state")
@track_filter_options
def sonic_pass(limit, batch_size, newest_first, max_duration,
               worker_id, worker_count, force,
               filters):
    """The sonic pass: CLAP segments and librosa features, one decode a track."""
    import hardware_profile
    hardware_profile.cap_torch_threads()   # the paces are kept per the profile's threads
    hardware_profile.into_the_share()      # and in the background's share, where they are kept
    from embeddings import sonic_pass as do_generate

    click.echo("🎵 Starting the sonic pass...")
    click.echo(f"🖥️  Model: {settings.embedding_model}")
    click.echo(f"📦 Batch size: {batch_size or settings.embedding_batch_size}")

    if limit:
        click.echo(f"⚠️  Limited to {limit} tracks (testing mode)")

    if force:
        click.echo("🔄 Force: re-embedding all analysis-source tracks")

    if newest_first:
        click.echo(f"🆕 Processing newest tracks first (by file modification date)")

    if max_duration:
        click.echo(f"⏱️  Time limit: {max_duration} seconds ({max_duration/60:.1f} minutes)")

    # Validate worker options
    if (worker_id is not None) != (worker_count is not None):
        click.echo("❌ Both --worker-id and --worker-count must be specified together", err=True)
        sys.exit(1)
    if worker_count is not None:
        if worker_count < 1:
            click.echo("❌ --worker-count must be >= 1", err=True)
            sys.exit(1)
        if worker_id < 0 or worker_id >= worker_count:
            click.echo(f"❌ --worker-id must be in range [0, {worker_count - 1}]", err=True)
            sys.exit(1)
        click.echo(f"👷 Worker {worker_id + 1}/{worker_count}")

    # Resolve track filters
    track_ids = _resolve_filters(filters)
    if track_ids is not None and len(track_ids) == 0:
        return

    try:
        stats = do_generate(limit=limit, batch_size=batch_size, order_by_date=newest_first, max_duration_seconds=max_duration, track_ids=track_ids, worker_id=worker_id, worker_count=worker_count, force=force)

        click.echo("\n✅ Sonic pass complete!")
        click.echo(f"📊 Statistics:")
        click.echo(f"   • Processed: {stats['processed']} tracks")
        click.echo(f"   • Success: {stats['success']} tracks "
                   f"({stats['embeddings']} embeddings, {stats['features']} features)")
        click.echo(f"   • Failed: {stats['failed']} tracks")
        if stats.get("stopped"):
            click.echo(f"   • Stopped (out of memory), the rest left for the next run: "
                       f"{stats['stopped']}")
        if stats.get("not_unit"):
            click.echo(f"   • New embedding not saved: {stats['not_unit']} tracks — this node's own "
                       "analysis made vectors that are not unit vectors; the log has the details")
        if stats.get("too_long"):
            click.echo(f"   • Too long for this machine now: {stats['too_long']} tracks")

        if stats['failed'] > 0:
            click.echo(f"\n⚠️  Check logs for error details")

        # Show sample results: the features the pass just made, and the
        # scores the database derives from its segments
        if stats['success'] > 0:
            try:
                with get_db_context() as db:
                    rows = db.execute(text("""
                        SELECT t.title, a2.name as artist,
                               af.bpm, af.key, af.mode,
                               round(z.vocal_score::numeric, 3) AS vocal_score,
                               round(z.danceability::numeric, 3) AS danceability
                        FROM audio_features af
                        JOIN tracks t ON af.track_id = t.id
                        JOIN track_artists ta ON t.id = ta.track_id AND ta.role = 'primary'
                        JOIN artists a2 ON ta.artist_id = a2.id
                        LEFT JOIN track_zero_shot z ON z.track_id = t.id
                        ORDER BY af.updated_at DESC NULLS LAST
                        LIMIT 5
                    """)).fetchall()
                    if rows:
                        click.echo(f"\n🎧 Sample results:")
                        for row in rows:
                            click.echo(
                                f"   • {row.artist} - {row.title}"
                                f"\n     BPM: {row.bpm or '?'} | Key: {row.key or '?'} {row.mode or ''}"
                                f" | Vocal score: {row.vocal_score if row.vocal_score is not None else '?'}"
                                f" | Dance: {row.danceability or '?'}"
                            )
            except Exception as e:
                # the pass's work is done and counted above; only its sample is missing
                logger.warning(f"The sample of what the pass wrote could not be shown: {e}",
                               exc_info=True)

    except Exception as e:
        click.echo(f"\n❌ Error: {e}", err=True)
        logger.exception("The sonic pass failed")
        sys.exit(1)


@cli.command()
def stats():
    """Show library statistics."""
    try:
        with get_db_context() as db:
            result = db.execute(text("SELECT * FROM library_stats")).fetchone()

            if result:
                click.echo("\n📊 Library Statistics:")
                click.echo(f"   • Artists: {result[0]:,}")
                click.echo(f"   • Albums: {result[1]:,}")
                click.echo(f"   • Tracks: {result[2]:,}")
                click.echo(f"   • Tracks with embeddings: {result[3]:,}")

                if result[4]:  # total_duration_seconds
                    hours = int(result[4] / 3600)
                    minutes = int((result[4] % 3600) / 60)
                    click.echo(f"   • Total duration: {hours}h {minutes}m")

                if result[5]:  # total_file_size_bytes
                    size_gb = result[5] / (1024**3)
                    click.echo(f"   • Total size: {size_gb:.2f} GB")

                click.echo(f"   • Unique genres: {result[6]}")
            else:
                click.echo("No data in database yet. Run 'scan' first.")

    except Exception as e:
        click.echo(f"❌ Error: {e}", err=True)
        logger.exception("Stats failed")
        sys.exit(1)


@cli.command()
@click.option("--limit", "-l", type=int, default=10, help="Number of tracks to show")
def list_tracks(limit):
    """List recently added tracks."""
    try:
        from models import Track, MediaFile, AlbumVariant, Album, TrackArtist, Artist

        with get_db_context() as db:
            rows = (
                db.query(Track, MediaFile, Album)
                .join(MediaFile, MediaFile.track_id == Track.id)
                .join(AlbumVariant, MediaFile.album_variant_id == AlbumVariant.id)
                .join(Album, AlbumVariant.album_id == Album.id)
                .order_by(Track.created_at.desc())
                .limit(limit)
                .all()
            )

            if not rows:
                click.echo("No tracks in database yet. Run 'scan' first.")
                return

            click.echo(f"\n🎵 Recently added tracks (showing {len(rows)}):\n")

            for track, mf, album in rows:
                artist_row = (
                    db.query(Artist.name)
                    .join(TrackArtist, TrackArtist.artist_id == Artist.id)
                    .filter(TrackArtist.track_id == track.id, TrackArtist.role == "primary")
                    .first()
                )
                artist_name = artist_row[0] if artist_row else "Unknown"
                duration = f"{int(mf.duration_seconds // 60)}:{int(mf.duration_seconds % 60):02d}" if mf.duration_seconds else "?"
                quality = f"{mf.sample_rate//1000}kHz/{mf.bit_depth}bit" if mf.sample_rate and mf.bit_depth else "?"

                click.echo(f"   • {artist_name} - {track.title}")
                click.echo(f"     Album: {album.title} | {duration} | {quality}")

    except Exception as e:
        click.echo(f"❌ Error: {e}", err=True)
        logger.exception("List tracks failed")
        sys.exit(1)


@cli.command()
def check_db():
    """Check database connection and schema."""
    click.echo("🔍 Checking database connection...")

    try:
        # Test connection
        with engine.connect() as conn:
            result = conn.execute(text("SELECT version()")).fetchone()
            click.echo(f"✅ PostgreSQL connected: {result[0][:50]}...")

            # Check pgvector
            result = conn.execute(
                text("SELECT extname, extversion FROM pg_extension WHERE extname = 'vector'")
            ).fetchone()

            if result:
                click.echo(f"✅ pgvector extension: v{result[1]}")
            else:
                click.echo("❌ pgvector extension not found!")
                sys.exit(1)

            # Check tables
            result = conn.execute(
                text("""
                    SELECT table_name
                    FROM information_schema.tables
                    WHERE table_schema = 'public'
                    ORDER BY table_name
                """)
            ).fetchall()

            click.echo(f"\n📋 Database tables ({len(result)}):")
            for row in result:
                click.echo(f"   • {row[0]}")

        click.echo("\n✅ Database is ready!")

    except Exception as e:
        click.echo(f"\n❌ Database error: {e}", err=True)
        logger.exception("Database check failed")
        sys.exit(1)


@cli.command()
@click.option("--path", "-p", type=str, required=True, help="Path to FLAC file")
def test_file(path):
    """Test metadata extraction from a single file."""
    from scanner import LibraryScanner
    from pathlib import Path

    file_path = Path(path)

    if not file_path.exists():
        click.echo(f"❌ File not found: {path}", err=True)
        sys.exit(1)

    if not file_path.suffix.lower() == ".flac":
        click.echo(f"❌ Not a FLAC file: {path}", err=True)
        sys.exit(1)

    click.echo(f"🎵 Extracting metadata from: {file_path.name}\n")

    metadata = LibraryScanner.extract_metadata(file_path)

    if not metadata:
        click.echo("❌ Failed to extract metadata", err=True)
        sys.exit(1)

    # Display metadata
    click.echo("📋 Metadata:")
    click.echo(f"   Title: {metadata.get('title')}")
    click.echo(f"   Artist: {metadata.get('artist')}")
    click.echo(f"   Album: {metadata.get('album')}")
    click.echo(f"   Album Artist: {metadata.get('album_artist')}")
    click.echo(f"   Genre: {metadata.get('genre')}")
    click.echo(f"   Year: {metadata.get('release_year')}")
    click.echo(f"   Track: {metadata.get('track_number')}")
    click.echo(f"   Disc: {metadata.get('disc_number')}")

    click.echo(f"\n🎧 Audio:")
    click.echo(f"   Duration: {metadata.get('duration_seconds')}s")
    click.echo(f"   Sample Rate: {metadata.get('sample_rate')} Hz")
    click.echo(f"   Bit Depth: {metadata.get('bit_depth')} bit")
    click.echo(f"   Channels: {metadata.get('channels')}")
    click.echo(f"   Bitrate: {metadata.get('bitrate')} kbps")

    click.echo(f"\n💿 Quality:")
    click.echo(f"   Format: {metadata.get('file_format', '?')}")
    click.echo(f"   File Size: {metadata.get('file_size_bytes') / (1024*1024):.2f} MB")


@cli.command("search-similar")
@click.option("--track-id", "-t", type=int, required=True, help="Source track ID")
@click.option("--limit", "-l", type=int, default=10, help="Number of results")
@click.option("--min-similarity", type=float, default=None, help="Minimum similarity (0-1)")
@click.option("--artist", type=str, default=None, help="Filter by artist name (partial match)")
@click.option("--genre", type=str, default=None, help="Filter by genre (partial match)")
@click.option("--lossless/--lossy", default=None, help="Filter by lossless/lossy format")
def search_similar(track_id, limit, min_similarity, artist, genre, lossless):
    """Find tracks similar to a given track by audio similarity."""
    from search import search_similar_tracks

    filters = {}
    if artist:
        filters["artist"] = artist
    if genre:
        filters["genre"] = genre
    if lossless is not None:
        filters["is_lossless"] = lossless

    try:
        with get_db_context() as db:
            result = search_similar_tracks(
                db, track_id, limit=limit, min_similarity=min_similarity, filters=filters
            )

        if "error" in result:
            click.echo(f"❌ {result['error']}", err=True)
            sys.exit(1)

        qt = result["query_track"]
        click.echo(f"\n🎵 Tracks similar to: {qt['artist']} - {qt['title']}")
        click.echo(f"   Album: {qt['album']} | Genre: {qt.get('genre', 'N/A')}")
        click.echo(f"\n{'#':<4} {'Sim':>5}  {'Artist':<25} {'Title':<35} {'Album':<30} {'Format':<10}")
        click.echo("-" * 113)

        for i, track in enumerate(result["results"], 1):
            sim = f"{track['similarity']:.2f}" if track["similarity"] else "N/A"
            artist_name = (track["artist"] or "Unknown")[:24]
            title = (track["title"] or "?")[:34]
            album_name = (track["album"] or "?")[:29]
            fmt = "Lossless" if track.get("is_lossless") else "Lossy" if track.get("is_lossless") is False else "?"
            click.echo(f"{i:<4} {sim:>5}  {artist_name:<25} {title:<35} {album_name:<30} {fmt:<10}")

        click.echo(f"\n📊 Found {result['count']} similar tracks")

    except Exception as e:
        click.echo(f"❌ Error: {e}", err=True)
        logger.exception("Similar search failed")
        sys.exit(1)


@cli.command("search-text")
@click.option("--query", "-q", type=str, required=True, help="Text description to search for")
@click.option("--limit", "-l", type=int, default=10, help="Number of results")
@click.option("--min-similarity", type=float, default=None, help="Minimum similarity (0-1)")
@click.option("--artist", type=str, default=None, help="Filter by artist name (partial match)")
@click.option("--genre", type=str, default=None, help="Filter by genre (partial match)")
@click.option("--lossless/--lossy", default=None, help="Filter by lossless/lossy format")
def search_text(query, limit, min_similarity, artist, genre, lossless):
    """Search tracks by text description using CLAP text-to-audio similarity."""
    from search import search_by_text

    click.echo(f"🔍 Searching for: \"{query}\"")
    click.echo("⏳ Loading CLAP model for text encoding...")

    filters = {}
    if artist:
        filters["artist"] = artist
    if genre:
        filters["genre"] = genre
    if lossless is not None:
        filters["is_lossless"] = lossless

    try:
        with get_db_context() as db:
            result = search_by_text(
                db, query, limit=limit, min_similarity=min_similarity, filters=filters
            )

        click.echo(f"\n{'#':<4} {'Sim':>5}  {'Artist':<25} {'Title':<35} {'Album':<30} {'Format':<10}")
        click.echo("-" * 113)

        for i, track in enumerate(result["results"], 1):
            sim = f"{track['similarity']:.2f}" if track["similarity"] else "N/A"
            artist_name = (track["artist"] or "Unknown")[:24]
            title = (track["title"] or "?")[:34]
            album_name = (track["album"] or "?")[:29]
            fmt = "Lossless" if track.get("is_lossless") else "Lossy" if track.get("is_lossless") is False else "?"
            click.echo(f"{i:<4} {sim:>5}  {artist_name:<25} {title:<35} {album_name:<30} {fmt:<10}")

        click.echo(f"\n📊 Found {result['count']} matching tracks")

    except Exception as e:
        click.echo(f"❌ Error: {e}", err=True)
        logger.exception("Text search failed")
        sys.exit(1)


@cli.command("normalize-artists")
@click.option("--dry-run", is_flag=True, help="Show what would be done without making changes")
@click.option("--verify-lastfm", is_flag=True, help="Verify individual artists exist on Last.fm (slow)")
def normalize_artists_cmd(dry_run, verify_lastfm):
    """Normalize compound artist names (split 'A & B' into separate artists)."""
    from canon.migrations import normalize_artists, show_artist_statistics

    click.echo("🎵 Normalizing compound artist names...")
    if dry_run:
        click.echo("⚠️  DRY RUN MODE - no changes will be made")
    if verify_lastfm:
        click.echo("🔍 Will verify artists on Last.fm (this will be slow)")
    click.echo()

    try:
        with get_db_context() as db:
            click.echo("📊 Current state:")
            show_artist_statistics(db)

            click.echo("\n" + "="*60)

            stats = normalize_artists(db, dry_run=dry_run, verify_on_lastfm=verify_lastfm)

            click.echo("\n" + "="*60)
            click.echo("\n📊 Statistics:")
            click.echo(f"   • Compound artists found: {stats['compound_artists_found']}")
            click.echo(f"   • Compound artists processed: {stats['compound_artists_processed']}")
            click.echo(f"   • New artists created: {stats['new_artists_created']}")
            click.echo(f"   • Track relationships updated: {stats['track_relationships_updated']}")
            click.echo(f"   • Compound artists deleted: {stats['compound_artists_deleted']}")

            if verify_lastfm:
                click.echo(f"   • Last.fm verified: {stats['lastfm_verified']}")
                click.echo(f"   • Last.fm not found: {stats['lastfm_not_found']}")

            if not dry_run and stats['compound_artists_processed'] > 0:
                click.echo("\n📊 After normalization:")
                show_artist_statistics(db)
                click.echo("\n✅ Artist normalization complete!")
                click.echo("💡 Tip: Run 'enrich-lastfm' to fetch data for new artists")
            elif stats['compound_artists_found'] == 0:
                click.echo("\n✅ No compound artists found - database is already normalized")
            elif dry_run:
                click.echo("\n⚠️  Dry run complete - no changes made")

    except Exception as e:
        click.echo(f"\n❌ Error: {e}", err=True)
        logger.exception("Artist normalization failed")
        sys.exit(1)


@cli.command("normalize-genres")
@click.option("--dry-run", is_flag=True, help="Show what would be done without making changes")
def normalize_genres_cmd(dry_run):
    """Normalize compound genre names (split 'A/B/C' into separate genres)."""
    from normalize_genres import normalize_genres, show_genre_statistics

    click.echo("🎵 Normalizing compound genre names...")
    if dry_run:
        click.echo("⚠️  DRY RUN MODE - no changes will be made\n")

    try:
        with get_db_context() as db:
            click.echo("📊 Current state:")
            show_genre_statistics(db)

            click.echo("\n" + "="*60)

            stats = normalize_genres(db, dry_run=dry_run)

            click.echo("\n" + "="*60)
            click.echo("\n📊 Statistics:")
            click.echo(f"   • Compound genres found: {stats['compound_genres_found']}")
            click.echo(f"   • Compound genres processed: {stats['compound_genres_processed']}")
            click.echo(f"   • New genres created: {stats['new_genres_created']}")
            click.echo(f"   • Track relationships updated: {stats['track_relationships_updated']}")
            click.echo(f"   • Compound genres deleted: {stats['compound_genres_deleted']}")

            if not dry_run and stats['compound_genres_processed'] > 0:
                click.echo("\n📊 After normalization:")
                show_genre_statistics(db)
                click.echo("\n✅ Genre normalization complete!")
                click.echo("💡 Tip: Run 'enrich-lastfm --genres' to fetch descriptions for new genres")
            elif stats['compound_genres_found'] == 0:
                click.echo("\n✅ No compound genres found - database is already normalized")
            elif dry_run:
                click.echo("\n⚠️  Dry run complete - no changes made")

    except Exception as e:
        click.echo(f"\n❌ Error: {e}", err=True)
        logger.exception("Genre normalization failed")
        sys.exit(1)


@cli.command("enrich-lastfm")
@click.option("--limit", "-l", type=int, default=None, help="Limit number of artists/genres to enrich")
@click.option("--artist", "-a", type=str, default=None, help="Enrich specific artist by name")
@click.option("--genres", is_flag=True, help="Enrich genres instead of artists")
@click.option("--no-skip", is_flag=True, help="Re-fetch data that already exists")
def enrich_lastfm(limit, artist, genres, no_skip):
    """Enrich artists or genres with Last.fm data."""
    from lastfm import LastFmService

    if not settings.lastfm_api_key:
        click.echo("❌ LASTFM_API_KEY is not configured. Set it in .env file.", err=True)
        sys.exit(1)

    try:
        service = LastFmService()

        with get_db_context() as db:
            if genres:
                # Enrich genres
                click.echo("🎵 Enriching genres with Last.fm tag data...")
                skip_existing = not no_skip
                click.echo(f"{'⚠️  Re-fetching all genres' if no_skip else '✓ Skipping genres with existing data'}")
                if limit:
                    click.echo(f"⚠️  Limited to {limit} genres")

                click.echo()

                stats = service.enrich_genres_batch(
                    db, limit=limit, skip_existing=skip_existing
                )

                click.echo("\n✅ Last.fm genre enrichment complete!")
                click.echo(f"📊 Statistics:")
                click.echo(f"   • Processed: {stats['processed']} genres")
                click.echo(f"   • Success: {stats['success']}")
                click.echo(f"   • Not found: {stats['not_found']}")
                click.echo(f"   • Errors: {stats['errors']}")

            elif artist:
                # Enrich specific artist
                click.echo(f"🔍 Looking for artist: {artist}")
                result = db.execute(
                    text("SELECT id, name FROM artists WHERE name ILIKE :name"),
                    {"name": f"%{artist}%"}
                ).fetchone()

                if not result:
                    click.echo(f"❌ Artist '{artist}' not found in database", err=True)
                    sys.exit(1)

                artist_id, artist_name = result
                click.echo(f"✓ Found: {artist_name} (ID: {artist_id})")

                result = service.enrich_artist(db, artist_id, artist_name)

                if result["status"] == "success":
                    click.echo(f"\n✅ Successfully enriched {artist_name}:")
                    click.echo(f"   • Bio: {'✓' if result['stored'].get('bio') else '✗'}")
                    click.echo(f"   • Tags: {result.get('tags_count', 0)} tags")
                    click.echo(f"   • Similar artists: {result.get('similar_count', 0)}")
                elif result["status"] == "not_found":
                    click.echo(f"\n⚠️  Artist not found on Last.fm: {artist_name}")
                else:
                    click.echo(f"\n❌ Error enriching {artist_name}: {result.get('error')}")

            else:
                # Batch enrich artists
                click.echo("🎵 Enriching artists with Last.fm data...")
                skip_existing = not no_skip
                click.echo(f"{'⚠️  Re-fetching all artists' if no_skip else '✓ Skipping artists with existing data'}")
                if limit:
                    click.echo(f"⚠️  Limited to {limit} artists")

                click.echo()

                stats = service.enrich_artists_batch(
                    db, limit=limit, skip_existing=skip_existing
                )

                click.echo("\n✅ Last.fm artist enrichment complete!")
                click.echo(f"📊 Statistics:")
                click.echo(f"   • Processed: {stats['processed']} artists")
                click.echo(f"   • Success: {stats['success']}")
                click.echo(f"   • Not found: {stats['not_found']}")
                click.echo(f"   • Errors: {stats['errors']}")

    except Exception as e:
        click.echo(f"\n❌ Error: {e}", err=True)
        logger.exception("Last.fm enrichment failed")
        sys.exit(1)


@cli.command("instrument-pass")
@click.option("--limit", "-l", type=int, default=None, help="Limit number of tracks to process")
@click.option("--force", is_flag=True, help="Re-tag tracks that already have instruments")
@click.option("--newest-first", is_flag=True, help="Process newest tracks first (by file modification date)")
@click.option("--max-duration", "-d", type=int, default=None, help="Maximum duration in seconds (e.g., 1800 for 30 minutes)")
@click.option("--worker-id", type=int, default=None, help="Worker index (0-based) for parallel processing")
@click.option("--worker-count", type=int, default=None, help="Total number of workers for parallel processing")
@track_filter_options
def instrument_pass(limit, force, newest_first, max_duration,
                    worker_id, worker_count,
                    filters):
    """The instrument pass: the AST+PaSST tagger, one decode a track — whatever
    the Recognise instruments switch says (a run by hand is the owner's)."""
    import hardware_profile
    hardware_profile.cap_torch_threads()   # the paces are kept per the profile's threads
    hardware_profile.into_the_share()      # and in the background's share, where they are kept
    from audio_analysis import AudioAnalyzer

    click.echo("🎵 Starting the instrument pass...")

    if limit:
        click.echo(f"⚠️  Limited to {limit} tracks")
    if force:
        click.echo(f"⚠️  Force mode: re-tagging all tracks")
    if newest_first:
        click.echo(f"🆕 Processing newest tracks first")
    if max_duration:
        click.echo(f"⏱️  Time limit: {max_duration} seconds ({max_duration/60:.1f} minutes)")

    # Validate worker options
    if (worker_id is not None) != (worker_count is not None):
        click.echo("❌ Both --worker-id and --worker-count must be specified together", err=True)
        sys.exit(1)
    if worker_count is not None:
        if worker_count < 1:
            click.echo("❌ --worker-count must be >= 1", err=True)
            sys.exit(1)
        if worker_id < 0 or worker_id >= worker_count:
            click.echo(f"❌ --worker-id must be in range [0, {worker_count - 1}]", err=True)
            sys.exit(1)
        click.echo(f"👷 Worker {worker_id + 1}/{worker_count}")

    # Resolve track filters
    track_ids = _resolve_filters(filters)
    if track_ids is not None and len(track_ids) == 0:
        return

    try:
        analyzer = AudioAnalyzer()
        stats = analyzer.instrument_pass(
            limit=limit, force=force, order_by_date=newest_first,
            max_duration_seconds=max_duration, track_ids=track_ids,
            worker_id=worker_id, worker_count=worker_count,
        )

        click.echo("\n✅ Instrument pass complete!")
        click.echo(f"📊 Statistics:")
        click.echo(f"   • Processed: {stats['processed']} tracks")
        click.echo(f"   • Success: {stats['success']}")
        click.echo(f"   • Failed: {stats['failed']}")
        if stats.get("stopped"):
            click.echo(f"   • Stopped (out of memory), the rest left for the next run: "
                       f"{stats['stopped']}")
        if stats.get("too_long"):
            click.echo(f"   • Too long for this machine now: {stats['too_long']}")

        # Show sample results: the instruments the pass just recognised
        if stats['success'] > 0:
            try:
                with get_db_context() as db:
                    rows = db.execute(text("""
                        SELECT t.title, a2.name as artist, ti.instruments
                        FROM track_instruments ti
                        JOIN tracks t ON ti.track_id = t.id
                        JOIN track_artists ta ON t.id = ta.track_id AND ta.role = 'primary'
                        JOIN artists a2 ON ta.artist_id = a2.id
                        ORDER BY ti.updated_at DESC NULLS LAST
                        LIMIT 5
                    """)).fetchall()
                    if rows:
                        click.echo(f"\n🎧 Sample results:")
                        for row in rows:
                            present = present_instruments(row.instruments or {})
                            top3 = sorted(present.items(), key=lambda x: -x[1])[:3]
                            click.echo(f"   • {row.artist} - {row.title}"
                                       f"\n     Instruments: {', '.join(k for k, _v in top3) or 'N/A'}")
            except Exception as e:
                # the pass's work is done and counted above; only its sample is missing
                logger.warning(f"The sample of what the pass wrote could not be shown: {e}",
                               exc_info=True)

    except Exception as e:
        click.echo(f"\n❌ Error: {e}", err=True)
        logger.exception("The instrument pass failed")
        sys.exit(1)


@cli.command("enrich-tracks")
@click.option("--limit", "-l", type=int, default=None, help="Limit number of tracks to process")
@click.option("--newest-first", is_flag=True, help="Process newest tracks first (by file modification date)")
@click.option("--max-duration", "-d", type=int, default=None, help="Maximum duration in seconds (e.g., 1800 for 30 minutes)")
@click.option("--skip-sonic", is_flag=True, help="Skip the sonic pass (CLAP segments + librosa features)")
@click.option("--skip-lastfm", is_flag=True, help="Skip Last.fm enrichment (artist, album, track)")
@click.option("--skip-lyrics", is_flag=True, help="Skip lyrics fetching (lrclib/genius)")
@click.option("--skip-instruments", is_flag=True, help="Skip the instrument pass (it follows the Recognise instruments switch otherwise)")
@click.option("--force-sonic", is_flag=True, help="Re-run the sonic pass even where its records exist")
@click.option("--force-instruments", is_flag=True, help="Re-tag instruments even where they exist")
@click.option("--worker-id", type=int, default=None, help="Worker ID for parallel processing (0-indexed, use with --worker-count)")
@click.option("--worker-count", type=int, default=None, help="Total number of workers for parallel processing (use with --worker-id)")
@track_filter_options
def enrich_tracks(limit, newest_first, max_duration, skip_sonic, skip_lastfm,
                  skip_lyrics, skip_instruments, force_sonic,
                  force_instruments,
                  worker_id, worker_count,
                  filters):
    """
    Comprehensive track enrichment with parallel pipelines.

    Phase 1 (parallel):
      A) GPU: the sonic pass, then the instrument pass (batched)
      B) Network: Last.fm artist bios
      C) Network: Lyrics fetching (lrclib/genius)
    Phase 2 (sequential):
      D) Text embeddings, lyrics embeddings, enrichment embeddings

    Only processes missing data unless --force flags are used.
    Supports all filter options for targeted processing.
    """
    import hardware_profile
    hardware_profile.cap_torch_threads()   # the paces are kept per the profile's threads
    hardware_profile.into_the_share()      # and in the background's share, where they are kept
    from track_enrichment import refused_said, run_parallel_enrichment

    # Validate worker parameters
    if (worker_id is not None) != (worker_count is not None):
        click.echo("❌ Error: --worker-id and --worker-count must be used together", err=True)
        sys.exit(1)

    if worker_count is not None:
        if worker_count < 1:
            click.echo("❌ Error: --worker-count must be at least 1", err=True)
            sys.exit(1)
        if worker_id < 0 or worker_id >= worker_count:
            click.echo(f"❌ Error: --worker-id must be between 0 and {worker_count - 1}", err=True)
            sys.exit(1)

    click.echo("🎵 Starting parallel track enrichment...")

    if worker_count is not None:
        click.echo(f"👷 Worker mode: {worker_id + 1}/{worker_count}")

    # Show configuration
    skip_steps = []
    if skip_sonic:
        skip_steps.append("the sonic pass")
    if skip_lastfm:
        skip_steps.append("Last.fm")
    if skip_lyrics:
        skip_steps.append("lyrics")
    if skip_instruments:
        skip_steps.append("the instrument pass")

    if skip_steps:
        click.echo(f"⚠️  Skipping: {', '.join(skip_steps)}")

    force_steps = []
    if force_sonic:
        force_steps.append("the sonic pass")
    if force_instruments:
        force_steps.append("the instrument pass")

    if force_steps:
        click.echo(f"🔄 Force regenerating: {', '.join(force_steps)}")

    if limit:
        click.echo(f"⚠️  Limited to {limit} tracks")

    if newest_first:
        click.echo(f"🆕 Processing newest tracks first")

    if max_duration:
        click.echo(f"⏱️  Time limit: {max_duration} seconds ({max_duration/60:.1f} minutes)")

    # Resolve track filters
    track_ids = _resolve_filters(filters)
    if track_ids is not None and len(track_ids) == 0:
        return

    def _print_progress(msg):
        click.echo(f"\r⏳ {msg}", nl=False)

    try:
        result = run_parallel_enrichment(
            limit=limit,
            skip_sonic=skip_sonic,
            skip_lastfm=skip_lastfm,
            skip_lyrics=skip_lyrics,
            skip_instruments=skip_instruments,
            force_sonic=force_sonic,
            force_instruments=force_instruments,
            progress_cb=_print_progress,
            track_ids=track_ids,
            order_by_date=newest_first,
            max_duration_seconds=max_duration,
            worker_id=worker_id,
            worker_count=worker_count,
        )

        gpu = result.get("gpu", {})
        if gpu.get("error"):
            click.echo(f"\n\n❌ The audio analysis failed: {gpu['error']}", err=True)
        else:
            click.echo("\n\n✅ Track enrichment complete!")
        click.echo(f"📊 Statistics:")

        # GPU stats
        sonic = gpu.get("sonic", {})
        instruments = gpu.get("instruments")
        if not skip_sonic:
            click.echo(f"   • Sonic pass: {sonic.get('success', 0)} success, {sonic.get('failed', 0)} failed"
                       + (f"{refused_said(sonic)} (this node's own analysis made vectors that "
                          "are not unit vectors; the log has the details)"
                          if sonic.get("not_unit") else "")
                       + (f", {sonic['too_long']} too long for this machine now" if sonic.get("too_long") else "")
                       + (", stopped (out of memory), the rest left for the next run"
                          if sonic.get("stopped") else ""))
        if instruments is not None:
            click.echo(f"   • Instruments: {instruments.get('success', 0)} success, {instruments.get('failed', 0)} failed"
                       + (f", {instruments['too_long']} too long for this machine now"
                          if instruments.get("too_long") else "")
                       + (", stopped (out of memory), the rest left for the next run"
                          if instruments.get("stopped") else ""))

        # Last.fm stats
        lastfm = result.get("lastfm", {})
        if not skip_lastfm:
            click.echo(f"   • Last.fm: {lastfm.get('processed', 0)} tracks processed")

        # Lyrics stats
        lyrics = result.get("lyrics", {})
        if not skip_lyrics:
            click.echo(f"   • Lyrics: {lyrics.get('found', 0)} found, {lyrics.get('not_found', 0)} not found")

        # Phase 2 stats
        text_emb = result.get("text_embeddings", {})
        if isinstance(text_emb, dict) and "error" not in text_emb:
            click.echo(f"   • Text embeddings: {text_emb.get('generated', text_emb.get('success', 0))}")
        lyrics_emb = result.get("lyrics_embeddings", {})
        if isinstance(lyrics_emb, dict) and "error" not in lyrics_emb:
            click.echo(f"   • Lyrics embeddings: {lyrics_emb.get('generated', lyrics_emb.get('success', 0))}")

    except Exception as e:
        click.echo(f"\n❌ Error: {e}", err=True)
        logger.exception("Track enrichment failed")
        sys.exit(1)
    if gpu.get("error"):
        sys.exit(1)


@cli.command("search-features")
@click.option("--bpm-min", type=float, default=None, help="Minimum BPM")
@click.option("--bpm-max", type=float, default=None, help="Maximum BPM")
@click.option("--key", "-k", type=str, default=None, help="Musical key (e.g. 'Am', 'C', 'F#m', 'D major')")
@click.option("--instrument", type=str, default=None, help="Instrument name (e.g. 'piano', 'saxophone')")
@click.option("--vocal", is_flag=True, default=False, help="Only tracks of artists known to sing")
@click.option("--instrumental", is_flag=True, default=False, help="Only tracks of artists known as instrumental")
@click.option("--danceable", is_flag=True, default=False, help="Only danceable tracks")
@click.option("--limit", "-l", type=int, default=20, help="Number of results")
@click.option("--artist", type=str, default=None, help="Filter by artist name")
@click.option("--genre", type=str, default=None, help="Filter by genre")
def search_features(bpm_min, bpm_max, key, instrument, vocal, instrumental, danceable, limit, artist, genre):
    """Search tracks by audio features (BPM, key, instruments, etc.)."""
    from search import search_by_features

    filters = {}
    if bpm_min:
        filters["bpm_min"] = bpm_min
    if bpm_max:
        filters["bpm_max"] = bpm_max
    if instrument:
        filters["instrument"] = instrument
    if vocal and instrumental:
        raise click.UsageError("--vocal and --instrumental name two kinds of artist: pass one")
    if vocal:
        filters["vocalist"] = "vocal"
    elif instrumental:
        filters["vocalist"] = "instrumental"
    if danceable:
        filters["danceable"] = True
    if artist:
        filters["artist"] = artist
    if genre:
        filters["genre"] = genre

    # Parse key string (e.g. "Am" -> key=A, mode=minor; "C" -> key=C; "F# major" -> key=F#, mode=major)
    if key:
        key_str = key.strip()
        if " " in key_str:
            parts = key_str.split()
            filters["key"] = parts[0]
            filters["mode"] = parts[1].lower()
        elif key_str.endswith("m") and len(key_str) >= 2 and key_str[-2] != "#":
            filters["key"] = key_str[:-1]
            filters["mode"] = "minor"
        else:
            filters["key"] = key_str

    if not filters:
        click.echo("❌ Specify at least one filter (--bpm-min, --key, --instrument, etc.)", err=True)
        sys.exit(1)

    desc_parts = []
    if filters.get("bpm_min") or filters.get("bpm_max"):
        bpm_str = f"{filters.get('bpm_min', '?')}-{filters.get('bpm_max', '?')} BPM"
        desc_parts.append(bpm_str)
    if filters.get("key"):
        k = filters["key"]
        m = filters.get("mode", "")
        desc_parts.append(f"Key: {k} {m}".strip())
    if filters.get("instrument"):
        desc_parts.append(f"Instrument: {filters['instrument']}")
    if filters.get("vocalist"):
        desc_parts.append(f"{filters['vocalist']} artists")
    if filters.get("danceable"):
        desc_parts.append("danceable")

    click.echo(f"🔍 Feature search: {', '.join(desc_parts)}")

    try:
        with get_db_context() as db:
            result = search_by_features(db, filters=filters, limit=limit)

        click.echo(f"\n{'#':<4} {'BPM':>5} {'Key':>4} {'Mode':>5} {'Vocal score':>12} {'Dance':>5}  {'Artist':<25} {'Title':<35}")
        click.echo("-" * 100)

        for i, track in enumerate(result["results"], 1):
            bpm = f"{track.get('bpm', 0):.0f}" if track.get("bpm") else "?"
            k = track.get("key") or "?"
            m = track.get("mode") or "?"
            v = f"{track['vocal_score']:.2f}" if track.get("vocal_score") is not None else "?"
            d = f"{track.get('danceability', 0):.2f}" if track.get("danceability") is not None else "?"
            artist_name = (track.get("artist") or "Unknown")[:24]
            title = (track.get("title") or "?")[:34]
            click.echo(f"{i:<4} {bpm:>5} {k:>4} {m:>5} {v:>12} {d:>5}  {artist_name:<25} {title:<35}")

        click.echo(f"\n📊 Found {result['count']} matching tracks")

    except Exception as e:
        click.echo(f"❌ Error: {e}", err=True)
        logger.exception("Feature search failed")
        sys.exit(1)


@cli.command()
@click.option("--limit", "-l", type=int, default=None, help="Limit number of tracks to update")
def update_file_dates(limit):
    """Update file_modified_at for existing media files from filesystem."""
    from pathlib import Path
    from datetime import datetime, timezone
    from models import MediaFile

    click.echo("🔄 Updating file modification dates from filesystem...")

    try:
        with get_db_context() as db:
            query = db.query(MediaFile).filter(MediaFile.file_modified_at.is_(None))

            if limit:
                query = query.limit(limit)

            files = query.all()
            total = len(files)

            if total == 0:
                click.echo("✅ All files already have file modification dates!")
                return

            click.echo(f"📊 Found {total} files to update")

            updated = 0
            errors = 0

            for mf in files:
                try:
                    file_path = Path(mf.file_path)

                    if file_path.exists():
                        mtime = file_path.stat().st_mtime
                        mf.file_modified_at = datetime.fromtimestamp(mtime, tz=timezone.utc)
                        updated += 1

                        if updated % 100 == 0:
                            click.echo(f"   • Updated {updated}/{total} tracks...")
                            db.commit()
                    else:
                        logger.warning(f"File not found: {mf.file_path}")
                        errors += 1

                except Exception as e:
                    logger.error(f"Failed to update media file {mf.id}: {e}")
                    errors += 1

            # Final commit
            db.commit()

            click.echo("\n✅ File dates update complete!")
            click.echo(f"📊 Statistics:")
            click.echo(f"   • Updated: {updated} files")
            click.echo(f"   • Errors: {errors}")

    except Exception as e:
        click.echo(f"\n❌ Error: {e}", err=True)
        logger.exception("File dates update failed")
        sys.exit(1)


@cli.command("fetch-lyrics")
@click.option("--limit", "-l", type=int, default=None, help="Limit number of tracks to process")
@click.option("--no-skip", is_flag=True, help="Re-fetch lyrics even if already attempted")
@click.option("--delay", type=float, default=None,
              help="Delay between requests (seconds). Default: 0.1 for lrclib, 1.0 for genius")
@click.option("--source", type=click.Choice(["lrclib", "genius", "all"]),
              default="all", help="Source: lrclib, genius, or all (per-track cascade)")
def fetch_lyrics(limit, no_skip, delay, source):
    """Fetch lyrics from LRCLIB and/or Genius.

    --source all: per-track cascade (LRCLIB first, Genius fallback if not found).
    --source genius: tries Genius for tracks where LRCLIB already failed first,
                     then tracks never attempted by any source.
    --source lrclib: LRCLIB only.
    """
    from config import settings

    use_genius = source in ("genius", "all")
    use_lrclib = source in ("lrclib", "all")

    # Validate Genius token
    if use_genius and not settings.genius_access_token:
        if source == "genius":
            click.echo("❌ GENIUS_ACCESS_TOKEN not set in .env", err=True)
            sys.exit(1)
        else:
            click.echo("⚠️  GENIUS_ACCESS_TOKEN not set — Genius fallback disabled")
            use_genius = False

    skip_existing = not no_skip
    lrclib_delay = delay if delay is not None else 0.1
    genius_delay = delay if delay is not None else 1.0

    mode_desc = {
        "all": "per-track cascade (LRCLIB → Genius)",
        "lrclib": "LRCLIB only",
        "genius": "Genius only (LRCLIB failures first)",
    }
    click.echo(f"🎤 Fetching lyrics — {mode_desc[source]}")
    click.echo(f"{'⚠️  Re-fetching all tracks' if no_skip else '✓ Skipping already attempted'}")
    if limit:
        click.echo(f"⚠️  Limited to {limit} tracks")
    click.echo()

    try:
        # Initialize services
        lrclib_service = None
        genius_service = None

        if use_lrclib:
            from lrclib import LrclibService
            lrclib_service = LrclibService()
        if use_genius:
            from genius import GeniusService
            genius_service = GeniusService(settings.genius_access_token)

        with get_db_context() as db:
            # Build track list depending on mode
            if source == "genius":
                # Genius-only: prioritize tracks where LRCLIB already failed
                query = text("""
                    SELECT t.id as track_id, t.title,
                           a.name as artist,
                           al.title as album,
                           mf.duration_seconds,
                           CASE WHEN em_lrclib.fetch_status = 'not_found' THEN 0 ELSE 1 END as priority
                    FROM tracks t
                    JOIN track_artists ta ON t.id = ta.track_id AND ta.role = 'primary'
                    JOIN artists a ON ta.artist_id = a.id
                    JOIN media_files mf ON mf.track_id = t.id
                    JOIN album_variants av ON mf.album_variant_id = av.id
                    JOIN albums al ON av.album_id = al.id
                    LEFT JOIN external_metadata em_lrclib
                        ON em_lrclib.entity_type = 'track'
                        AND em_lrclib.entity_id = t.id::text
                        AND em_lrclib.source = 'lrclib'
                        AND em_lrclib.metadata_type = 'lyrics'
                    WHERE NOT EXISTS (
                        SELECT 1 FROM track_lyrics tl WHERE tl.track_id = t.id
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM external_metadata em
                        WHERE em.entity_type = 'track'
                          AND em.entity_id = t.id::text
                          AND em.source = 'genius'
                          AND em.metadata_type = 'lyrics'
                    )
                    GROUP BY t.id, t.title, a.name, al.title, mf.duration_seconds, em_lrclib.fetch_status
                    ORDER BY priority, a.name, al.title, t.title
                """)
            elif skip_existing:
                # lrclib or all: tracks without lyrics and not yet attempted by first source
                first_source = "lrclib" if use_lrclib else "genius"
                query = text("""
                    SELECT t.id as track_id, t.title,
                           a.name as artist,
                           al.title as album,
                           mf.duration_seconds
                    FROM tracks t
                    JOIN track_artists ta ON t.id = ta.track_id AND ta.role = 'primary'
                    JOIN artists a ON ta.artist_id = a.id
                    JOIN media_files mf ON mf.track_id = t.id
                    JOIN album_variants av ON mf.album_variant_id = av.id
                    JOIN albums al ON av.album_id = al.id
                    WHERE NOT EXISTS (
                        SELECT 1 FROM track_lyrics tl WHERE tl.track_id = t.id
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM external_metadata em
                        WHERE em.entity_type = 'track'
                          AND em.entity_id = t.id::text
                          AND em.source = :source
                          AND em.metadata_type = 'lyrics'
                    )
                    GROUP BY t.id, t.title, a.name, al.title, mf.duration_seconds
                    ORDER BY a.name, al.title, t.title
                """).bindparams(source=first_source)
            else:
                query = text("""
                    SELECT t.id as track_id, t.title,
                           a.name as artist,
                           al.title as album,
                           mf.duration_seconds
                    FROM tracks t
                    JOIN track_artists ta ON t.id = ta.track_id AND ta.role = 'primary'
                    JOIN artists a ON ta.artist_id = a.id
                    JOIN media_files mf ON mf.track_id = t.id
                    JOIN album_variants av ON mf.album_variant_id = av.id
                    JOIN albums al ON av.album_id = al.id
                    GROUP BY t.id, t.title, a.name, al.title, mf.duration_seconds
                    ORDER BY a.name, al.title, t.title
                """)

            if limit:
                raw_sql = str(query.text) if hasattr(query, 'text') else str(query)
                if skip_existing and source != "genius":
                    query = text(raw_sql + f" LIMIT {limit}").bindparams(source="lrclib" if use_lrclib else "genius")
                elif source == "genius":
                    query = text(raw_sql + f" LIMIT {limit}")
                else:
                    query = text(raw_sql + f" LIMIT {limit}")

            tracks = db.execute(query).fetchall()

            if not tracks:
                click.echo("✓ No tracks to process")
                return

            total = len(tracks)
            click.echo(f"Found {total} tracks to process\n")

            stats = {
                "processed": 0,
                "synced": 0, "plain_only": 0, "instrumental": 0,
                "not_found": 0, "errors": 0,
                "lrclib_found": 0, "genius_found": 0,
            }

            for i, row in enumerate(tracks, 1):
                track_id = row.track_id
                artist = row.artist
                title = row.title
                album = row.album
                duration = int(row.duration_seconds) if row.duration_seconds else None

                found_by = None
                status = None

                try:
                    # Try LRCLIB first (if enabled and not rate-limited)
                    if lrclib_service and not cooling_down('lrclib'):
                        result = lrclib_service.fetch_and_store(
                            db, track_id=track_id, track_name=title,
                            artist_name=artist, album_name=album, duration=duration,
                        )
                        status = result["status"]
                        if status not in ("not_found", "error"):
                            found_by = "lrclib"

                        if lrclib_delay > 0:
                            time.sleep(lrclib_delay)

                    # Try Genius fallback (if enabled, not found yet, not rate-limited)
                    if genius_service and found_by is None and not cooling_down('genius'):
                        result = genius_service.fetch_and_store(
                            db, track_id=track_id, track_name=title,
                            artist_name=artist, album_name=album, duration=duration,
                        )
                        status = result["status"]
                        if status not in ("not_found", "error"):
                            found_by = "genius"

                        if genius_delay > 0:
                            time.sleep(genius_delay)

                    stats["processed"] += 1

                    if status == "synced":
                        stats["synced"] += 1
                        icon = "🎵"
                    elif status == "plain":
                        stats["plain_only"] += 1
                        icon = "📝"
                    elif status == "instrumental":
                        stats["instrumental"] += 1
                        icon = "🎹"
                    elif status == "not_found":
                        stats["not_found"] += 1
                        icon = "❌"
                    else:
                        stats["errors"] += 1
                        icon = "⚠️"

                    if found_by:
                        stats[f"{found_by}_found"] += 1

                    source_tag = f" [{found_by}]" if found_by else ""
                    if i % 50 == 0 or i == total:
                        click.echo(
                            f"  [{i}/{total}] {icon} {artist} - {title} → {status}{source_tag}"
                        )

                except Exception as e:
                    db.rollback()
                    stats["errors"] += 1
                    stats["processed"] += 1
                    logger.error(f"Error processing {artist} - {title}: {e}")
                    if i % 50 == 0:
                        click.echo(f"  [{i}/{total}] ⚠️ {artist} - {title} → error")

            click.echo(f"\n✅ Lyrics fetch complete!")
            click.echo(f"📊 Statistics:")
            click.echo(f"   • Processed: {stats['processed']} tracks")
            if stats['synced']:
                click.echo(f"   • Synced lyrics: {stats['synced']}")
            if stats['plain_only']:
                click.echo(f"   • Plain lyrics: {stats['plain_only']}")
            if stats['instrumental']:
                click.echo(f"   • Instrumental: {stats['instrumental']}")
            click.echo(f"   • Not found: {stats['not_found']}")
            if stats['errors']:
                click.echo(f"   • Errors: {stats['errors']}")
            if use_lrclib and stats['lrclib_found']:
                click.echo(f"   • Found by LRCLIB: {stats['lrclib_found']}")
            if use_genius and stats['genius_found']:
                click.echo(f"   • Found by Genius: {stats['genius_found']}")

        # Close services
        if lrclib_service:
            lrclib_service.close()
        if genius_service:
            genius_service.close()

    except Exception as e:
        click.echo(f"\n❌ Error: {e}", err=True)
        logger.exception("Lyrics fetch failed")
        sys.exit(1)


@cli.command("generate-lyrics-embeddings")
@click.option("--limit", "-l", type=int, default=None, help="Limit number of tracks to process")
@click.option("--batch-size", "-b", type=int, default=None, help="Override batch size (default from config)")
@click.option("--force", is_flag=True, help="Regenerate embeddings even if they already exist")
@click.option("--max-duration", "-d", type=int, default=None, help="Maximum duration in seconds (e.g., 3600 for 1 hour)")
@click.option("--worker-id", type=int, default=None, help="Worker index (0-based) for parallel processing")
@click.option("--worker-count", type=int, default=None, help="Total number of workers for parallel processing")
def generate_lyrics_embeddings_cmd(limit, batch_size, force, max_duration, worker_id, worker_count):
    """Generate embeddings from track lyrics for semantic lyrics search."""
    from lyrics_embeddings import generate_lyrics_embeddings

    click.echo("🎤 Generating lyrics embeddings...")
    if limit:
        click.echo(f"⚠️  Limited to {limit} tracks")
    if force:
        click.echo(f"🔄 Force regenerating existing embeddings")
    if max_duration:
        click.echo(f"⏱️  Time limit: {max_duration}s ({max_duration/60:.1f} min)")

    # Validate worker options
    if (worker_id is not None) != (worker_count is not None):
        click.echo("❌ Both --worker-id and --worker-count must be specified together", err=True)
        sys.exit(1)
    if worker_count is not None:
        if worker_count < 1:
            click.echo("❌ --worker-count must be >= 1", err=True)
            sys.exit(1)
        if worker_id < 0 or worker_id >= worker_count:
            click.echo(f"❌ --worker-id must be in range [0, {worker_count - 1}]", err=True)
            sys.exit(1)
        click.echo(f"👷 Worker {worker_id + 1}/{worker_count}")

    try:
        stats = generate_lyrics_embeddings(
            limit=limit,
            batch_size=batch_size,
            force=force,
            max_duration_seconds=max_duration,
            worker_id=worker_id,
            worker_count=worker_count,
        )

        click.echo(f"\n✅ Lyrics embedding generation complete!")
        click.echo(f"📊 Statistics:")
        click.echo(f"   • Processed: {stats['processed']} tracks")
        click.echo(f"   • Success: {stats['success']} tracks")
        click.echo(f"   • Chunks: {stats['chunks']} embeddings")
        click.echo(f"   • Skipped: {stats['skipped']} (empty after processing)")
        click.echo(f"   • Failed: {stats['failed']} tracks")

    except Exception as e:
        click.echo(f"\n❌ Error: {e}", err=True)
        logger.exception("Lyrics embedding generation failed")
        sys.exit(1)


@cli.command("generate-text-embeddings")
@click.option("--limit", "-l", type=int, default=None, help="Limit number of tracks to process")
@click.option("--batch-size", "-b", type=int, default=None, help="Override batch size (default from config)")
@click.option("--force", is_flag=True, help="Regenerate embeddings even if they already exist")
@click.option("--max-duration", "-d", type=int, default=None, help="Maximum duration in seconds (e.g., 3600 for 1 hour)")
@click.option("--worker-id", type=int, default=None, help="Worker index (0-based) for parallel processing")
@click.option("--worker-count", type=int, default=None, help="Total number of workers for parallel processing")
def generate_text_embeddings_cmd(limit, batch_size, force, max_duration, worker_id, worker_count):
    """Generate text embeddings from track metadata for semantic search."""
    from text_embeddings import generate_text_embeddings

    click.echo("📝 Generating text embeddings...")
    click.echo(f"🤖 Model: {settings.text_embedding_model}")
    if limit:
        click.echo(f"⚠️  Limited to {limit} tracks")
    if force:
        click.echo(f"🔄 Force regenerating existing embeddings")
    if max_duration:
        click.echo(f"⏱️  Time limit: {max_duration}s ({max_duration/60:.1f} min)")

    if (worker_id is not None) != (worker_count is not None):
        click.echo("❌ Both --worker-id and --worker-count must be specified together", err=True)
        sys.exit(1)
    if worker_count is not None:
        if worker_count < 1:
            click.echo("❌ --worker-count must be >= 1", err=True)
            sys.exit(1)
        if worker_id < 0 or worker_id >= worker_count:
            click.echo(f"❌ --worker-id must be in range [0, {worker_count - 1}]", err=True)
            sys.exit(1)
        click.echo(f"👷 Worker {worker_id + 1}/{worker_count}")

    try:
        stats = generate_text_embeddings(
            limit=limit,
            batch_size=batch_size,
            force=force,
            max_duration_seconds=max_duration,
            worker_id=worker_id,
            worker_count=worker_count,
        )

        click.echo(f"\n✅ Text embedding generation complete!")
        click.echo(f"📊 Statistics:")
        click.echo(f"   • Processed: {stats['processed']} tracks")
        click.echo(f"   • Success: {stats['success']} tracks")
        click.echo(f"   • Failed: {stats['failed']} tracks")

    except Exception as e:
        click.echo(f"\n❌ Error: {e}", err=True)
        logger.exception("Text embedding generation failed")
        sys.exit(1)


@cli.command("generate-enrichment-embeddings")
@click.option("--limit", "-l", type=int, default=None, help="Limit number of entities per type")
@click.option("--batch-size", "-b", type=int, default=None, help="Override batch size")
@click.option("--force", is_flag=True, help="Regenerate even if already exists")
@click.option("--type", "-t", "emb_type", type=click.Choice(["all", "artist-bios", "genre-descs"]),
              default="all", help="Which enrichment type to generate")
def generate_enrichment_embeddings_cmd(limit, batch_size, force, emb_type):
    """Generate embeddings for artist bios, album info, genre descriptions."""
    from enrichment_embeddings import (
        generate_all_enrichment_embeddings,
        generate_artist_bio_embeddings,
        generate_genre_desc_embeddings,
    )

    click.echo(f"📝 Generating enrichment embeddings ({emb_type})...")
    click.echo(f"🤖 Model: {settings.text_embedding_model}")
    if limit:
        click.echo(f"⚠️  Limited to {limit} entities per type")
    if force:
        click.echo(f"🔄 Force regenerating existing embeddings")

    try:
        if emb_type == "all":
            results = generate_all_enrichment_embeddings(limit=limit, batch_size=batch_size, force=force)
            for name, stats in results.items():
                click.echo(f"\n📊 {name}: {stats['success']} ok, {stats['chunks']} chunks, "
                           f"{stats['failed']} failed, {stats['skipped']} skipped")
        elif emb_type == "artist-bios":
            stats = generate_artist_bio_embeddings(limit=limit, batch_size=batch_size, force=force)
            click.echo(f"\n📊 Artist bios: {stats['success']} ok, {stats['chunks']} chunks")
        elif emb_type == "genre-descs":
            stats = generate_genre_desc_embeddings(limit=limit, batch_size=batch_size, force=force)
            click.echo(f"\n📊 Genre descs: {stats['success']} ok, {stats['chunks']} chunks")

        click.echo("\n✅ Enrichment embedding generation complete!")

    except Exception as e:
        click.echo(f"\n❌ Error: {e}", err=True)
        logger.exception("Enrichment embedding generation failed")
        sys.exit(1)


@cli.command("fix-analysis-source")
@click.option("--dry-run", is_flag=True, help="Show what would be done without making changes")
def fix_analysis_source(dry_run):
    """Recalculate is_analysis_source for all tracks.

    Sets the best quality file per track as analysis source.
    Priority: a present copy's file, then CD (16bit lossless) > other
    lossless > lossy (canon.identity.ANALYSIS_SOURCE_ORDER).
    """
    with get_db_context() as db:
        # Count current state
        result = db.execute(text(
            "SELECT COUNT(DISTINCT track_id) FROM media_files WHERE is_analysis_source = true"
        )).scalar()
        click.echo(f"Current tracks with analysis source: {result}")

        total_tracks = db.execute(text("SELECT COUNT(*) FROM tracks")).scalar()
        click.echo(f"Total tracks: {total_tracks}")
        click.echo(f"Missing analysis source: {total_tracks - result}")

        from canon.identity import ANALYSIS_SOURCE_ORDER
        if dry_run:
            # Show breakdown by format for tracks that would get analysis source
            rows = db.execute(text(f"""
                WITH no_source AS (
                    SELECT t.id as track_id
                    FROM tracks t
                    WHERE NOT EXISTS (
                        SELECT 1 FROM media_files mf
                        WHERE mf.track_id = t.id AND mf.is_analysis_source = true
                    )
                ),
                best_file AS (
                    SELECT mf.track_id, mf.file_format, mf.is_lossless,
                           ROW_NUMBER() OVER (
                               PARTITION BY mf.track_id ORDER BY {ANALYSIS_SOURCE_ORDER}
                           ) as rn
                    FROM media_files mf
                    JOIN album_variants av ON av.id = mf.album_variant_id
                    JOIN no_source ns ON ns.track_id = mf.track_id
                )
                SELECT file_format, is_lossless, COUNT(*) as cnt
                FROM best_file WHERE rn = 1
                GROUP BY file_format, is_lossless
                ORDER BY cnt DESC
            """)).fetchall()
            click.echo("\nWould set analysis source for:")
            for row in rows:
                click.echo(f"  {row.file_format} (lossless={row.is_lossless}): {row.cnt}")
            click.echo("\nRun without --dry-run to apply.")
            return

        # Reset all and recalculate, by the one rule (ANALYSIS_SOURCE_ORDER)
        click.echo("Recalculating is_analysis_source for all tracks...")
        db.execute(text("UPDATE media_files SET is_analysis_source = false"))
        updated = db.execute(text(f"""
            WITH ranked AS (
                SELECT mf.id,
                       ROW_NUMBER() OVER (PARTITION BY mf.track_id
                                          ORDER BY {ANALYSIS_SOURCE_ORDER}) as rn
                FROM media_files mf
                JOIN album_variants av ON av.id = mf.album_variant_id
            )
            UPDATE media_files SET is_analysis_source = true
            WHERE id IN (SELECT id FROM ranked WHERE rn = 1)
        """)).rowcount

        db.commit()

        # Verify
        new_count = db.execute(text(
            "SELECT COUNT(DISTINCT track_id) FROM media_files WHERE is_analysis_source = true"
        )).scalar()

        # Breakdown
        rows = db.execute(text("""
            SELECT file_format, is_lossless, COUNT(*) as cnt
            FROM media_files WHERE is_analysis_source = true
            GROUP BY file_format, is_lossless
            ORDER BY cnt DESC
        """)).fetchall()

        click.echo(f"\nUpdated {updated} files.")
        click.echo(f"Tracks with analysis source: {new_count} / {total_tracks}")
        click.echo("\nBreakdown:")
        for row in rows:
            click.echo(f"  {row.file_format} (lossless={row.is_lossless}): {row.cnt}")


@cli.command()
@click.option("--tracks", "-n", type=int, default=5,
              help="Sample size (random owned tracks, 2-8 min long)")
def bench(tracks):
    """Measure the full per-track analysis pipeline on THIS machine.

    Times decode + CLAP segments + librosa features (the sonic pass) +
    AST/PaSST instruments (the instrument pass) on a random sample and
    prints tracks/hour plus a whole-library ETA —
    the honest number behind the "analyze locally vs import via P2P"
    decision (docs/design/HARDWARE-TIERS.md)."""
    import hardware_profile
    hardware_profile.cap_torch_threads()   # the paces are kept per the profile's threads
    hardware_profile.into_the_share()      # and in the background's share, where they are kept
    import time as _time

    from sqlalchemy import text as sql_text

    from config import settings
    from hardware_profile import resolve as hw_resolve

    profile = hw_resolve()
    click.echo(f"Profile: {profile.name} ({profile.device}, "
               f"{profile.accel_memory_gb:.1f} GB accel, {profile.cores} cores)")

    with get_db_context() as db:
        rows = db.execute(sql_text("""
            SELECT mf.file_path, mf.duration_seconds,
                   mf.cue_start_seconds, mf.cue_end_seconds
            FROM media_files mf
            JOIN album_variants av ON av.id = mf.album_variant_id
            WHERE mf.is_analysis_source = true AND av.absent_since IS NULL
              AND mf.duration_seconds BETWEEN 120 AND 480
            ORDER BY random()
            LIMIT :n
        """), {"n": tracks}).fetchall()
        library_total = db.execute(sql_text(
            "SELECT count(*) FROM media_files WHERE is_analysis_source = true"
        )).scalar()
    if not rows:
        click.echo("No owned tracks to sample — scan the library first.")
        return

    click.echo("Loading models (first run may download/cold-load)...")
    from audio_analysis import AudioAnalyzer, load_full_track_48k
    from embeddings import AudioEmbeddingGenerator
    embedder = AudioEmbeddingGenerator()
    embedder.load_model()
    analyzer = AudioAnalyzer()
    analyzer.load_model()

    audio_seconds = 0.0
    wall_seconds = 0.0
    for row in rows:
        local_path = settings.translate_to_local_path(row.file_path)
        t0 = _time.monotonic()
        try:
            audio = load_full_track_48k(local_path, row.cue_start_seconds,
                                        row.cue_end_seconds)
            embedder._compute_segments(audio)
            analyzer.features_from_array(audio, sr=48000)
            analyzer.ensemble.tag_full_track(audio)
        except Exception as e:
            click.echo(f"  SKIP {local_path[-60:]}: {e}")
            continue
        dt = _time.monotonic() - t0
        wall_seconds += dt
        audio_seconds += float(row.duration_seconds)
        rt = float(row.duration_seconds) / dt
        click.echo(f"  {dt:6.1f}s for {row.duration_seconds:.0f}s of audio "
                   f"({rt:.1f}x realtime)  {row.file_path[-60:]}")

    if not wall_seconds:
        click.echo("Every sample failed — check ffmpeg and the music mount.")
        return

    realtime_factor = audio_seconds / wall_seconds
    avg_track = audio_seconds / max(1, len(rows))
    tracks_per_hour = 3600.0 / (wall_seconds / max(1, len(rows)))
    eta_hours = library_total / tracks_per_hour if tracks_per_hour else 0
    click.echo(f"\nThroughput: {realtime_factor:.1f}x realtime "
               f"≈ {tracks_per_hour:.0f} tracks/hour (avg {avg_track:.0f}s track)")
    click.echo(f"Library ETA: {library_total} tracks ≈ {eta_hours:.1f} h "
               f"({eta_hours/24:.1f} days) of continuous analysis")
    if realtime_factor < 1.0:
        click.echo("NOTE: slower than realtime — streams heard wait in the "
                   "spool for their analysis, and a full spool (2 GiB) leaves "
                   "the next ones unanalysed; P2P import is the right "
                   "analysis source for this machine.")


if __name__ == "__main__":
    logging.config.dictConfig(LOGGING_CONFIG)
    cli()
