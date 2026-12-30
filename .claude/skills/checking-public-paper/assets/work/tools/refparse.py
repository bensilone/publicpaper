"""Rule-based reference parser. parse(text) -> (fields, None) or (None, why). Refuses whatever it is not sure of."""
import re

U=r"A-ZÀ-ÖØ-ÞŁŚŽŠČĆŞİŐ"
L=r"a-zß-öø-ÿłśžščćşığńęąőűřěďťňźż"
W=rf"(?:(?:O|D|L)[’'])?[{U}][{L}]+(?:[{U}][{L}]+)?(?:[-‐‑’'][{U}]?[{L}]+)*"
PART=r"(?:(?:van|von|de|del|der|den|da|di|du|la|le|dos|das|el|al|bin|ter|ten|De|Van|Von|Del|Di|Da|Le|La|El|Al)[ -])"
SUR=rf"(?:{PART}){{0,3}}{W}(?: {W})?"
DOT=rf"(?:[{U}]\.(?:\s?-?\s?[{U}]\.)*(?:-?[{U}]\.)?)"      # A. B.  /  W.-C.
BARE=rf"(?:[{U}]{{1,4}})(?![{U}{L}])"                      # AB
ENTRY={
 "apa":   re.compile(rf"(?P<s>{SUR}),\s*(?P<g>{DOT})"),                     # Smith, A. B.
 "sdot":  re.compile(rf"(?P<s>{SUR}) (?P<g>{DOT})"),                        # Smith A. B.
 "vanc":  re.compile(rf"(?P<s>{SUR}) (?P<g>{BARE})"),                       # Smith AB
}
SEP=re.compile(r"\s*(?:[,;]\s*(?:&\s*|and\s+)?|&\s*|and\s+)?")
ETAL=re.compile(r"(et\.? al\.?)")
DOI=re.compile(r"\b10\.\d{4,9}/[^\s\"<>]+(?:<[\d:][^\s\"<>]*>[^\s\"<>]+)?")      # with the <0225:AFSEOA> part of old Wiley, AMS and AFS DOIs
YEAR=r"(?<![\d/.\-–:])(?:19|20)\d\d"
ABBR={"vs","v","e.g","i.e","al","st","dr","no","vol","fig","approx","spp","sp","var","subsp","cf","jr","sr","inc","ltd","co","mt","ft","u.s","u.k","ed","eds"}

