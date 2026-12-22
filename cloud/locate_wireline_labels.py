"""Collect previously unlocated labels on selected wireline charts. No replacements or sequence numbering."""
from pathlib import Path
import os, re, tempfile
from recheck_depth_sources import q, source, fitz, read, put, save, support, render, SUP

support.DEST = 'stage-cluster-rescan/20261220/uncov22/annotations/'
pattern = re.compile(r'perfor|perf\b|shot|clu[s5]t|clstr|zone|depth|stage|bridge|plug|gun|run\b|date|time|(?:\d{1,4}[-:./]\d{1,4})|(?:\d[,\s]?\d{3})|mKB|\bMD\b|TVD|misfire|fired',re.I)

def locate(page, pg):
    # Retain coordinates and confidence on the sparse chart layer, separate from the old paragraph OCR.
    image, dpi = render(page, 405)
    words = support.words(image, 11)
    if not words:
        raise ValueError("EmptyLayout")
    labels = {w[6] for w in words if pattern.search(w[5])}
    return [pg,dpi,11,list(page.rect),[w for w in words if w[6] in labels or w[5].strip('.').isdigit()]]

def run():
    assert len(os.sched_getaffinity(0)) == 1
    if q.paused(): return
    plan = read('plan')['rows']
    todo = sum(len(p) for _,p,w in plan)
    done, failed = 0, []
    def checkpoint():
        put('progress',dict(done=done,planned=todo,failed=failed,run=os.environ['GITHUB_RUN_ID'],at=source.now()))
    client = source.BCERClient(delay=1.6)
    client.login()
    checkpoint()
    for key, pages, wa in plan:
        if q.paused():return
        try:
            item = q.absolute(SUP+key)
            h = item['source_sha256']
            assert item['wa']==wa and len(pages)==len(set(pages)) and min(pages)>0 and max(pages)<=item['pages']
            remaining=[]
            for pg in pages:
                prior=read('receipt/'+h+'/'+str(pg))
                if prior and prior['source_sha256']==h and prior['page']==pg:
                    done+=1
                else:
                    remaining.append(pg)
            if not remaining:continue
            folder=item['path'].rsplit('/',1)[0]
            entry=next(e for e in client.list_folder(folder) if e['full_path']==item['path'])
            assert client.iso_date(entry['LastModified'])==item['modified']
            with tempfile.TemporaryDirectory() as td:
                target=Path(td)/'log.pdf'
                assert client.download(entry,target)['sha256']==h
                with fitz.open(target) as pdf:
                    for pg in remaining:
                        if q.paused():return
                        try:
                            row=locate(pdf[pg-1],pg)
                            if not row[-1]:raise ValueError("NoCoordinates")
                            part=h+'/'+str(pg)
                            hashes=save('proof/'+part,[row])
                            put('receipt/'+part,dict(wa=wa,page=pg,source_sha256=h,path=item['path'],
                                modified=item['modified'],proof_hashes=hashes,words=len(row[-1]),dpi=row[1],
                                at=source.now(),original_values_replaced=False))
                            done+=1
                        except Exception as exc:
                            failed.append([key,pg,type(exc).__name__])
                        if done<=2 or done%5==0:checkpoint()
        except Exception as exc:
            failed.append([key,0,type(exc).__name__])
        checkpoint()
    checkpoint()
    if failed or done!=todo:raise SystemExit(2)
if __name__=='__main__':run()
