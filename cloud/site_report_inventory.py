"""Inventory account-visible BCER files without downloading document contents.

Metadata and comparison results stay in the owner's private catalog. A matching
receipt establishes prior reading of that path/mtime/size, not field completeness.
"""
import argparse
import base64
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import PurePosixPath
import re
import time
import zlib

from bcer_client import BCERClient, SourceError
import private_report_store as store

PREFIX = 'site-inventory/20261207/'
READ_PREFIX = 'full-read/20261130/'
SHARDS = 4
MAX_DATABASE_BYTES = 3_500_000_000
OFFICE = {'.doc', '.docx', '.rtf', '.odt', '.ppt', '.pptx', '.xls', '.xlsx', '.xlsm', '.ods', '.txt'}
IMAGES = {'.tif', '.tiff', '.png', '.jpg', '.jpeg', '.bmp', '.gif'}
ARCHIVES = {'.zip', '.7z', '.rar', '.gz', '.tar'}
OLD_FILTER = re.compile(r'_(?:COMP|FRAC|STIM|PERF)(?:_|\.)', re.I)
store.PREFIX = PREFIX


def now():
    return datetime.now(timezone.utc).isoformat()


def query(sql, args):
    rows = store.pipeline([(sql, tuple(args))])[0]
    return [[c.get('value') for c in row] for row in rows]


def catalog_records(prefix):
    cursor = ''
    while True:
        rows = query('SELECT result_key,result_json FROM project_results WHERE project_id=? AND result_key LIKE ? AND result_key>? ORDER BY result_key LIMIT 100',
                     [store.PROJECT, prefix+'%', cursor])
        if not rows:
            return
        for key, body in rows:
            yield key, json.loads(body)
        cursor = rows[-1][0]


def check_space():
    count = int(query('PRAGMA page_count', [])[0][0])
    size = int(query('PRAGMA page_size', [])[0][0])
    if count*size >= MAX_DATABASE_BYTES:
        raise RuntimeError('Private metadata storage budget reached')


def listing(client, folder, records=None):
    if records is None:
        reply = client.post('GetFileSubTree', {'subFolderPath': folder})
        records = reply.get('FilesList')
        if not isinstance(records, list):
            raise SourceError('file_listing_missing')
        for key in ('TotalCount', 'TotalFileCount', 'TotalFiles'):
            if isinstance(reply.get(key), int) and reply[key] > len(records):
                raise SourceError('listing_pagination_requires_review')
    rows = []
    seen = set()
    for r in records:
        path = client.full_path(r)
        if not path.startswith('/') or '..' in PurePosixPath(path).parts:
            raise SourceError('unexpected_directory_path')
        if folder != '/' and str(PurePosixPath(path).parent) != folder.rstrip('/'):
            raise SourceError('nonchild_directory_entry')
        if path in seen:
            raise SourceError('duplicate_directory_entry')
        seen.add(path)
        try:
            modified = client.iso_date(r.get('LastModified'))
        except SourceError:
            modified = None
        try:
            size = int(r['Size']) if r.get('Size') is not None else None
        except (ValueError, TypeError):
            size = None
        rows.append([path, bool(r.get('IsFolder')), size, modified])
    return rows


def dir_key(owner, path):
    return 'dir/'+str(owner)+'/'+hashlib.sha256(path.encode()).hexdigest()


def persist_listing(owner, path, rows):
    key = dir_key(owner, path)
    raw = store.encode(rows).encode()
    packed = base64.b64encode(zlib.compress(raw, 9)).decode()
    manifest = dict(path=path, scanned_at=now(), entries=len(rows),
                    files=sum(not r[1] for r in rows), sha256=hashlib.sha256(raw).hexdigest())
    if len(packed) <= 48000:
        manifest['entries_zlib_base64'] = packed
    else:
        pieces = [packed[i:i+48000] for i in range(0, len(packed), 48000)]
        manifest['parts'] = len(pieces)
        manifest['part_prefix'] = 'listing/'+key.split('/', 1)[1]+'/'
        store.write([(manifest['part_prefix']+str(i), p) for i, p in enumerate(pieces)])
    store.write([(key, manifest)])
    return manifest


def unpack(manifest):
    packed = manifest.get('entries_zlib_base64')
    if packed is None:
        pieces = [store.get(manifest['part_prefix']+str(i)) for i in range(manifest['parts'])]
        if any(not isinstance(p, str) for p in pieces):
            raise ValueError('Missing inventory checkpoint part')
        packed = ''.join(pieces)
    raw = zlib.decompress(base64.b64decode(packed))
    if hashlib.sha256(raw).hexdigest() != manifest['sha256']:
        raise ValueError('Inventory checksum mismatch')
    rows = json.loads(raw)
    if len(rows) != manifest['entries'] or sum(not r[1] for r in rows) != manifest['files']:
        raise ValueError('Inventory count mismatch')
    return rows


