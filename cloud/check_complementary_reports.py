"""Look only for complementary or revised sources in the same well directories.
Keep separate candidate evidence. Never reuse a stage just because a pressure matches.
"""
import collections, hashlib, os, re, tempfile
from pathlib import Path
import pymupdf as fitz
import resume_fracture_reports as q
from resume_fracture_reports import source,store
from check_interval_layout import save_rows
import check_interval_layout as audit
from verify_interval_sources import ocr

audit.DEST='stage-cluster-complements/20261219/'
read,put=audit.read,audit.put
focus=re.compile(r'perf|frac|compl|_comp(?:_|\.|\d)|_stim|treat|stg|_wbd|wellbore.?dia|_cmt|_pst|pressure|_ftlr|_wcr|_dcr|_wsc|_pfr',re.I)
cue=re.compile(r'perforat|perf\s*(?:interval|#)|\bcluster|shot[s/]|\bstage\s*(?:no|#|number|\d)|breakdown pressure|ISIP|frac[- ]?hit|fracture[- ]driven|offset.{0,55}pressure|pressure.{0,55}offset',re.I)

def examine(file,docs,full):
    evidence=[];modes=collections.Counter();hits=[];unread=[]
    with fitz.open(file) as pdf:
        for p in pdf:
            pg=p.number+1
            try:
                text=p.get_text('text',sort=True);method='native'
                if len(re.sub(r'\s+','',text))<40:
                    if not full:
                        modes['scan_pending']+=1;continue
                    dpi=min(310,int(72*5300/max(p.rect.width,p.rect.height)))
                    pix=p.get_pixmap(dpi=dpi,colorspace=fitz.csGRAY,alpha=False)
                    text=ocr(pix.tobytes('png'),6);method=str(dpi)+'dpi-6'
                    if not text.strip():unread.append(pg)
                modes[method]+=1
                if not cue.search(text):continue
                for line in text.splitlines():
                    if cue.search(line):evidence.append([pg,method,line.strip()[:500]])
                for d in docs:
                    for item in q.field_candidates(d,[(pg,method,text)]):
                        if item['field']!='cluster':continue
                        hits.append([d['source_sha256'],item['row_id'],pg,item['candidate'],item['evidence']])
            except Exception:
                unread.append(pg);modes['needs_review']+=1
        return dict(pages=len(pdf),modes=dict(modes),unread=unread,quotes=len(evidence),possible_cluster_rows=len(hits)),evidence,hits

def main():
    if q.paused():return
    plan=store.get('plan');wells=collections.defaultdict(list)
    for i,g in enumerate(plan['groups']):
        for item in q.load_group(i,g['parts']):
            if 'intervals' in item:wells[item['wa']].append(item)
    assert len(wells)==33
    client=source.BCERClient(delay=1.4);client.login()
    done=collections.Counter();fail=[]
    for wa,docs in sorted(wells.items(),key=lambda w:-sum(len(d['stages']) for d in w[1])):
        if q.paused():return
        known={(d['path'],d['modified'],d['bytes']) for d in docs}
        inventory=[];families=collections.defaultdict(list)
        for directory in sorted({d['path'].rsplit('/',1)[0] for d in docs}):
            for r in client.list_folder(directory):
                path=r['full_path'];ext=Path(path).suffix.lower()
                if ext not in ('.pdf','.xls','.xlsx','.csv','.las','.txt','.tif','.tiff','.zip'):continue
                v=client.iso_date(r['LastModified']);size=int(r['Size'])
                families[source.inventory.family([path])].append((v,path,size,r))
        for variants in families.values():
            newest=max(t[0] for t in variants)
            for version,path,size,record in variants:
                status='current'
                if (path,version,size) in known:status='already_reviewed'
                elif version!=newest:status='earlier_revision'
                elif Path(path).suffix.lower()!='.pdf':status='native_file_index'
                inventory.append([path,version,size,status])
        put('inventory/'+str(wa),dict(wa=wa,files=inventory,checked_at=source.now()))
        done['wells']+=1
        todo={p for p,v,n,s in inventory if s=='current'}
        for version,path,size,r in sorted((x for f in families.values() for x in f if x[1] in todo),key=lambda x:not focus.search(Path(x[1]).name)):
            if q.paused():return
            ident=hashlib.sha256((path+'|'+version+'|'+str(size)).encode()).hexdigest()
            key='receipt/'+ident
            try:
                rr=read(key)
                if not rr:
                    with tempfile.TemporaryDirectory() as tmp:
                        file=Path(tmp)/'document.pdf'
                        sha=client.download(r,file)['sha256']
                        if sha in {d['source_sha256'] for d in docs}:
                            data,proof,hits=dict(pages=0,modes={'duplicate':1},unread=[],quotes=0,possible_cluster_rows=0),[],[]
                        else:data,proof,hits=examine(file,docs,bool(focus.search(Path(path).name)))
                    rr=dict(data,wa=wa,path=path,modified=version,source_sha256=sha,checked_at=source.now(),
                            evidence=save_rows('lines/'+ident,proof),candidates=save_rows('candidates/'+ident,hits),
                            original_values_replaced=False,requires_review=True)
                    put(key,rr)
                done.update(reports=1,pages_scanned_for_text=rr['pages'],possible_cluster_rows=rr['possible_cluster_rows'],pending_image_pages=rr['modes'].get('scan_pending',0),unread=len(rr['unread']))
            except Exception as exc:fail.append([ident,type(exc).__name__])
            put('progress',dict(counts=dict(done),failed=fail,checked_at=source.now(),run=os.environ['GITHUB_RUN_ID']))
    put('summary',dict(counts=dict(done),failed=fail,checked_at=source.now(),run=os.environ['GITHUB_RUN_ID']))
    if fail:raise SystemExit(2)
if __name__=='__main__':main()
