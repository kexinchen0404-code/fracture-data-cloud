"""Source recovery for missing stage/cluster fields; no numerical imputation."""
import argparse
import base64
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
import tempfile
import time
import traceback
import zlib

import site_report_inventory as inventory
import read_report_pages as reader
from bcer_client import BCERClient, SourceError
import private_report_store as store

PREFIX='fracture-supplement/20261208/'
GROUPS=4
SOURCE_PREFIX=PREFIX
OCR_PREFIX='fracture-ocr/20261211/'
FOCUS_PREFIX=os.environ.get('BCER_FOCUS_PREFIX','stage-cluster-focused/20261211/')
DEEP_PREFIX='stage-cluster-complete/20261211/'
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


def manifests(prefix):
    cursor='';key_prefix=prefix+'report/'
    while True:
        rows=inventory.query('SELECT result_key,result_json FROM project_results WHERE project_id=? AND result_key LIKE ? AND length(result_key)=CAST(? AS INTEGER) AND result_key>? ORDER BY result_key LIMIT 200',
                             [store.PROJECT,key_prefix+'%',str(len(key_prefix)+64),cursor])
        if not rows:return
        for key,body in rows:yield key,json.loads(body)
        cursor=rows[-1][0]


def hash_index(ref,hashes):
    if len(hashes)<=256:return dict(part_hashes=hashes)
    batches=[hashes[i:i+256] for i in range(0,len(hashes),256)]
    store.write([(ref+'/source-hashes/'+str(i),part) for i,part in enumerate(batches)])
    return dict(part_hashes_parts=len(batches),part_hashes_prefix=ref+'/source-hashes/')


def recover_archive(ref,manifest,item):
    # The old writer saved every text block before its oversized final index.
    # Recover only if all pages/segments reconcile; otherwise read the source again.
    rows_by_page={};hashes={};tag_counts=Counter();coverage=Counter()
    for key,v in inventory.catalog_records(PREFIX+ref+'/source-text/'):
        part=int(key.rsplit('/',1)[-1]);raw=zlib.decompress(base64.b64decode(v['data']))
        assert hashlib.sha256(raw).hexdigest()==v['sha256']
        hashes[part]=v['sha256']
        for page,source,segment,body,tags in json.loads(raw):
            if page not in rows_by_page:rows_by_page[page]=[source,{},tags]
            saved_source,segments,saved_tags=rows_by_page[page]
            assert source==saved_source and tags==saved_tags and segment not in segments
            segments[segment]=body
    if not hashes or set(hashes)!=set(range(len(hashes))):return None
    if set(rows_by_page)!=set(range(1,manifest['page_count']+1)):return None
    page_receipts={}
    for part in range(1,manifest['parts']['pages']+1):
        for page,source,chars,chart in store.get(ref+'/pages/'+str(part)):
            assert page not in page_receipts
            page_receipts[page]=(source,chars)
    if set(page_receipts)!=set(rows_by_page):return None
    for page,(source,segments,tags) in rows_by_page.items():
        if set(segments)!=set(range(len(segments))):return None
        body=''.join(segments[i] for i in range(len(segments)))
        if page_receipts[page]!=(source,len(body.strip())):return None
        coverage[source]+=1;tag_counts.update(tags)
    text_info=dict(parts=len(hashes),page_sources=dict(coverage),candidate_page_tags=dict(tag_counts),
                   **hash_index(ref,[hashes[i] for i in range(len(hashes))]))
    manifest.update(source_text=text_info,text_archive_verified=True,lane=item['lane'],inventory_source=item,
                    verified_at=now(),archive_recovered=True,parameter_review='candidate_requires_well_event_stage_cluster_validation')
    store.write([(ref,manifest)])
    assert store.get(ref)==manifest
    return manifest


def make_ocr_plan():
    store.PREFIX=PREFIX
    if store.get('plan'):
        print('Existing priority OCR plan retained',flush=True);return
    original=at(SOURCE_PREFIX,store.get,'plan');queues={i:[] for i in range(GROUPS)};pages=0
    for key,m in manifests(SOURCE_PREFIX):
        if not m.get('text_archive_verified'):continue
        pending=m['source_text']['page_sources'].get('ocr_pending',0)
        tags=m['source_text']['candidate_page_tags'];item=m['inventory_source']
        if not pending or not (item['priority']==0 or any(tags.get(t,0) for t in ('stage_cluster','fracture_pressure','fdi_candidate'))):continue
        item=dict(item,lane='ocr_priority',expected_source_sha256=m['source_sha256'],source_manifest=key,pending_pages=pending)
        queues[int(item['wa'])%GROUPS].append(item);pages+=pending
    groups={}
    for group,items in queues.items():
        items.sort(key=lambda x:(x['priority'],x['pending_pages'],int(x['wa']),x['path']))
        parts=list(store.chunks(items));store.write([('queue/'+str(group)+'/'+str(i),p) for i,p in enumerate(parts)])
        groups[str(group)]=dict(parts=len(parts),reports=len(items))
    plan=dict(created_at=now(),groups=groups,held_sha256=original['held_sha256'],pending_ocr_pages=pages,
              task_requirements_key='project/task-mainline',method='OCR pages missing native text in current stage cohort or source-tagged fracture/perforation/FDI reports.',
              source_prefix=SOURCE_PREFIX,numerical_imputation=False)
    store.write([('plan',plan)]);print(json.dumps(dict(groups=groups,pending_ocr_pages=pages)),flush=True)


