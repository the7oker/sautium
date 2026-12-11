"""What a DSP setting costs on an HQPlayer's host (backend/playback/hqp_load.py)
and the schema behind it (migrations 033 to 043).

The sampler's gate is pure. The rollup, the coverage the benchmark skips by,
the headroom classes and the retention run on a real PostgreSQL — a
throwaway database built from the migrations, the pool pointed at it. The
migrations are checked twice over: they re-apply on the schema 001 builds,
and on a database that lacks what they add they build exactly what 001
declares. Skipped where there is no cluster.
"""

import os
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

psycopg2 = pytest.importorskip("psycopg2")

from hqplayer_client import PlaybackState, TrackStatus  # noqa: E402
from playback import hqp_load  # noqa: E402

PG = dict(host=os.environ.get("SAUTIUM_TEST_PGHOST", "postgres"),
          port=int(os.environ.get("SAUTIUM_TEST_PGPORT", "5432")),
          user=os.environ.get("SAUTIUM_TEST_PGUSER", "musicai"),
          password=os.environ.get("SAUTIUM_TEST_PGPASSWORD", "supervisor"))
DBNAME = "sautium_hqp_load_test"
MIGRATIONS = [Path(__file__).resolve().parent.parent / "desktop" / "migrations" / name
              for name in ("033_hqp_dsp_load.sql", "034_hqp_benchmark_points.sql",
                           "035_hqp_point_unstarted.sql", "036_hqp_run_left.sql",
                           "037_hqp_run_restored.sql", "038_hqp_run_dsd_source.sql",
                           "039_hqp_run_measured_unchecked.sql",
                           "040_hqp_run_measured_refused.sql",
                           "041_hqp_run_return_point.sql",
                           "042_hqp_run_point_onset.sql",
                           "043_hqp_run_point_onset_backfill.sql", "071_hqp_bench_63.sql",
                           "077_hqp_build_end.sql", "096_ab_replays.sql",
                           "105_ab_slow_starts.sql")]


def _status(**kw) -> TrackStatus:
    base = dict(state=PlaybackState.PLAYING, track_index=1, track_id="", position=30.0,
                length=300.0, volume=-3.0, process_speed=2.5, active_mode="SDM (DSD)",
                active_filter="poly-sinc-gauss-xla", active_shaper="ASDM7ECv3",
                active_rate=11289600, src_rate=44100, src_bits=16, src_channels=2,
                src_sdm=False, input_fill=-1.0, output_fill=0.99)
    base.update(kw)
    return TrackStatus(**base)


# -- the sampler's gate (pure) ------------------------------------------------------

def test_sampler_waits_out_the_initialisation_then_samples_a_minute_apart():
    s = hqp_load.Sampler()
    st = _status()
    # the setting first seen now: HQPlayer's average still holds its start
    assert not s.due(st, ours=True, engine="6.2.3", now=100.0)
    assert not s.due(st, ours=True, engine="6.2.3", now=114.0)
    assert s.due(st, ours=True, engine="6.2.3", now=115.0)
    s.taken(115.0)
    assert not s.due(st, ours=True, engine="6.2.3", now=150.0)
    assert s.due(st, ours=True, engine="6.2.3", now=175.0)
    s.taken(175.0)
    # another modulator: a new key, and 15 s of steady state again — then at once
    other = _status(active_shaper="ASDM7EC-super")
    assert not s.due(other, ours=True, engine="6.2.3", now=180.0)
    assert s.due(other, ours=True, engine="6.2.3", now=195.0)


def test_sampler_wants_our_slot_playing_well_into_the_track():
    s = hqp_load.Sampler()
    assert not s.due(_status(), ours=False, engine="6.2.3", now=0.0)                 # another controller
    assert not s.due(_status(state=PlaybackState.PAUSED), ours=True, engine="6.2.3", now=1.0)
    s2 = hqp_load.Sampler()
    s2.due(_status(position=2.0), ours=True, engine="6.2.3", now=0.0)
    assert not s2.due(_status(position=12.0), ours=True, engine="6.2.3", now=20.0)  # 12 s into the track
    assert s2.due(_status(position=16.0), ours=True, engine="6.2.3", now=24.0)
    # a pause restarts the steady clock
    s2.due(_status(state=PlaybackState.PAUSED), ours=True, engine="6.2.3", now=25.0)
    assert not s2.due(_status(position=40.0), ours=True, engine="6.2.3", now=26.0)


def test_sampler_needs_the_speed_and_the_source():
    s = hqp_load.Sampler()
    for st in (_status(process_speed=None), _status(process_speed=0.0),
               _status(src_rate=None, src_channels=None), _status(active_filter="")):
        s.due(st, ours=True, engine="6.2.3", now=0.0)
        assert not s.due(st, ours=True, engine="6.2.3", now=30.0)


def test_sampler_waits_out_a_matrix_or_convolution_change():
    s = hqp_load.Sampler()
    st = _status()
    state = {"matrix_profile": "", "convolution": False}
    s.due(st, ours=True, engine="6.2.3", now=0.0)
    assert s.due(st, ours=True, engine="6.2.3", now=20.0)
    assert s.steady(state, 20.0)
    s.taken(20.0)
    # a minute on, the matrix profile is another one: the setting changed
    # under the same <Status/> — the sample waits out its start like any change
    assert s.due(st, ours=True, engine="6.2.3", now=80.0)
    assert not s.steady({**state, "matrix_profile": "Room"}, 80.0)
    assert not s.due(st, ours=True, engine="6.2.3", now=90.0)
    assert s.due(st, ours=True, engine="6.2.3", now=95.0)
    assert s.steady({**state, "matrix_profile": "Room"}, 95.0)


def test_sampler_waits_while_the_meter_is_open_and_after_it_closes():
    s = hqp_load.Sampler()
    st = _status()
    s.due(st, ours=True, engine="6.2.3", now=0.0)
    # our meter stream is open: HQPlayer computes meters, no sample describes the setting alone
    assert not s.due(st, ours=True, engine="6.2.3", now=20.0, metering=True)
    assert not s.due(st, ours=True, engine="6.2.3", now=80.0, metering=True)
    # closed: its work is still in HQPlayer's running average — waited out like a change
    assert not s.due(st, ours=True, engine="6.2.3", now=81.0)
    assert not s.due(st, ours=True, engine="6.2.3", now=95.0)
    assert s.due(st, ours=True, engine="6.2.3", now=96.0)


def test_sampler_skips_a_dsd_source_on_5_17_0():
    dsd = _status(src_rate=2822400, src_bits=1, src_sdm=True)
    s = hqp_load.Sampler()
    s.due(dsd, ours=True, engine="5.17.0", now=0.0)
    assert not s.due(dsd, ours=True, engine="5.17.0", now=30.0)
    s = hqp_load.Sampler()
    s.due(dsd, ours=True, engine="5.18.0", now=0.0)
    assert s.due(dsd, ours=True, engine="5.18.0", now=30.0)


def test_an_engine_longer_than_any_build_reads_as_none():
    # HQPlayer's own string: int() would raise on a digit run past 4300
    # digits, in every status tick that plays a DSD slot of ours
    assert hqp_load.build("5.17.0".ljust(hqp_load.MAX_ENGINE_LEN)) == (5, 17, 0)
    assert hqp_load.build("5.17.0".ljust(hqp_load.MAX_ENGINE_LEN + 1)) == ()
    long = "5.17." + "0" * 5000
    dsd = _status(src_rate=2822400, src_bits=1, src_sdm=True)
    s = hqp_load.Sampler()
    s.due(dsd, ours=True, engine=long, now=0.0)
    assert s.due(dsd, ours=True, engine=long, now=30.0)


# -- the database -----------------------------------------------------------------

def _make_db(name):
    try:
        admin = psycopg2.connect(dbname="postgres", **PG)
    except psycopg2.OperationalError as e:
        pytest.skip(f"no PostgreSQL for the DSP load test: {e}")
    admin.autocommit = True
    from desktop import db_init, node_backup as nb
    nb._drop_database(admin, name)
    with admin.cursor() as cur:
        cur.execute(f"CREATE DATABASE {name}")
    conn = psycopg2.connect(dbname=name, **PG)
    db_init.apply_migrations(conn)
    conn.commit()
    conn.close()
    return admin, nb


@pytest.fixture(scope="module")
def dsn():
    admin, nb = _make_db(DBNAME)
    yield f"postgresql://{PG['user']}:{PG['password']}@{PG['host']}:{PG['port']}/{DBNAME}"
    nb._drop_database(admin, DBNAME)
    admin.close()


class _Db:
    """The test's own connection and the endpoint every sample belongs to."""

    def __init__(self, conn, endpoint_id):
        self.conn, self.endpoint_id = conn, endpoint_id

    def cursor(self):
        return self.conn.cursor()


@pytest.fixture
def db(dsn, monkeypatch):
    import db_pool
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=dsn, options="-c timezone=UTC")
    monkeypatch.setattr(db_pool, "_pool", pool)
    monkeypatch.setattr(hqp_load, "_pruned_at", None)
    conn = psycopg2.connect(dsn, options="-c timezone=UTC")
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("TRUNCATE hqp_endpoints CASCADE")
        cur.execute("""INSERT INTO hqp_endpoints (name, host, port, product, hqp_engine, cuda)
                       VALUES ('STUDIO-PC', '127.0.0.1', 4321, 'Signalyst HQPlayer Desktop', '6.2.3', 'full')
                       RETURNING id""")
        endpoint_id = cur.fetchone()[0]
    yield _Db(conn, endpoint_id)
    conn.close()
    pool.closeall()


def _q(conn, sql, *params):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def _sample(conn, speed, **kw) -> hqp_load.Sample:
    base = dict(endpoint_id=conn.endpoint_id, source="listen", mode="SDM (DSD)", rate_out=11289600,
                filter="poly-sinc-gauss-xla", shaper="ASDM7ECv3", matrix_profile=None,
                convolution=False, adaptive=True, src_rate=44100, src_bits=16, src_channels=2,
                src_sdm=False, process_speed=speed)
    base.update(kw)
    return hqp_load.Sample(**base)


