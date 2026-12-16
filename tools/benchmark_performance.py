#!/usr/bin/env python3
"""Measure synthetic recovery hot paths and public CLI workloads in temporary cases.

Run with PYTHONPATH pointing to the source revision being measured. Timings are
diagnostic, never a pass/fail threshold or a full-image recovery prediction.
"""
from __future__ import annotations

import argparse
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import tracemalloc
from types import SimpleNamespace
from unittest.mock import patch

import videorebuild
from videorebuild.bmff import Chunk
from videorebuild.candidate_tiers import CandidateTiers
from videorebuild.engine import _TranslationPlan, check_samples
from videorebuild.image_recovery import _backfill_fragment_manifests, validate_prefix
from videorebuild.ranges import Extent
from videorebuild.reports import report
from videorebuild.storage import Case, ReaderPool, file_sha256, scan_logical, source_identity


def quick_screen(trials: int) -> dict:
    sample_count, hypotheses = 100_000, 100
    elapsed = []
    with tempfile.TemporaryDirectory(prefix='videorebuild-benchmark-') as directory:
        source = Path(directory) / 'samples.bin'
        source.write_bytes(b'\0\0\0\4\x65ABC' * sample_count)
        with ReaderPool({1: source_identity(source)}) as pool:
            for _ in range(trials):
                chunk = Chunk(0, 0, 0, (8,) * sample_count, 0)
                movie = SimpleNamespace(chunks=[chunk], tracks=[SimpleNamespace(
                    handler=b'vide', codec=b'avc1', nal_length=4)])
                started = time.perf_counter()
                plan = _TranslationPlan(movie)
                accepted = sum(check_samples(movie, plan.mapping(1, 0), pool, quick=True)
                               for _ in range(hypotheses))
                elapsed.append(time.perf_counter() - started)
                if accepted != hypotheses:
                    raise AssertionError('quick screening lost a valid hypothesis')
        if source.read_bytes() != b'\0\0\0\4\x65ABC' * sample_count:
            raise AssertionError('screening changed its source')
    return result(elapsed, samples=sample_count, hypotheses=hypotheses,
                  scope='plan construction and sparse framing checks; no decode')


def tier_gate(trials: int) -> dict:
    count, requests = 100_000, 1_000
    elapsed = []
    with tempfile.TemporaryDirectory(prefix='videorebuild-benchmark-') as directory:
        root = Path(directory)
        source = root / 'image.bin'
        source.write_bytes(b'X' * (2 * count))
        with Case(root / 'case') as case:
            sid = case.register_source(source, 'image')
            logical = case.add_stream('mapped.mp4',
                [Extent(i, sid, 2 * i, 1) for i in range(count)], size=count)
            sources = {row['id']: dict(row) for row in case.db.execute('SELECT * FROM sources')}
            with ReaderPool(sources, physical_sources=case.physical_sources()) as pool:
                view = CandidateTiers(case, pool).view()
                for _ in range(trials):
                    started = time.perf_counter()
                    permitted = sum(view.candidate_permits(logical, count - 1, 1)
                                    for _ in range(requests))
                    elapsed.append(time.perf_counter() - started)
                    if permitted != requests:
                        raise AssertionError('tier lookup rejected an unused mapped byte')
    return result(elapsed, extents=count, requests=requests,
                  scope='narrow candidate tier lookups near end of mapped source')


def scan(trials: int) -> dict:
    count = 30_000
    raw = (struct.pack('>I4s', 12, b'mdat') + b'DATA') * count
    digest = hashlib.sha256(raw).hexdigest()
    elapsed = []
    with tempfile.TemporaryDirectory(prefix='videorebuild-benchmark-') as directory:
        root = Path(directory)
        source = root / 'atoms.bin'
        source.write_bytes(raw)
        for trial in range(trials):
            with Case(root / f'case-{trial}') as case:
                sid = case.register_source(source, 'image')
                started = time.perf_counter()
                scan_logical(case, sid)
                elapsed.append(time.perf_counter() - started)
                atoms = case.db.execute('SELECT offset,size,header FROM atoms ORDER BY offset').fetchall()
                if [(row[0], row[1], row[2]) for row in atoms] != [
                        (i * 12, 12, 8) for i in range(count)]:
                    raise AssertionError('scan changed atom locations or sizes')
                if case.sources()[sid]['sha256'] != digest:
                    raise AssertionError('scan changed source digest')
        if hashlib.sha256(source.read_bytes()).hexdigest() != digest:
            raise AssertionError('scan changed source bytes')
    return result(elapsed, atoms=count, bytes=len(raw),
                  scope='dense synthetic atom indexing including database commits')


