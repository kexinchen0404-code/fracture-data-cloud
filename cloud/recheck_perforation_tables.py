"""Read only selected original tables and nonblank pages without OCR text."""
import base64, collections, csv, hashlib, io, json, os, re, sys, tempfile, zlib
from pathlib import Path
from datetime import datetime
import resume_fracture_reports as q
from verify_interval_sources import ocr
from resume_fracture_reports import store,source

MD_ONLY=os.environ.get('MD_ONLY')=='1'
DEST='stage-cluster-md/20261218/' if MD_ONLY else 'stage-cluster-recheck/20261218/'
CONTEXT=os.environ.get('CONTEXT_ONLY')=='1'
if CONTEXT:DEST='stage-cluster-context/20261218/'
LAYOUT=os.environ.get('LAYOUT_ONLY')=='1'
if LAYOUT:
    CONTEXT=True
    DEST='stage-cluster-layout/20261218/'
def read(key):return q.absolute(DEST+key)
def save(key,data):
    source.at(DEST,store.write,[(key,data)])
    assert read(key)==data

def page_text(ref,m):
    data=collections.defaultdict(str)
    for i in range(m['text']['parts']):
        segment=q.absolute(ref+'/source-text/'+str(i))
        raw=zlib.decompress(base64.b64decode(segment['data']))
        assert hashlib.sha256(raw).hexdigest()==segment['sha256']
        for pg,mode,n,txt,tags in json.loads(raw):data[pg]+=txt if mode!='blank_render' else 'BLANK_RENDER'
    assert sorted(data)==sorted(m['page_numbers'])
    return data

def crop_table(page):
    import pymupdf as fitz
    if page.rotation:return None
    dpi=400 if MD_ONLY else 320
    pix=page.get_pixmap(dpi=dpi,colorspace=fitz.csGRAY,alpha=False)
    image=pix.tobytes('png')
    for psm in ((3,6,4) if MD_ONLY else (6,)):
        words=[]
        for word in csv.DictReader(io.StringIO(ocr(image,psm,'tsv')),delimiter='\t',quoting=csv.QUOTE_NONE):
            s=(word.get('text') or '').strip(' _|.:,').lower()
            if not s:continue
            x,y,w,h=[int(word[k]) for k in ('left','top','width','height')]
            words.append((s,x,y+h/2,w,h))
        for name,x,y,w,h in words:
            if MD_ONLY:
                if not name.startswith('top'):continue
            elif name!='date':continue
            row=sorted([a for a in words if a[1]>=x and abs(a[2]-y)<max(17,h*.84)],key=lambda a:a[1])
            header=' '.join(a[0] for a in row)
            prefix='' if MD_ONLY else r'date.{0,5}'
            if not re.search(prefix+r'top\s*m[do].{0,22}(?:btm|bottom|bim|bt)\s*m[do]',header):continue
            ends=[a for a in row if a[0].startswith(('phase','charge','formation','shots')) and a[1]-x<pix.width*.48]
            right=ends[-1][1]+ends[-1][3] if ends else min(pix.width,x+int(pix.width*.38))
            has_date=any(a[0]=='date' and 0<x-a[1]<pix.width*.13 and abs(a[2]-y)<max(18,h) for a in words)
            left=max(0,x-(round(w*4.4) if MD_ONLY and has_date else max(65,round(w*1.2))))
            box=(left,max(0,y-2*h),min(right+int(pix.width*.02),pix.width),min(pix.height,y+max(80*h,pix.height*.70)))
            return [round(a*72/dpi,2) for a in box]
    return None