def _ctx(conn, **kw):
    base = {"endpoint_id": conn.endpoint_id, "engine": "6.2.3", "cuda": "full",
            "mode": "SDM (DSD)", "matrix_profile": None, "convolution": False}
    base.update(kw)
    return base


def _schema(conn):
    """What 033 to 043, 071, 077, 096 and 105 touch, as the catalogue describes it."""
    tables = ("hqp_endpoints", "hqp_benchmark_runs", "hqp_dsp_samples", "hqp_dsp_speed",
              "hqp_benchmark_points", "hqp_ab_slow_starts")
    return (
        _q(conn, """SELECT table_name, column_name, data_type, udt_name, is_nullable, column_default
                      FROM information_schema.columns WHERE table_name = ANY(%s)
                     ORDER BY table_name, column_name""", list(tables)),
        _q(conn, """SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid)
                      FROM pg_constraint WHERE conrelid::regclass::text = ANY(%s)
                     ORDER BY 1, 2""", list(tables)),
        _q(conn, "SELECT tablename, indexname, indexdef FROM pg_indexes WHERE tablename = ANY(%s) ORDER BY 2",
           list(tables)),
        _q(conn, """SELECT t.typname, e.enumlabel FROM pg_type t JOIN pg_enum e ON e.enumtypid = t.oid
                     WHERE t.typname IN ('hqp_cuda', 'hqp_sample_source', 'hqp_bench_outcome',
                                         'hqp_point_result', 'hqp_build_end')
                     ORDER BY 1, e.enumsortorder"""),
    )


def test_033_to_043_071_077_096_and_105_re_apply_and_build_what_001_declares():
    name = "sautium_hqp_load_mig_test"
    admin, nb = _make_db(name)
    try:
        conn = psycopg2.connect(dbname=name, **PG)
        conn.autocommit = True
        declared = _schema(conn)
        with conn.cursor() as cur:
            for m in MIGRATIONS:
                cur.execute(m.read_text())         # a no-op on 001's schema
        assert _schema(conn) == declared
        with conn.cursor() as cur:                 # a node that ran neither
            cur.execute("""DROP TABLE hqp_ab_slow_starts, hqp_benchmark_points, hqp_dsp_speed,
                                      hqp_dsp_samples, hqp_benchmark_runs;
                           ALTER TABLE hqp_endpoints DROP COLUMN hqp_version, DROP COLUMN hqp_engine,
                             DROP COLUMN hqp_platform, DROP COLUMN cuda, DROP COLUMN host_cpu,
                             DROP COLUMN host_cores, DROP COLUMN host_gpu, DROP COLUMN host_ram_gb;
                           DROP TYPE hqp_cuda, hqp_sample_source, hqp_bench_outcome,
                                     hqp_point_result;""")
            for m in MIGRATIONS:
                cur.execute(m.read_text())
        assert _schema(conn) == declared
        with conn.cursor() as cur:                 # a node that ran 033 before 034 existed
            cur.execute("""DROP TABLE hqp_benchmark_points;
                           ALTER TABLE hqp_benchmark_runs DROP COLUMN cuda, DROP COLUMN matrix_profile,
                             DROP COLUMN convolution, DROP COLUMN own_mode, DROP COLUMN own_rate,
                             DROP COLUMN own_filter, DROP COLUMN own_filter1x, DROP COLUMN own_shaper,
                             DROP COLUMN last_rate, DROP COLUMN last_filter, DROP COLUMN last_filter1x,
                             DROP COLUMN last_shaper;
                           DROP TYPE hqp_point_result;""")
            for m in MIGRATIONS[1:]:               # 034 as it shipped, then 035 to 043 and 071
                cur.execute(m.read_text())
        assert _schema(conn) == declared
        with conn.cursor() as cur:                 # a node that ran 035 before 036 existed
            cur.execute("ALTER TABLE hqp_benchmark_runs DROP COLUMN left_at")
            cur.execute(MIGRATIONS[3].read_text())
        assert _schema(conn) == declared
        with conn.cursor() as cur:                 # a node that ran 036 before 037 existed
            cur.execute("""ALTER TABLE hqp_benchmark_runs DROP COLUMN lost_at,
                             DROP COLUMN restored_at, DROP COLUMN volume_left""")
            cur.execute(MIGRATIONS[4].read_text())
        assert _schema(conn) == declared
        with conn.cursor() as cur:                 # a node that ran 037 before 038 existed
            cur.execute("ALTER TABLE hqp_benchmark_runs DROP COLUMN dsd_uri")
            cur.execute(MIGRATIONS[5].read_text())
        assert _schema(conn) == declared
        with conn.cursor() as cur:                 # a node that ran 038 before 039 existed
            cur.execute("ALTER TABLE hqp_benchmark_runs DROP COLUMN measured_unchecked_at")
            cur.execute(MIGRATIONS[6].read_text())
        assert _schema(conn) == declared
        with conn.cursor() as cur:                 # a node that ran 039 before 040 existed
            cur.execute("ALTER TABLE hqp_benchmark_runs DROP COLUMN measured_refused_at")
            cur.execute(MIGRATIONS[7].read_text())
        assert _schema(conn) == declared
        with conn.cursor() as cur:                 # a node that ran 040 before 041 existed
            cur.execute("""ALTER TABLE hqp_benchmark_runs DROP COLUMN measured_from_mode,
                             DROP COLUMN measured_from_mode_name, DROP COLUMN measured_from_rate,
                             DROP COLUMN measured_from_filter, DROP COLUMN measured_from_filter1x,
                             DROP COLUMN measured_from_shaper""")
            cur.execute(MIGRATIONS[8].read_text())
        assert _schema(conn) == declared
        with conn.cursor() as cur:                 # a node that ran 041 before 042 existed
            cur.execute("ALTER TABLE hqp_benchmark_runs DROP COLUMN measured_from_at")
            cur.execute(MIGRATIONS[9].read_text())
        assert _schema(conn) == declared
        with conn.cursor() as cur:                 # a node that ran 071 before 077 existed
            cur.execute("""DROP TABLE hqp_ab_slow_starts;
                           ALTER TABLE hqp_benchmark_points DROP COLUMN build_end, DROP COLUMN build_s;
                           DROP TYPE hqp_build_end""")
            cur.execute(MIGRATIONS[-3].read_text())
            cur.execute(MIGRATIONS[-1].read_text())    # 105's table is of that type
        assert _schema(conn) == declared
        with conn.cursor() as cur:                 # a node that ran 077 before 096 existed
            cur.execute("""ALTER TABLE hqp_dsp_samples DROP CONSTRAINT chk_hqp_dsp_samples_benchmark;
                           ALTER TABLE hqp_dsp_samples ADD CONSTRAINT chk_hqp_dsp_samples_benchmark
                             CHECK (source = 'benchmark' OR (run_id IS NULL AND dropout IS NULL))""")
            cur.execute(MIGRATIONS[-2].read_text())
        assert _schema(conn) == declared
        conn.close()
    finally:
        nb._drop_database(admin, name)
        admin.close()


def test_a_comparisons_slow_start_is_read_beside_the_points_at_its_own_key(db):
    """AB-5b (the live sitting of 2026-12-11): a start a comparison's speed
    play waited out past the build limit is kept outside any run — a
    comparison has none — and headroom's `refused` reads it as a point's
    slow_start, at its own key alone, the newest answer there deciding."""
    ctx = _ctx(db)
    key = dict(mode="SDM (DSD)", matrix_profile=None, convolution=False, rate_out=11289600,
               shaper="ASDM7ECv3", src_rate=44100, src_channels=2)

    def refused(**kw):
        ask = dict(rate_out=11289600, filter="poly-sinc-gauss-xla", shaper="ASDM7ECv3", src_rate=44100,
                   src_channels=2)
        ask.update(kw)
        return hqp_load.headroom(ctx, **ask)["refused"]
    mark = hqp_load.slow_start(db.endpoint_id, filter="poly-sinc-long-mp", **key)
    assert refused() == {"filters": {"poly-sinc-long-mp": "slow_start"}, "shapers": {}}
    hqp_load.slow_start_ended(mark, "answered", 153.04)
    assert _q(db, "SELECT build_end::text, build_s FROM hqp_ab_slow_starts") == [("answered", 153.0)]
    assert refused()["filters"] == {"poly-sinc-long-mp": "slow_start"}
    # another shaper, output rate, source, matrix, offload, mode or build: another key, never asked there
    assert refused(shaper="DSD7") == refused(rate_out=5644800) == refused(src_rate=96000) \
        == refused(src_channels=6) == {"filters": {}, "shapers": {}}
    for other in (dict(convolution=True), dict(matrix_profile="room"), dict(cuda=None), dict(mode="PCM"),
                  dict(engine="6.2.4")):
        assert hqp_load.headroom(_ctx(db, **other), rate_out=11289600, filter="poly-sinc-gauss-xla",
                                 shaper="ASDM7ECv3", src_rate=44100, src_channels=2)["refused"]["filters"] == {}, other
    # the shaper picker of the filter it is of reads it at the shaper it was at
    assert refused(filter="poly-sinc-long-mp", shaper="DSD7") == {"filters": {}, "shapers": {"ASDM7ECv3": "slow_start"}}
    # HQPlayer went away or was restarted in that build: too heavy here, as a point's
    ended = hqp_load.slow_start(db.endpoint_id, filter="sinc-L", **key)
    hqp_load.slow_start_ended(ended, "ended", 71.0)
    assert refused()["filters"] == {"poly-sinc-long-mp": "slow_start", "sinc-L": "too_heavy"}
    # of the start, so a speed read at a listen since does not take it back …
    hqp_load.write(_sample(db, 2.4, filter="poly-sinc-long-mp"))
    hr = hqp_load.headroom(ctx, rate_out=11289600, filter="poly-sinc-gauss-xla", shaper="ASDM7ECv3",
                           src_rate=44100, src_channels=2)
    assert "poly-sinc-long-mp" in hr["filters"]
    assert hr["refused"]["filters"] == {"poly-sinc-long-mp": "slow_start", "sinc-L": "too_heavy"}
    # … where it does a refusal's or a start that never came
    _asked(db, _run_row(db), "unstarted", filter="poly-sinc-xtr")
    assert "poly-sinc-xtr" in refused()["filters"]
    hqp_load.write(_sample(db, 2.4, filter="poly-sinc-xtr"))
    assert "poly-sinc-xtr" not in refused()["filters"]
    # a rung a neighbour answered for since says nothing of a build: the start's answer stands
    _implied(db, _run_row(db), 11289600, True, by=5644800, filter="sinc-L")
    assert refused()["filters"]["sinc-L"] == "too_heavy"
    # a twin's key, or an earlier build's, that met it keeps the filter out of what a sitting plays on its own
    twin = hqp_load.priors(ctx, rate_out=12288000, shaper="ASDM7ECv3", src_rate=48000, src_channels=2)
    assert (twin["sinc-L"]["heavy"], twin["poly-sinc-long-mp"]["heavy"]) == ("too_heavy", "slow_start")
    # the newest answer at the key decides: a benchmark that measured it since
    run = _run_row(db)
    _asked(db, run, "measured", filter="poly-sinc-long-mp", at="now() + interval '1 second'")
    assert refused()["filters"] == {"sinc-L": "too_heavy"}
    # an endpoint whose build was never read has no key to keep it at
    with db.cursor() as cur:
        cur.execute("UPDATE hqp_endpoints SET hqp_engine = NULL WHERE id = %s", (db.endpoint_id,))
    assert hqp_load.slow_start(db.endpoint_id, filter="x", **key) is None