def catalogue(trials: int) -> dict:
    count = 30_000
    detail = {'reason': 'synthetic < & é', 'outputs': [],
              'nested': {'samples': list(range(10)), 'truth': True}}
    elapsed = []
    with tempfile.TemporaryDirectory(prefix='videorebuild-benchmark-') as directory:
        with Case(Path(directory) / 'case') as case:
            case.db.executemany('INSERT INTO jobs VALUES(?,?,?,?,?)',
                (('ordinary', f'movie-{i:06}', 'blocked', json.dumps(detail), 0.0)
                 for i in range(count)))
            case.db.commit()
            for _ in range(trials):
                started = time.perf_counter()
                overview = report(case)
                elapsed.append(time.perf_counter() - started)
                document = json.loads((case.root / 'reports' / 'results.json').read_text())
                if overview['processed'] != count or len(document['jobs']) != count:
                    raise AssertionError('catalogue lost jobs')
                if any(job['detail'] != detail for job in document['jobs']):
                    raise AssertionError('catalogue changed job details')
    return result(elapsed, jobs=count, scope='all JSON, CSV and HTML report passes')


def packet_validation(trials: int) -> dict:
    count = 100_000
    payload = b'\0\0\0\2\x65X'
    digest = hashlib.sha256(payload).hexdigest()
    samples = [SimpleNamespace(track_id=1, offset=i * len(payload), size=len(payload),
                               duration=1, composition_offset=0) for i in range(count)]
    prefix = SimpleNamespace(starts={1: 0}, counts={1: count},
        fragments=[SimpleNamespace(samples=samples)],
        initialization=SimpleNamespace(tracks={1: SimpleNamespace(
            handler='vide', codec='avc1', timescale=1000)}))
    probe_json = json.dumps({'streams': [{'id': '0x1', 'index': 0, 'codec_name': 'h264',
        'time_base': '1/1000', 'nb_read_packets': str(count), 'nb_read_frames': str(count)}],
        'packets': [{'stream_index': 0, 'data_hash': 'SHA256:' + digest,
                     'dts': i, 'pts': i, 'duration': 1} for i in range(count)]})

    def fake_tool(argv, timeout, **kwargs):
        return {'argv': argv, 'returncode': 0, 'timeout': False, 'stderr': '',
                'stdout': probe_json if argv[0] == 'ffprobe' else '',
                'stdout_truncated': False, 'stderr_truncated': False}

    elapsed = []
    raw = payload * count
    with patch('videorebuild.image_recovery.run_tool', side_effect=fake_tool):
        for _ in range(trials):
            started = time.perf_counter()
            evidence = validate_prefix(Path('synthetic.mp4'), raw, prefix,
                {'ffprobe': {'path': 'ffprobe'}, 'ffmpeg': {'path': 'ffmpeg'}}, 30)
            elapsed.append(time.perf_counter() - started)
            if not evidence['ok']:
                raise AssertionError(evidence['reason'])
    return result(elapsed, packets=count,
                  scope='Python packet hashing, JSON parsing and exact timing; subprocesses stubbed')


def manifest_backfill(trials: int) -> dict:
    count = 2_000
    elapsed = []
    with tempfile.TemporaryDirectory(prefix='videorebuild-benchmark-') as directory:
        with Case(Path(directory) / 'case') as case:
            detail = json.dumps({'outputs': [], 'padding': 'X' * 8192})
            case.db.executemany('INSERT INTO jobs VALUES(?,?,?,?,?)',
                (('fragmented', str(i), 'blocked', detail, 0.0) for i in range(count)))
            case.db.commit()
            for _ in range(trials):
                started = time.perf_counter()
                _backfill_fragment_manifests(case, SimpleNamespace())
                elapsed.append(time.perf_counter() - started)
            tracemalloc.start()
            try:
                _backfill_fragment_manifests(case, SimpleNamespace())
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            unchanged = case.db.execute('SELECT COUNT(*) FROM jobs WHERE detail=?', (detail,)).fetchone()[0]
            if unchanged != count:
                raise AssertionError('manifest backfill changed blocked jobs')
    return result(elapsed, jobs=count, detail_padding_bytes=8192, peak_traced_bytes=peak,
                  scope='manifest startup over completed blocked jobs; Python allocations exclude setup')


