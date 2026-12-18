"""Cross-check high-resolution perforation strips, subsequent events and source tables."""
from recheck_depth_sources import read,put,save,q,source,store,fitz,render,work,SUP,support
from pathlib import Path
import os, re, tempfile, collections, concurrent.futures

def shots(page,kind,lo,hi):
    w,h=page.rect.width,page.rect.height
    if kind=='strip':
        for dpi,m,l,r in [(610,6,.545,.805),(495,4,.50,.84),(580,11,.53,.87)]:
            yield dpi,m,fitz.Rect(w*l,lo*72/345,w*r,min(h,hi*72/345))
    elif kind=='successor':
        for dpi,m in [(425,6),(510,4)]:yield dpi,m,fitz.Rect(.29*w,0,w,.65*h)
    else:
        # Detect the perforation columns using repeated top/base entries, not a guessed cluster order.
        image,dpi=render(page,310)
        groups=collections.defaultdict(list)
        for x,y,dx,dy,c,t,g in support.words(image,6):
            if re.fullmatch(r'\d[,\.]?\d{3}\.\d{1,2}',t.strip('|()[]')):
                groups[g].append((x,y,dx,dy,t))
        pairs=[]
        for row in groups.values():
            for a,b in zip(row,row[1:]):
                try:diff=float(b[4].replace(',',''))-float(a[4].replace(',',''))
                except ValueError:continue
                if 0<diff<=1:pairs.append((a[0],b[0]+b[2]))
        if pairs:
            start,end=collections.Counter((round(x*72/dpi/w*40),round(y*72/dpi/w*40)) for x,y in pairs).most_common(1)[0][0]
            l=max(.01,start/40-.102);r=min(1,end/40+.13)
        else:l,r=.41,.87
        for dpi,m,extra in [(475,6,0),(560,6,.018)]:
            yield dpi,m,fitz.Rect(w*(l-extra/2),0,w*min(1,r+extra),h)
def run():
    if q.paused():return
    spec=read('strip-request-v1');plan=store.get('plan')
    docs=[r for i,x in enumerate(plan['groups']) for r in q.load_group(i,x['parts']) if 'intervals' in r]
    idx={r[0]:(d,r[1]) for d in docs for r in d['intervals']}
    entries=collections.defaultdict(list);db={}
    def add(d,pg,kind,lo=None,hi=None):
        h=d['source_sha256'];db[h]=d;entries[h].append((pg,kind,lo,hi))
    for i,lo,hi in spec['lines']:add(*idx[i],'strip',lo,hi)
    for i,p in spec['continuous']:add(idx[i][0],p,'successor')
    for v,p in spec['extra']:add(q.absolute(SUP+v),p,'table')
    for i,p in spec['tables']:add(idx[i][0],p,'table')
    client=source.BCERClient(delay=1.5);client.login();folders={};done=0;failed=[]
    for h,tasks in entries.items():
        if q.paused():return
        d=db[h];key='strip/'+h
        try:
            if not read(key):
                folder=d['path'].rsplit('/',1)[0]
                if folder not in folders:folders[folder]={r['full_path']:r for r in client.list_folder(folder)}
                r=folders[folder][d['path']]
                assert client.iso_date(r['LastModified'])==d['modified']
                results=[]
                with tempfile.TemporaryDirectory() as tmp:
                    path=Path(tmp)/'original.pdf'
                    assert client.download(r,path)['sha256']==h
                    with fitz.open(path) as pdf, concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                        for pg,kind,lo,hi in tasks:
                            batch=[]
                            page=pdf[pg-1]
                            for dpi,mode,box in shots(page,kind,lo,hi):
                                img,dpi=render(page,dpi,box)
                                batch.append(pool.submit(work,pg,img,dpi,mode,list(box),False))
                            for job in batch:
                                v=job.result()
                                if kind=='table':v[6]=[s for s in v[6] if re.search(r'\d{3}|\bMD\b|perfor|date|clu[s5]ter|stage|shot|\bTVD\b',s,re.I)]
                                results.append(v+[kind])
                proofs=save('strip-proof/'+h,results)
                put(key,dict(wa=d['wa'],modified=d['modified'],source_sha256=h,path=d['path'],tasks=[list(t) for t in tasks],proof_hashes=proofs,checked_at=source.now(),original_values_replaced=False))
            done+=len(tasks)
        except Exception as exc:failed.append([h,type(exc).__name__])
        put('strip-progress',dict(pages=done,errors=failed,at=source.now(),run=os.environ['GITHUB_RUN_ID']))
    if failed:raise SystemExit(2)
if __name__=='__main__':run()
