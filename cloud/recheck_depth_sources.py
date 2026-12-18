"""Read the frozen backlog first. Keep all OCR and interval associations provisional."""
import collections, concurrent.futures, hashlib, os, re, tempfile
from pathlib import Path
import pymupdf as fitz
import check_interval_layout as support
from verify_interval_sources import ocr
from resume_fracture_reports import source,store
import resume_fracture_reports as q
support.DEST='stage-cluster-rescan/20261219/'
read,put,save=support.read,support.put,support.save_rows
SUP='stage-cluster-complements/20261219/receipt/'
interest=re.compile(r'perforat|frac(?:tur|\.|\s|#)|shot[ /s]|\bclu[s5]ter|\bclstr\b|stage[\s#]|[Ii1]S[I1]P|[Tt]oe\s+port|test\s+interval|(?:\d\s*[–-]\s*\d+.*?m[Kk][Bb])|[Oo]ffset.*pressure|pressure.*offset',re.I)
def render(p,dpi,box=None):
    dpi=min(dpi,int(72*7700/max(p.rect.width,p.rect.height)))
    return p.get_pixmap(colorspace=fitz.csGRAY,dpi=dpi,clip=box,alpha=False).tobytes('png'),dpi
def work(pg,image,dpi,mode,box,scan):
    try:
        body=ocr(image,mode)
        labels=[s.strip()[:640] for s in body.splitlines() if s.strip() and (not scan or interest.search(s))]
        return [pg,dpi,mode,box,len(body),len(re.findall(r'[a-zA-Z0-9]',body)),labels,hashlib.sha256(body.encode()).hexdigest()]
    except Exception as exc:
        return [pg,dpi,mode,box,0,0,[],type(exc).__name__]
def process(doc,pdf,src,targets,scan):
    jobs=[];results=[]
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        for pg in sorted(targets):
            page=pdf[pg-1]
            if scan:
                jobspec=[(285,6,None)]
            else:
                lo,hi=targets[pg];r=page.rect
                box=fitz.Rect(0.22*r.width,max(0,lo*72/345),r.width,min(r.height,hi*72/345))
                if box.is_empty or page.rotation:box=r
                jobspec=[(455,6,box),(550,4,box)]
            for dpi,mode,clip in jobspec:
                if len(jobs)>=4:results.append(jobs.pop(0).result())
                image,actual=render(page,dpi,clip)
                jobs.append(pool.submit(work,pg,image,actual,mode,list(clip or page.rect),scan))
        results.extend(f.result() for f in jobs)
    if scan:
        for item in results:
            if item[5]<20:
                img,actual=render(pdf[item[0]-1],345)
                other=work(item[0],img,actual,11,item[3],True)
                if other[5]>item[5]:item[:]=other
    assert {v[0] for v in results}==set(targets)
    lookup=[(r[0],str(r[1])+'dpi-'+str(r[2]),'\n'.join(r[6])) for r in results]
    ids=[]
    for d in src:
        for candidate in q.field_candidates(d,lookup):
            if candidate['field']=='cluster':ids.append([d['source_sha256'],candidate])
    return results,ids

def run():
    if q.paused():return
    spec=read('request-v1')
    assert len(set(spec['ids']))==142 and len(spec['abnormal'])==10 and len(spec['stage_missing'])==34
    plan=store.get('plan')
    docs=[r for i,x in enumerate(plan['groups']) for r in q.load_group(i,x['parts']) if 'intervals' in r]
    byid={r[0]:(d['source_sha256'],r[1]) for d in docs for r in d['intervals']}
    boxes=collections.defaultdict(dict)
    for i,a,b in spec['crop_bounds_345dpi']:
        sha,pg=byid[i];boxes[sha][pg]=(a,b)
    assert {(sha,p) for sha,z in boxes.items() for p in z}=={byid[i] for i in spec['ids']}
    scans=[q.absolute(SUP+i) for i in spec['receipt_ids']]
    assert all(r['modes'].get('scan_pending')==r['pages'] for r in scans) and sum(r['pages'] for r in scans)==42
    main=[d for d in docs if d['source_sha256'] in boxes]
    urgent={byid[i][0] for i in spec['abnormal']}
    items=[(x,True) for x in sorted(scans,key=lambda x:x['pages'])]+[(x,False) for x in sorted(main,key=lambda x:(x['source_sha256'] not in urgent,len(boxes[x['source_sha256']])))]
    client=None;folders={};counts=collections.Counter();failed=[]
    for d,scan in items:
        if q.paused():return
        sha=d['source_sha256'];key=('extra/' if scan else 'interval/')+sha
        meta=read(key)
        if meta is None:
            if client is None:
                client=source.BCERClient(delay=1.3);client.login()
            try:
                folder=d['path'].rsplit('/',1)[0]
                if folder not in folders:folders[folder]={r['full_path']:r for r in client.list_folder(folder)}
                r=folders[folder][d['path']]
                assert client.iso_date(r['LastModified'])==d['modified']
                with tempfile.TemporaryDirectory() as tmp:
                    path=Path(tmp)/'source.pdf'
                    assert client.download(r,path)['sha256']==sha
                    with fitz.open(path) as pdf:
                        target=range(1,d['pages']+1) if scan else boxes[sha]
                        if scan:assert len(pdf)==d['pages']
                        findings,clusters=process(d,pdf,[u for u in docs if u['wa']==d['wa']],target,scan)
                sha_parts=save('proof/'+sha,findings)
                meta=dict(wa=d['wa'],path=d['path'],modified=d['modified'],source_sha256=sha,pages=sorted(target),
                          low_text_pages=[p for p in target if not any(r[0]==p and r[5]>=20 for r in findings)],
                          proof_hashes=sha_parts,cluster_candidates=clusters,original_values_replaced=False,
                          checked_at=source.now(),ids=[] if scan else [i for i in spec['ids'] if byid[i][0]==sha])
                put(key,meta)
            except Exception as e:
                failed.append([sha,type(e).__name__]);put('errors',dict(failed=failed));continue
        assert meta['source_sha256']==sha
        counts.update(reports=1,scan_pages=len(meta['pages']) if scan else 0,interval_pages=0 if scan else len(meta['pages']),
                      intervals=len(meta['ids']),low_text_pages=len(meta['low_text_pages']),candidates=len(meta['cluster_candidates']))
        put('progress',dict(counts=dict(counts),failed=failed,run=os.environ['GITHUB_RUN_ID'],at=source.now()))
    put('summary',dict(counts=dict(counts),failed=failed,run=os.environ['GITHUB_RUN_ID'],at=source.now()))
    if failed:raise SystemExit(2)
if __name__=='__main__':run()
