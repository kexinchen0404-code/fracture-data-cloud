"""Extract calibrated native curves; keep every continuous path and source identity."""
import argparse
from datetime import datetime,timedelta
import json
from pathlib import Path
import re
import tempfile

import pdfplumber
from bcer_client import BCERClient
from bcer_bulk import revision
from bcer_vectors import SERIES,calibrate,read_curves
import private_report_store as store

store.PREFIX='curves/20261202/'


def extract(page):
    body=page.extract_text() or ''
    stages=set(re.findall(r'Interval\s+(\d+)\s*[–-]\s*(?:Entire Treatment|Treatment Part)',body,re.I))
    if len(stages)!=1:raise ValueError('ambiguous_chart_stage')
    words=page.extract_words(extra_attrs=['non_stroking_color'])
    for color,tokens in zip(SERIES,(('Treating','Pressure'),('Slurry','Rate'),('Slurry','Proppant'),('BH','Proppant'))):
        legend={w['text'] for w in words if w.get('non_stroking_color')==color}
        if not set(tokens)<=legend:raise ValueError('legend_not_confirmed')
    if not re.search(r'\bMPa\b',body):raise ValueError('pressure_unit_not_confirmed')
    units=body.replace('³','3')
    if not re.search(r'm3\s*/\s*min',units) or not re.search(r'kg\s*/\s*m3',units):
        raise ValueError('rate_or_proppant_unit_not_confirmed')
    cal=calibrate(page)
    if len(cal['time']['anchors'])<3 or cal['time']['slope']<=0 or cal['time']['max_residual']>2:
        raise ValueError('time_calibration_failed')
    for axis in cal['y_axes']:
        span=abs(axis['slope']*(cal['bounds'][3]-cal['bounds'][1]))
        if axis['max_residual']>0.001*max(span,1e-12):raise ValueError('vertical_calibration_failed')
    paths=read_curves(page,cal)
    if not paths:raise ValueError('no_matching_curve_paths')
    return next(iter(stages)),cal,paths


def records(paths):
    for pid,path in enumerate(paths):
        for i,(x,y,t,v) in enumerate(path['points']):
            # Retain more precision than the 0.002 pt geometric tolerance.
            yield [pid,i,round(x,6),round(y,6),round(t,6),round(v,9)]


def features(paths,cal):
    origin=datetime.fromisoformat(cal['time_origin_local'])
    for pid,path in enumerate(paths):
        pts=path['points'];axis=cal['y_axes'][path['axis']]
        for kind,p in [('path_first',pts[0]),('path_last',pts[-1]),('path_minimum',min(pts,key=lambda v:v[3])),('path_maximum',max(pts,key=lambda v:v[3]))]:
            x,y,t,value=p
            yield [path['series'],path['unit'],kind,pid,(origin+timedelta(seconds=t)).isoformat(timespec='microseconds'),value,x,y,axis['max_residual'],cal['time']['max_residual'],abs(axis['slope'])*path['linewidth_pt']/2,cal['time']['slope']*path['linewidth_pt']/2]


def save_parts(key,rows):
    pending=[];count=0;part=0
    for part,batch in enumerate(store.chunks(rows),1):
        pending.append((key+'/'+str(part),batch));count+=len(batch)
        if len(pending)==8:store.write(pending);pending=[]
    if pending:store.write(pending)
    return dict(parts=part,rows=count)


def run(index):
    plan=store.get('plan');entry=plan['reports'][index]
    client=BCERClient();client.login()
    listing=client.list_folder(entry['path'].rsplit('/',1)[0])
    record=next(r for r in listing if r['full_path']==entry['path'])
    if client.iso_date(record['LastModified'])!=entry['modified']:raise ValueError('source_revision_changed')
    family,current=revision(record)
    if any(revision(r)[0]==family and revision(r)[1][0]>current[0] for r in listing if not r.get('IsFolder')):
        raise ValueError('newer_report_revision_exists')
    root='report/'+entry['sha256'];done=[];errors=[]
    with tempfile.TemporaryDirectory() as scratch:
        path=Path(scratch)/'source.pdf'
        receipt=client.download(record,path)
        if receipt['sha256']!=entry['sha256']:raise ValueError('source_hash_changed')
        with pdfplumber.open(path,pages=entry['pages']) as pdf:
            for page in pdf.pages:
                pg=page.page_number;key=root+'/page/'+str(pg)
                saved=store.get(key)
                if saved and saved.get('state')=='complete':done.append(pg);page.close();continue
                try:
                    limit=plan.get('max_database_bytes')
                    if limit:
                        size=store.pipeline([('PRAGMA page_count',()),('PRAGMA page_size',())])
                        if int(size[0][0][0]['value'])*int(size[1][0][0]['value'])>=limit:
                            errors.extend(dict(page=n,reason='private_storage_budget_reached') for n in entry['pages'] if n>=pg)
                            break
                    stage,cal,paths=extract(page)
                    vertices=save_parts(key+'/vertices',records(paths))
                    points=save_parts(key+'/features',features(paths,cal))
                    meta=dict(state='complete',wa=entry['wa'],source_sha256=entry['sha256'],source_path=entry['path'],modified=entry['modified'],page=pg,stage=stage,calibration=cal,vertices=vertices,features=points,paths=[dict(id=i,series=p['series'],unit=p['unit'],points=len(p['points']),linewidth_pt=p['linewidth_pt'],max_backtrack_seconds=p['max_backtrack_seconds']) for i,p in enumerate(paths)],identity_status='source_hash_matches_current_catalog;well_and_stage_association_pending_review',measurement_type='digitized_native_pdf_path_not_instrument_samples',interpolation='none_across_paths;native_Bezier_flattened_at_0.002_pt')
                    store.write([(key,meta)])
                    check=store.get(key)
                    if check['vertices']!=vertices or check['source_sha256']!=entry['sha256']:raise RuntimeError('curve_readback_mismatch')
                    done.append(pg)
                except (ValueError,KeyError,IndexError,TypeError) as exc:
                    errors.append(dict(page=pg,reason=str(exc)[:160]))
                finally:page.close()
                store.write([(root,dict(wa=entry['wa'],source_sha256=entry['sha256'],planned_pages=entry['pages'],completed_pages=done,errors=errors,state='running'))])
                print('CHART_PROGRESS',json.dumps(dict(wa=entry['wa'],complete=len(done),pending_review=len(errors))),flush=True)
    result=dict(wa=entry['wa'],source_sha256=entry['sha256'],planned_pages=entry['pages'],completed_pages=done,errors=errors,state='complete' if not errors else 'complete_with_review_gaps')
    store.write([(root,result)])
    print('CHART_REPORT',json.dumps(result),flush=True)


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--index',type=int,required=True);args=p.parse_args();run(args.index)