def test_043_dates_a_return_point_kept_before_its_onset(db):
    """A node whose checks kept return points before 042 (their onset
    unwritten): 043 dates each from the run's mark, else — a run still owed
    — its start; the notice that HQPlayer stayed in the measured mode orders
    by that onset, and an undated one broke every notices read. A point
    dated already, and a row with no point, stay as they are; a second run
    changes nothing."""
    import datetime
    utc = datetime.timezone.utc
    start = datetime.datetime(2026, 10, 15, 9, 0, tzinfo=utc)
    mark = datetime.datetime(2026, 10, 15, 10, 0, tzinfo=utc)
    end = datetime.datetime(2026, 10, 15, 10, 5, tzinfo=utc)
    dated = datetime.datetime(2026, 10, 15, 11, 0, tzinfo=utc)

    def run(*, finished: bool, point: bool, onset=None) -> int:
        with db.cursor() as cur:
            cur.execute("""INSERT INTO hqp_benchmark_runs
                               (hqp_endpoint_id, hqp_engine, mode, points_planned, pre_mode,
                                pre_rate, pre_filter, pre_filter1x, pre_shaper, pre_volume,
                                started_at, finished_at, outcome, measured_unchecked_at,
                                measured_from_mode, measured_from_at)
                           VALUES (%s, '6.2.3', 'PCM', 8, 2, 2, 0, 0, 0, -3.0, %s, %s, %s, %s,
                                   %s, %s) RETURNING id""",
                        (db.endpoint_id, start, end if finished else None,
                         "interrupted" if finished else None, mark if finished else None,
                         2 if point else None, onset))
            return cur.fetchone()[0]
    marked, owed = run(finished=True, point=True), run(finished=False, point=True)
    kept, none = run(finished=True, point=True, onset=dated), run(finished=True, point=False)
    with db.cursor() as cur:
        for _ in range(2):
            cur.execute(MIGRATIONS[10].read_text())         # 043
    assert _q(db.conn, "SELECT id, measured_from_at FROM hqp_benchmark_runs ORDER BY id") == [
        (marked, mark), (owed, start), (kept, dated), (none, None)]


def test_rollup_p10_and_median_since_the_newest_benchmark_point(db):
    for v in (2.0, 2.2, 2.4, 2.6, 2.8):
        assert hqp_load.write(_sample(db, v))
    n, p10, med, bench = _q(db, "SELECT n, speed_p10, speed_median, bench_at FROM hqp_dsp_speed")[0]
    assert (n, round(p10, 3), round(med, 3), bench) == (5, 2.08, 2.4, None)
    # a benchmark point supersedes what came before it ...
    hqp_load.write(_sample(db, 1.5, source="benchmark", settled=False, init_s=3.2, settle_s=None,
                           dropout=False))
    n, p10, bench_settled, init = _q(db, "SELECT n, speed_p10, bench_settled, bench_init_s FROM hqp_dsp_speed")[0]
    assert (n, round(p10, 3), bench_settled, round(init, 1)) == (1, 1.5, False, 3.2)
    # ... and listens after it refine it
    hqp_load.write(_sample(db, 1.6))
    hqp_load.write(_sample(db, 1.7))
    n, p10, med = _q(db, "SELECT n, speed_p10, speed_median FROM hqp_dsp_speed")[0]
    assert (n, round(p10, 3), round(med, 3)) == (3, 1.52, 1.6)
    # every sample took the endpoint's build and CUDA offload
    assert _q(db, "SELECT DISTINCT hqp_engine, cuda::text FROM hqp_dsp_samples") == [("6.2.3", "full")]


def test_a_sample_waits_for_the_endpoints_build(db):
    with db.cursor() as cur:
        cur.execute("UPDATE hqp_endpoints SET hqp_engine = NULL")
    assert not hqp_load.write(_sample(db, 2.0))
    assert _q(db, "SELECT count(*) FROM hqp_dsp_samples") == [(0,)]


def test_covered_by_a_benchmark_point_or_three_listens_of_this_context(db):
    hqp_load.write(_sample(db, 2.0, shaper="A", source="benchmark", dropout=False, settled=True))
    for _ in range(2):
        hqp_load.write(_sample(db, 2.0, shaper="B"))
    for _ in range(3):
        hqp_load.write(_sample(db, 2.0, shaper="C"))
    for _ in range(3):
        hqp_load.write(_sample(db, 2.0, shaper="D", convolution=True))
    covered = hqp_load.covered(_ctx(db))
    assert {k[2] for k in covered} == {"A", "C"}
    assert {k[2] for k in hqp_load.covered(_ctx(db, convolution=True))} == {"D"}
    assert hqp_load.covered(_ctx(db, engine="6.2.4")) == set()
    assert hqp_load.covered(_ctx(db, cuda="off")) == set()
    # a key not seen within the retention is measured again
    with db.cursor() as cur:
        cur.execute("UPDATE hqp_dsp_speed SET last_seen = now() - interval '100 days' WHERE shaper = 'A'")
    assert {k[2] for k in hqp_load.covered(_ctx(db))} == {"C"}


def _run_row(conn, **kw):
    row = dict(hqp_endpoint_id=conn.endpoint_id, hqp_engine="6.2.3", mode="SDM (DSD)", points_planned=10,
               pre_mode=2, pre_rate=3, pre_filter=53, pre_filter1x=49, pre_shaper=21, pre_volume=-3.0,
               cuda="full", convolution=False)
    row.update(kw)
    with conn.cursor() as cur:
        cur.execute(f"INSERT INTO hqp_benchmark_runs ({', '.join(row)}) "
                    f"VALUES ({', '.join(['%s'] * len(row))}) RETURNING id", list(row.values()))
        return cur.fetchone()[0]


def _asked(conn, run_id, result, rate=11289600, filter="poly-sinc-gauss-xla", shaper="ASDM7ECv3",
           at="now()"):
    with conn.cursor() as cur:
        cur.execute(f"""INSERT INTO hqp_benchmark_points (run_id, rate_hz, filter, shaper, src_rate,
                          src_channels, result, at)
                        VALUES (%s, %s, %s, %s, 44100, 2, %s, {at})""",
                    (run_id, rate, filter, shaper, result))


def test_covered_by_what_a_run_asked_and_heard_back(db):
    run = _run_row(db)
    _asked(db, run, "refused", rate=5644800, shaper="ASDM7EC-light 512+fs")    # never a sample
    _asked(db, run, "measured", rate=0, shaper="A")                            # an asked auto rate
    _asked(db, run, "failed", shaper="B")                                      # did not run: again
    _asked(db, run, "unsettled", shaper="C", at="now() - interval '100 days'")  # past the retention
    _asked(db, run, "refused", rate=22579200, shaper="D", at="now() - interval '1 day'")
    _asked(db, run, "unstarted", rate=22579200, shaper="D")    # the host did not build it in time
    covered = hqp_load.covered(_ctx(db))
    assert covered == {(5644800, "poly-sinc-gauss-xla", "ASDM7EC-light 512+fs", 44100, 2),
                       (0, "poly-sinc-gauss-xla", "A", 44100, 2),
                       (22579200, "poly-sinc-gauss-xla", "D", 44100, 2)}
    # in another context the run asked nothing
    assert hqp_load.covered(_ctx(db, cuda="off")) == set()
    assert hqp_load.covered(_ctx(db, mode="PCM")) == set()
    assert hqp_load.covered(_ctx(db, engine="6.2.4")) == set()
    # the results sheet shows each key's newest answer without a speed, until
    # a sample of the key exists
    asked = [(r["rate_out"], r["shaper"], r["class"]) for r in hqp_load.results(_ctx(db))
             if r["speed"] is None]
    assert asked == [(5644800, "ASDM7EC-light 512+fs", "refused"), (22579200, "D", "unstarted")]
    hqp_load.write(_sample(db, 1.4, rate_out=5644800, shaper="ASDM7EC-light 512+fs"))
    assert [r for r in hqp_load.results(_ctx(db)) if r["class"] == "refused"] == []


