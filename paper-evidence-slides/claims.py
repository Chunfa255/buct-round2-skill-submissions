"""Catch common scientific overclaims before the editable deck is saved."""
import re

registration = re.compile(r'pre[\s-]?regist(?:ered|ration)|预注册', re.I)
quantity = re.compile(r'(?<![\w.])(\d+(?:\.\d+)?)\s*[- ]?\s*(percentage[ -]points?|pp\b|个百分点|%|ms\b|minutes?\b|min\b|秒|小时)', re.I)

def values(text):
    for number, unit in quantity.findall(text):
        unit = unit.lower()
        if unit.startswith('min'):
            unit = 'min'
        if unit.startswith('percentage') or unit == '个百分点':
            unit = 'pp'
        yield (float(number),unit)

def verify(slides):
    issues=[]
    def lines(s):
        return '\n'.join([*s['fields'].values(),s['notes']]+
            [' '.join(map(str,row)) for tab in s.get('tables',[]) for row in tab['rows']])
    def quotes(s):
        return '\n'.join(e['quote'] for e in s['evidence'])
    for i,s in enumerate(slides,1):
        text=lines(s)
        support=quotes(s)
        concepts = (
            (r"non[- ]?random|not (?:assigned at random|randomi[sz]ed)|非随机", "non-random assignment"),
            (r"(?:one|single)[ -](?:site|cent(?:er|re))\b|单中心","single site"),
        )
        if not s.get("quantity_review","").strip():
            for pattern, name in concepts:
                if re.search(pattern,text,re.I) and not re.search(pattern,support,re.I) and any(re.search(pattern,quotes(row),re.I) for row in slides):
                    issues.append(f"{i}: cite the study design evidence for {name} on this slide.")
            for val in set(values(text))-set(values(support)):
                pages = {e["page"] for row in slides for e in row["evidence"] if val in set(values(e["quote"]))}
                if pages and not pages.intersection(e["page"] for e in s["evidence"]):
                    issues.append(f"{i}: {val} occurs in source quotes on pages {sorted(pages)}. Cite it locally or explain independent derivation in quantity_review.")
        # Missing observations are not zero. Check headings separately, as
        # qualifiers elsewhere on the page cannot repair an absolute title.
        headline = s["claim"].strip().lower()
        if re.search(r"\bno causal (?:effect|increase|decrease|impact|link|relationship)\b(?! (?:was |is )?(?:established|demonstrated|shown|proven))|无因果效应", headline) and re.search(r"cannot establish|does not establish|无法证明|不能确定|无法确定",support,re.I):
            issues.append(f"{i}: distinguish unestablished causation from absence of an effect in the claim.")
        for m in re.finditer(r"\bno ((?:[a-z]+ )?[a-z]+)(?=[:,.;]|$)", headline):
            variable = m.group(1)
            if re.search(r"\b"+re.escape(variable)+r" (?:was|were|is|are) not (?:measured|recorded|collected|assessed)",support,re.I):
                issues.append(f"{i}: {variable} was unmeasured. Do not imply the variable was absent.")
        if registration.search(text) and not registration.search(support):
            issues.append(f'{i}: registration not attested by quotes. State only the actual design or timing.')
        for line in text.splitlines():
            if re.search(r'=\s*[+−-]?\d+(?:\.\d+)?\s*[a-zA-Zµμ°][\w²³/·^.-]*\s*=\s*[+−-]?\d+(?:\.\d+)?\s*%',line):
                issues.append(f'{i}: separate the absolute change with units from the normalized percent equation.')
        covered={e['page'] for e in s['evidence']}
        # A repeated derived value mentioned only in notes should point to the
        # same measurement pages as the slide where the comparison was shown.
        for val in set(values(s['notes']))-set(values('\n'.join(s['fields'].values())))-set(values(support)):
            for j,other in enumerate(slides,1):
                if j==i or val not in set(values('\n'.join(other['fields'].values()))):
                    continue
                if not covered.intersection(e['page'] for e in other['evidence']) and not s.get('quantity_review','').strip():
                    issues.append(f'{i}: notes repeat {val} from slide {j} with disjoint citations. Add source evidence, omit digression, or document independent derivation in quantity_review.')
    if issues:
        raise ValueError(' | '.join(issues))