def plan():
    existing = store.get('plan')
    if existing:
        if existing['shards'] != SHARDS:
            raise ValueError('Inventory shard count changed')
        print('Existing inventory plan resumed', flush=True)
        return
    check_space()
    client = BCERClient(delay=1.0)
    roots = listing(client, '/', client.login())
    persist_listing('plan', '/', roots)
    seeds = []
    for path, isdir, _, _ in roots:
        if not isdir:
            continue
        try:
            rows = listing(client, path)
        except SourceError:
            # A root listing failure must not hide other accessible trees.
            seeds.append(path)
            continue
        persist_listing('plan', path, rows)
        seeds.extend(r[0] for r in rows if r[1])
    if len(seeds) != len(set(seeds)):
        raise ValueError('Overlapping inventory seeds')
    shards = [[] for _ in range(SHARDS)]
    for path in seeds:
        shards[int(hashlib.sha256(path.encode()).hexdigest(), 16) % SHARDS].append(path)
    store.write([('seeds/'+str(i), sorted(paths)) for i, paths in enumerate(shards)])
    store.write([('plan', dict(created_at=now(), shards=SHARDS, roots=[r[0] for r in roots if r[1]],
                              seed_counts=list(map(len, shards)), scope='All files recursively visible to the authenticated account. No filename, extension, well or formation filter.',
                              document_policy='All PDF files; Office documents, images, archives and data files counted separately. Archive members are not enumerated.',
                              receipt_policy='Exact path, source modification timestamp and byte size. No new document content downloads.',
                              storage_budget_bytes=MAX_DATABASE_BYTES))])
    print('Inventory plan saved privately; shards', SHARDS, 'seeds', len(seeds), flush=True)


def crawl(shard, seconds):
    if not store.get('plan'):
        raise ValueError('Missing inventory plan')
    client = BCERClient(delay=1.0)
    client.login()
    pending = list(reversed(store.get('seeds/'+str(shard))))
    seen = set()
    failed = []
    files = 0
    completed = 0
    deadline = time.monotonic()+seconds
    while pending and time.monotonic()<deadline:
        path = pending.pop()
        if path in seen:
            raise ValueError('Repeated directory in inventory traversal')
        seen.add(path)
        if completed % 100 == 0:
            check_space()
        saved = store.get(dir_key(shard, path))
        try:
            if saved:
                rows = unpack(saved)
            else:
                rows = listing(client, path)
                persist_listing(shard, path, rows)
        except SourceError as exc:
            failed.append(path)
            store.write([('error/'+str(shard)+'/'+hashlib.sha256(path.encode()).hexdigest(),
                          dict(path=path, error=str(exc), checked_at=now()))])
            continue
        pending.extend(r[0] for r in reversed(rows) if r[1])
        completed += 1
        files += sum(not r[1] for r in rows)
        if completed % 100 == 0:
            store.write([('progress/'+str(shard), dict(status='running', scanned_directories=completed,
                         discovered_files=files, pending_directories=len(pending), failed_directories=len(failed), updated_at=now()))])
            print('Shard', shard, 'directories', completed, 'files', files, flush=True)
    status = 'complete' if not pending and not failed else 'incomplete'
    store.write([('progress/'+str(shard), dict(status=status, scanned_directories=completed,
                 discovered_files=files, pending_directories=len(pending), failed_directories=len(failed), updated_at=now()))])
    print('Shard', shard, status, 'directories', completed, 'files', files, flush=True)
    if status != 'complete':
        raise SystemExit(2)


def receipt_index():
    receipts = {}
    known_paths = set()
    cursor = ''
    prefix = READ_PREFIX+'report/'
    while True:
        rows = query("SELECT result_key,json_extract(result_json,'$.path'),json_extract(result_json,'$.state') FROM project_results WHERE project_id=? AND result_key LIKE ? AND length(result_key)=CAST(? AS INTEGER) AND result_key>? ORDER BY result_key LIMIT 1000",
                     [store.PROJECT, prefix+'%', str(len(prefix)+64), cursor])
        if not rows:
            break
        for key, path, state in rows:
            receipts[key] = state
            known_paths.add(path)
        cursor = rows[-1][0]
    if not receipts:
        raise ValueError('Extraction receipt index is empty')
    return receipts, known_paths


def read_state(row, receipts, known_paths):
    path, _, size, modified = row
    if size is None or modified is None:
        return 'metadata_unknown'
    key = READ_PREFIX+'report/'+hashlib.sha256(store.encode([path, modified, size]).encode()).hexdigest()
    state = receipts.get(key)
    if state == 'processed':
        return 'complete'
    if state == 'processed_with_page_gaps':
        return 'partial'
    if state in ('known_damaged_source', 'unreadable_all_pages'):
        return 'damaged_or_unreadable'
    if state:
        return 'other_receipt_state'
    return 'source_changed' if path in known_paths else 'not_read'