def invoke(command: list[str], *, cwd: Path | None = None) -> None:
    completed = subprocess.run(command, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, timeout=120,
                               env={key: value for key, value in os.environ.items() if key != 'FFREPORT'})
    if completed.returncode:
        raise RuntimeError(f'{command!r} exited {completed.returncode}\n{completed.stderr}\n{completed.stdout}')


def encoded_payload(path: Path) -> bytes:
    from videorebuild.bmff import boxes, parse_movie

    raw = path.read_bytes()
    metadata = next(box for box in boxes(raw) if box.kind == b'moov')
    movie = parse_movie(raw[metadata.start:metadata.end])
    return b''.join(raw[chunk.offset:chunk.offset+chunk.size] for chunk in movie.chunks)


def cli_job(case: Path, status: str) -> dict:
    catalogue = json.loads((case / 'reports' / 'results.json').read_text())
    jobs = catalogue['jobs']
    if len(jobs) != 1 or jobs[0]['kind'] != 'ordinary' or jobs[0]['status'] != status:
        raise AssertionError(f'Expected one ordinary job with status {status}, got {jobs!r}')
    return jobs[0]


def cli_recovery(trials: int, tools: dict, *, strict=False, workers=None, retry=False) -> dict:
    from videorebuild.bmff import boxes, parse_movie
    from videorebuild.engine import groups_for

    elapsed, observations = [], []
    command = 'recover' if workers is not None or retry else 'run'
    flags = [] if strict else ['--reconstruct-only']
    if workers is not None:
        flags += ['--deep', '--search-workers', str(workers)]
    if retry:
        flags += ['--retry']
    with tempfile.TemporaryDirectory(prefix='videorebuild-cli-benchmark-') as directory:
        root = Path(directory)
        source = root / 'original.mp4'
        invoke([tools['ffmpeg']['path'], '-hide_banner', '-nostdin', '-loglevel', 'error',
                '-f', 'lavfi', '-i', 'testsrc2=size=160x96:rate=12:duration=2',
                '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=2',
                '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-threads', '1',
                '-bf', '0', '-g', '12', '-c:a', 'aac', '-b:a', '64k', '-shortest', str(source)], cwd=root)
        expected = encoded_payload(source)
        expected_digest = hashlib.sha256(expected).hexdigest()
        intake = ['--input', str(source)]
        inputs = [source]
        if command == 'recover':
            raw = source.read_bytes()
            metadata = next(box for box in boxes(raw) if box.kind == b'moov')
            movie = parse_movie(raw[metadata.start:metadata.end])
            groups = groups_for(movie)
            if len(groups) < 2:
                raise AssertionError('Scattered fixture requires multiple encoded extent groups')
            inputs = [root / f'disk-{i}.img' for i in range(2)]
            for i, image in enumerate(inputs):
                # Distribute payload extents without any intact mdat box or complete source.
                pieces = [raw[group.start:group.start+group.span] for group in groups[i::2]]
                image.write_bytes(b'Z' * 8192 + (movie.data if i == 0 else b'') +
                                  b''.join(b'Z' * 997 + piece for piece in pieces))
            intake = [arg for path in inputs for arg in ('--image', str(path))]
        input_digests = [file_sha256(path) for path in inputs]
        for trial in range(trials):
            case = root / f'case-{trial}'
            prefix = [sys.executable, '-P', '-m', 'videorebuild']
            case_args = ['--case', str(case), '--no-progress']
            retry_previous = None
            if command == 'recover':
                invoke([*prefix, 'scan', *case_args, *intake])
                if retry:
                    shallow = [*prefix, 'recover', *case_args, '--reconstruct-only']
                    invoke(shallow)
                    retry_previous = cli_job(case, 'unresolved')
                    invoke(shallow)
                    if cli_job(case, 'unresolved') != retry_previous:
                        raise AssertionError('A normal resume unexpectedly re-evaluated an unresolved job')
            argv = [command, *case_args, *(intake if command == 'run' else []), *flags]
            started = time.perf_counter()
            invoke([*prefix, *argv])
            elapsed.append(time.perf_counter() - started)

            status = 'unresolved' if retry else 'matched' if strict else 'reconstructed'
            job = cli_job(case, status)
            state = json.loads((case / 'run-status.json').read_text())
            if state['state'] != 'completed' or state['argv'] != argv:
                raise AssertionError('CLI receipt did not record the completed benchmark command')
            detail = job['detail']
            outputs = detail['outputs']
            media_digest = None
            expected_stage = 'scattered_extents' if workers is not None else 'whole_payload'
            if detail['stage'] != expected_stage or detail['decode_checked'] is not strict:
                raise AssertionError('CLI report did not record the expected recovery stage and validation mode')
            if retry:
                if (outputs or job['key'] != retry_previous['key'] or job['updated'] <= retry_previous['updated'] or
                        detail['run_key'] != retry_previous['detail']['run_key']):
                    raise AssertionError('--retry failed to re-evaluate the same unresolved job')
            else:
                if len(outputs) != 1 or encoded_payload(case / outputs[0]) != expected:
                    raise AssertionError('CLI output did not preserve the expected encoded bytes')
                media_digest = expected_digest
                validation = detail['candidates'][0]['validation']
                if not validation['ok']:
                    raise AssertionError('CLI report did not record successful validation')
                if strict:
                    for phase, name in (('decode', 'ffmpeg'), ('probe', 'ffprobe')):
                        if Path(validation[phase]['argv'][0]).resolve() != Path(tools[name]['path']):
                            raise AssertionError(f'CLI validation used an unexpected {name} executable')
                elif validation['reason'] != 'structural_reconstruction_only':
                    raise AssertionError('CLI report did not record structural-only validation')
            observation = dict(status=status, stage=detail['stage'], decode_checked=detail['decode_checked'],
                               outputs=len(outputs), encoded_sha256=media_digest)
            if workers is not None:
                discovery = detail['discovery']
                if (discovery['search_workers'] != workers or
                        discovery['discovery_sources_scanned'] != len(inputs)):
                    raise AssertionError(f'Deep recovery did not scan both sources with {workers} workers')
                observation.update(discovery_sources_scanned=discovery['discovery_sources_scanned'],
                                   search_workers=discovery['search_workers'])
            if retry:
                observation['unresolved_job_re_evaluated'] = True
            observations.append(observation)
        if [file_sha256(path) for path in inputs] != input_digests:
            raise AssertionError('CLI recovery changed its sources')
    scope = ('CLI startup, input scan, recovery, and reporting' if command == 'run' else
             'CLI startup, recovery of an already indexed case, and reporting')
    return result(elapsed, scope=scope, command=command, option_flags=flags, input_sha256=input_digests,
                  observations=observations)


