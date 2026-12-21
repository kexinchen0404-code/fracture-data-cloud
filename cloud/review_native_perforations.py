"""Inspect only identified LAS and plug/perf TIFF records. No inferred cluster numbers."""
import hashlib, json, os, re, tempfile
from pathlib import Path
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
        import pyvips as v
        v.cache_set_max_mem(96*1024*1024)
        v.cache_set_max(32)
        f=v.Image.tiffload(str(file),page=0,n=1,access='random')
        frames=f.get('n-pages') if f.get_typeof('n-pages') else 1
        if not 0<frames<=150:raise ValueError('frame count')
        for page in range(frames):
            if page:f=v.Image.tiffload(str(file),page=page,n=1,access='random')
            w,h=f.width,f.height
            if max(w,h)>2500000 or w*h>3500000000 or min(w,h)>24000:raise ValueError('frame size')
            step=max(640,min(2800,20000000//min(w,h)))
            for y in range(0,max(w,h),step):
                start=max(0,y-80);end=min(max(w,h),y+step+80)
                box=(0,start,w,end-start) if h>=w else (start,0,end-start,h)
                tile=f.crop(*box)
                if w>h:tile=tile.rot('d90')
                if tile.width>3600:tile=tile.resize(3600/tile.width)
                body=ocr(tile.write_to_buffer('.png'),6)
                for line in body.splitlines():
                    if tags.search(line):evidence.append([page+1,box,line.strip()[:520]])
                receipt.append(dict(frame=page+1,box=list(box),characters=len(body.strip()),text_sha=hashlib.sha256(body.encode()).hexdigest()))
    return evidence,receipt

def run():
    spec=read('plan');client=source.BCERClient(delay=1.6);client.login()
    failed=[];done=0
    part=os.environ.get('TIFF_PART')
    total=0
    for wa,indices,manifest in spec['wells']:
        if q.paused():return
        files=q.absolute(INV+wa)['files']
        assert hashlib.sha256(json.dumps(files,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()==manifest
        if part is not None and int(wa)%2!=int(part):continue
        folders={}
        for idx in sorted(indices,key=lambda i:not files[i][0].lower().endswith('.tif')):
            if q.paused():return
            path,modified,size,kind=files[idx]
            ext=Path(path).suffix.lower()
            if part is not None and ext!='.tif':continue
            total+=1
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
                assert meta['modified']==modified and meta['path']==path and meta['size']==size
                if os.environ.get('VERIFY_NATIVE'):
                    import base64, zlib
                    lines=0
                    for part_no,digest in enumerate(meta['proof_hashes']):
                        z=read('proof/'+key+'/'+str(part_no))
                        raw=zlib.decompress(base64.b64decode(z['data']))
                        assert hashlib.sha256(raw).hexdigest()==digest==z['sha256']
                        lines+=len(json.loads(raw))
                    assert lines==meta['hits'] and meta['receipt'] and not meta['original_values_replaced']
                done+=1
            except Exception as exc:failed.append([key,type(exc).__name__])
            put(('verified' if os.environ.get('VERIFY_NATIVE') else 'progress') if part is None else 'tiff-'+part,dict(files=done,total=spec['count'] if part is None else total,failed=failed,at=source.now(),run=os.environ['GITHUB_RUN_ID']))
    if failed or done!=(spec['count'] if part is None else total):raise SystemExit(2)
if __name__=='__main__':run()
