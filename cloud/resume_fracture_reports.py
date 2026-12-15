"""Resume private OCR by source hash. Store only source-backed additions separately."""
import base64
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import zlib

import fracture_source_supplement as source
import private_report_store as store
from stage_identity_review import stage_for_literal, phase_context

BASE = 'stage-cluster-auto/20261216/'
store.PREFIX = BASE
ORIGINAL = 'stage-cluster-original-evidence/20261213/source-check/'
LEGACY = 'stage-cluster-priority/'
DEPTH = r'(\d{1,4}(?:,\d{3})?\.\d+)'
PAIR = re.compile(r'(?<![\d.,])(?:(\d{1,2}/\d{1,2}/\d{4})\s+)?'+DEPTH+r'\s*[|]?\s*'+DEPTH+r'(?![\d.,])')
HEAD = re.compile(r'Top\s+(MD|TVD)\s*\(m\).{0,40}?(?:Btm|Bottom|Base|Bt)\s+\1\s*\(m\).{0,100}?Shots',re.I|re.S)
REJECT = re.compile(r'\b(proposed|plan(?:ned)?|design)\b',re.I)


def absolute(key):
    return source.at('',store.get,key)


def load_group(group, part_hashes):
    items=[]
    for i,digest in enumerate(part_hashes):
        z=store.get(f'queue/{group}/{i}')
        raw=zlib.decompress(base64.b64decode(z['data']))
        assert hashlib.sha256(raw).hexdigest()==digest==z['sha256']
        items.extend(json.loads(raw))
    return items


def pair(a,b):
    return Decimal(str(a).replace(',','')),Decimal(str(b).replace(',',''))


def field_candidates(doc, texts):
    """Require exact endpoints on one table row. Keep conflicting passes unresolved."""
    targets=defaultdict(list)
    for entry in doc['intervals']:
        targets[pair(*entry[3:5])].append(entry)
    hits=defaultdict(list)
    for pg,method,body in texts:
        def add(kind,entry,name,value,label,line):
            hits[kind,entry[0],name].append([pg,method,str(value),label[:220],line.strip()[:500]])
        for h in HEAD.finditer(body):
            tail=body[h.end():h.end()+8000]
            # Never carry a header into a second table or an unrelated operation.
            tail=re.split(r'\b(?:Top\s+(?:MD|TVD)|End of Report|CASING DETAILS|PROPOSED PERFORATIONS)\b',tail,flags=re.I)[0]
            for line in tail.splitlines():
                if REJECT.search(line) or not re.search(r'\b(?:SDP|Owen|charge|shots)\b',line,re.I):
                    continue
                matches=list(PAIR.finditer(line))
                if len(matches)!=1:continue
                m=matches[0]
                key=pair(*m.group(2,3))
                if not 0 < key[1]-key[0] <= 5 or len(targets.get(key,[]))!=1:continue
                entry=targets[key][0]
                add('interval',entry,'depth_type',h[1].upper(),h[0],line)
                if m[1]:
                    try:date=datetime.strptime(m[1],'%m/%d/%Y').date().isoformat()
                    except ValueError:continue
                    add('interval',entry,'date',date,h[0],line)
        # Only explicit executed cluster rows, never depth order, count or a proposed row.
        if re.search(r'Perforated\b',body,re.I):
            for stage,field,_,unit,literal in source.reader.collect_page(body)[1]:
                if field!='perforated_cluster_row' or unit!='mKB':continue
                rec=json.loads(literal)
                key=pair(rec['top_mKB'],rec['bottom_mKB'])
                if len(targets.get(key,[]))!=1 or not 0<key[1]-key[0]<=5:continue
                entry=targets[key][0]
                if str(stage)==entry[2] and rec['cluster']>0:
                    add('interval',entry,'cluster',rec['cluster'],'Perforated / explicit cluster',literal)
        for entry in doc['stages']:
            if entry[1]!=pg:continue
            stage,_,proof=stage_for_literal(body,entry[5])
            if stage and phase_context(body,entry[5])[0]=='压裂施工或其他工况尚未区分':
                add('stage',entry,'stage',stage,proof or '',entry[5])
    result=[]
    indexes={'interval':{r[0]:r for r in doc['intervals']},'stage':{r[0]:r for r in doc['stages']}}
    for (kind,i,field),proof in hits.items():
        entry=indexes[kind][i]
        old=entry[6] if kind=='stage' or field=='depth_type' else entry[7] if field=='date' else ''
        values={p[2] for p in proof}
        pages={p[0] for p in proof}
        methods={p[1] for p in proof}
        value=next(iter(values)) if len(values)==1 else None
        if not value or len(pages)>1 or (old and old!=value) or (kind=='stage' and ('冲突' in entry[7] or old)):
            state='conflict_review'
        elif kind=='stage' and not entry[7].startswith('仍待核'):
            state='operation_review'
        elif 'native' in methods:
            state='native_candidate'
        elif len(methods)>=2:
            state='corroborated_ocr_candidate'
        else:
            state='single_ocr_review'
        # A corroborated OCR supplement is a separate layer, never an observed value.
        # Ambiguous dates and identifiers need the source image before promotion.
        multi_resolution=any(m.startswith('400dpi-') for m in methods) and any(m.startswith('450dpi-') for m in methods)
        fill=None
        if state=='corroborated_ocr_candidate' and multi_resolution and field=='depth_type' and value=='MD':
            fill=value
        if state=='corroborated_ocr_candidate' and multi_resolution and field=='date' and int(value[-2:])>12:
            fill=value
        result.append(dict(ocr_supplement=fill,kind=kind,row_id=i,source_page=entry[1],field=field,candidate=value,
                           previous_candidate=old,status=state,evidence=proof,numerical_imputation=False))
    return result


