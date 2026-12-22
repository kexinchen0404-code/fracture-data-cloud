"""Check previously unresolved time columns and original disputed depth cells. No report-wide reruns."""
from pathlib import Path
import collections, os, re, tempfile
from recheck_depth_sources import q,source,store,fitz,read,put,save,support,render
support.DEST='stage-cluster-rescan/20261220/uncov22/'

def crop(p,pg,rect,dpi,mode):
    img,dpi=render(p,dpi,rect)
    lines=collections.defaultdict(list)
    for x,y,w,h,c,t,k in support.words(img,mode):
        lines[k].append((x,y,w,h,t))
    rows=[]
    for words in lines.values():
        s=' '.join(a[4]for a in words)
        if not re.search(r'\d|shot|perfor|stage|cluster|start|date|depth|time|misfire',s,re.I):continue
        xx=min(a[0]for a in words);yy=min(a[1]for a in words)
        rows.append([round(rect.x0+72*xx/dpi,1),round(rect.y0+36*(yy+max(a[1]+a[3]for a in words))/dpi,1),s[:240]])
    return [pg,dpi,mode,list(rect),rows]

def run():
    assert len(os.sched_getaffinity(0))==1
    plan=store.get('plan');spec=read('plan');regions=read('regions')
    idx={r[0]:d for i,g in enumerate(plan['groups'])for d in q.load_group(i,g['parts'])for r in d.get('intervals',[])}
    client=source.BCERClient(delay=1.6);client.login()
    folders={};failed=[];done=0;counts=collections.Counter()
    for i,gutter,depth in spec['rows']:
        if q.paused():return
        d=idx[i];h=d['source_sha256'];key='receipt/'+h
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
                    with fitz.open(path) as pdf:
                        rows=[]
                        for pg in gutter:
                            p=pdf[pg-1];r=p.rect
                            for dpi,mode,scale in [(505,6,.263),(565,11,.158)]:
                                rows.append(crop(p,pg,fitz.Rect(0,85,scale*r.width,r.height-20),dpi,mode))
                        for pg in depth:
                            p=pdf[pg-1];rect=fitz.Rect(*regions[str(i)][str(pg)])&p.rect
                            for mode in (4,6):rows.append(crop(p,pg,rect,605,mode))
                    hashes=save('proof/'+h,rows)
                    meta=dict(wa=d['wa'],path=d['path'],modified=d['modified'],source_sha256=h,proof_hashes=hashes,
                              gutter=gutter,depth=depth,checked_at=source.now(),original_values_replaced=False)
                    put(key,meta)
            assert meta['gutter']==gutter and meta['depth']==depth and meta['source_sha256']==h
            done+=1;counts['time']+=len(gutter);counts['depth']+=len(depth)
        except Exception as exc:failed.append([h,type(exc).__name__])
        put('progress',dict(done=done,failed=failed,counts=dict(counts),at=source.now(),run=os.environ['GITHUB_RUN_ID']))
    if failed:raise SystemExit(2)
if __name__=='__main__':run()
