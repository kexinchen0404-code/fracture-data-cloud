"""Recheck only requested source pages; raw PDFs/images remain temporary."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from bcer_client import BCERClient
import private_report_store as store

PREFIX='stage-cluster-verification/20261212/'

def main():
    import pymupdf as fitz
    store.PREFIX=PREFIX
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
                    for mode in (3,6):
                        p=subprocess.run(['tesseract','stdin','stdout','-l','eng','--psm',str(mode)],input=image,capture_output=True,timeout=150,check=True)
                        passes[str(mode)]=p.stdout.decode('utf8','replace')
                    rows.append(dict(page=pg,native_text=page.get_text(),ocr_400dpi=passes,
                                     method='same source image; two segmentation passes are not independent measurements'))
        value=dict(wa=item['wa'],path=item['path'],source_sha256=item['source_sha256'],modified=item['modified'],pages=rows,
                   state='source_hash_verified_higher_resolution_ocr',numerical_imputation=False)
        store.write([(key,value)]);assert store.get(key)==value
        done+=1;print(json.dumps(dict(reports_rechecked=done,pages=len(rows))),flush=True)
    store.write([('summary' if group<0 else 'group-summary/'+str(group),dict(state='finished',reports=len(selected),pages=sum(len(m['pages']) for m in selected),checked_at=time.time()))])

if __name__=='__main__':main()