def read_pages(item, path, ref):
    import pymupdf as fitz
    from verify_interval_sources import ocr
    focus='intervals' in item
    prior=absolute(ORIGINAL+item['source_sha256']) if focus else None
    if prior:
        assert all(prior[k]==item[k] for k in ('path','modified','source_sha256'))
    extra=[]
    for p in (prior or {}).get('pages',[]):
        for mode,txt in p['ocr_400dpi'].items():
            extra.append((p['page'],'400dpi-'+mode,txt))
    db=source.database()
    counts=Counter()
    facts=[]
    variants=[]
    try:
        with fitz.open(path) as pdf:
            for pg in item['pages']:
                assert 1<=pg<=len(pdf)
                page=pdf[pg-1]
                body=page.get_text('text',sort=True)
                method='native'
                if len(re.sub(r'\s','',body))<40:
                    if focus:
                        # Independent rendering and layout, with an additional pass on schematic tables.
                        pix=page.get_pixmap(dpi=450,colorspace=fitz.csGRAY,alpha=False)
                        image=pix.tobytes('png')
                        method='450dpi-6'
                        body=ocr(image,6)
                        if any(t[0]==pg for t in extra) or re.search(r'\b(?:perforations|shots|cluster|Btm\s+MD)\b',body,re.I):
                            other=ocr(image,4)
                            variants.append((pg,'450dpi-4',other))
                    else:
                        try:body,method=source.reader.ocr(page)
                        except Exception:
                            body,method,renderer=source.reader.fallback_ocr(path,pg,len(pdf))
                            method+='-'+renderer
                counts[method]+=1
                if not body.strip() and method!='blank_render':counts['empty_text_review']+=1
                db.execute('insert into source_text values(?,?,?)',(pg,method,body))
                _,records=source.reader.collect_page(body)
                for stage,name,value,unit,literal in records:
                    facts.append([pg,method,stage,name,value,unit,literal,'candidate_requires_event_review'])
                if source.reader.CHART.search(body):
                    facts.append([pg,method,None,'chart_requires_calibration',None,None,None,'pending'])
        pages=list(db.execute('select page,source,body from source_text order by page'))
        assert [p[0] for p in pages]==sorted(item['pages'])
        text=source.save_text(db,ref)
        assert sum(text['page_sources'].values())==len(pages)
        updates=field_candidates(item,pages+extra+variants) if focus else []
        parts={}
        for name,records in [('facts',facts),('fields',updates)]:
            blocks=list(store.chunks(records))
            store.write([(ref+'/'+name+'/'+str(i),v) for i,v in enumerate(blocks)])
            parts[name]=len(blocks)
        return dict(pages=len(pages),modes=dict(counts),text=text,parts=parts,fields=len(updates),
                    supplements=dict(Counter(r['field'] for r in updates if r['ocr_supplement'])),
                    new_candidates=dict(Counter(r['field'] for r in updates if not r['previous_candidate'] and
                                                r['status'] in ('native_candidate','corroborated_ocr_candidate'))),
                    status_counts=dict(Counter(r['status'] for r in updates)),facts=len(facts))
    finally:db.close()


