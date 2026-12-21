"""Read omitted date/shot columns only, retaining original TIFF coordinates. Never recalculate prior tiles."""
import collections, hashlib, os, re, tempfile
from pathlib import Path
from review_native_perforations import source, q, support, read, put, save
import pyvips as v

def lines(im,y0,psm,scale):
    grouped=collections.defaultdict(list)
    if scale!=1:im=im.resize(scale)
    for x,y,w,h,conf,txt,key in support.words(im.write_to_buffer('.png'),psm):
        grouped[key].append((x,y,w,h,txt))
    for row in grouped.values():
        text=' '.join(a[4] for a in row).strip()
        if not re.search(r'perforat|shot|stag[e3]|cluster|clstr|[0-9]{4}|bridge|plug|date|[0-9]{1,2}[/.-][0-9]{1,2}|depth|misfire|toe port|pressure|[Ii]SIP',text,re.I):continue
        yield [psm,round(min(a[0]for a in row)/scale),y0+round(min(a[1]for a in row)/scale),
               round(max(a[0]+a[2]for a in row)/scale),y0+round(max(a[1]+a[3]for a in row)/scale),text[:320]]

def run():
    assert len(os.sched_getaffinity(0))==1
    v.cache_set_max_mem(80000000)
    v.cache_set_max(24)
    plan=read('column-plan')
    client=source.BCERClient(delay=1.6);client.login()
    done=0;failed=[]
    for key,windows in plan['windows']:
        if q.paused():return
        try:
            d=read('file/'+key);meta=read('column/'+key)
            assert d['path'].lower().endswith('.tif') and d['receipt']
            if not meta:
                folder=d['path'].rsplit('/',1)[0]
                rec=next(r for r in client.list_folder(folder) if r['full_path']==d['path'])
                assert client.iso_date(rec['LastModified'])==d['modified'] and int(rec['Size'])==d['size']
                with tempfile.TemporaryDirectory() as td:
                    path=Path(td)/'source.tif'
                    assert client.download(rec,path)['sha256']==d['source_sha256']
                    f=v.Image.tiffload(str(path),page=0,n=1,access='random')
                    assert f.width==d['receipt'][0]['box'][2] and f.width<5000
                    rows=[];cuts=[]
                    for a,b in windows:
                        assert 0<=a<b<=min(f.height,20500)
                        for y in range(a,b,3500):
                            start=max(a,y-95);end=min(b,y+3595)
                            crop=f.crop(0,start,f.width,end-start)
                            cuts.append([start,end])
                            for mode,scale in [(6,1),(4,1.26)]:
                                rows.extend(lines(crop,start,mode,scale))
                    hashes=save('column-proof/'+key,rows)
                    meta=dict(source_sha256=d['source_sha256'],wa=d['wa'],windows=windows,cuts=cuts,
                              frame=1,width=f.width,height=f.height,proof_hashes=hashes,hits=len(rows),
                              checked_at=source.now(),original_values_replaced=False)
                    put('column/'+key,meta)
            assert meta['source_sha256']==d['source_sha256'] and meta['windows']==windows
            done+=1
        except Exception as exc:failed.append([key,type(exc).__name__])
        put('column-progress',dict(done=done,failed=failed,at=source.now(),run=os.environ['GITHUB_RUN_ID']))
    if failed:raise SystemExit(2)
if __name__=='__main__':run()
