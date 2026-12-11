"""Explicit LSD/Stage completion template; never infer cluster geometry."""
import re

VERSION='lsd-stage-20261211-v1'
HEADER=re.compile(r'LSD\s*/\s*Stage\s+Number\s*#\s*(\d+)\b',re.I)
FIELDS={
    'perforation_count_reported':('文字记载的总射孔孔数','孔','总孔数与射孔簇数不同。'),
    'perforation_endpoint_1_reported':('段射孔区间原文第一个端点','m','按原文顺序保留，未推定MD/TVD及顶底顺序；不是单簇深度。'),
    'perforation_endpoint_2_reported':('段射孔区间原文第二个端点','m','按原文顺序保留，未推定MD/TVD及顶底顺序；不是单簇深度。'),
    'pad_volume_reported':('前置液体积','m³','Pad Volume，原文直接读取。'),
    'main_body_volume_reported':('主体施工液体积','m³','Main Body Volume，原文直接读取。'),
    'flush_volume_reported':('顶替液体积','m³','Flush Volume，原文直接读取。'),
    'proppant_in_formation_reported':('报告记载进入地层的支撑剂质量','t','Total proppant in formation，不等同于计划加砂量。'),
}

def regions(body):
    hits=list(HEADER.finditer(body))
    if not hits:return None
    if not re.search(r'Number\s+of\s+perf\s+clusters|Interval:\s*top',body,re.I):return None
    chunks=[]
    if body[:hits[0].start()].strip():chunks.append((None,body[:hits[0].start()]))
    for i,h in enumerate(hits):chunks.append((str(int(h[1])),body[h.start():hits[i+1].start() if i+1<len(hits) else len(body)]))
    return chunks

def extra_fields(body):
    num=r'([\d,]+(?:\.\d+)?)'
    interval=re.search(r'Interval:\s*top\s+(?:n|and|&)\s+bottom\s+Perf\s*'+num+r'\s*m\s*'+num+r'\s*m\b',body,re.I)
    if interval:
        for field,raw in zip(('perforation_endpoint_1_reported','perforation_endpoint_2_reported'),interval.groups()):
            yield field,float(raw.replace(',','')),'m',interval[0]
    for field,label,unit,source_unit in (
        ('perforation_count_reported',r'total\s+perfs','holes',r''),
        ('pad_volume_reported',r'Pad\s+Volume','m3',r'm[³3]'),
        ('main_body_volume_reported',r'Main\s+Body\s+Volume','m3',r'm[³3]'),
        ('flush_volume_reported',r'Flush\s+Volume','m3',r'm[³3]'),
        ('proppant_in_formation_reported',r'Total\s+proppant\s+in\s+formation','t',r'tonnes?'),
    ):
        match=re.search(label+r'\s*[=:]?\s*'+num+r'\s*'+source_unit,body,re.I)
        if match:yield field,float(match[1].replace(',','')),unit,match[0]

