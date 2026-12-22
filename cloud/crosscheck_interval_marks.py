"""Review only disputed glyphs and previously unlocated log pages; store private page coordinates."""
import base64, hashlib, os, tempfile, zlib
from pathlib import Path
import locate_wireline_labels as loc
from recheck_depth_sources import q, source, store, fitz, read, put, save, support, SUP
support.DEST='stage-cluster-rescan/20261220/uncov22/chartlinks/'

def disputed():
    assert len(os.sched_getaffinity(0))==1
    if q.paused():return
    plan=store.get('plan')
    idx={r[0]:d for i,g in enumerate(plan['groups']) for d in q.load_group(i,g['parts']) for r in d.get('intervals',[])}
    client=source.BCERClient(delay=1.6)
    client.login()
    failed=[]
    for key,rects in read('boxes')['rows']:
        if q.paused():return
        try:
            d=idx[key] if isinstance(key,int) else q.absolute(SUP+key)
            h=d['source_sha256']
            if read('checked/'+h):continue
            entry=next(e for e in client.list_folder(d['path'].rsplit('/',1)[0]) if e['full_path']==d['path'])
            assert client.iso_date(entry['LastModified'])==d['modified']
            rows=[]
            with tempfile.TemporaryDirectory() as td:
                path=Path(td)/'doc.pdf'
                assert client.download(entry,path)['sha256']==h
                with fitz.open(path) as pdf:
                    for pg,*bounds in rects:
                        page=pdf[pg-1]
                        box=fitz.Rect(*bounds)&page.rect
                        assert box.width<=340 and box.height<=140 and box.get_area()>0
                        pix=page.get_pixmap(dpi=288,clip=box,colorspace=fitz.csGRAY,alpha=False)
                        mask=bytes(1 if b<151 else 0 for b in pix.samples)
                        packed=base64.b64encode(zlib.compress(mask,9)).decode()
                        rows.append([pg,list(box),pix.width,pix.height,hashlib.sha256(mask).hexdigest(),packed])
            hashes=save('marks/'+h,rows)
            put('checked/'+h,dict(wa=d['wa'],path=d['path'],modified=d['modified'],source_sha256=h,
                proof_hashes=hashes,rects=rects,dpi=288,at=source.now(),original_values_replaced=False))
        except Exception as ex:failed.append([key,type(ex).__name__])
    put('mark-status',dict(failed=failed,run=os.environ['GITHUB_RUN_ID'],at=source.now()))
    return failed

if __name__=='__main__':
    pending=disputed()
    loc.pattern=loc.re.compile(loc.pattern.pattern+r'|[A-Za-z]{4,}|\d{2,}',loc.re.I)
    loc.run()
    if pending:raise SystemExit(2)