def parse(text):
    t=text.strip()
    dois=[d.rstrip(".,;:)]") for d in DOI.findall(t)]
    if not dois: return None,"no doi"
    if len({d.lower() for d in dois})>1: return None,"two dois"
    doi=dois[0]
    if "…" in t or ". . ." in t or "..." in t: return None,"ellipsis"
    m=re.match(r"(?:\[\s*\d+\s*\]|\d{1,4}(?=[\s.)]))?\s*[.)]?\s*(?:,\s*)?",t); start=m.end()
    paren=False
    m=re.compile(r"\(\s*").match(t,start)
    if m: start=m.end(); paren=True
    else:
        m=re.compile(rf"{W}(?: et al\.?| and {W}| & {W})?,? \((?:19|20)\d\d[a-z]?\)\s+").match(t,start)   # leading "Smith et al. (2020) " label
        if m: start=m.end()
    best=None
    for style,rx in ENTRY.items():
        pos=start; au=[]; end=start
        while True:
            m=rx.match(t,pos)
            if not m: break
            au.append((m["s"],m["g"])); end=m.end()
            pos=SEP.match(t,end).end()
        if au and (best is None or end>best[2]): best=(style,au,end)
    if not best: return None,"author style"
    style,au,end=best
    authors=[f"{s}, {g.strip()}" for s,g in au]
    # a two-word surname with no particle is often a missed separator, a suffix or a full given name: leave it to the model
    if any(" " in x and not re.match(PART,x) for x,_ in au): return None,"two-word surname"
    if any(re.fullmatch(r"(?i)i{2,3}|iv|jr|sr",x) for x,_ in au): return None,"suffix read as a surname"     # "Alpha D. F. Iii C. O. R."
    pos=SEP.match(t,end).end()
    m=ETAL.match(t,pos)
    if m:
        e=m[1]; authors.append(e); pos=m.end()
    elif re.search(r"(?<![A-Za-z])et\.? al\b",t[:pos+200]): return None,"et al elsewhere"
    if len(authors)<2: return None,"one author"
    # without commas between authors (or a bracketed / leading year) the layout often has no period before the journal
    commas=bool(re.search(r"[,;]",t[start:end])) if style!="apa" else True
    # year printed between authors and title
    year=None
    m=re.compile(rf"[\s,.:]*\(?\s*((?:19|20)\d\d)[a-z]?\s*\)?\s*[.:,]?\s*").match(t,pos)
    if m: year=m[1]; pos=m.end()
    else:
        m=re.compile(r"[\s.:,]*").match(t,pos); pos=m.end()
        if paren: return None,"bracket without year"
    rest=t[pos:]
    q=re.match(r"[“\"]\s*(.+?)\s*[.,]?\s*[”\"]",rest)
    if q: title=q[1].rstrip(" .,"); after=rest[q.end():]
    else:
        m=None
        for c in re.finditer(r"\s\.(?=\s)|(?<!\s)\.(?=\s+[\dA-ZÀ-Þ(\[“])|\?(?=\s)",rest):
            head=rest[:c.start()]; last=re.split(r"[\s(]",head)[-1]
            if not (commas or paren or year or c[0].startswith(" ")): return None,"unmarked title end"
            if c[0].strip()=="." and re.fullmatch(rf"(?:[{U}]\.)*[{U}]",last): return None,"title may end in a capital"
            if c[0].strip()=="." and last.lower().rstrip(".") in ABBR: continue
            m=c; break
        if not m: return None,"no title end"
        title=rest[:m.start()].strip()+("?" if m[0]=="?" else ""); after=rest[m.end():]
    if re.match(r"\s*\d",after): return None,"title may be cut"
    after=after.strip(" .,")
    if not re.match(r"[“\"]?[^\W\d_]",after): return None,"no journal after title"
    if re.match(r"(?:[A-ZÀ-Þ][\w'-]+ ){1,3}[A-Z]{2,3} +[“\"A-Z]",title): return None,"author left in title"
    words=title.split()
    if len(words)<4 or len(title)<20 or len(title)>260: return None,"title length"
    if not re.match(rf"[{U}“\"‘'(\[]",title): return None,"title start"
    if re.search(rf"\b10\.\d{{4}}|https?:|\bdoi\b|\bpp?\.\s*\d|\d+\s*[:;]\s*\d+\s*[-–]|\(\s*(?:19|20)\d\d\s*\)|\bet al\b|\bIn:|\bvol\.|\d{{4}};",title,re.I): return None,"title has citation parts"
    if re.search(rf"(?:^|[,;] )(?:{SUR}) (?:{BARE}|{DOT})(?:[,;]|$)",title) or re.match(rf"(?:{W}|{DOT})[,.]? (?:{BARE}|{DOT})",title): return None,"title has names"
    if re.search(rf"\b(?:J|Int|Proc|Rev|Ann|Am|Eur|Sci|Res|Med|Clin)\.?(?:\s+[{U}][{L}]*\.?){{0,4}}$",title): return None,"title ends like a journal"
    # "... megacity (Delhi, India) Environ" + "Monit. Assess.": first word of an abbreviated journal left in the title
    if re.search(rf"(?:[{L}]{{2,}}|\)|[A-Z]{{2,}}) [{U}][{L}]+$",title) and re.match(rf"[{U}][{L}]+\. ",after+" ") and sum(w[0].isupper() for w in words[1:-1] if len(w)>3)*2<=sum(len(w)>3 for w in words[1:-1]): return None,"title may end in a journal word"
    if re.search(r"\b(?:OA|PLo?S(?: One| ONE)?|BMC|BMJ|JAMA)$",title): return None,"title may end in a journal word"
    if re.search(r"\b(?:in|of|the|and|for|from|with|an?|to|on|by|rural|urban)$",title): return None,"title may be cut"
    if not after or re.match(rf"[{L}]",after): return None,"nothing like a journal follows"
    if re.search(r"(?<!vs)(?<!e\.g)(?<!spp)\. |\bJr\b|Study Group|Consortium|Collaborat|Committee|Initiative| , |^(?:19|20)\d\d\b",title) or title.count("(")!=title.count(")"): return None,"title may be cut or include names"
    if re.search(rf"(?:^|\s){W} (?:{BARE}) {W}",title[:80]): return None,"title starts with a name"
    # a journal name is mostly capitalised: ordinary lower-case words here mean a subtitle or a species name was cut off
    seg=re.split(r"[\d(;]|\s\.\s|\.\s",after,maxsplit=1)[0]
    if len([w for w in re.findall(rf"(?<![\w’'-])[{L}]{{3,}}",seg) if w not in ("and","the","der","des","del","for","und")])>=2: return None,"title may be cut"
    if re.match(rf"[{U}][{L}]+ [{L}]{{6,}}",after) and re.search(r"\s\.\s*$",t[:t.find(after)]): return None,"title may be cut"
    if doi.count("/")>2 or re.search(r"/(?:AM|abstract|full)\b",doi): return None,"doi has a suffix"
    if re.search(r"\.full|\.pdf",doi): return None,"doi has a suffix"
    if year is None:
        tail=DOI.sub(" ",re.sub(r"https?://\S+|[Aa]ccessed[^.)\]]*[\d)\]]"," ",t[pos+len(title):]))
        first=re.split(r"\b(?:PMID|PMC\d|PubMed)",tail)[0]
        ys=set(re.findall(rf"\(\s*({YEAR})[a-z]?\s*\)",first)) or set(re.findall(rf"({YEAR})(?![\d\-–])",first))
        if len(ys)!=1: return None,"year unclear"
        # "2020 ; 287 ( 1936 ): 2020": the bracket after a volume can be an issue number
        if re.search(rf"\d\s*\(\s*{next(iter(ys))}\s*\)",first) and set(re.findall(rf"({YEAR})(?=\s*;)",first))-ys: return None,"year unclear"
        # "Journal (1992) 2022;68": the bracketed year belongs to the journal name
        if re.search(rf"\(\s*{YEAR}\s*\)\s*{YEAR}[^;.]{{0,12}};",first): return None,"year unclear"
        year=ys.pop()
    return {"title":title,"authors":authors,"year":year,"doi":doi},None