def test_keeps_up_by_the_hosts_boundary_never_a_dropout_or_a_point_that_never_started(db):
    def bench_point(speed, shaper, dropout=False):
        hqp_load.write(_sample(db, speed, shaper=shaper, source="benchmark", settled=True,
                               init_s=1.0, settle_s=5.0, dropout=dropout))
    bench_point(1.6, "A")                       # ok: at 1.25× or above
    bench_point(1.1, "B")                       # tight
    bench_point(0.8, "C", dropout=True)         # dropped out (the boundary stays at 1×)
    _asked(db, _run_row(db), "unstarted", shaper="D")
    for v in (2.0, 2.1):                        # two listens: not known yet
        hqp_load.write(_sample(db, v, shaper="E"))
    # a DSD source plays HQPlayer's integrator whatever filter was asked: the
    # point is known by its ask as well as by what played
    sid = hqp_load.write(_sample(db, 0.5, filter="FIR2/XFi", src_rate=5644800, src_sdm=True,
                                 source="benchmark", settled=False, init_s=9.0, settle_s=None,
                                 dropout=True))
    with db.cursor() as cur:
        cur.execute("""INSERT INTO hqp_benchmark_points (run_id, rate_hz, filter, shaper, src_rate,
                         src_channels, result, sample_id)
                       VALUES (%s, 11289600, 'poly-sinc-gauss-hires-mp', 'ASDM7ECv3', 5644800, 2,
                               'dropout', %s)""", (_run_row(db), sid))
    known = hqp_load.keeps_up(_ctx(db))
    assert known == {**{(11289600, "poly-sinc-gauss-xla", sh, 44100, 2): ok
                        for sh, ok in (("A", True), ("B", False), ("C", False), ("D", False))},
                     (11289600, "poly-sinc-gauss-hires-mp", "ASDM7ECv3", 5644800, 2): False,
                     (11289600, "FIR2/XFi", "ASDM7ECv3", 5644800, 2): False}
    assert hqp_load.keeps_up(_ctx(db, engine="6.2.4")) == {}


def _dropped(conn, speed, **kw):
    """A benchmark point that dropped out — however its run ended."""
    return hqp_load.write(_sample(conn, speed, source="benchmark", dropout=True, settled=False, **kw))


def test_the_boundary_is_the_speed_the_point_dropped_out_at_not_the_listens_after(db):
    # the rollup's p10 takes in every listen after the benchmark point: twenty
    # at 2× would have read as a dropout at ~2× and reclassed the whole host
    _dropped(db, 1.3, shaper="A")
    for _ in range(20):
        hqp_load.write(_sample(db, 2.0, shaper="A"))
    th = hqp_load.thresholds(_ctx(db))
    assert th["dropout_speed"] == pytest.approx(1.3) and th["no"] == 1.35


def test_the_boundary_comes_from_points_that_dropped_out_on_this_build_and_mode(db):
    _dropped(db, 1.6, shaper="P", mode="PCM")
    with db.cursor() as cur:                       # another build's
        cur.execute("UPDATE hqp_endpoints SET hqp_engine = '6.1.0'")
    _dropped(db, 1.4, shaper="Q")
    with db.cursor() as cur:
        cur.execute("UPDATE hqp_endpoints SET hqp_engine = '6.2.3'")
    assert hqp_load.thresholds(_ctx(db)) == {"ok": 1.25, "no": 1.0, "dropout_speed": None}
    # a run a trial-mode Embedded cut short still says where this host gives up
    _dropped(db, 1.12, shaper="A")
    assert hqp_load.thresholds(_ctx(db)) == {"ok": 1.44, "no": 1.15, "dropout_speed": pytest.approx(1.12)}
    assert hqp_load.thresholds(_ctx(db, mode="PCM"))["no"] == 1.65
    # a key measured again without dropping out no longer counts ...
    _dropped(db, 1.3, shaper="B")
    assert hqp_load.thresholds(_ctx(db))["no"] == 1.35
    hqp_load.write(_sample(db, 2.4, shaper="B", source="benchmark", dropout=False, settled=True))
    assert hqp_load.thresholds(_ctx(db))["no"] == 1.15
    # ... and neither does one past the retention
    with db.cursor() as cur:
        cur.execute("UPDATE hqp_dsp_speed SET bench_at = now() - interval '100 days' WHERE shaper = 'A'")
    assert hqp_load.thresholds(_ctx(db))["dropout_speed"] is None


def test_headroom_classes_by_axis_and_the_hosts_own_boundary(db):
    cur_f, cur_s, cur_r = "poly-sinc-gauss-xla", "ASDM7ECv3", 11289600
    rows = [  # (filter, shaper, rate, speed)
        ("sinc-L", cur_s, cur_r, 0.8), ("poly-sinc-ext2", cur_s, cur_r, 1.1), (cur_f, cur_s, cur_r, 2.5),
        (cur_f, "ASDM7EC-super", cur_r, 1.2), (cur_f, cur_s, 22579200, 1.2),
        ("sinc-L", "ASDM7EC-super", 22579200, 0.3),        # varies two axes: on no picker
    ]
    for f, s, r, v in rows:
        hqp_load.write(_sample(db, v, filter=f, shaper=s, rate_out=r))
    hr = hqp_load.headroom(_ctx(db), rate_out=cur_r, filter=cur_f, shaper=cur_s,
                           src_rate=44100, src_channels=2)
    assert {k: e["class"] for k, e in hr["filters"].items()} == {
        "sinc-L": "no", "poly-sinc-ext2": "tight", cur_f: "ok"}
    assert {k: e["class"] for k, e in hr["shapers"].items()} == {"ASDM7EC-super": "tight", cur_s: "ok"}
    assert {k: e["class"] for k, e in hr["rates"].items()} == {"22579200": "tight", str(cur_r): "ok"}
    assert hr["thresholds"] == {"ok": 1.25, "no": 1.0, "dropout_speed": None}
    # another source rate: nothing measured, nothing guessed
    other = hqp_load.headroom(_ctx(db), rate_out=cur_r, filter=cur_f, shaper=cur_s,
                              src_rate=96000, src_channels=2)
    assert (other["filters"], other["shapers"], other["rates"]) == ({}, {}, {})
    # a point that dropped out at 1.12× (from a 96 kHz source: on no picker
    # here) moves "no" just above it on this host
    _dropped(db, 1.12, filter="sinc-M", src_rate=96000)
    hr = hqp_load.headroom(_ctx(db), rate_out=cur_r, filter=cur_f, shaper=cur_s,
                           src_rate=44100, src_channels=2)
    assert hr["thresholds"] == {"ok": 1.44, "no": 1.15, "dropout_speed": pytest.approx(1.12)}
    assert hr["filters"]["poly-sinc-ext2"]["class"] == "no"
    assert hr["shapers"]["ASDM7EC-super"]["class"] == "tight"


def test_fit_gives_one_names_rows_by_their_labels_never_by_speed(db):
    f = "poly-sinc-gauss-xla"
    # (source rate, output rate, shaper, speed): the speeds run neither up nor
    # down along the labels, so an order by speed either way reads otherwise
    for src, rate, shaper, speed in ((44100, 5644800, "ASDM7ECv3", 3.0),
                                     (44100, 11289600, "ASDM7EC-super", 1.9),
                                     (44100, 11289600, "ASDM7ECv3", 2.0),
                                     (88200, 11289600, "ASDM7ECv3", 1.1),
                                     (2822400, 11289600, "ASDM7ECv3", 0.9)):
        hqp_load.write(_sample(db, speed, filter=f, shaper=shaper, rate_out=rate, src_rate=src))
    hqp_load.write(_sample(db, 1.5, filter="sinc-L"))
    run = _run_row(db)
    _asked(db, run, "refused", rate=22579200, filter=f)
    _asked(db, run, "unstarted", rate=0, filter=f, shaper="ASDM7EC-super")
    got = hqp_load.fit(_ctx(db), filter=f)
    assert [(r["src_rate"], r["rate_out"], r["shaper"], r["speed"], r["class"]) for r in got["rows"]] == [
        (44100, 0, "ASDM7EC-super", None, "unstarted"),
        (44100, 5644800, "ASDM7ECv3", 3.0, "ok"),
        (44100, 11289600, "ASDM7EC-super", 1.9, "ok"),
        (44100, 11289600, "ASDM7ECv3", 2.0, "ok"),
        (44100, 22579200, "ASDM7ECv3", None, "refused"),
        (88200, 11289600, "ASDM7ECv3", 1.1, "tight"),
        (2822400, 11289600, "ASDM7ECv3", 0.9, "no")]
    assert (got["total"], got["thresholds"]) == (7, {"ok": 1.25, "no": 1.0, "dropout_speed": None})
    at = hqp_load.fit(_ctx(db), filter=f, rate_out=11289600)
    assert [(r["src_rate"], r["shaper"]) for r in at["rows"]] == [
        (44100, "ASDM7EC-super"), (44100, "ASDM7ECv3"), (88200, "ASDM7ECv3"), (2822400, "ASDM7ECv3")]
    first = hqp_load.fit(_ctx(db), filter=f, limit=2)
    assert ([r["rate_out"] for r in first["rows"]], first["total"]) == ([0, 5644800], 7)
    by_shaper = hqp_load.fit(_ctx(db), shaper="ASDM7EC-super")
    assert [(r["rate_out"], r["filter"]) for r in by_shaper["rows"]] == [(0, f), (11289600, f)]
    held = hqp_load.names(_ctx(db))
    assert (sorted(held["filters"]), sorted(held["shapers"]), held["rates"]) == (
        [f, "sinc-L"], ["ASDM7EC-super", "ASDM7ECv3"], [0, 5644800, 11289600, 22579200])
    # Another build, CUDA state or mode: another context, nothing of this one
    for other in (_ctx(db, engine="6.2.4"), _ctx(db, cuda="off"), _ctx(db, mode="PCM")):
        assert (hqp_load.fit(other, filter=f)["rows"], hqp_load.names(other)) == \
            ([], {"filters": [], "shapers": [], "rates": []})
    # A point that dropped out moves the host's boundary, and the classes with it
    _dropped(db, 1.12, filter="sinc-M", src_rate=96000)
    moved = hqp_load.fit(_ctx(db), filter=f, rate_out=11289600)
    assert [r["class"] for r in moved["rows"]] == ["ok", "ok", "no", "no"]
    assert moved["thresholds"]["no"] == 1.15