def result(elapsed: list[float], **workload) -> dict:
    return {'seconds': elapsed, 'median_seconds': statistics.median(elapsed), **workload}


COMPONENTS = {'quick-screen': quick_screen, 'tier-gate': tier_gate,
              'scan': scan, 'catalogue': catalogue, 'packet-validation': packet_validation,
              'manifest-backfill': manifest_backfill}
CLI = {'cli-run-strict': partial(cli_recovery, strict=True),
       'cli-run-reconstruct-only': cli_recovery,
       'cli-recover-deep-serial': partial(cli_recovery, workers=1),
       'cli-recover-deep-parallel': partial(cli_recovery, workers=2),
       'cli-recover-retry': partial(cli_recovery, retry=True)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--scenario', choices=(*COMPONENTS, *CLI), action='append',
                           help='Repeat to select individual scenarios; default runs all')
    selection.add_argument('--suite', choices=('components', 'cli'), help='Run only one suite')
    parser.add_argument('--trials', type=int, default=5)
    parser.add_argument('--output', type=Path, help='Write JSON evidence here; default stdout')
    args = parser.parse_args()
    if args.trials < 1:
        parser.error('--trials must be positive')
    scenarios = list(dict.fromkeys(args.scenario or
                     {'components': COMPONENTS, 'cli': CLI, None: (*COMPONENTS, *CLI)}[args.suite]))
    tools = {}
    if any(name in CLI for name in scenarios):
        from videorebuild.validate import doctor

        tools = doctor()
        for tool in tools.values():
            executable = Path(tool['path']).resolve()
            tool.update(path=str(executable), sha256=file_sha256(executable))
    modules = Path(videorebuild.__file__).resolve().parent
    native = getattr(sys.modules.get('videorebuild._native'), '__file__', None)
    evidence = {'python': sys.version, 'platform': platform.platform(), 'version': videorebuild.__version__,
        'source_sha256': {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                          for path in sorted(modules.glob('*.py'))},
        'native_sha256': file_sha256(Path(native)) if native else None,
        'tools': tools,
        'scenarios': {name: CLI[name](args.trials, tools) if name in CLI else COMPONENTS[name](args.trials)
                      for name in scenarios}}
    rendered = json.dumps(evidence, indent=2) + '\n'
    if args.output:
        args.output.write_text(rendered, encoding='utf-8')
    else:
        print(rendered, end='')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
