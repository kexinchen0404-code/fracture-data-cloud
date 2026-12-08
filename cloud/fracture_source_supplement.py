"""Source recovery for missing stage/cluster fields; no numerical imputation."""
import argparse
import base64
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import tempfile
import time
import zlib

import site_report_inventory as inventory
import read_report_pages as reader
from bcer_client import BCERClient, SourceError
import private_report_store as store

PREFIX='fracture-supplement/20261208/'
GROUPS=4
EXTRA_NAMES=re.compile(r'_(?:PST|FTLR)(?:_|\.)|pressure|flowback|fractur|perforat|stimulat|completion',re.I)
TAGS={
    'stage_cluster':r'perforat|\bcluster\b|frac(?:ture)?\s+stage|interval\s*(?:number|#)',
    'fracture_pressure':r'\bISIP\b|break\s*down\s+pressure|treat(?:ing|ment)\s+pressure',
    'fdi_candidate':r'frac[- ]?hit|fracture[- ]driven|offset.{0,60}pressure|pressure.{0,60}offset',
    'formation':r'\b(?:upper|middle|lower)\s+montney\b',
    'energizer':r'liquid\s+nitrogen|\bnitrogen\b|carbon\s+dioxide|\b(?:N2|CO2)\b',
    'fluid_proppant':r'proppant|total\s+(?:fluid|slurry)|fluid\s+(?:pumped|volume)',
    'flowback':r'flow\s*back|two[- ]phase|return.{0,15}fluid',
    'tubular':r'\b(?:casing|tubing)\b',
    'timing':r'(?:frac|treat(?:ment)?|pump|shut[- ]?in).{0,25}(?:start|end|time|date)',
}


def now():return datetime.now(timezone.utc).isoformat()


def at(prefix, method, *args):
    old=store.PREFIX
    try:
        store.PREFIX=prefix
        return method(*args)
    finally:store.PREFIX=old


def well_id(path):
    m=re.search(r'/WellData/\d+-\d+/\d+-\d+/(\d+)(?:/|$)',path)
    return str(int(m[1])) if m else None


def make_plan():
    store.PREFIX=inventory.PREFIX
    summary=store.get('summary')
    if not summary or summary['status']!='complete':raise ValueError('Full inventory not complete')
    if at(PREFIX,store.get,'plan'):
        print('Existing source supplement plan retained',flush=True);return
    config=at(inventory.READ_PREFIX,store.get,'scope')
    request=at(PREFIX,store.get,'request') or {}
    priority=set(map(str,request.get('priority_wells',[])))
    official=set(Path(__file__).with_name('structured_wells.txt').read_text().split())
    receipts,known_paths=inventory.receipt_index()
    queues={i:[] for i in range(GROUPS)};counts=Counter();core_wells=set();native_wells=set()
    for _,manifest in inventory.catalog_records(inventory.PREFIX+'dir/'):
        families=defaultdict(list)
        for row in inventory.unpack(manifest):
            if not row[1] and PurePosixPath(row[0]).suffix.lower()=='.pdf':families[inventory.family(row)].append(row)
        for family,rows in families.items():
            if any(r[3] is None for r in rows):
                counts['version_metadata_unknown']+=len(rows);continue
            latest=max(r[3] for r in rows);latest_rows=[r for r in rows if r[3]==latest]
            for row in latest_rows:
                state=inventory.read_state(row,receipts,known_paths)
                if state=='complete':continue
                name=PurePosixPath(row[0]).name
                core=bool(inventory.OLD_FILTER.search(name))
                if core:counts['core_'+state]+=1
                if config['superseded_paths'].get(row[0])==row[3]:
                    counts['explicitly_superseded_excluded']+=1;continue
                if state not in ('not_read','source_changed'):
                    counts['existing_gap_or_other_state_retained']+=1;continue
                if not core and not EXTRA_NAMES.search(name):
                    counts['other_pdf_native_search_deferred']+=1;continue
                wa=well_id(row[0])
                if wa is None:
                    counts['well_identity_unresolved']+=1;continue
                lane='core' if core else 'native_priority'
                item=dict(wa=wa,path=row[0],modified=row[3],bytes=row[2],lane=lane,
                          previous_state=state,version_tie=len(latest_rows)>1,
                          priority=0 if wa in priority else 1 if wa in official else 2)
                queues[int(wa)%GROUPS].append(item)
                counts['queued_'+lane]+=1
                (core_wells if core else native_wells).add(wa)
    store.PREFIX=PREFIX
    groups={}
    for group,items in queues.items():
        items.sort(key=lambda x:(x['lane']!='core',x['priority'],int(x['wa']),x['path']))
        parts=list(store.chunks(items))
        store.write([('queue/'+str(group)+'/'+str(i),p) for i,p in enumerate(parts)])
        groups[str(group)]=dict(parts=len(parts),reports=len(items))
    plan=dict(created_at=now(),counts=dict(counts),groups=groups,core_wells=len(core_wells),native_priority_wells=len(native_wells),
              task_requirements_key='project/task-mainline',inventory_snapshot=summary['created_at'],
              method='Unmatched current core reports: native text plus OCR. Other priority pressure/flowback/name-hinted reports: native text first, explicit OCR backlog.',
              evidence_policy='Page text and keyword hits are source candidates, not confirmed frac-hit or validated stage/cluster measurements.',
              held_sha256=config['held_sha256'],numerical_imputation=False)
    store.write([('plan',plan)])
    print(json.dumps(dict(counts=counts,groups=groups,core_wells=len(core_wells),native_priority_wells=len(native_wells))),flush=True)