def test_retention_drops_old_samples_and_keeps_the_rollup(db):
    for _ in range(3):
        hqp_load.write(_sample(db, 2.0))
    with db.cursor() as cur:
        cur.execute("UPDATE hqp_dsp_samples SET sampled_at = now() - interval '91 days'")
    hqp_load._pruned_at = None
    hqp_load.write(_sample(db, 1.4, shaper="other"))
    assert _q(db, "SELECT shaper FROM hqp_dsp_samples") == [("other",)]
    assert _q(db, "SELECT n FROM hqp_dsp_speed WHERE shaper = 'ASDM7ECv3'") == [(3,)]
    # at most once a day: an old sample written now stays until tomorrow's
    with db.cursor() as cur:
        cur.execute("UPDATE hqp_dsp_samples SET sampled_at = now() - interval '91 days'")
    hqp_load.write(_sample(db, 1.4, shaper="third"))
    assert _q(db, "SELECT count(*) FROM hqp_dsp_samples") == [(2,)]


def test_note_info_keeps_the_build_and_this_machine(db, monkeypatch):
    import hqp_library
    info = {"name": "STUDIO-PC", "product": "Signalyst HQPlayer Desktop", "version": "6",
            "platform": "Windows", "engine": "6.2.4"}
    hqp_library.note_info(db.endpoint_id, info, here=False)
    assert _q(db, "SELECT hqp_version, hqp_engine, hqp_platform, cuda::text, host_cpu FROM hqp_endpoints") == \
        [("6", "6.2.4", "Windows", "full", None)]
    monkeypatch.setattr(hqp_library, "_this_machine",
                        lambda: {"cpu": "Example CPU", "cores": 32, "gpu": "Example GPU", "ram_gb": 31.2})
    monkeypatch.setattr(hqp_library, "local_cuda", lambda: (True, "off"))
    hqp_library.note_info(db.endpoint_id, info, here=True)
    assert _q(db, "SELECT cuda::text, host_cpu, host_cores, host_gpu FROM hqp_endpoints") == \
        [("off", "Example CPU", 32, "Example GPU")]
    # settings that could not be read leave the answer standing ...
    monkeypatch.setattr(hqp_library, "local_cuda", lambda: (False, None))
    monkeypatch.setattr(hqp_library, "nvidia_here", lambda: True)
    hqp_library.set_cuda(db.endpoint_id, "full")
    hqp_library.note_info(db.endpoint_id, info, here=True)
    assert _q(db, "SELECT cuda::text FROM hqp_endpoints") == [("full",)]
    # ... but on a machine with no NVIDIA GPU there is no offload to read (B-305)
    monkeypatch.setattr(hqp_library, "nvidia_here", lambda: False)
    hqp_library.note_info(db.endpoint_id, info, here=True)
    assert _q(db, "SELECT cuda::text FROM hqp_endpoints") == [("off",)]
    # ... settings read with a value never seen are not known: not the old answer
    monkeypatch.setattr(hqp_library, "local_cuda", lambda: (True, None))
    hqp_library.note_info(db.endpoint_id, info, here=True)
    assert _q(db, "SELECT cuda::text FROM hqp_endpoints") == [(None,)]


def test_local_cuda_reads_hqplayers_engine_setting(tmp_path, monkeypatch):
    import hqp_library
    from playback import hqp_diagnostics
    monkeypatch.setattr(hqp_diagnostics, "local_log_dir", lambda: tmp_path)
    assert hqp_library.local_cuda() == (False, None)
    # the three states of HQPlayer's CUDA box as Desktop 6.2.3 writes them,
    # and a value never seen: not known, not the answer before it
    for i, (value, expect) in enumerate((("1", "full"), ("convolution", "convolution"),
                                         ("0", "off"), ("2", None)), start=1):
        path = tmp_path / "settings.xml"
        path.write_text(f'<?xml version="1.0"?><hqplayer><engine cuda="{value}" type="asio"/></hqplayer>')
        os.utime(path, ns=(0, i * 1000))                            # a new version of the file
        assert hqp_library.local_cuda() == (True, expect)
    # a data folder that is there but cannot be read (a mount that dropped)
    monkeypatch.setattr(hqp_diagnostics, "local_log_dir", lambda: tmp_path / "gone")
    assert hqp_library.local_cuda() == (False, None)


def test_local_engine_reads_hqplayers_adaptive_output_rate_in_its_three_states(tmp_path, monkeypatch):
    import hqp_library
    from playback import hqp_diagnostics
    monkeypatch.setattr(hqp_diagnostics, "local_log_dir", lambda: tmp_path)
    assert hqp_library.local_engine()[:4] == (False, None, None, None)
    # each state as Desktop 6.2.4 writes it, named as the manual names it;
    # a pair never seen, half of one, and none at all: not known
    for i, (attr, expect) in enumerate((('adaptive_rate="0" auto_family="0"', "not checked"),
                                        ('adaptive_rate="1" auto_family="0"', "grayed"),
                                        ('adaptive_rate="1" auto_family="1"', "checked"),
                                        ('adaptive_rate="0" auto_family="1"', None),
                                        ('adaptive_rate="1"', None), ("", None)), start=1):
        path = tmp_path / "settings.xml"
        path.write_text(f'<?xml version="1.0"?><hqplayer><engine cuda="1" {attr} type="asio"/></hqplayer>')
        os.utime(path, ns=(0, i * 1000))                            # a new version of the file
        assert hqp_library.local_engine()[:4] == (True, "full", expect, None)
        assert hqp_library.local_cuda() == (True, "full")
    path.write_text('<?xml version="1.0"?><hqplayer><output/></hqplayer>')
    os.utime(path, ns=(0, 9000))
    assert hqp_library.local_engine()[:4] == (True, None, None, None)


def test_on_a_host_agent_node_hqplayers_file_is_read_by_the_agents_view(tmp_path, monkeypatch):
    """Where the host records HQPlayer's unit, the node reads none of its
    files itself: the agent's view says them (B-305 item 1)."""
    import host_channel
    import hqp_here
    import hqp_library
    from playback import hqp_diagnostics
    monkeypatch.setattr(hqp_diagnostics, "local_log_dir", lambda: tmp_path)
    (tmp_path / "settings.xml").write_text('<hqplayer><engine cuda="0" type="alsa"/></hqplayer>')
    view = {"unit": {"loaded": True, "runs_hqplayer": True},
            "settings": {"cuda": "1", "auto-family": "on", "alsa-device": "Standa-0", "output": "alsa"}}
    monkeypatch.setattr(host_channel, "available", lambda: True)
    monkeypatch.setattr(hqp_here, "host_view", lambda: view)
    assert hqp_library.local_engine()[:4] == (True, "full", "checked", "Standa")
    # the same answer is the same object: the poller's rate check tells a moved setting by identity
    assert hqp_library.local_engine() is hqp_library.local_engine()
    view["settings"] = {"cuda": "2", "auto-family": None, "alsa-device": None, "output": "network"}
    assert hqp_library.local_engine()[:4] == (True, None, None, None)
    # no CUDA value in the view (the agent did not read it, or an older agent): CUDA not read, the rest said
    view["settings"] = {"cuda": None, "auto-family": "grayed", "alsa-device": None, "output": None}
    assert hqp_library.local_engine()[:3] == (True, None, "grayed")
    assert hqp_library.local_cuda() == (False, None)
    # no unit recorded yet (before `./sautium hqplayer`): its file, as before
    view["unit"] = None
    assert hqp_library.local_engine().cuda == "off"


def test_an_nvidia_gpu_is_known_absent_only_on_a_linux_kernel_without_its_driver(tmp_path, monkeypatch):
    import sys
    import hqp_library
    release = tmp_path / "osrelease"
    monkeypatch.setattr(hqp_library, "KERNEL_RELEASE", release)
    monkeypatch.setattr(hqp_library, "NVIDIA_DRIVER", tmp_path / "nvidia")
    monkeypatch.setattr(sys, "platform", "linux")
    release.write_text("6.6.51+rpt-rpi-2712\n")
    assert hqp_library.nvidia_here() is False
    (tmp_path / "nvidia").write_text("NVRM version")
    assert hqp_library.nvidia_here() is True
    (tmp_path / "nvidia").unlink()
    # a Docker Desktop node on Windows: WSL2's kernel, the GPU the Windows driver's
    release.write_text("5.15.167.4-microsoft-standard-WSL2\n")
    assert hqp_library.nvidia_here() is True
    monkeypatch.setattr(sys, "platform", "darwin")
    assert hqp_library.nvidia_here() is False


def test_this_computer_is_named_by_its_board_where_the_kernel_names_no_cpu(monkeypatch):
    import io
    import sys
    from desktop.p2p import identity_pow
    pi = "processor\t: 0\nBogoMIPS\t: 108.00\nRevision\t: d04170\nModel\t\t: Raspberry Pi 5 Model B Rev 1.0\n"
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(identity_pow, "open", lambda *a, **k: io.StringIO(pi), raising=False)
    assert identity_pow.cpu_label() == "Raspberry Pi 5 Model B Rev 1.0"
    x86 = "processor\t: 0\nmodel name\t: Example CPU @ 3.00GHz\n"
    monkeypatch.setattr(identity_pow, "open", lambda *a, **k: io.StringIO(x86), raising=False)
    assert identity_pow.cpu_label() == "Example CPU @ 3.00GHz"