def recheck(doc,pdf):
    import pymupdf as fitz
    h=doc['source_sha256']
    previous=q.absolute(q.ORIGINAL+h)
    assert all(previous[k]==doc[k] for k in ('wa','source_sha256','path','modified'))
    targets=collections.defaultdict(list)
    for r in doc['intervals']:targets[q.pair(*r[3:5])].append(r)
    hits=[];boxes={};labels=[]
    for prior in previous['pages']:
        pg=prior['page']
        if not any(re.search(r'perforations|(?:top|btm)\s+m[do]|total\s+shots|charge\s+desc|interval\s+top|cluster\s*#',s,re.I)
                   for s in prior['ocr_400dpi'].values()):continue
        page=pdf[pg-1]
        box=crop_table(page)
        if not box:continue
        boxes[str(pg)]=box
        for dpi,mode in ((420,6),(550,6)):
            image=page.get_pixmap(clip=fitz.Rect(*box),dpi=dpi,colorspace=fitz.csGRAY,alpha=False)
            text=ocr(image.tobytes('png'),mode)
            header=q.HEAD.search(text[:900])
            if not header or header[1].upper()!='MD' or q.REJECT.search(text[:header.end()]):continue
            labels.append([pg,dpi,header[0]])
            tail=re.split(r'\b(?:Top\s+(?:MD|TVD)|End of Report|CASING DETAILS|PROPOSED PERFORATIONS)\b',text[header.end():],flags=re.I)[0]
            for line in tail.splitlines():
                if q.REJECT.search(line):continue
                clean=re.sub(r'(?<=\d),(?=\d{3}\.)','',line)
                mm=list(q.PAIR.finditer(clean))
                if len(mm)!=1:continue
                m=mm[0];key=q.pair(*m.group(2,3))
                if len(targets.get(key,[]))!=1 or not 0<key[1]-key[0]<=5:continue
                entry=targets[key][0]
                date=None
                if m[1]:
                    try:date=datetime.strptime(m[1],'%m/%d/%Y').date().isoformat()
                    except ValueError:pass
                hits.append([entry[0],pg,dpi,date,line.strip()[:360]])
    return dict(tables=boxes,headers=labels,rows=hits,examined=len(previous['pages']),scope='table_candidates_only')

def recover(pages,pdf,filename):
    import pymupdf as fitz
    records=[]
    for pg in pages:
        page=pdf[pg-1]
        scale=min(360,int(72*7200/max(page.rect.width,page.rect.height)))
        pix=page.get_pixmap(dpi=max(36,scale),colorspace=fitz.csGRAY,alpha=False)
        txt=ocr(pix.tobytes('png'),11)
        if not txt.strip():
            txt,_,renderer=source.reader.fallback_ocr(filename,pg,len(pdf))
            method=renderer
        else:method='sparse-'+str(max(36,scale))
        state='readable_candidate' if len(re.findall(r'[A-Za-z0-9]',txt))>=20 and re.search('[a-zA-Z]{3}',txt) else 'manual_review'
        tags=[k for k,v in source.TAGS.items() if re.search(v,txt,re.I)]
        records.append([pg,method,state,len(txt),tags,txt[:300]])
        if txt.strip():
            for part,idx in enumerate(range(0,len(txt),10000)):
                save('text/'+hashlib.sha256(txt.encode()).hexdigest()+'/'+str(part),dict(text=txt[idx:idx+10000]))
            records[-1].append(hashlib.sha256(txt.encode()).hexdigest())
    return dict(pages=records,examined=len(pages),scope='previously_empty_ocr')