def database():
    db=sqlite3.connect(':memory:')
    db.executescript('''CREATE TABLE pages(path TEXT,page INTEGER,source TEXT,chars INTEGER,chart TEXT);
    CREATE TABLE evidence(path TEXT,page INTEGER,stage TEXT,field TEXT,value REAL,unit TEXT,literal TEXT,source TEXT,identity TEXT);
    CREATE TABLE points(path TEXT,page INTEGER,stage TEXT,point TEXT);
    CREATE TABLE source_text(page INTEGER PRIMARY KEY,source TEXT,body TEXT);''')
    return db


def save_text(db,ref):
    pending=[];size=0;part=0;parts=[];tag_counts=Counter();coverage=Counter()
    def flush():
        nonlocal pending,size,part
        if not pending:return
        raw=store.encode(pending).encode();packed=base64.b64encode(zlib.compress(raw,9)).decode()
        value=dict(codec='zlib-json-utf8-base64',sha256=hashlib.sha256(raw).hexdigest(),data=packed)
        assert json.loads(zlib.decompress(base64.b64decode(packed)))==pending
        store.write([(ref+'/source-text/'+str(part),value)])
        parts.append(value['sha256']);part+=1;pending=[];size=0
    for page,source,body in db.execute('SELECT page,source,body FROM source_text ORDER BY page'):
        coverage[source]+=1
        tags=[tag for tag,pattern in TAGS.items() if re.search(pattern,body,re.I)]
        tag_counts.update(tags)
        for n,start in enumerate(range(0,max(1,len(body)),6000)):
            row=[page,source,n,body[start:start+6000],tags]
            width=len(store.encode(row).encode())+1
            if size+width>32000:flush()
            pending.append(row);size+=width
    flush()
    return dict(parts=part,part_hashes=parts,page_sources=dict(coverage),candidate_page_tags=dict(tag_counts),
                note='Full text segments; candidate tags do not establish scientific identity or interaction.')