def test_local_engine_reads_hqplayers_alsa_card_by_its_name(tmp_path, monkeypatch):
    """HQPlayer's DAC, as its settings name it on ALSA (HQP-SERVICE-1): the
    card by its id, which survives the card's number moving — none for
    another output."""
    import hqp_library
    from playback import hqp_diagnostics
    monkeypatch.setattr(hqp_diagnostics, "local_log_dir", lambda: tmp_path)
    path = tmp_path / "settings.xml"
    for i, (kind, device, card) in enumerate((("alsa", "hw:CARD=Standa,DEV=0", "Standa"),
                                              ("alsa", "hw:CARD=Standa", "Standa"),
                                              ("alsa", "default", None),
                                              ("network", "hw:CARD=Standa,DEV=0", None)), start=1):
        path.write_text(f'<hqplayer><engine type="{kind}"><alsa device="{device}"/></engine></hqplayer>')
        os.utime(path, ns=(0, i * 1000))
        assert hqp_library.local_engine().alsa_card == card, (kind, device)


def test_sources_reads_the_queues_source_rates_in_one_query(db):
    """The rate check's sources: by path from media_files (a CUE image's
    every slice a slot), by endpoint and path from an HQPlayer's own library,
    DSD files and streams apart, a file whose row gives no rate in none."""
    import uuid
    from hqp_rate_check import Sources
    album, track = str(uuid.uuid4()), str(uuid.uuid4())
    with db.cursor() as cur:
        cur.execute("INSERT INTO albums (id, title) VALUES (%s, 'Q')", (album,))
        cur.execute("INSERT INTO tracks (id, title) VALUES (%s, 'q')", (track,))
        cur.execute("INSERT INTO album_variants (album_id, directory_path) VALUES (%s, '/m/Q') RETURNING id",
                    (album,))
        local = cur.fetchone()[0]
        cur.execute("INSERT INTO album_variants (album_id, directory_path, location, hqp_endpoint_id) "
                    "VALUES (%s, '/box/Q', 'hqplayer', %s) RETURNING id", (album, db.endpoint_id))
        held = cur.fetchone()[0]
        for path, fmt, rate, cue in (("/m/Q/01.flac", "FLAC", 44100, None), ("/m/Q/02.flac", "FLAC", 48000, None),
                                     ("/m/Q/03.flac", "FLAC", 44100, None), ("/m/Q/04.dsf", "DSF", 2822400, None),
                                     ("/m/Q/05.flac", "FLAC", None, None),
                                     ("/m/Q/image.flac", "FLAC", 88200, 0.0),
                                     ("/m/Q/image.flac", "FLAC", 88200, 245.5),
                                     ("/m/Q/image.flac", "FLAC", 88200, 501.0)):
            cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, file_format, "
                        "sample_rate, channels, cue_start_seconds) VALUES (%s, %s, %s, %s, %s, 2, %s)",
                        (track, local, path, fmt, rate, cue))
        cur.execute("INSERT INTO hqp_library_files (track_id, album_variant_id, hqp_path, file_format, "
                    "sample_rate, channels) VALUES (%s, %s, '/box/Q/01.flac', 'FLAC', 96000, 2)", (track, held))
        # WavPack holding DSD: one bit a sample, the rate its tags give
        cur.execute("INSERT INTO media_files (track_id, album_variant_id, file_path, file_format, sample_rate, "
                    "bit_depth, channels) VALUES (%s, %s, '/m/Q/06.wv', 'WV', 352800, 1, 2)", (track, local))
        cur.execute("INSERT INTO hqp_library_files (track_id, album_variant_id, hqp_path, file_format, "
                    "sample_rate, bit_depth, channels) VALUES (%s, %s, '/box/Q/02.wv', 'WV', 352800, 1, 2)",
                    (track, held))
    try:
        def f(path, **span):
            return {"kind": "file", "path": path, "format": "FLAC", **span}

        held_file = {"kind": "hqp", "path": "/box/Q/01.flac", "format": "FLAC", "endpoint": db.endpoint_id}
        openers = [f("/m/Q/01.flac"), f("/m/Q/02.flac"), f("/m/Q/image.flac", cue_start=0.0),
                   f("/m/Q/image.flac", cue_start=245.5), f("/m/Q/03.flac"), f("/m/Q/04.dsf"), held_file,
                   {**held_file, "endpoint": db.endpoint_id + 1},      # another HQPlayer's library
                   {"kind": "proxy", "token": "t1"}, {"kind": "uri", "uri": "http://example.com/a.flac"},
                   f("/m/Q/05.flac"), {"kind": "unplayable"}]
        assert hqp_load.sources(openers) == Sources({44100: 2, 48000: 1, 88200: 2, 96000: 1}, dsd=1,
                                                    streamed=2, first=44100)
        # the slot HQPlayer reads first a stream, or a DSD file: no PCM rate of its own — the DSD
        # file's own kept apart, for a verdict to know it a DSD track
        assert hqp_load.sources(openers[8:]) == Sources({}, streamed=2)
        assert hqp_load.sources(openers[5:7]) == Sources({96000: 1}, dsd=1, first_dsd=2822400)
        # a DSD file of another format counts as one, never as a PCM rate
        assert hqp_load.sources([f("/m/Q/06.wv"), {**held_file, "path": "/box/Q/02.wv"}, f("/m/Q/01.flac")]) == \
            Sources({44100: 1}, dsd=2, first_dsd=352800)
        assert hqp_load.sources([]) == Sources({})
    finally:
        with db.cursor() as cur:
            cur.execute("DELETE FROM tracks WHERE id = %s", (track,))
            cur.execute("DELETE FROM albums WHERE id = %s", (album,))