def review_context(doc,pdf):
    """Locate execution context and table rows. Keep proposals separate from source fields."""
    import pymupdf as fitz
    h=doc['source_sha256']
    earlier=q.absolute('stage-cluster-md/20261218/review/'+h) or q.absolute('stage-cluster-recheck/20261218/review/'+h)
    assert earlier['source_sha256']==h and earlier['modified']==doc['modified']
    tables=earlier['tables']
    stage_pages={e[1] for e in doc['stages']}
    targets={p for x in stage_pages for p in (x-1,x,x+1) if 0<p<=len(pdf)}
    targets.update(int(i) for i in tables)
    targets.update(e[1] for e in doc['intervals'])
    fragments=[];audit=[];modes=collections.Counter()
    cues=re.compile(r'\b(?:perforat\w*|cluster\w*|frac(?:ture)?\s*(?:stage|#)|stage\s*(?:number|#|[0-9])|zone\s*#?\s*\d+|interval\s*[:#]|ISIP|breakdown|DFIT|toe\s+port|shots?\b|treating\s+pressure|top\s*MD|btm\s*MD)',re.I)
    for pg in sorted(targets):
        page=pdf[pg-1]
        native=page.get_text('text',sort=True)
        views=[]
        if len(native.strip())>=40:views.append(('native',native))
        else:
            dpi=max(36,min(375,int(72*6800/max(page.rect.width,page.rect.height))))
            pix=page.get_pixmap(dpi=dpi,colorspace=fitz.csGRAY,alpha=False)
            views.append((str(dpi)+'dpi-11',ocr(pix.tobytes('png'),11)))
        if str(pg) in tables and not page.rotation:
            x,y,x2,y2=tables[str(pg)]
            box=fitz.Rect(max(0,x-20),max(0,y-5),min(x2+8,page.rect.width),min(page.rect.height,y2+125))
            for dpi,mode in ((460,4),(510,3)):
                image=page.get_pixmap(clip=box,dpi=dpi,colorspace=fitz.csGRAY,alpha=False)
                views.append((str(dpi)+'dpi-'+str(mode)+'-table',ocr(image.tobytes('png'),mode)))
        for method,body in views:
            modes[method]+=1
            fragments.append((pg,method,body))
            for line in body.splitlines():
                if cues.search(line):
                    audit.append([pg,method,line.strip()[:600]])
    found=q.field_candidates(doc,fragments)
    for row in found:row['ocr_supplement']=None
    parts={}
    for kind,rows in [('lines',audit),('candidates',found)]:
        chunks=list(store.chunks(rows))
        for i,payload in enumerate(chunks):save('context/'+h+'/'+kind+'/'+str(i),dict(data=payload))
        parts[kind]=dict(count=len(rows),chunks=len(chunks))
    return dict(scope='context_only',examined=len(targets),pages=sorted(targets),source_tables=tables,
                methods=dict(modes),parts=parts,stage_rows=len(doc['stages']),interval_rows=len(doc['intervals']),
                candidate_fields=dict(collections.Counter(r['field'] for r in found)),manual_check=True)

def layout_targets(doc):
    return sorted({x[1] for x in doc['stages'] if x[6] or x[2]=='breakdown_pressure' or x[7].startswith('仍待核')})

def review_layout(doc,pdf):
    """Preserve word positions for resolving adjacent columns in the same report."""
    import pymupdf as fitz
    saved=[]
    for pg in layout_targets(doc):
        page=pdf[pg-1]
        for requested,mode in ((350,6),(430,11)):
            dpi=min(requested,int(72*7600/max(page.rect.width,page.rect.height)))
            pix=page.get_pixmap(dpi=dpi,colorspace=fitz.csGRAY,alpha=False)
            raw=ocr(pix.tobytes('png'),mode,'tsv')
            words=[]
            for w in csv.DictReader(io.StringIO(raw),delimiter='\t',quoting=csv.QUOTE_NONE):
                if not (w.get('text') or '').strip():continue
                words.append([int(w[k]) for k in ('left','top','width','height')]+[round(float(w['conf'])),w['text']])
            chunks=list(store.chunks(words))
            for i,batch in enumerate(chunks):
                path='words/'+doc['source_sha256']+'/'+str(pg)+'/'+str(mode)+'/'+str(i)
                save(path,dict(data=batch))
            saved.append([pg,dpi,mode,pix.width,pix.height,len(words),len(chunks)])
    return dict(scope='word_positions_only',examined=len(layout_targets(doc)),views=saved,
                stage_rows=sum(r[1] in layout_targets(doc) for r in doc['stages']),interval_rows=0,manual_check=True)

