"""Inspect only identified LAS and plug/perf TIFF records. No inferred cluster numbers."""
import hashlib, io, json, os, re, tempfile
from pathlib import Path
from PIL import Image
from recheck_depth_sources import q,source,support,read,put,save,ocr

support.DEST='stage-cluster-rescan/20261220/native21/'
INV='stage-cluster-complements/20261219/inventory/'
tags=re.compile(r'perfor|cluster|clstr|\bcl\s*#|\bstage|shots?|frac|pump|date|depth|[0-9]{4}\s*[.]\d{1,3}|pressure|plug|offset|ISIP|\bMD\b|TVD',re.I)
number=re.compile(r'\b(?:cluster|clstr|cl)\s*(?:#|no\.?|num(?:ber)?)?\s*\d+\b',re.I)

def extract(file,ext):
    evidence=[];receipt=[]
    if ext=='.las':
        section='';samples=0
        with file.open(encoding='latin1') as fh:
            for n,line in enumerate(fh,1):
                line=line.strip()
                if line.startswith('~'):section=line[:2].upper()
                if section=='~A' and not line.startswith(('#','~')):
                    if line:samples+=1
                    continue
                if line and (line.startswith('~') or section=='~C' or tags.search(line)):
                    evidence.append([0,n,line[:500]])
        receipt.append(dict(samples=samples,metadata_lines=len(evidence)))
    else:
        with Image.open(file) as f:
            for page in range(f.n_frames):
                f.seek(page)
                w,h=f.size
                for y in range(0,h,2550):
                    if y and y+80>=h:break
                    box=(0,max(0,y-90),w,min(h,y+2640))
                    part=f.crop(box).convert('L')
                    if w>4800:part.thumbnail((4800,2800))
                    buf=io.BytesIO();part.save(buf,format='PNG')
                    body=ocr(buf.getvalue(),6)
                    for line in body.splitlines():
                        if tags.search(line):evidence.append([page+1,box[1],line.strip()[:520]])
                    receipt.append(dict(frame=page+1,box=box,characters=len(body.strip()),text_sha=hashlib.sha256(body.encode()).hexdigest()))
    return evidence,receipt

def run():
    spec=read('plan');client=source.BCERClient(delay=1.6);client.login()
    failed=[];done=0
    for wa,indices,manifest in spec['wells']:
        if q.paused():return
        files=q.absolute(INV+wa)['files']
        assert hashlib.sha256(json.dumps(files,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()==manifest
        folders={}
        for idx in sorted(indices,key=lambda i:not files[i][0].lower().endswith('.tif')):
            if q.paused():return
            path,modified,size,kind=files[idx]
            ext=Path(path).suffix.lower()
            assert ext in ('.tif','.las') and kind=='native_file_index' and '/'+wa+'/' in path
            key=hashlib.sha256((path+'|'+modified).encode()).hexdigest()
            try:
                meta=read('file/'+key)
                if not meta:
                    folder=path.rsplit('/',1)[0]
                    if folder not in folders:folders[folder]={d['full_path']:d for d in client.list_folder(folder)}
                    entry=folders[folder][path]
                    assert client.iso_date(entry['LastModified'])==modified and int(entry['Size'])==size
                    with tempfile.TemporaryDirectory() as td:
                        file=Path(td)/('source'+ext)
                        result=client.download(entry,file)
                        assert result['bytes']==size
                        evidence,receipt=extract(file,ext)
                    parts=save('proof/'+key,evidence)
                    meta=dict(wa=wa,path=path,modified=modified,source_sha256=result['sha256'],size=size,receipt=receipt,proof_hashes=parts,
                              hits=len(evidence),number_candidates=sum(bool(number.search(s))for _,_,s in evidence),
                              checked_at=source.now(),original_values_replaced=False)
                    put('file/'+key,meta)
                assert meta['modified']==modified and meta['path']==path
                done+=1
            except Exception as exc:failed.append([key,type(exc).__name__])
            put('progress',dict(files=done,total=spec['count'],failed=failed,at=source.now(),run=os.environ['GITHUB_RUN_ID']))
    if failed or done!=spec['count']:raise SystemExit(2)
if __name__=='__main__':run()
