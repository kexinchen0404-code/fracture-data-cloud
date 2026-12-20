"""Re-read perforation summary tables with positions and verify distinct supporting documents."""
from pathlib import Path
import collections, concurrent.futures, os, re, tempfile
from recheck_depth_sources import q, source, store, fitz, read, put, save, SUP, support, render

support.DEST='stage-cluster-rescan/20261220/'

def capture(pg,img,dpi,mode,rect):
    words=support.words(img,mode)
    if os.environ.get('EVENT_TIMES'):
        grouped=collections.defaultdict(list)
        for x,y,w,h,c,t,g in words:grouped[g].append((x,y,w,h,c,t))
        lines=[]
        for row in grouped.values():
            phrase=' '.join(v[5] for v in row)
            if re.search(r'\d{1,2}[:/.-]\d{1,2}|\b(?:ELO|ELP|ISIP|CCL|DFIT|HCR|MD|TVD|BPI|FSM)\b|perf|frac|clus|[Ss]tage|shot|toe port|misfire|did not fire|[Pp]lug|[Oo]ffset|[Zz]one',phrase,re.I):
                lines.append([min(v[0] for v in row),min(v[1] for v in row),max(v[0]+v[2] for v in row),max(v[1]+v[3] for v in row),phrase[:800]])
        return [pg,dpi,mode,rect,lines]
    return [pg,dpi,mode,rect,words]

def run():
    if q.paused():return
    plan=store.get('plan');spec=read('wl-plan')
    idx={r[0]:d for i,g in enumerate(plan['groups']) for d in q.load_group(i,g['parts']) for r in d.get('intervals',[])}
    queue=[(q.absolute(SUP+k),pages,'summary') for k,pages,wa in spec['summaries']]
    queue[3:3]=[(idx[i],pages,'daily') for i,pages in spec['primary']]
    queue.extend((q.absolute(SUP+k),pages,'low') for k,pages in spec['weak'])
    client=source.BCERClient(delay=1.6);client.login()
    folders={};completed=collections.Counter();failed=[]
    for d,pages,kind in queue:
        if q.paused():return
        h=d['source_sha256'];key='wl-check/'+h
        try:
            meta=read(key)
            if not meta:
                folder=d['path'].rsplit('/',1)[0]
                if folder not in folders:folders[folder]={r['full_path']:r for r in client.list_folder(folder)}
                entry=folders[folder][d['path']]
                assert client.iso_date(entry['LastModified'])==d['modified']
                with tempfile.TemporaryDirectory() as td:
                    path=Path(td)/'source.pdf'
                    assert client.download(entry,path)['sha256']==h
                    with fitz.open(path) as pdf,concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                        jobs=[];rows=[]
                        for pg in pages:
                            p=pdf[pg-1];rect=p.rect
                            options=[(355,6),(465,4)] if kind=='summary' else [(420,6),(365,11)] if kind=='low' else [(370,4)]
                            timer=bool(os.environ.get('EVENT_TIMES'))
                            details=kind=='daily' and os.environ.get('DETAIL_TABLES')
                            if timer:options=[(310,6),(435,4)]
                            elif details:options=[(430,6),(550,4)]
                            for dpi,mode in options:
                                if len(jobs)>=3:rows.append(jobs.pop(0).result())
                                clip=fitz.Rect(0,0,.38*rect.width,rect.height) if timer and mode==4 and not p.rotation else rect
                                if details and not p.rotation:
                                    clip=fitz.Rect(rect.width*(.36 if mode==6 else .43),0,rect.width,rect.height)
                                img,dpi=render(p,dpi,clip)
                                jobs.append(pool.submit(capture,pg,img,dpi,mode,list(clip)))
                        rows.extend(f.result() for f in jobs)
                assert {r[0] for r in rows}==set(pages)
                proof=save('wl-proof/'+h,rows)
                meta=dict(wa=d['wa'],path=d['path'],modified=d['modified'],source_sha256=h,pages=pages,kind=kind,proof_hashes=proof,
                          checked_at=source.now(),original_values_replaced=False)
                put(key,meta)
            assert meta['pages']==pages and meta['kind']==kind
            completed[kind]+=len(pages)
        except Exception as exc:failed.append([h,type(exc).__name__])
        put('wl-progress',dict(counts=dict(completed),failed=failed,run=os.environ['GITHUB_RUN_ID'],at=source.now()))
    put('wl-summary',dict(counts=dict(completed),failed=failed,run=os.environ['GITHUB_RUN_ID'],at=source.now()))
    if failed:raise SystemExit(2)

if __name__=='__main__':run()