def run(group,client=None):
    import pymupdf as fitz
    plan=store.get('plan')
    docs=q.load_group(group,plan['groups'][group]['parts'])
    start=q.BASE+'result/'+str(group)+'/'
    empty=source.inventory.query("SELECT result_key,json_extract(result_json,'$.source_sha256') FROM project_results WHERE project_id=? AND result_key>=? AND result_key<? AND length(result_key)=cast(? as integer) AND json_extract(result_json,'$.modes.empty_text_review')>0",[store.PROJECT,start,start[:-1]+'0',str(len(start)+64)])
    refs={} if (MD_ONLY or CONTEXT) else {sha:key for key,sha in empty}
    focus=[d for d in docs if 'intervals' in d]
    if LAYOUT:focus=[d for d in focus if layout_targets(d)]
    if CONTEXT:focus.sort(key=lambda d:-len(d["stages"]))
    elif MD_ONLY:
        focus=[d for d in focus if not (q.absolute('stage-cluster-recheck/20261218/review/'+d['source_sha256']) or {}).get('rows')]
    items=focus+[d for d in docs if d['source_sha256'] in refs and 'intervals' not in d]
    assert len(items)==len(focus)+len(refs)
    if not items or q.paused():return
    if client is None:
        client=source.BCERClient(delay=1.0)
        client.login()
    count=collections.Counter()
    for d in items:
        if q.paused():return
        h=d['source_sha256'];key='review/'+h
        try:
            value=read(key)
            if not value:
                pages=[]
                if h in refs:
                    m=q.absolute(refs[h])
                    pages=[pg for pg,t in page_text(refs[h],m).items() if not t.strip()]
                    assert len(pages)==m['modes']['empty_text_review']
                folder=d['path'].rsplit('/',1)[0]
                record=next(r for r in client.list_folder(folder) if r.get('full_path')==d['path'])
                assert int(record['Size'])==d['bytes'] and client.iso_date(record['LastModified'])==d['modified']
                with tempfile.TemporaryDirectory() as tmp:
                    path=Path(tmp)/'original.pdf'
                    assert client.download(record,path)['sha256']==h
                    with fitz.open(path) as pdf:
                        result=review_layout(d,pdf) if LAYOUT else review_context(d,pdf) if CONTEXT else recheck(d,pdf) if 'intervals' in d else recover(pages,pdf,path)
                value=dict(result,wa=d['wa'],source_sha256=h,modified=d['modified'],checked_at=source.now(),original_values_replaced=False)
                save(key,value)
            assert value['source_sha256']==h
            count['reports']+=1
            if CONTEXT:
                count['stages']+=value['stage_rows'];count['intervals']+=value['interval_rows'];count['pages']+=value['examined']
            elif 'intervals' in d:
                count['focus']+=1;count['table_pages']+=len(value['tables']);count['row_reads']+=len(value['rows'])
            else:
                count['empty_pages']+=value['examined'];count['candidates']+=sum(r[2]=='readable_candidate' for r in value['pages'])
        except Exception as e:
            count['failed']+=1
            save('unresolved/'+h,dict(reason=type(e).__name__,checked_at=source.now()))
        save('progress/'+str(group),dict(counts=dict(count),expected=len(items),checked_at=source.now(),run=os.environ['GITHUB_RUN_ID']))
    print('Checked',count['reports'],'pending',count['failed'])
    if count['failed']:raise SystemExit(2)

if __name__=='__main__':
    if LAYOUT and sys.argv[1]=='serial':
        if q.paused():sys.exit(0)
        client=source.BCERClient(delay=1.5)
        client.login()
        failed=False
        for group in range(8):
            if q.paused():break
            try:run(group,client)
            except SystemExit:failed=True
        if failed:sys.exit(2)
    else:run(int(sys.argv[1]))
