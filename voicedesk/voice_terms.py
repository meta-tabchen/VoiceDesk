import json, re, threading, uuid
from pathlib import Path
FILE=Path(__file__).resolve().parents[1]/'data'/'voice-terms.json'
LOCK=threading.Lock()
DEFAULT=[]
def parse(lines):
    rules={}
    for line in lines:
        if not line.strip():continue
        pair=line.replace('->','→').split('→')
        a,b=pair[0].strip(),pair[-1].strip()
        if len(pair)>2 or not all(re.fullmatch(r'[\w .·+#-]{1,32}',v) for v in (a,b)):
            raise ValueError('每行填一个热词或「误写 → 正确写法」，每个词最多 32 字')
        if a in rules and rules[a]!=b:raise ValueError('同一写法只能对应一个热词')
        rules[a]=b
    if len(rules)>50 or sum(map(len,rules.values()))>480:raise ValueError('最多 50 行，热词合计不超过 480 字')
    return rules
def fetch():
    return json.loads(FILE.read_text('utf8')) if FILE.exists() else dict(lines=DEFAULT,revision='0')
def save(lines,revision):
    parse(lines)
    with LOCK:
        if fetch()['revision']!=revision:raise ValueError('词表已更新，请重新打开设置')
        value=dict(lines=[x.strip() for x in lines if x.strip()],revision=uuid.uuid4().hex)
        temp=FILE.with_suffix('.tmp')
        temp.write_text(json.dumps(value,ensure_ascii=False),'utf8')
        temp.replace(FILE)
        return value
def params():
    words=list(dict.fromkeys(parse(fetch()['lines']).values()))
    if not words:return {}
    return dict(prompt='热词列表：['+', '.join(words)+']\n\n请将音频转写为文本，每一段需以起始时间戳和说话人编号（[S01]、[S02]、[S03]…）开头，正文为对应的语音内容，并在段末标注结束时间戳，以清晰标明该段语音范围。')