def run(group,seconds):
    store.PREFIX=PREFIX
    plan=store.get('plan');g=plan['groups'][str(group)]
    previous=store.get('progress/'+str(group))
    if previous and previous.get('state')=='queue_finished':
        print('Group already finished',group,flush=True);return
    work=[row for i in range(g['parts']) for row in store.get('queue/'+str(group)+'/'+str(i))]
    assert len(work)==g['reports']
    client=BCERClient(delay=1.0);client.login();reader.BLOCKED.update(plan['held_sha256'])
    counts=Counter();deadline=time.monotonic()+seconds;folders={};finished=0
    for i,item in enumerate(work):
        if time.monotonic()>=deadline:break
        if i%10==0:inventory.check_space()
        source_key=inventory.READ_PREFIX+'report/'+hashlib.sha256(store.encode([item['path'],item['modified'],item['bytes']]).encode()).hexdigest()
        ref=source_key[len(inventory.READ_PREFIX):]
        saved=store.get(ref)
        if saved and saved.get('text_archive_verified'):
            counts[saved['state']]+=1;finished+=1;continue
        folder=str(PurePosixPath(item['path']).parent)
        try:
            if folder not in folders:folders[folder]={r['full_path']:r for r in client.list_folder(folder) if not r.get('IsFolder')}
            record=folders[folder].get(item['path'])
            if record is None or client.iso_date(record['LastModified'])!=item['modified'] or int(record['Size'])!=item['bytes']:
                counts['source_metadata_changed']+=1
                store.write([('exception/'+ref.split('/')[-1],dict(item=item,status='source_metadata_changed',checked_at=now()))])
                continue
            db=database()
            try:
                with tempfile.TemporaryDirectory() as scratch:
                    sink=lambda page,source,body:db.execute('INSERT INTO source_text VALUES (?,?,?)',(page,source,body))
                    sha,n,state=reader.read_pdf(db,item['wa'],record,client,Path(scratch)/'report.pdf',
                                               page_sink=sink,native_only=item['lane']!='core')
                assert db.execute('SELECT COUNT(*) FROM pages').fetchone()[0]==n
                assert db.execute('SELECT COUNT(*) FROM source_text').fetchone()[0]==n
                manifest=store.save_report(db,record,client,item['wa'],sha,n,state)
                text_info=save_text(db,ref)
                assert sum(text_info['page_sources'].values())==n
                manifest.update(source_text=text_info,text_archive_verified=True,lane=item['lane'],
                                inventory_source=item,verified_at=now(),parameter_review='candidate_requires_well_event_stage_cluster_validation')
                store.write([(ref,manifest)])
                assert store.get(ref)==manifest
                counts[state]+=1;finished+=1
                print('Report stored',group,finished,'/',len(work),'state',state,'pages',n,flush=True)
            finally:db.close()
        except Exception as exc:
            counts['failed_attempt']+=1
            store.write([('exception/'+ref.split('/')[-1],dict(item=item,status='failed_attempt',error_class=type(exc).__name__,checked_at=now()))])
        store.write([('progress/'+str(group),dict(state='running',queued_reports=len(work),finished_reports=finished,counts=dict(counts),checked_at=now()))])
    state='queue_finished' if finished==len(work) else 'remaining_reports'
    store.write([('progress/'+str(group),dict(state=state,queued_reports=len(work),finished_reports=finished,counts=dict(counts),checked_at=now()))])
    print('Group',group,state,finished,'/',len(work),flush=True)
    if state!='queue_finished':raise SystemExit(2)


def summarize():
    store.PREFIX=PREFIX
    plan=store.get('plan');progress=[store.get('progress/'+str(i)) for i in range(GROUPS)]
    counts=Counter();tags=Counter();page_sources=Counter();reports=0;evidence=0
    def manifests():
        cursor=''
        prefix=PREFIX+'report/'
        while True:
            rows=inventory.query('SELECT result_key,result_json FROM project_results WHERE project_id=? AND result_key LIKE ? AND length(result_key)=CAST(? AS INTEGER) AND result_key>? ORDER BY result_key LIMIT 500',
                                 [store.PROJECT,prefix+'%',str(len(prefix)+64),cursor])
            if not rows:return
            for key,body in rows:yield key,json.loads(body)
            cursor=rows[-1][0]
    for key,m in manifests():
        if not m.get('text_archive_verified'):continue
        reports+=1;counts[m['state']]+=1;tags.update(m['source_text']['candidate_page_tags']);page_sources.update(m['source_text']['page_sources'])
        evidence+=m['counts']['evidence']
    value=dict(created_at=now(),state='queue_finished' if all(p and p['state']=='queue_finished' for p in progress) else 'partial',
               queued_reports=sum(g['reports'] for g in plan['groups'].values()),saved_reports=reports,report_states=dict(counts),
               page_sources=dict(page_sources),candidate_page_tags=dict(tags),candidate_evidence=evidence,progress=progress,
               task_requirements_key='project/task-mainline',numerical_imputation=False,
               scope='Missing core reports and priority pressure/flowback/name-hinted PDFs only. Other editable-PDF search remains separate.',
               complete_stage_cluster_extraction=False,workbook_merged=False,
               note='Stored source text prepares missing-field recovery. OCR-pending pages, source gaps and candidate identities remain explicit.')
    store.write([('summary',value)]);print(json.dumps(value),flush=True)


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--phase',choices=['plan','run','summary'],required=True)
    p.add_argument('--group',type=int,choices=range(GROUPS));p.add_argument('--seconds',type=int,default=16500);a=p.parse_args()
    if a.phase=='plan':make_plan()
    elif a.phase=='run':
        if a.group is None:p.error('--group required')
        run(a.group,a.seconds)
    else:summarize()