def diagnose(group):
    """Inspect unresolved source containers without claiming readable pages."""
    store.PREFIX=PREFIX
    completed={key for key,m in manifests(PREFIX) if m.get('text_archive_verified')}
    work=[(key,e) for key,e in inventory.catalog_records(PREFIX+'exception/')
          if key.replace('/exception/','/report/') not in completed and int(e['item']['wa'])%GROUPS==group]
    if not work:return
    client=BCERClient(delay=1.0);client.login()
    for key,e in work:
        item=e['item'];result=dict(item=item,checked_at=now(),state='source_diagnosis_only')
        try:
            folder=str(PurePosixPath(item['path']).parent)
            record=next(r for r in client.list_folder(folder) if r.get('full_path')==item['path'])
            if client.iso_date(record['LastModified'])!=item['modified'] or int(record['Size'])!=item['bytes']:raise ValueError('source_metadata_changed')
            with tempfile.TemporaryDirectory() as scratch:
                path=Path(scratch)/'report.pdf';receipt=client.download(record,path)
                result.update(source_sha256=receipt['sha256'],bytes=item['bytes'])
                with path.open('rb') as f:header=f.read(1024)
                result['container']='pdf' if b'%PDF-' in header else 'ole_compound' if header.startswith(bytes.fromhex('d0cf11e0a1b11ae1')) else 'zip_container' if header.startswith(b'PK\x03\x04') else 'unknown_non_pdf'
                info=subprocess.run(['pdfinfo',str(path)],capture_output=True,timeout=60)
                count=re.search(rb'^Pages:\s*(\d+)\s*$',info.stdout,re.M)
                result['poppler_pages']=int(count[1]) if count else None
                result['poppler_returncode']=info.returncode
                # An independent reader checks whether the PDF page tree is usable.
                code='import pypdfium2 as p,sys,json; d=p.PdfDocument(sys.argv[1]); print(json.dumps({"pages":len(d)})); d.close()'
                import sys
                other=subprocess.run([sys.executable,'-c',code,str(path)],capture_output=True,timeout=60)
                result['pdfium_returncode']=other.returncode
                result['pdfium_pages']=json.loads(other.stdout)['pages'] if other.returncode==0 else None
        except Exception as exc:
            result.update(state='diagnosis_failed',error_class=type(exc).__name__)
        store.write([('diagnosis/'+key.rsplit('/',1)[-1],result)])
        print('Source diagnosis',group,item['wa'],result.get('container'),result.get('poppler_pages'),result.get('pdfium_pages'),flush=True)


def make_focus_plan():
    store.PREFIX=PREFIX
    if store.get('plan'):return
    request=store.get('request')
    if not request or not request.get('reports'):raise ValueError('Missing source-grounded cluster queue')
    original=at(SOURCE_PREFIX,store.get,'plan');groups={}
    for group in range(GROUPS):
        items=[x for x in request['reports'] if int(x['wa'])%GROUPS==group]
        items.sort(key=lambda x:(len(x['selected_ocr_pages']),int(x['wa']),x['path']))
        parts=list(store.chunks(items));store.write([('queue/'+str(group)+'/'+str(i),p) for i,p in enumerate(parts)])
        groups[str(group)]=dict(parts=len(parts),reports=len(items))
    plan=dict(created_at=now(),groups=groups,held_sha256=original['held_sha256'],task_requirements_key='project/task-mainline',
              method='Complete remaining scanned pages while reusing SHA-matched text; eight workers; no cluster depths inferred from counts.' if PREFIX==DEEP_PREFIX else 'All native text plus targeted OCR of explicit cluster-count pages and neighbours; eight independent workers; no cluster depths inferred from counts.',
              selected_ocr_pages=sum(len(x['selected_ocr_pages']) for x in request['reports']),source_reports=len(request['reports']),
              target_wells=len({x['wa'] for x in request['reports']}),numerical_imputation=False)
    if PREFIX==DEEP_PREFIX:plan.update(additional_ocr_pages=sum(x['remaining_ocr_pages'] for x in request['reports']),expected_reused_pages=sum(x['reused_pages_expected'] for x in request['reports']))
    store.write([('plan',plan)]);print(json.dumps(plan),flush=True)


