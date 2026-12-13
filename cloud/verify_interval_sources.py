"""Recheck only requested source pages; raw PDFs/images remain temporary."""
import hashlib
import csv
from collections import defaultdict
import io
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import time

from bcer_client import BCERClient
import private_report_store as store

PREFIX='stage-cluster-verification/20261212/'

def ocr(image,mode,*args):
    result=subprocess.run(['tesseract','stdin','stdout','-l','eng','--psm',str(mode),*args],
                          input=image,capture_output=True,timeout=150,check=True)
    return result.stdout.decode('utf8','replace')


def review_lines(page,image,targets):
    """Read the original line at higher resolution, retaining its page coordinates."""
    page_width=round(page.rect.width*400/72)
    page_height=round(page.rect.height*400/72)
    found=defaultdict(list)
    rows=csv.DictReader(io.StringIO(ocr(image,3,'tsv')),delimiter='\t')
    for word in rows:
        if word['level']=='5' and word['text'].strip():
            found[tuple(word[k] for k in ('block_num','par_num','line_num'))].append(word)
    results=[]
    for target in targets:
        tokens=set(target['tokens'])
        hits=[]
        for words in found.values():
            line=' '.join(w['text'] for w in words)
            if not (tokens & set(re.findall(r'\d+(?:\.\d+)?',line))) or not re.search(r'm\s*kb|shots?',line,re.I):
                continue
            min_x=min(int(w['left']) for w in words); min_y=min(int(w['top']) for w in words)
            max_x=max(int(w['left'])+int(w['width']) for w in words)
            max_y=max(int(w['top'])+int(w['height']) for w in words)
            import pymupdf as fitz
            bounds=[max(0,min_x-35),max(0,min_y-10),min(page_width,max_x+70),min(page_height,max_y+10)]
            if page.rotation:
                continue
            box=fitz.Rect(*(coord*72/400 for coord in bounds))
            checks={}
            for dpi in (500,650):
                patch=page.get_pixmap(dpi=dpi,clip=box,colorspace=fitz.csGRAY,alpha=False)
                checks[str(dpi)]=ocr(patch.tobytes('png'),7).strip()
            hits.append(dict(line_400dpi=line,box_pt=list(box),line_reads=checks))
        results.append(dict(target=target,hits=hits))
    return results

def main():
    import pymupdf as fitz
    store.PREFIX=os.environ.get('VERIFY_PREFIX',PREFIX)
    request=store.get('request');client=BCERClient();client.login();done=0
    group=int(os.environ.get('GROUP','-1'))
    selected=[m for m in request['reports'] if group<0 or int(m['wa'])%4==group]
    for item in selected:
        key='source-check/'+item['source_sha256']
        cached=store.get(key)
        rows=cached['pages'] if cached else []
        requested=set(item['pages'])-{r['page'] for r in rows}
        if not requested:continue
        folder=item['path'].rsplit('/',1)[0]
        records=client.list_folder(folder)
        record=next(r for r in records if r['full_path']==item['path'])
        assert int(record['Size'])==item['bytes'] and client.iso_date(record['LastModified'])==item['modified'],'Source version changed'
        with tempfile.TemporaryDirectory() as temp:
            target=Path(temp)/'source.pdf';receipt=client.download(record,target)
            assert receipt['sha256']==item['source_sha256'],'Source hash mismatch'
            with fitz.open(target) as doc:
                for pg in sorted(requested):
                    page=doc[pg-1]
                    # Higher resolution and two segmentation settings, without inferred digits.
                    pix=page.get_pixmap(dpi=400,colorspace=fitz.csGRAY,alpha=False)
                    image=pix.tobytes('png');passes={}
                    for mode in (3,6):passes[str(mode)]=ocr(image,mode)
                    row=dict(page=pg,native_text=page.get_text(),ocr_400dpi=passes,
                             method='same source image; two segmentation passes are not independent measurements')
                    targets=item.get('line_targets',{}).get(str(pg))
                    if targets:row['line_review']=review_lines(page,image,targets)
                    rows.append(row)
        value=dict(wa=item['wa'],path=item['path'],source_sha256=item['source_sha256'],modified=item['modified'],pages=rows,
                   state='source_hash_verified_higher_resolution_ocr',numerical_imputation=False)
        store.write([(key,value)]);assert store.get(key)==value
        done+=1;print(json.dumps(dict(reports_rechecked=done,pages=len(rows))),flush=True)
    store.write([('summary' if group<0 else 'group-summary/'+str(group),dict(state='finished',reports=len(selected),pages=sum(len(m['pages']) for m in selected),checked_at=time.time()))])

if __name__=='__main__':main()