def process(client,item,ref):
    directory=item['path'].rsplit('/',1)[0]
    record=next((r for r in client.list_folder(directory) if r.get('full_path')==item['path']),None)
    if not record or int(record['Size'])!=item['bytes'] or client.iso_date(record['LastModified'])!=item['modified']:
        raise ValueError('source_version_changed')
    with tempfile.TemporaryDirectory() as folder:
        path=Path(folder)/'input.pdf'
        receipt=client.download(record,path)
        if receipt['sha256']!=item['source_sha256']:raise ValueError('source_hash_changed')
        details=read_pages(item,path,ref)
    data={k:item[k] for k in ('wa','path','modified','bytes','source_sha256')}
    data.update(details,original_manifest=item.get('archived'),aliases=item.get('aliases',[]),
                page_numbers=item['pages'],verified_at=source.now(),state='pages_saved',
                review_required=True,original_values_replaced=False)
    store.write([(ref,data)])
    assert store.get(ref)==data
    return data


def legacy_receipts():
    done={}
    defer=set()
    for day in ('20261215','20261216'):
        prefix=LEGACY+day+'/'
        # Retire a previous lease on completion or after a stale runner timeout.
        summary=absolute(prefix+'summary')
        if not summary:
            fresh=source.inventory.query(
                "select 1 from project_results where project_id=? and result_key>=? and result_key<? "
                "and updated_at>datetime('now','-5 hours') limit 1",
                [store.PROJECT,prefix+'progress/',prefix+'progress0'])
            if fresh:defer.add(day)
        p=prefix+'report/'
        rows=source.inventory.query(
            "select json_extract(result_json,'$.source_sha256'),json_extract(result_json,'$.source_text.page_sources'),result_key "
            "from project_results where project_id=? and result_key>=? and result_key<? and length(result_key)=cast(? as integer) "
            "and json_extract(result_json,'$.state')='processed' and json_extract(result_json,'$.text_archive_verified')=1",
            [store.PROJECT,p,prefix+'report0',str(len(p)+64)])
        for sha,modes,key in rows:
            counts=json.loads(modes)
            done[sha]=(counts.get('ocr',0)+counts.get('blank_render',0),key)
    return done,defer


def completed(group):
    start=BASE+f'result/{group}/'
    rows=source.inventory.query(
        "select json_extract(result_json,'$.source_sha256'),json_extract(result_json,'$.pages'),"
        "json_extract(result_json,'$.new_candidates'),json_extract(result_json,'$.status_counts'),json_extract(result_json,'$.supplements') "
        "from project_results where project_id=? and result_key>=? and result_key<? and length(result_key)=cast(? as integer) "
        "and json_extract(result_json,'$.state')='pages_saved'",
        [store.PROJECT,start,start[:-1]+'0',str(len(start)+64)])
    return {h:(int(n),json.loads(add),json.loads(states),json.loads(fills)) for h,n,add,states,fills in rows}


def paused():
    return bool((store.get('control') or {}).get('paused'))