def cached_pages(item):
    key=item.get('reuse_text_manifest')
    if not key:return None
    m=at('',store.get,key)
    assert m['text_archive_verified'] and m['source_sha256']==item['expected_source_sha256']
    pages=defaultdict(dict);modes={}
    for i in range(m['source_text']['parts']):
        packed=at('',store.get,key+'/source-text/'+str(i));raw=zlib.decompress(base64.b64decode(packed['data']))
        assert hashlib.sha256(raw).hexdigest()==packed['sha256']
        for pg,mode,segment,body,tags in json.loads(raw):
            if mode not in ('native_text','ocr','blank_render'):continue
            assert segment not in pages[pg];pages[pg][segment]=body;modes[pg]=mode
    result={}
    for pg,segments in pages.items():
        assert set(segments)==set(range(len(segments)))
        result[pg]=(''.join(segments[i] for i in range(len(segments))),modes[pg])
    return result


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
    return dict(parts=part,**hash_index(ref,parts),page_sources=dict(coverage),candidate_page_tags=dict(tag_counts),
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
    cached={key[len(PREFIX):]:m for key,m in manifests(PREFIX)}
    for i,item in enumerate(work):
        if time.monotonic()>=deadline:break
        if i%10==0:inventory.check_space()
        source_key=inventory.READ_PREFIX+'report/'+hashlib.sha256(store.encode([item['path'],item['modified'],item['bytes']]).encode()).hexdigest()
        ref=source_key[len(inventory.READ_PREFIX):]
        saved=cached.get(ref)
        if saved and saved.get('text_archive_verified'):
            counts[saved['state']]+=1;finished+=1;continue
        folder=str(PurePosixPath(item['path']).parent)
        phase='recover_saved_archive'
        report_started=time.monotonic()
        try:
            if saved and saved.get('page_count') and PREFIX==SOURCE_PREFIX:
                recovered=recover_archive(ref,saved,item)
                if recovered:
                    counts[recovered['state']]+=1;finished+=1
                    print('Saved archive recovered',group,finished,'pages',recovered['page_count'],flush=True)
                    store.write([('progress/'+str(group),dict(state='running',queued_reports=len(work),finished_reports=finished,counts=dict(counts),checked_at=now()))])
                    continue
            phase='source_metadata'
            if folder not in folders:folders[folder]={r['full_path']:r for r in client.list_folder(folder) if not r.get('IsFolder')}
            record=folders[folder].get(item['path'])
            if record is None or client.iso_date(record['LastModified'])!=item['modified'] or int(record['Size'])!=item['bytes']:
                counts['source_metadata_changed']+=1
                store.write([('exception/'+ref.split('/')[-1],dict(item=item,status='source_metadata_changed',checked_at=now()))])
                continue
            db=database()
            try:
                previous_pages=cached_pages(item)
                with tempfile.TemporaryDirectory() as scratch:
                    phase='read_pdf'
                    sink=lambda page,source,body:db.execute('INSERT INTO source_text VALUES (?,?,?)',(page,source,body))
                    sha,n,state=reader.read_pdf(db,item['wa'],record,client,Path(scratch)/'report.pdf',
                                               page_sink=sink,native_only=item['lane']=='native_priority',
                                               selected_ocr_pages=set(item['selected_ocr_pages']) if 'selected_ocr_pages' in item else None,
                                               extract_vectors=PREFIX!=FOCUS_PREFIX,cached_pages=previous_pages,
                                               cached_source_sha=item.get('expected_source_sha256'))
                if item.get('expected_source_sha256') and sha!=item['expected_source_sha256']:raise ValueError('source_hash_changed')
                assert db.execute('SELECT COUNT(*) FROM pages').fetchone()[0]==n
                assert db.execute('SELECT COUNT(*) FROM source_text').fetchone()[0]==n
                phase='save_page_evidence'
                manifest=store.save_report(db,record,client,item['wa'],sha,n,state)
                phase='save_text'
                text_info=save_text(db,ref)
                assert sum(text_info['page_sources'].values())==n
                manifest.update(source_text=text_info,text_archive_verified=True,lane=item['lane'],
                                inventory_source=item,verified_at=now(),elapsed_seconds=round(time.monotonic()-report_started,3),
                                reused_text_pages=len(previous_pages or {}),
                                parameter_review='candidate_requires_well_event_stage_cluster_validation')
                phase='save_manifest'
                store.write([(ref,manifest)])
                assert store.get(ref)==manifest
                counts[state]+=1;finished+=1
                print('Report stored',group,finished,'/',len(work),'state',state,'pages',n,flush=True)
            finally:db.close()
        except Exception as exc:
            counts['failed_attempt']+=1
            # Only fixed diagnostics and code locations, never source text or secrets.
            allowed={'Private record exceeds chunk limit','Private database statement rejected','unreadable_page_tree','source_hash_changed'}
            code=str(exc) if str(exc) in allowed else 'details_redacted'
            frames=[dict(file=Path(f.filename).name,line=f.lineno,function=f.name) for f in traceback.extract_tb(exc.__traceback__)[-4:]]
            store.write([('exception/'+ref.split('/')[-1],dict(item=item,status='failed_attempt',error_class=type(exc).__name__,error_code=code,phase=phase,frames=frames,checked_at=now()))])
            print('Report exception',group,type(exc).__name__,phase,code,flush=True)
        store.write([('progress/'+str(group),dict(state='running',queued_reports=len(work),finished_reports=finished,counts=dict(counts),checked_at=now()))])
    state='queue_finished' if finished==len(work) else 'remaining_reports'
    store.write([('progress/'+str(group),dict(state=state,queued_reports=len(work),finished_reports=finished,counts=dict(counts),checked_at=now()))])
    print('Group',group,state,finished,'/',len(work),flush=True)
    if state!='queue_finished':raise SystemExit(2)


def summarize():
    store.PREFIX=PREFIX
    plan=store.get('plan');progress=[store.get('progress/'+str(i)) for i in range(GROUPS)]
    counts=Counter();tags=Counter();page_sources=Counter();parsers=Counter();reports=0;evidence=0;scoped=0
    for key,m in manifests(PREFIX):
        if not m.get('text_archive_verified'):continue
        reports+=1;counts[m['state']]+=1;tags.update(m['source_text']['candidate_page_tags']);page_sources.update(m['source_text']['page_sources'])
        evidence+=m['counts']['evidence']
        parsers[m.get('parser_version','initial')]+=1;scoped+=m.get('scoped_numeric_candidates',0)
    value=dict(created_at=now(),state='queue_finished' if all(p and p['state']=='queue_finished' for p in progress) else 'partial',
               queued_reports=sum(g['reports'] for g in plan['groups'].values()),saved_reports=reports,report_states=dict(counts),
               page_sources=dict(page_sources),candidate_page_tags=dict(tags),candidate_evidence=evidence,progress=progress,
               task_requirements_key='project/task-mainline',numerical_imputation=False,
               scope='Source-grounded cluster-count cohort: full native text and selected OCR only; unselected scanned pages remain pending.' if PREFIX==FOCUS_PREFIX else 'Selected stage-cohort or fracture/perforation/FDI-tagged reports with OCR gaps.' if PREFIX==OCR_PREFIX else 'Missing core reports and priority pressure/flowback/name-hinted PDFs only. Other editable-PDF search remains separate.',
               complete_stage_cluster_extraction=False,workbook_merged=False,
               note='Stored source text prepares missing-field recovery. OCR-pending pages, source gaps and candidate identities remain explicit.')
    if PREFIX==FOCUS_PREFIX:
        from stage_cluster_templates import VERSION
        value.update(parser_version=VERSION if reports and parsers[VERSION]==reports else None,
                     parser_report_counts=dict(parsers),scoped_numeric_candidates=scoped)
    store.write([('summary',value)]);print(json.dumps(value),flush=True)


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--phase',choices=['plan','run','summary','diagnose'],required=True)
    p.add_argument('--group',type=int,choices=range(8));p.add_argument('--seconds',type=int,default=16500)
    mode=p.add_mutually_exclusive_group();mode.add_argument('--ocr',action='store_true');mode.add_argument('--focus',action='store_true');mode.add_argument('--deep',action='store_true');a=p.parse_args()
    if a.deep:FOCUS_PREFIX=DEEP_PREFIX;PREFIX=FOCUS_PREFIX;GROUPS=8
    elif a.focus:PREFIX=FOCUS_PREFIX;GROUPS=8
    elif a.ocr:PREFIX=OCR_PREFIX
    if a.group is not None and a.group>=GROUPS:p.error('Group outside selected plan')
    if a.phase=='plan':
        if a.focus or a.deep:make_focus_plan()
        elif a.ocr:make_ocr_plan()
        else:make_plan()
    elif a.phase in ('run','diagnose'):
        if a.group is None:p.error('--group required')
        if a.phase=='diagnose':diagnose(a.group)
        else:run(a.group,a.seconds)
    else:summarize()