def family(row):
    name = PurePosixPath(row[0]).name.upper()
    name = re.sub(r'[_ ]REVISED\d*', '', name)
    name = re.sub(r'_INITIAL(?: COMP)?(?=\.[^.]+$)', '', name)
    name = re.sub(r'(?:[_ -]+RESUBMIT(?:TED)?|(?<=\d)V\d+)(?=\.[^.]+$)', '', name)
    return name


def summarize():
    plan_info = store.get('plan')
    if not plan_info:
        raise ValueError('Missing inventory plan')
    progress = [store.get('progress/'+str(i)) for i in range(SHARDS)]
    receipts, known_paths = receipt_index()
    total = Counter(files=0, declared_file_bytes=0, unknown_file_size=0, superseded_pdf_versions=0)
    categories = Counter()
    extensions = Counter()
    all_pdf_states = Counter()
    latest_pdf_states = Counter()
    latest_old_filter_states = Counter()
    all_office_states = Counter()
    types = Counter()
    visited = set()
    discovered_dirs = set(plan_info['roots'])
    for _, manifest in catalog_records(PREFIX+'dir/'):
        path = manifest['path']
        if path in visited:
            raise ValueError('Directory checkpoint overlap')
        visited.add(path)
        rows = unpack(manifest)
        pdf_groups = {}
        for r in rows:
            if r[1]:
                discovered_dirs.add(r[0])
                continue
            ext = PurePosixPath(r[0]).suffix.lower() or '(none)'
            extensions[ext] += 1
            total['files'] += 1
            if r[2] is not None:
                total['declared_file_bytes'] += r[2]
            else:
                total['unknown_file_size'] += 1
            category = 'pdf' if ext=='.pdf' else 'office_and_text' if ext in OFFICE else 'image' if ext in IMAGES else 'archive' if ext in ARCHIVES else 'other_data_and_files'
            categories[category] += 1
            if ext == '.pdf':
                all_pdf_states[read_state(r, receipts, known_paths)] += 1
                pdf_groups.setdefault(family(r), []).append(r)
                match = re.match(r'^\d+_([^_ .]+)', PurePosixPath(r[0]).name)
                types[match[1].upper() if match else '(other_filename)'] += 1
            elif ext in OFFICE:
                all_office_states[read_state(r, receipts, known_paths)] += 1
        for group in pdf_groups.values():
            if any(r[3] is None for r in group):
                current = group
                total['version_groups_missing_timestamp'] += 1
            else:
                newest = max(r[3] for r in group)
                current = [r for r in group if r[3]==newest]
            total['superseded_pdf_versions'] += len(group)-len(current)
            if len(current)>1:
                total['version_tie_groups'] += 1
            for r in current:
                state = read_state(r, receipts, known_paths)
                latest_pdf_states[state] += 1
                if OLD_FILTER.search(PurePosixPath(r[0]).name):
                    latest_old_filter_states[state] += 1
    missing_dirs = discovered_dirs-visited
    traversal_complete = all(p and p['status']=='complete' for p in progress) and not missing_dirs
    summary = dict(status='complete' if traversal_complete else 'partial', created_at=now(),
                   scan_started_at=plan_info['created_at'], scope=plan_info['scope'],
                   directories_scanned=len(visited), known_directories_not_scanned=len(missing_dirs),
                   shard_progress=progress, **total, file_categories=dict(categories), extensions=dict(extensions),
                   pdf_all_versions=dict(all_pdf_states), pdf_latest_candidates=dict(latest_pdf_states),
                   latest_previous_four_types=dict(latest_old_filter_states), office_and_text=dict(all_office_states),
                   pdf_filename_types=dict(types.most_common(100)),
                   pdf_filename_types_other_count=sum(v for _, v in types.most_common()[100:]),
                   matched_receipt_count=len(receipts),
                   limits=['Inventory reflects account-visible listings over a scan interval, not a simultaneous website snapshot.',
                           'Exact metadata matching verifies previous reading, not complete stage/cluster extraction or new byte hashes.',
                           'All PDFs are counted regardless of topic; Office/text, images and archives are separate. Archive members are unknown.',
                           'Revision grouping removes only explicit supported revision markers within the same folder. Different dates/events remain separate.',
                           'Missing directories or failed shards mean all reported totals are lower bounds.'])
    assert sum(all_pdf_states.values()) == categories['pdf']
    assert sum(latest_pdf_states.values())+total['superseded_pdf_versions'] == categories['pdf']
    store.write([('summary', summary)])
    print(json.dumps({k:summary[k] for k in ('status','directories_scanned','known_directories_not_scanned','files','file_categories','pdf_all_versions','pdf_latest_candidates')}, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--phase', choices=['plan', 'crawl', 'summary'], required=True)
    p.add_argument('--shard', type=int, choices=range(SHARDS))
    p.add_argument('--seconds', type=int, default=16500)
    args = p.parse_args()
    if args.phase == 'plan':
        plan()
    elif args.phase == 'crawl':
        if args.shard is None:
            p.error('--shard is required for crawl')
        crawl(args.shard, args.seconds)
    else:
        summarize()

