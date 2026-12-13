"""Explicit LSD/Stage completion template; never infer cluster geometry."""
import re

VERSION='lsd-stage-20261212-v2'
# An LSD may precede or follow the stage. Do not accept pump-schedule Stage Number.
HEADER=re.compile(r'LSD\s*/\s*Stage\s+Number\s*(?:[A-Z0-9]+-\d{2}-\d{3}-\d{2}W\dM\s*)?#\s*(\d+)(?=\b|[A-Z]\d{2}-)',re.I)
PLAIN_HEADER=re.compile(r'\bStage\s+Number\s+(\d+)\s*(?=\n|$)',re.I)
EXECUTED_HEADER=re.compile(r'perforated\s+the\s+following\s+intervals\s+for\s+(?:Montney\s+)?frac\s*#\s*(\d+)\s*:',re.I)
INTERVAL=re.compile(r'(?:Perforated\s+wellbore\s+from\s*)?(\d[\d,]*(?:\.\d+)?)\s*[-–]\s*(\d[\d,]*(?:\.\d+)?)\s*m\s*KB\b\.?\s*(?:\(\s*(\d+)\s*shots?\s*\))?',re.I)
FIELDS={
    'delayed_shut_in_pressure':('停泵一段时间后的压力（时长见原文）','MPa','原文注明1/5/10分钟等延迟，不能作为瞬时停泵压力ISIP。'),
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
    if not hits and re.search(r'Interval:\s*top\s+(?:n|and|&)\s+bottom\s+Perf',body,re.I) and re.search(r'Number\s+of\s+perf\s+clusters',body,re.I):
        hits=list(PLAIN_HEADER.finditer(body))
    if not hits:return None
    if not re.search(r'Number\s+of\s+perf\s+clusters|Interval:\s*top',body,re.I):return None
    chunks=[]
    if body[:hits[0].start()].strip():chunks.append((None,body[:hits[0].start()]))
    for i,h in enumerate(hits):chunks.append((str(int(h[1])),body[h.start():hits[i+1].start() if i+1<len(hits) else len(body)]))
    return chunks


def executed_intervals(body):
    """Keep explicit executed intervals separate from numbered cluster rows."""
    normalized=body.replace('|',' ')
    for h in EXECUTED_HEADER.finditer(normalized):
        tail=normalized[h.end():h.end()+1800]
        stop=re.search(r'\b(?:POOH|pull(?:ed|ing)?|LSD\s*/|end\s+of\s+report)\b|^\s*\d{1,2}:\d{2}\s',tail,re.I|re.M)
        if stop:tail=tail[:stop.start()]
        for ordinal,m in enumerate(INTERVAL.finditer(tail),1):
            start,end=(float(v.replace(',','')) for v in m.group(1,2))
            if not 0<start<10000 or not 0<end<10000:continue
            flags=['OCR/原图待核','未记载簇号','射孔日期未关联','MD/TVD未明示']
            if end<=start:flags.append('原文端点逆序或OCR错误')
            if abs(end-start)>5:flags.append('射孔区间长度异常待核')
            yield str(int(h[1])),dict(
                interval_order_in_text=ordinal,cluster=None,date=None,
                endpoint_1_m=start,endpoint_2_m=end,depth_reference='mKB',
                depth_type=None,shots=int(m[3]) if m[3] else None,
                meaning='报告明确记载已射孔的区间；未提供簇号，不代表有效进液簇',
                header=body[h.start():h.end()],
                literal=body[h.end()+m.start():h.end()+m.end()],flags=flags)

def extra_fields(body):
    num=r'(\d[\d,]*(?:\.\d+)?)'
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

