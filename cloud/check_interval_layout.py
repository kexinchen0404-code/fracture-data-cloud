"""Check every outstanding stage/interval source page. Store evidence only, never assign sequential IDs."""
import base64, collections, concurrent.futures, csv, hashlib, io, json, os, re, tempfile, zlib
from pathlib import Path
import pymupdf as fitz
import resume_fracture_reports as q
from resume_fracture_reports import source,store
from verify_interval_sources import ocr
DEST='stage-cluster-page-audit/20261218/'
def read(key):return q.absolute(DEST+key)
def put(key,data):
    source.at(DEST,store.write,[(key,data)])
    assert read(key)==data

def save_rows(key,rows):
    chunks=[]
    for i,block in enumerate(store.chunks(rows)):
        raw=store.encode(block).encode()
        digest=hashlib.sha256(raw).hexdigest()
        put(key+'/'+str(i),dict(sha256=digest,data=base64.b64encode(zlib.compress(raw,9)).decode()))
        chunks.append(digest)
    return chunks

def words(image,mode):
    stream=io.StringIO(ocr(image,mode,'tsv'))
    result=[]
    for r in csv.DictReader(stream,delimiter='\t',quoting=csv.QUOTE_NONE):
        if (r.get('text') or '').strip():
            result.append([int(r[k]) for k in ('left','top','width','height')]+[round(float(r['conf'])),r['text'],r['block_num']+'.'+r['par_num']+'.'+r['line_num']])
    return result

def chart(doc,pdf):
    h=doc['source_sha256'];page=pdf[2];rect=page.rect
    if read('chart/'+h):return
    # The treatment summary is on the right of this schematic, separate from the perforations.
    views=[]
    for dpi,mode,f in ((440,6,.68),(510,4,.72),(390,11,.64)):
        box=fitz.Rect(rect.width*f,0,rect.width,rect.height)
        pix=page.get_pixmap(dpi=dpi,clip=box,colorspace=fitz.csGRAY,alpha=False)
        w=words(pix.tobytes('png'),mode)
        parts=save_rows('chart-words/'+h+'/'+str(mode),w)
        views.append([dpi,mode,list(box),pix.width,pix.height,len(w),parts])
    put('chart/'+h,dict(wa=doc['wa'],source_sha256=h,modified=doc['modified'],page=3,views=views,checked_at=source.now()))

LABEL=re.compile(r'\b(?:clu[s5]t[e3]r(?:s)?|clstr|perf(?:oration)?\s*(?:no\.?|#|id)|st[a4]ge\s*(?:#|number|no\.?|\d)|zone\s*\d|montney\s+frac|[Ii]sip\b|[Tt]oe\s+port|dfit)',re.I)
CONTEXT=re.compile(r'\b(?:[Pp]erforat\w*|interval\s*[:#]|top\s*m[do]|shots?|[Ii]njection\s+test|flush|sweep|feed\s*rate|[Ss]hut in|[Pp]re.frac|[Pp]ump.down|[Bb]reakdown\s+[Pp]ressure)',re.I)
def analyze(pg,dpi,png,istage):
    w=words(png,6)
    grouped=collections.defaultdict(list)
    for word in w:grouped[word[6]].append(word)
    rows=[]
    for g in grouped.values():
        line=' '.join(a[5] for a in g)
        rows.append((line,[min(x[0] for x in g),min(x[1] for x in g),max(x[0]+x[2] for x in g),max(x[1]+x[3] for x in g)]))
    relevant=[];hits=0
    for i,(line,box) in enumerate(rows):
        if LABEL.search(line) or CONTEXT.search(line) or istage or re.search(r'\d{4}\.\d+\s*[-–]\s*\d{4}\.',line):
            relevant.append([pg,dpi,i,box,line[:640]])
        if re.search(r'\b(?:clu[s5]t[e3]r|clstr)\s*(?:#|id|no\.?|num(?:ber)?|[:\d])',line,re.I):hits+=1
    return [pg,dpi,len(w),len(rows),hits],relevant,'\n'.join(x[0] for x in rows)

def review(doc,pdf):
    h=doc['source_sha256']
    if any(r[6] for r in doc['stages']):chart(doc,pdf)
    stages=[r for r in doc['stages'] if not r[7].startswith('示意')]
    sp={r[1] for r in stages};ip={r[1] for r in doc['intervals']}
    prior=q.absolute('stage-cluster-md/20261218/review/'+h) or q.absolute('stage-cluster-recheck/20261218/review/'+h)
    extra={int(i) for i in prior.get('tables',{})}
    target=sorted(sp|ip|extra)
    proof=[];texts=[];stats=[]
    def finish(job):
        data,points,text=job.result()
        stats.append(data);proof.extend(points)
        texts.append((data[0],str(data[1])+'dpi-6-layout',text))
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        pending=[]
        for pg in target:
            if len(pending)>=3:finish(pending.pop(0))
            page=pdf[pg-1]
            dpi=min(345,int(72*5600/max(page.rect.width,page.rect.height)))
            pix=page.get_pixmap(dpi=dpi,colorspace=fitz.csGRAY,alpha=False)
            pending.append(pool.submit(analyze,pg,dpi,pix.tobytes('png'),pg in sp))
        for job in pending:finish(job)
    findings=[x for x in q.field_candidates(doc,texts) if x['field'] in ('cluster','stage')]
    assert set(r[0] for r in stats)==set(target)
    return dict(wa=doc['wa'],source_sha256=h,modified=doc['modified'],pages=stats,stage_ids=[r[0] for r in stages],
                interval_ids=[r[0] for r in doc['intervals']],candidate_labels=sum(r[-1] for r in stats),
                proofs=save_rows('evidence/'+h,proof),candidates=findings,checked_at=source.now(),original_values_replaced=False)

def run():
    if q.paused():return
    plan=store.get('plan')
    docs=[x for i,spec in enumerate(plan['groups']) for x in q.load_group(i,spec['parts']) if 'intervals' in x]
    docs.sort(key=lambda d:(-sum(bool(r[6]) for r in d['stages']),-len(d['stages']),len(d['pages'])))
    assert len(docs)==46 and sum(len(r['intervals']) for r in docs)==1631
    client=None;fail=[];done=collections.Counter()
    for d in docs:
        if q.paused():return
        h=d['source_sha256'];key='receipt/'+h
        result=read(key)
        if result is None:
            if client is None:
                client=source.BCERClient(delay=1.2)
                client.login()
            try:
                folder=d['path'].rsplit('/',1)[0]
                record=next(r for r in client.list_folder(folder) if r.get('full_path')==d['path'])
                assert int(record['Size'])==d['bytes'] and client.iso_date(record['LastModified'])==d['modified']
                with tempfile.TemporaryDirectory() as tmp:
                    path=Path(tmp)/'original.pdf'
                    assert client.download(record,path)['sha256']==h
                    with fitz.open(path) as pdf:result=review(d,pdf)
                put(key,result)
            except Exception as e:
                fail.append([h,type(e).__name__]);continue
        assert result['source_sha256']==h
        done.update(reports=1,pages=len(result['pages']),intervals=len(result['interval_ids']),stages=len(result['stage_ids']),linked_candidates=len(result['candidates']))
        put('progress',dict(counts=dict(done),failed=fail,checked_at=source.now(),run=os.environ['GITHUB_RUN_ID']))
    put('summary',dict(counts=dict(done),failed=fail,checked_at=source.now(),run=os.environ['GITHUB_RUN_ID']))
    if fail:raise SystemExit(2)
if __name__=='__main__':run()
