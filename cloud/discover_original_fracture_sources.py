"""List nearby original completion and perforating report candidates for review."""
from collections import defaultdict
import os
from pathlib import PurePosixPath
import re

from bcer_client import BCERClient
import private_report_store as store

DIRECT=re.compile(r'_(?:PERF|FRAC|STIM)(?:_|\.)|perforat(?:ing|ion)|fractur(?:ing|e)|wellbore[ _-]+schematic',re.I)
COMPLETION=re.compile(r'_COMP_',re.I)
RELATED_OTHER=re.compile(r'depth.?tens|bhsa|simops|workover|abandon|flowback',re.I)
YEAR=re.compile(r'_(20\d{2})(?=[A-Z])',re.I)


def main():
    store.PREFIX=os.environ['VERIFY_PREFIX']
    group=int(os.environ['GROUP'])
    request=store.get('request')
    wells=defaultdict(list)
    for item in request['reports']:
        if int(item['wa'])%4==group:
            wells[item['wa']].append(item)
    if not wells:return
    client=BCERClient(delay=1.0)
    client.login()
    candidates=0
    for wa,sources in sorted(wells.items()):
        key='original-source-discovery/'+str(wa)
        previous=store.get(key)
        if previous:
            candidates+=len(previous['candidates'])
            continue
        folders={str(PurePosixPath(s['path']).parent) for s in sources}
        known={s['path'] for s in sources}
        years={int(m[1]) for s in sources if (m:=YEAR.search(PurePosixPath(s['path']).name))}
        picks=[]
        for folder in sorted(folders):
            for record in client.list_folder(folder):
                if record.get('IsFolder') or record['full_path'] in known:continue
                name=record['Name']
                if PurePosixPath(name.lower()).suffix!='.pdf' or RELATED_OTHER.search(name):continue
                year=YEAR.search(name)
                adjacent=bool(year and years and min(abs(int(year[1])-y) for y in years)<=1)
                direct=bool(DIRECT.search(name))
                if not direct and not (adjacent and COMPLETION.search(name)):continue
                picks.append(dict(path=record['full_path'],modified=client.iso_date(record['LastModified']),
                                  bytes=int(record['Size']),direct_filename_hint=direct,nearby_year=adjacent,
                                  event_identity='requires original contents'))
        picks.sort(key=lambda r:(not r['direct_filename_hint'],not r['nearby_year'],r['path']))
        entry=dict(wa=wa,source_years=sorted(years),candidates=picks,status='inventory_candidates_only')
        store.write([(key,entry)])
        assert store.get(key)==entry
        candidates+=len(picks)
    store.write([('discovery-summary/'+str(group),dict(wells=len(wells),candidates=candidates,state='finished'))])
    print('Directory screening completed for',len(wells),'wells',flush=True)


if __name__=='__main__':main()