def _implied(conn, run_id, rate, ok, *, by=11289600, filter="poly-sinc-gauss-xla",
             shaper="ASDM7ECv3"):
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO hqp_benchmark_points (run_id, rate_hz, filter, shaper, src_rate,
                         src_channels, result, implied_from, implied_ok)
                       VALUES (%s, %s, %s, %s, 44100, 2, 'implied', %s, %s)""",
                    (run_id, rate, filter, shaper, by, ok))


def _bench_point(conn, run_id, speed, *, rate=11289600, shaper="ASDM7ECv3", dropout=False):
    """A benchmark point measured at `speed`: its sample and its ledger row."""
    sid = hqp_load.write(_sample(conn, speed, rate_out=rate, shaper=shaper, source="benchmark",
                                 run_id=run_id, settled=True, init_s=1.0, settle_s=5.0, dropout=dropout))
    with conn.cursor() as cur:
        cur.execute("""INSERT INTO hqp_benchmark_points (run_id, rate_hz, filter, shaper, src_rate,
                         src_channels, result, sample_id)
                       VALUES (%s, %s, 'poly-sinc-gauss-xla', %s, 44100, 2,
                               %s, %s)""", (run_id, rate, shaper, "dropout" if dropout else "measured", sid))


def test_a_slow_start_and_an_implied_rung_are_answers_of_their_own(db):
    """HQP-BENCH-63 §3.2, §5.2, §12.2: a point that did not start within the
    build limit (`slow_start`) is
    covered and does not keep up, and reads as its own class. A rung a
    neighbour on its ladder answered for (`implied`) reads as a mark of that
    class with no speed — never as not measured — while the neighbour still
    says so; planning never reads it (covered and keeps_up are the
    measurements'), and a neighbour measured again takes it back."""
    run = _run_row(db)
    _asked(db, run, "slow_start", rate=11289600, shaper="H")
    _bench_point(db, run, 0.8)                         # too slow at DSD256 …
    _implied(db, run, 22579200, False)               # … so at DSD512 too
    _bench_point(db, run, 2.0, shaper="K")           # keeps up at DSD256 …
    _implied(db, run, 5644800, True, shaper="K")     # … so at DSD128 too
    ctx = _ctx(db)
    covered = hqp_load.covered(ctx)
    assert (11289600, "poly-sinc-gauss-xla", "H", 44100, 2) in covered
    assert (22579200, "poly-sinc-gauss-xla", "ASDM7ECv3", 44100, 2) not in covered
    known = hqp_load.keeps_up(ctx)
    assert known[(11289600, "poly-sinc-gauss-xla", "H", 44100, 2)] is False
    assert (5644800, "poly-sinc-gauss-xla", "K", 44100, 2) not in known
    assert hqp_load.implied(ctx) == {(22579200, "poly-sinc-gauss-xla", "ASDM7ECv3", 44100, 2): (11289600, False),
                                     (5644800, "poly-sinc-gauss-xla", "K", 44100, 2): (11289600, True)}
    rows = {(r["rate_out"], r["shaper"]): r for r in hqp_load.results(ctx)}
    assert rows[(11289600, "H")]["class"] == "slow_start" and rows[(11289600, "H")]["speed"] is None
    assert (rows[(22579200, "ASDM7ECv3")]["class"], rows[(22579200, "ASDM7ECv3")]["implied_from"]) == \
        ("no", 11289600)
    assert rows[(5644800, "K")]["class"] == "ok"
    assert "H" in hqp_load.names(ctx)["shapers"]
    hr = hqp_load.headroom(ctx, rate_out=11289600, filter="poly-sinc-gauss-xla", shaper="ASDM7ECv3",
                           src_rate=44100, src_channels=2)
    assert hr["refused"]["shapers"] == {"H": "slow_start"}
    assert hr["rates"]["22579200"] == {"class": "no", "speed": None, "n": 0, "settled": True,
                                       "lo": None, "hi": None, "implied_from": 11289600}
    at_k = hqp_load.headroom(ctx, rate_out=5644800, filter="poly-sinc-gauss-xla", shaper="K",
                             src_rate=44100, src_channels=2)
    assert at_k["filters"]["poly-sinc-gauss-xla"]["class"] == "ok"
    # the neighbour measured again keeping up: what it implied stands no more
    _bench_point(db, run, 1.9)
    hr = hqp_load.headroom(ctx, rate_out=11289600, filter="poly-sinc-gauss-xla", shaper="ASDM7ECv3",
                           src_rate=44100, src_channels=2)
    assert "22579200" not in hr["rates"]
    assert (22579200, "ASDM7ECv3") not in {(r["rate_out"], r["shaper"]) for r in hqp_load.results(ctx)}
    # an implied row names its neighbour, or is no row
    with pytest.raises(psycopg2.IntegrityError):
        _asked(db, run, "implied", shaper="L")


def test_the_engines_own_answers_outlive_the_retention_on_the_same_engine(db):
    """BENCH-GUARD-1 Gap 1 (Q1): a combination that took past the build limit,
    one the host never got going and one HQPlayer refused stay answered for
    as long as the engine build is the same — a slow build does not get
    faster with time — while a measured point keeps the retention; under
    another engine build none of them answers."""
    run = _run_row(db)
    old = "now() - interval '200 days'"
    _asked(db, run, "slow_start", shaper="S", at=old)
    _asked(db, run, "unstarted", shaper="U", at=old)
    _asked(db, run, "refused", shaper="R", at=old)
    _asked(db, run, "unsettled", shaper="M", at=old)
    ctx = _ctx(db)
    key = lambda sh: (11289600, "poly-sinc-gauss-xla", sh, 44100, 2)   # noqa: E731
    assert hqp_load.covered(ctx) == {key("S"), key("U"), key("R")}
    known = hqp_load.keeps_up(ctx)
    assert (known[key("S")], known[key("U")]) == (False, False)
    hr = hqp_load.headroom(ctx, rate_out=11289600, filter="poly-sinc-gauss-xla", shaper="ASDM7ECv3",
                           src_rate=44100, src_channels=2)
    assert hr["refused"]["shapers"] == {"S": "slow_start", "U": "unstarted", "R": "refused"}
    # a rung its old slow-start neighbour answers for still stands on it
    _implied(db, run, 22579200, False, shaper="S")
    assert (22579200, "S") in {(r["rate_out"], r["shaper"]) for r in hqp_load.results(ctx)}
    newer = _ctx(db, engine="6.2.4")
    assert hqp_load.covered(newer) == set() and hqp_load.keeps_up(newer) == {}


def test_build_facts_are_this_hosts_measured_builds_never_a_guess(db):
    """BENCH-GUARD-1 (B-153 (3)): what the word said while HQPlayer builds in
    silence reads — the usual build, the longest start measured within a
    rate family (20 s at least); across families the longest start
    measured, the longest a slow start took once HQPlayer answered, how many
    slow starts, whether one ended HQPlayer; a named setting's own answer —
    on the engine build and CUDA state the endpoint holds now."""
    from playback import hqp_benchmark
    assert hqp_load.LONG_BUILD_FLOOR_S == hqp_benchmark.LONG_BUILD_S
    def bench(init_s, rate_out, **kw):
        hqp_load.write(_sample(db, 2.0, rate_out=rate_out, source="benchmark", settled=True,
                               init_s=init_s, settle_s=5.0, dropout=False, **kw))
    facts = hqp_load.build_facts(db.endpoint_id)
    assert facts == {"usual_s": 20.0, "measured": False, "across": {"start_s": None, "built_s": None, "slow": 0,
                                                                    "ended": False}, "own": None}

    bench(5.0, 2822400)                                    # a start under the floor: no usual build measured
    assert hqp_load.build_facts(db.endpoint_id)["measured"] is False      # review round 2 L3
    bench(25.1, 11289600)                                  # 256× from 44.1 kHz: within the family
    bench(3.0, 5644800)
    bench(40.0, 12288000, shaper="X")                      # 48k × 256 from 44.1 kHz: across
    run = _run_row(db)
    with db.cursor() as cur:
        for rate, shaper, end, took in ((12288000, "A", "answered", 358.0), (12288000, "B", "ended", None),
                                        (12288000, "C", None, None), (11289600, "D", "answered", 63.0)):
            cur.execute("""INSERT INTO hqp_benchmark_points (run_id, rate_hz, filter, shaper, src_rate,
                             src_channels, result, build_end, build_s)
                           VALUES (%s, %s, 'poly-sinc-gauss-xla', %s, 44100, 2, 'slow_start', %s, %s)""",
                        (run, rate, shaper, end, took))
    facts = hqp_load.build_facts(db.endpoint_id)
    assert (facts["usual_s"], facts["measured"]) == (25.1, True)
    assert facts["across"] == {"start_s": 40.0, "built_s": 358.0, "slow": 3, "ended": True}
    own = hqp_load.build_facts(db.endpoint_id, rate_out=12288000, filter="poly-sinc-gauss-xla",
                               src_rate=44100)["own"]
    assert own == {"slow_start": True, "ended": True, "built_s": None}       # its end, first
    own = hqp_load.build_facts(db.endpoint_id, rate_out=12288000, filter="poly-sinc-gauss-xla",
                               shaper="A", src_rate=44100)["own"]
    assert own == {"slow_start": True, "ended": False, "built_s": 358.0}
    own = hqp_load.build_facts(db.endpoint_id, rate_out=5644800, filter="poly-sinc-gauss-xla",
                               src_rate=44100)["own"]
    assert own == {"start_s": 3.0}
    # another CUDA state on the endpoint now: nothing of this one
    with db.cursor() as cur:
        cur.execute("UPDATE hqp_endpoints SET cuda = 'off' WHERE id = %s", (db.endpoint_id,))
    assert hqp_load.build_facts(db.endpoint_id)["usual_s"] == 20.0


def test_a_slow_start_that_ended_hqplayer_reads_too_heavy_where_it_is_shown(db):
    """BENCH-GUARD-1 Gap 2 (Q2): planning reads the result alone — a slow
    start that ended HQPlayer is covered and does not keep up — and the
    readers that show it name it too heavy here; an end is a slow start's."""
    run = _run_row(db)
    with db.cursor() as cur:
        cur.execute("""INSERT INTO hqp_benchmark_points (run_id, rate_hz, filter, shaper, src_rate,
                         src_channels, result, build_end, build_s)
                       VALUES (%s, 11289600, 'poly-sinc-gauss-xla', 'T', 44100, 2, 'slow_start', 'ended',
                               NULL), (%s, 11289600, 'poly-sinc-gauss-xla', 'W', 44100, 2, 'slow_start',
                               'answered', 412.0)""", (run, run))
    ctx = _ctx(db)
    key = (11289600, "poly-sinc-gauss-xla", "T", 44100, 2)
    assert key in hqp_load.covered(ctx) and hqp_load.keeps_up(ctx)[key] is False
    rows = {r["shaper"]: r for r in hqp_load.results(ctx)}
    assert (rows["T"]["class"], rows["W"]["class"], rows["W"]["build_s"]) == ("too_heavy", "slow_start", 412.0)
    hr = hqp_load.headroom(ctx, rate_out=11289600, filter="poly-sinc-gauss-xla", shaper="ASDM7ECv3",
                           src_rate=44100, src_channels=2)
    assert hr["refused"]["shapers"] == {"T": "too_heavy", "W": "slow_start"}
    assert "T" in hqp_load.names(ctx)["shapers"]
    with pytest.raises(psycopg2.IntegrityError):
        with db.cursor() as cur:
            cur.execute("""INSERT INTO hqp_benchmark_points (run_id, rate_hz, filter, shaper, src_rate,
                             src_channels, result, build_end)
                           VALUES (%s, 0, 'f', 's', 44100, 2, 'failed', 'ended')""", (run,))


def test_a_points_range_rides_its_mark_and_an_earlier_engines_mark_is_only_a_hint(db):
    """HQP-BENCH-63 §2.1: a benchmark point's lowest and highest reading ride
    its key's mark; C1 (the owner's, 2026-11-22): on a key the running engine
    has not measured, the newest earlier engine's mark in the same CUDA state
    and mode is a hint beside it — never a mark, and never a newer
    engine's, another CUDA state's or a key this engine measured."""
    def bench(speed, **kw):
        hqp_load.write(_sample(db, speed, source="benchmark", settled=True, init_s=1.0, settle_s=5.0,
                               dropout=False, **kw))

    def engine(e, cuda="full"):
        with db.cursor() as cur:
            cur.execute("UPDATE hqp_endpoints SET hqp_engine = %s, cuda = %s WHERE id = %s",
                        (e, cuda, db.endpoint_id))
    engine("6.2.3")
    bench(2.1, filter="A")
    bench(3.0, filter="B")
    engine("6.2.4")
    bench(2.4, filter="A")
    engine("6.3.4")
    bench(5.0, filter="C")
    engine("6.3.3", cuda="off")
    bench(9.0, filter="D")
    engine("6.3.3")
    bench(21.29, filter="B", speed_lo=21.0, speed_hi=33.46)
    hr = hqp_load.headroom(_ctx(db, engine="6.3.3"), rate_out=11289600, filter="B",
                           shaper="ASDM7ECv3", src_rate=44100, src_channels=2)
    assert set(hr["filters"]) == {"B"}
    assert (hr["filters"]["B"]["lo"], hr["filters"]["B"]["hi"]) == (21.0, 33.46)
    assert hr["earlier"]["filters"] == {"A": {"engine": "6.2.4", "speed": 2.4}}
    rows = {r["filter"]: r for r in hqp_load.results(_ctx(db, engine="6.3.3"))}
    assert (rows["B"]["lo"], rows["B"]["hi"]) == (21.0, 33.46)


def test_072_names_the_points_hqplayer_answered_nothing_in_slow_start(db):
    """The two real hangs of 2026-11-20 were ledgered 'unstarted' with the
    silent-build note; 072 makes them 'slow_start', leaves a build HQPlayer
    answered through as it was, and a second run changes nothing."""
    run = _run_row(db)
    with db.cursor() as cur:
        for shaper, note in (("A", "HQPlayer stayed silent 10 min building it — this host does not get "
                                   "it going, or HQPlayer hung"),
                             ("B", "HQPlayer was still starting it 10 min after Play — this host does "
                                   "not get it going")):
            cur.execute("""INSERT INTO hqp_benchmark_points (run_id, rate_hz, filter, shaper, src_rate,
                             src_channels, result, note)
                           VALUES (%s, 11289600, 'f', %s, 44100, 2, 'unstarted', %s)""", (run, shaper, note))
        delta = Path(__file__).resolve().parent.parent / "desktop" / "migrations" / "072_hqp_bench_63_slow_start.sql"
        for _ in range(2):
            cur.execute(delta.read_text())
    assert _q(db.conn, "SELECT shaper, result::text FROM hqp_benchmark_points ORDER BY shaper") == \
        [("A", "slow_start"), ("B", "unstarted")]


# -- AB-3: a comparison by ear's speed play, and what may admit a filter there -------------

def test_a_sitting_reading_is_read_where_a_benchmark_point_is(db):
    """AB-3: a speed play outside a run ('sitting') supersedes the listens
    before it, covers its key and, dropped out, moves the boundary."""
    for v in (2.0, 2.2, 2.4):
        hqp_load.write(_sample(db, v))
    hqp_load.write(_sample(db, 1.4, source="sitting", dropout=False, settled=True, init_s=0.8,
                           settle_s=5.0))
    assert _q(db, "SELECT n, round(speed_p10::numeric, 2)::float, bench_at IS NOT NULL "
                  "FROM hqp_dsp_speed") == [(1, 1.4, True)]
    assert {k[2] for k in hqp_load.covered(_ctx(db))} == {"ASDM7ECv3"}
    hqp_load.write(_sample(db, 0.9, shaper="B", source="sitting", dropout=True, settled=False))
    assert hqp_load.thresholds(_ctx(db))["dropout_speed"] == pytest.approx(0.9)


def _engine(db, engine):
    with db.cursor() as cur:
        cur.execute("UPDATE hqp_endpoints SET hqp_engine = %s WHERE id = %s", (engine, db.endpoint_id))


def test_priors_this_builds_twin_then_earlier_builds_newest_first_never_another_major(db):
    """AB-3 (B-319, Q17): for a 48 kHz track at 12.288 MHz with no mark of
    6.2.4 there — this build's mark at the 44.1 kHz twin (11.2896 MHz)
    first, then the earlier builds of 6.x at the track's own key, then at
    its twin, each tier newest first (F: 6.2.2 at the track's key before
    6.2.3's twin — review round 2); the first key that knows a filter
    decides it, a dropout there included (review round 1); 5.x admits
    nothing."""
    twin = dict(src_rate=44100, rate_out=11289600)
    own = dict(src_rate=48000, rate_out=12288000)
    marks = {"6.2.4": [("A", 3.0, twin)],
             "6.2.3": [("A", 0.5, own), ("B", 1.4, own), ("D", 1.1, own), ("F", 2.5, twin)],
             "6.2.2": [("B", 3.0, own), ("C", 2.0, twin), ("D", 1.9, own), ("F", 1.7, own)],
             "5.36.3": [("E", 4.0, own)]}
    for engine, rows in marks.items():
        _engine(db, engine)
        for name, speed, at in rows:
            hqp_load.write(_sample(db, speed, filter=name, source="benchmark", settled=True,
                                   dropout=name == "D" and engine == "6.2.3", **at))
    _engine(db, "6.2.4")
    got = hqp_load.priors(_ctx(db, engine="6.2.4"), shaper="ASDM7ECv3", src_channels=2,
                          **own)
    assert {n: (p["speed"], p["engine"], p["src"], p["dropout"]) for n, p in got.items()} == {
        "A": (3.0, None, 44100, False), "B": (1.4, "6.2.3", None, False),
        "C": (2.0, "6.2.2", 44100, False), "D": (1.1, "6.2.3", None, True),
        "F": (1.7, "6.2.2", None, False)}
    assert got["A"]["k"] == pytest.approx(48000 / 44100) and got["B"]["k"] == 1.0
    assert got["A"]["out"] == 11289600
    # a 44.1 kHz track has no twin: only the earlier builds at its own key
    assert hqp_load.priors(_ctx(db, engine="6.2.4"), shaper="ASDM7ECv3", src_channels=2,
                           **twin).keys() == {"C", "F"}


def test_priors_a_ladder_rung_knows_a_filter_by_its_neighbour(db):
    """AB-3 (§ 0.1, review rounds 2 and 3): a twin rung no run played but a
    neighbour on its ladder answered for is known by that answer, of any
    age — "keeps up" carries the neighbour's own speed (G, its rows 200 days
    old: a lower bound there); "does not" (H) or a start slower than the
    build limit (S) decides the filter out, so an earlier build's mark at
    the track's key admits it no more. A refusal (R) or a point that never
    started (U) says nothing of speed, nor does an implication its
    neighbour's mark no longer bears out (T): passed over. A mark at the
    key beats an answer there (M). A start too slow or too heavy at any key
    keeps a filter out whatever comes first (Q: this build's twin mark, an
    earlier build's twin too heavy — the design session, round 3)."""
    _engine(db, "6.2.4")
    run = _run_row(db, hqp_engine="6.2.4")
    for name, speed in (("G", 2.0), ("H", 0.8), ("T", 0.9), ("M", 0.8)):
        hqp_load.write(_sample(db, speed, filter=name, source="benchmark", settled=True,
                               rate_out=11289600, run_id=run))
    hqp_load.write(_sample(db, 2.2, filter="M", source="benchmark", settled=True,
                           rate_out=5644800, run_id=run))
    _implied(db, run, 5644800, True, filter="G")
    _implied(db, run, 5644800, False, filter="H")
    _implied(db, run, 5644800, True, filter="T")
    _implied(db, run, 5644800, False, filter="M")
    _asked(db, run, "refused", rate=5644800, filter="R")
    _asked(db, run, "unstarted", rate=5644800, filter="U")
    _asked(db, run, "slow_start", rate=5644800, filter="S")
    hqp_load.write(_sample(db, 2.0, filter="Q", source="benchmark", settled=True,
                           rate_out=5644800, run_id=run))
    with db.cursor() as cur:
        cur.execute("UPDATE hqp_benchmark_points SET at = now() - interval '200 days' WHERE filter = 'G'")
        cur.execute("UPDATE hqp_dsp_speed SET last_seen = now() - interval '200 days' WHERE filter = 'G'")
    _engine(db, "6.2.3")
    for name in ("G", "H", "R", "S", "T", "U"):
        hqp_load.write(_sample(db, 3.0, filter=name, source="benchmark", settled=True,
                               src_rate=48000, rate_out=6144000))
    old = _run_row(db, hqp_engine="6.2.3")
    _asked(db, old, "slow_start", rate=5644800, filter="Q")
    with db.cursor() as cur:                     # it ended HQPlayer in that build: too heavy
        cur.execute("UPDATE hqp_benchmark_points SET build_end = 'ended' WHERE run_id = %s", (old,))
    _engine(db, "6.2.4")
    got = hqp_load.priors(_ctx(db, engine="6.2.4"), shaper="ASDM7ECv3", src_channels=2,
                          src_rate=48000, rate_out=6144000)
    assert {n: (p["speed"], p["engine"], p["src"], p["out"], p["dropout"]) for n, p in got.items()
            if not p["heavy"]} == {
        "G": (2.0, None, 44100, 5644800, False), "M": (2.2, None, 44100, 5644800, False),
        "R": (3.0, "6.2.3", None, None, False), "T": (3.0, "6.2.3", None, None, False),
        "U": (3.0, "6.2.3", None, None, False)}
    # the heavy ones named with their answer (AB-4: a comparison says it, never "slow")
    assert {n: (p["heavy"], p["engine"], p["speed"]) for n, p in got.items() if p["heavy"]} == {
        "S": ("slow_start", None, None), "Q": ("too_heavy", "6.2.3", None)}


def test_a_prior_is_measured_as_a_mark_is_a_benchmark_point_or_three_listens(db):
    """AB-4 (Q-B): where no speed play can read a filter, a prior admits it
    only when measured as covered() counts a key — a benchmark point, or
    PASSIVE_COVER listens; two listens are a hint."""
    _engine(db, "6.2.3")
    for name, n in (("L2", 2), ("L3", 3)):
        for _ in range(n):
            hqp_load.write(_sample(db, 3.0, filter=name, src_rate=48000, rate_out=6144000))
    hqp_load.write(_sample(db, 3.0, filter="B", source="benchmark", settled=True,
                           src_rate=48000, rate_out=6144000))
    _engine(db, "6.2.4")
    got = hqp_load.priors(_ctx(db, engine="6.2.4"), shaper="ASDM7ECv3", src_channels=2,
                          src_rate=48000, rate_out=6144000)
    assert {n: p["measured"] for n, p in got.items()} == {"L2": False, "L3": True, "B": True}


def test_a_key_that_dropped_out_is_not_green_in_the_picker(db):
    """One verdict (the design session, 2026-12-09): a key whose benchmark
    point dropped out is class 'no' wherever it is shown, its speed
    notwithstanding, and its mark says it dropped out."""
    hqp_load.write(_sample(db, 1.3, filter="D", source="benchmark", settled=True, dropout=True))
    for _ in range(5):              # listens since, faster: the p10 alone would read green
        hqp_load.write(_sample(db, 3.0, filter="D"))
    hqp_load.write(_sample(db, 3.0, filter="K", source="benchmark", settled=True, dropout=False))
    ctx = _ctx(db)
    assert _q(db, "SELECT speed_p10 > %s FROM hqp_dsp_speed WHERE filter = 'D'",
              hqp_load.thresholds(ctx)["ok"]) == [(True,)]
    hr = hqp_load.headroom(ctx, rate_out=_sample(db, 1.0).rate_out, filter="D",
                           shaper=_sample(db, 1.0).shaper, src_rate=_sample(db, 1.0).src_rate, src_channels=2)
    assert (hr["filters"]["D"]["class"], hr["filters"]["D"]["dropout"]) == ("no", True)
    assert (hr["filters"]["K"]["class"], hr["filters"]["K"]["dropout"]) == ("ok", False)
    assert {r["filter"]: r["class"] for r in hqp_load.results(ctx)} == {"D": "no", "K": "ok"}