def work(group):
    end=time.monotonic()+6000
    plan=store.get('plan')
    spec=plan['groups'][group]
    items=load_group(group,spec['parts'])
    assert len(items)==len({d['source_sha256'] for d in items})==spec['reports']
    legacy,defer=legacy_receipts()
    saved=completed(group)
    counts=Counter()
    fields=Counter()
    statuses=Counter()
    fills=Counter()
    todo=[]
    errors=store.get(f'backoff/{group}') or {}
    def account(item,add,states):
        key='gap' if 'intervals' in item else 'ocr'
        counts[key+'_reports']+=1
        counts[key+'_pages']+=len(item['pages'])
        if key=='gap':
            counts['intervals_reviewed']+=len(item['intervals'])
            counts['stages_reviewed']+=len(item['stages'])
        fields.update(add)
        statuses.update(states)
    for d in items:
        sha=d['source_sha256']
        if sha in saved:
            n,add,states,prior_fills=saved[sha]
            fills.update(prior_fills)
            assert n==len(d['pages'])
            account(d,add,states)
        elif sha in legacy and d.get('legacy') and legacy[sha][0]==len(d['pages']):
            counts['legacy_reports']+=1
            account(d,{},{})
        elif d.get('legacy') in defer:
            counts['legacy_active']+=1
        else:
            todo.append(d)
    def report(state):
        left=len(items)-counts['gap_reports']-counts['ocr_reports']
        value=dict(state='complete' if left==0 else state,remaining=left,counts=dict(counts),
                   ocr_supplements=dict(fills),new_candidates=dict(fields),status_counts=dict(statuses),retry_pending=len(errors),
                   checked_at=source.now(),run=os.environ['GITHUB_RUN_ID'])
        store.write([(f'progress/{group}',value)])
        print('Group',group,'remaining',left,'queued for retry',len(errors),flush=True)
    report('active')
    client=None
    for idx,d in enumerate(todo):
        if time.monotonic()>=end:break
        sha=d['source_sha256']
        if errors.get(sha,[0,0])[1]>time.time():continue
        if paused():return report('paused')
        if idx%10==0:source.inventory.check_space()
        if client is None:
            client=source.BCERClient(delay=1.0)
            client.login()
        try:
            result=process(client,d,f'result/{group}/{sha}')
        except Exception as exc:
            attempts=errors.get(sha,[0])[0]+1
            errors[sha]=[attempts,int(time.time())+min(86400,1200*2**min(attempts,7))]
            code=str(exc) if str(exc) in ('source_version_changed','source_hash_changed') else type(exc).__name__
            store.write([(f'failure/{group}/{sha}',dict(attempts=attempts,reason=code,checked_at=source.now())),
                         (f'backoff/{group}',errors)])
            if type(exc).__name__=='SourceError':client=None
            print('Retry deferred',type(exc).__name__,flush=True)
        else:
            if errors.pop(sha,None):store.write([(f'backoff/{group}',errors)])
            fills.update(result['supplements'])
            account(d,result['new_candidates'],result['status_counts'])
        report('active')
    report('remaining')


def summarize():
    plan=store.get('plan')
    progress=[store.get('progress/'+str(i)) for i in range(len(plan['groups']))]
    counts=Counter()
    fields=Counter()
    statuses=Counter()
    fills=Counter()
    for p in progress:
        if p:
            counts.update(p['counts'])
            fields.update(p['new_candidates'])
            statuses.update(p['status_counts'])
            fills.update(p['ocr_supplements'])
    remaining={k:plan[k]-counts[k] for k in ('ocr_reports','ocr_pages','gap_reports','gap_pages')}
    assert min(remaining.values())>=0
    complete=all(p and p['state']=='complete' for p in progress) and not any(remaining.values())
    result=dict(state='complete' if complete else 'paused' if paused() else 'remaining',
                checked_at=source.now(),remaining=remaining,counts=dict(counts),ocr_supplements=dict(fills),new_candidates=dict(fields),
                statuses=dict(statuses),scientific_fields_complete=False,run=os.environ['GITHUB_RUN_ID'])
    store.write([('summary',result)])
    assert store.get('summary')==result
    print('Private extraction checkpoint verified:',result['state'],flush=True)


if __name__=='__main__':
    if sys.argv[1]=='summary':summarize()
    else:work(int(sys.argv[1]))
