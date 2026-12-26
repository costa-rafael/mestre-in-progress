#!/usr/bin/env python3
"""Motor determinístico da app "Mestrados UE" (v2).

O LLM faz pesquisa e juízo; este script faz tudo o que deve ser exato:
validação/normalização dos dados, plano de verificação, aplicação de
alterações com evidência, comandos vindos de respostas por email,
cálculo do relatório (HTML do email) e sincronização de calendário.

Uso:  python3 tools/app.py <comando> [args]
  validate                 normaliza programs.json/status.json/docs.json (corrige e reporta)
  plan                     devolve JSON com os lotes a verificar hoje (por níveis)
  ingest <dir> [--extra f] valida e aplica as respostas brutas dos verificadores (lote-<n>.txt)
  apply <results.json>     aplica resultados já estruturados (usado pelo ingest)
  commands <cmds.json>     aplica comandos extraídos de respostas por email
  report [--out f.html]    gera o email (HTML) + assunto; imprime JSON {subject, html_path, text}
  calendar-plan            eventos de calendário a criar/atualizar/apagar
  calendar-saved <map.json> regista ids de eventos criados {key: event_id|null}
  finish                   cópia para history/, limpa >60 dias, marca execução concluída
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
F_PROGRAMS = DATA / "programs.json"
F_STATUS = DATA / "status.json"
F_DOCS = DATA / "docs.json"
F_PROFILE = DATA / "profile.json"
F_STATE = DATA / "state.json"
F_CHANGELOG = DATA / "changelog.md"
D_HISTORY = DATA / "history"
D_RUNS = DATA / "runs"

TODAY = dt.date.fromisoformat(os.environ.get("APP_TODAY", dt.date.today().isoformat()))

TYPES = {"erasmus_mundus", "eu_joint_master", "tuition_free", "low_tuition", "portugal"}
TYPE_LABEL = {
    "erasmus_mundus": "Erasmus Mundus",
    "eu_joint_master": "Mestrado conjunto UE",
    "tuition_free": "Sem propinas",
    "low_tuition": "Propinas baixas",
    "portugal": "Portugal",
}
ESTADOS = ["novo", "interesse", "a preparar", "submetida", "entrevista", "aceite",
           "rejeitada", "descartado"]
ACTIVE_ESTADOS = {"interesse", "a preparar", "submetida", "entrevista"}
DEAD_ESTADOS = {"rejeitada", "descartado"}
CONF_MAP = {"high": "high", "alta": "high", "medium": "medium", "media": "medium",
            "média": "medium", "low": "low", "baixa": "low"}
ELIG = {"ok", "atencao", "bloqueio"}
DEADLINE_FIELDS = ("deadline_scholarship", "deadline_selffunded")
# campos que exigem citação literal para serem alterados
CRITICAL_FIELDS = set(DEADLINE_FIELDS) | {"deadline_is_confirmed_2027", "applications_open",
                                          "tuition_eu_selffunded", "requirements"}

# Inventário de documentos pessoais: categoria -> palavras-chave que a identificam
DOC_CATEGORIES = {
    "ingles": ("Certificado de inglês (IELTS/TOEFL/Cambridge)",
               ["inglês", "ingles", "english", "ielts", "toefl", "língua", "lingua", "cambridge"]),
    "transcricoes": ("Transcrições / certidão de notas",
                     ["transcri", "transcript", "notas", "certidão", "certidao", "diploma"]),
    "cartas": ("Cartas de recomendação", ["recomenda", "referee", "reference"]),
    "motivacao": ("Carta de motivação", ["motivação", "motivacao", "motivation",
                                          "statement of purpose", "sop"]),
    "video": ("Vídeo de motivação/CV", ["vídeo", "video"]),
    "cv": ("CV (Europass)", ["cv", "curriculum", "europass"]),
    "identificacao": ("Passaporte/CC válido", ["passaporte", "passport", "cc", "id"]),
    "residencia": ("Comprovativo de residência", ["residência", "residencia", "residence"]),
    "ucs": ("Descrição das UCs (syllabi)", ["ucs", "syllab", "descrição das", "course desc",
                                           "module desc"]),
    "matricula": ("Declaração de matrícula / conclusão prevista",
                  ["matrícula", "matricula", "conclusão prevista", "conclusao prevista",
                   "enrolment", "enrollment"]),
    "taxa": ("Taxa de candidatura", ["taxa", "fee"]),
}
DOC_ESTADOS = ["falta", "em curso", "pronto", "n/a"]

# Antecedências recomendadas (dias antes do primeiro prazo relevante)
LEAD = {"ingles": 35, "cartas": 28, "transcricoes": 14, "motivacao": 10, "video": 7,
        "ucs": 14, "matricula": 14}


# ---------------------------------------------------------------- utilitários
def load(path: Path, default):
    if not path.exists():
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save(path: Path, obj) -> None:
    """Escrita atómica: nunca deixa um JSON meio escrito."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, path)


def out(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=1))


def parse_deadline(v):
    """Devolve (date, precisao) com precisao 'dia'|'mes' ou (None, None)."""
    if not v or not isinstance(v, str):
        return None, None
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", v)
    if m:
        try:
            return dt.date.fromisoformat(v), "dia"
        except ValueError:
            return None, None
    m = re.match(r"^(\d{4})-(\d{2})$", v)
    if m:
        y, mo = int(m[1]), int(m[2])
        nxt = dt.date(y + (mo == 12), mo % 12 + 1, 1)
        return nxt - dt.timedelta(days=1), "mes"
    return None, None


def fmt(d: dt.date | None, prec="dia") -> str:
    if not d:
        return "—"
    return d.strftime("%m/%Y") if prec == "mes" else d.strftime("%d/%m/%Y")


def estado_of(status: dict, pid: str) -> str:
    v = status.get(pid)
    if isinstance(v, dict):
        return v.get("estado", "novo")
    return v or "novo"


def doc_categories_for(program: dict) -> set[str]:
    cats = set()
    for d in program.get("documents") or []:
        low = " " + d.lower() + " "
        for key, (_, kws) in DOC_CATEGORIES.items():
            for kw in kws:
                if len(kw) <= 3:  # palavras curtas: exigir fronteira de palavra
                    if re.search(rf"(?<![a-zà-ú]){re.escape(kw)}(?![a-zà-ú])", low):
                        cats.add(key)
                elif kw in low:
                    cats.add(key)
    if "diploma" in " ".join(program.get("documents") or []).lower():
        cats.add("matricula")  # finalista: diploma ainda não existe
    return cats


def deadlines(p: dict):
    """Lista de (date, precisao, tipo) de prazos de um programa."""
    res = []
    for f, label in (("deadline_scholarship", "bolsa"), ("deadline_selffunded", "geral")):
        d, prec = parse_deadline(p.get(f))
        if d:
            res.append((d, prec, label))
    return sorted(res)


def next_deadline(p: dict):
    fut = [x for x in deadlines(p) if x[0] >= TODAY]
    return fut[0] if fut else None


# ---------------------------------------------------------------- validate
def cmd_validate() -> dict:
    programs = load(F_PROGRAMS, [])
    status = load(F_STATUS, {})
    docs = load(F_DOCS, {})
    fixes, problems = [], []
    seen = set()
    for p in programs:
        pid = p.get("id")
        if not pid or pid in seen:
            problems.append(f"id em falta/duplicado: {pid}")
            continue
        seen.add(pid)
        c = p.get("confidence")
        if c not in ("high", "medium", "low"):
            p["confidence"] = CONF_MAP.get(str(c).lower(), "low")
            fixes.append(f"{pid}: confidence {c!r} -> {p['confidence']}")
        if p.get("type") not in TYPES:
            problems.append(f"{pid}: type desconhecido {p.get('type')!r}")
        if p.get("eligibility") not in ELIG:
            problems.append(f"{pid}: eligibility inválida {p.get('eligibility')!r}")
        for f in DEADLINE_FIELDS:
            v = p.get(f)
            if v is None:
                continue
            d, _ = parse_deadline(v)
            if d is None:
                m = re.match(r"^(\d{4}-\d{2}(?:-\d{2})?)", str(v))
                new = m[1] if m and parse_deadline(m[1])[0] else None
                note = f"[{f} original: {v}]"
                if note not in (p.get("notes") or ""):
                    p["notes"] = ((p.get("notes") or "") + " " + note).strip()
                p[f] = new
                fixes.append(f"{pid}: {f} {v!r} -> {new!r}")
        p.setdefault("portal", None)
        p.setdefault("sources", [])
        p.setdefault("cycle", "2027/28")
        try:
            fit = int(p.get("fit") or 0)
            if fit != p.get("fit") or not 1 <= fit <= 5:
                p["fit"] = min(5, max(1, fit))
                fixes.append(f"{pid}: fit normalizado")
        except (TypeError, ValueError):
            p["fit"] = 3
            problems.append(f"{pid}: fit inválido -> 3")
    # status
    for pid in list(status):
        v = status[pid]
        if not isinstance(v, dict):
            status[pid] = {"estado": v if v in ESTADOS else "novo", "notas": ""}
            fixes.append(f"status {pid}: convertido para objeto")
        elif v.get("estado") not in ESTADOS:
            problems.append(f"status {pid}: estado desconhecido {v.get('estado')!r}")
        if pid not in seen:
            problems.append(f"status {pid}: sem programa correspondente")
    for pid in seen - set(status):
        status[pid] = {"estado": "novo", "notas": ""}
        fixes.append(f"status {pid}: acrescentado como novo")
    # docs
    for key, (label, _) in DOC_CATEGORIES.items():
        if key not in docs:
            docs[key] = {"nome": label, "estado": "falta", "notas": ""}
            fixes.append(f"docs {key}: acrescentado")
    save(F_PROGRAMS, programs)
    save(F_STATUS, status)
    save(F_DOCS, docs)
    return {"ok": not problems, "fixes": fixes, "problems": problems, "programs": len(programs)}


# ---------------------------------------------------------------- plan
def tier(p: dict, estado: str) -> str:
    nd = next_deadline(p)
    days = (nd[0] - TODAY).days if nd else None
    last = p.get("last_checked")
    stale = (TODAY - dt.date.fromisoformat(last)).days if last else 999
    if estado in ACTIVE_ESTADOS or (days is not None and days <= 45):
        return "A"
    if not p.get("deadline_is_confirmed_2027") or p.get("confidence") == "low":
        return "B"
    return "C" if stale < 7 else "B"


def cmd_plan(batch_size: int = 6) -> dict:
    programs = load(F_PROGRAMS, [])
    status = load(F_STATUS, {})
    wd = TODAY.weekday()
    todo, skipped = [], []
    for p in programs:
        e = estado_of(status, p["id"])
        if e in DEAD_ESTADOS:
            continue
        if all(d < TODAY for d, _, _ in deadlines(p)) and deadlines(p) and e not in ACTIVE_ESTADOS:
            skipped.append({"id": p["id"], "motivo": "prazos 2027 já passaram"})
            continue
        t = tier(p, e)
        h = int(hashlib.md5(p["id"].encode()).hexdigest(), 16)
        due = (t == "A"
               or (t == "B" and (h + TODAY.toordinal()) % 2 == 0)
               or (t == "C" and h % 7 == wd))
        last = p.get("last_checked")
        if last and (TODAY - dt.date.fromisoformat(last)).days >= 7:
            due = True
        (todo if due else skipped).append(
            {"id": p["id"], "name": p["name"], "url": p["url"], "tier": t,
             "portal": p.get("portal"),
             "atual": {k: p.get(k) for k in ("deadline_scholarship", "deadline_selffunded",
                                             "deadline_is_confirmed_2027", "applications_open",
                                             "tuition_eu_selffunded", "funding")}
             | {"requirements." + k: (p.get("requirements") or {}).get(k)
                for k in ("english", "final_year_students_allowed")},
             "focus": focus_for(p)} if due else {"id": p["id"], "motivo": f"nível {t}, não calha hoje"})
    by_id = {p["id"]: p for p in programs}
    batches = make_batches(todo, by_id)
    plan_batches = [{"lote": i + 1, "grupo": b["grupo"], "programas": b["programas"]}
                    for i, b in enumerate(batches)]
    save(D_RUNS / f"{TODAY}.plan.json", {"batches": plan_batches})
    return {
        "today": TODAY.isoformat(),
        "weekday": ["seg", "ter", "qua", "qui", "sex", "sab", "dom"][wd],
        "run_bolsas": wd == 0,
        "run_monthly_review": TODAY.day <= 7 and wd == 0,
        "existing": [{"id": p["id"], "name": p["name"]} for p in programs],
        "batches": plan_batches,
        "skipped": skipped,
        "counts": {"verificar": len(todo), "saltados": len(skipped)},
    }


MIN_BATCHES, MAX_BATCHES, TARGET_PER_BATCH = 4, 6, 6


def group_key(p: dict) -> str:
    """Portal > país (programas de um só país) > 'multi-país' (Erasmus Mundus/conjuntos)."""
    if p.get("portal"):
        return p["portal"]
    cs = p.get("countries") or []
    if p.get("type") in ("erasmus_mundus", "eu_joint_master") or len(cs) > 1:
        return "multi-país"
    return cs[0] if cs else "?"


def make_batches(todo: list, by_id: dict) -> list:
    """Divide os programas do dia em 4–6 lotes, mantendo cada país/portal junto sempre que possível."""
    n = len(todo)
    if n == 0:
        return []
    k = max(MIN_BATCHES, min(MAX_BATCHES, -(-n // TARGET_PER_BATCH)))
    k = min(k, n)
    cap = -(-n // k) + 1  # tolerância de +1 para não partir grupos sem necessidade
    groups = {}
    for x in todo:
        groups.setdefault(group_key(by_id[x["id"]]), []).append(x)
    # grupos maiores do que a capacidade são partidos em pedaços
    pieces = []
    for g, items in groups.items():
        items.sort(key=lambda x: (x["tier"], x["id"]))
        for i in range(0, len(items), cap):
            pieces.append((g, items[i:i + cap]))
    pieces.sort(key=lambda gp: -len(gp[1]))
    batches = [{"grupos": [], "programas": []} for _ in range(k)]
    for g, items in pieces:  # first-fit decrescente no lote menos carregado
        b = min(batches, key=lambda b: len(b["programas"]))
        b["programas"].extend(items)
        if g not in b["grupos"]:
            b["grupos"].append(g)
    batches = [b for b in batches if b["programas"]]
    for b in batches:
        b["grupo"] = " + ".join(b.pop("grupos"))
    return batches


def focus_for(p: dict) -> str:
    bits = []
    if not p.get("deadline_is_confirmed_2027"):
        bits.append("confirmar prazos 2027/28 (bolsa e geral)")
    if not p.get("tuition_eu_selffunded") or "confirmar" in str(p.get("tuition_eu_selffunded")).lower():
        bits.append("propinas UE")
    if p.get("type") == "erasmus_mundus":
        bits.append("n.º de bolsas e regras de finalistas")
    if not p.get("portal"):
        bits.append("portal de candidatura (ex.: universityadmissions.se, studyinfo.fi, uni-assist, Studielink)")
    return "; ".join(bits) or "alterações desde a última verificação"


# ---------------------------------------------------------------- ingest (respostas dos subagentes)
# Campos que um verificador pode propor e o tipo esperado do valor
ALLOWED_FIELDS = {
    "deadline_scholarship": "date", "deadline_selffunded": "date",
    "deadline_is_confirmed_2027": "bool", "applications_open": "bool",
    "tuition_eu_selffunded": "str", "funding": "str", "notes": "str", "portal": "str",
    "language": "str", "duration": "str", "start": "str", "url": "url", "documents": "list",
    "requirements.degree": "str", "requirements.gpa_min": "str", "requirements.english": "str",
    "requirements.final_year_students_allowed": "str", "requirements.other": "str",
}
OFFICIAL_DOMAINS = {  # portais/entidades oficiais aceites como fonte, além do domínio do programa
    "universityadmissions.se", "antagning.se", "studyinfo.fi", "opintopolku.fi", "uni-assist.de",
    "studielink.nl", "studyinholland.nl", "daad.de", "europa.eu", "dges.gov.pt", "a3es.pt",
    "optagelse.dk", "samordnaopptak.no", "campusfrance.org", "dreamapply.com",
}
NO_CHANGES = re.compile(r"^\W*sem\s+altera[çc][õo]es\W*$", re.I)


def reg_domain(url: str) -> str:
    m = re.match(r"^https://([^/:?#]+)", (url or "").strip().lower())
    if not m:
        return ""
    host = m[1].removeprefix("www.")
    parts = host.split(".")
    # domínios de 2.º nível compostos (ex.: ac.uk, edu.pt, gov.pt, com.pt)
    if len(parts) >= 3 and parts[-2] in ("ac", "edu", "gov", "co", "com", "org"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def parse_batch_output(text: str):
    """Devolve ('sem', None) | ('json', lista) | ('erro', motivo)."""
    t = (text or "").strip()
    if not t:
        return "erro", "resposta vazia"
    if NO_CHANGES.match(t):
        return "sem", None
    m = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if m:
        t = m[1].strip()
        if NO_CHANGES.match(t):
            return "sem", None
    i, j = t.find("["), t.rfind("]")
    if i < 0 or j < i:
        return "erro", "não é JSON nem 'sem alterações'"
    try:
        data = json.loads(t[i:j + 1])
    except json.JSONDecodeError as e:
        return "erro", f"JSON inválido ({e.msg})"
    if not isinstance(data, list):
        return "erro", "JSON não é uma lista"
    return "json", data


def validate_change(c: dict, p: dict):
    """Devolve (campo, valor) normalizados ou lança ValueError com o motivo."""
    campo, valor, fonte = c.get("campo"), c.get("valor"), c.get("fonte")
    kind = ALLOWED_FIELDS.get(campo)
    if not kind:
        raise ValueError(f"campo não permitido: {campo}")
    dom = reg_domain(fonte)
    if not dom:
        raise ValueError("fonte em falta ou não é https")
    allowed = {reg_domain(p.get("url"))} | OFFICIAL_DOMAINS
    if dom not in allowed and not any(dom.endswith("." + d) for d in OFFICIAL_DOMAINS):
        raise ValueError(f"fonte não oficial ({dom})")
    if kind == "date":
        if valor is not None:
            d, _ = parse_deadline(valor)
            if not d:
                raise ValueError("data não está em AAAA-MM-DD/AAAA-MM")
            if not dt.date(2026, 9, 1) <= d <= dt.date(2028, 6, 30):
                raise ValueError(f"data fora do ciclo 2027/28 ({valor})")
    elif kind == "bool":
        if not isinstance(valor, bool):
            raise ValueError("valor tem de ser true/false")
    elif kind == "list":
        if not (isinstance(valor, list) and all(isinstance(v, str) for v in valor)):
            raise ValueError("valor tem de ser lista de textos")
    elif kind == "url":
        if not reg_domain(valor):
            raise ValueError("URL inválido")
    else:
        if not isinstance(valor, str) or not valor.strip() or len(valor) > 600:
            raise ValueError("texto vazio ou demasiado longo")
        valor = valor.strip()
    return campo, valor


def cmd_ingest(lotes_dir: str, extra_path: str | None = None) -> dict:
    """Lê $RUN/lote-<n>.txt (resposta bruta de cada subagente, tal como veio), valida e aplica.
    Lote sem ficheiro ou ilegível = falhou: os seus programas ficam 'por verificar'."""
    plan = load(D_RUNS / f"{TODAY}.plan.json", {})
    programs = {p["id"]: p for p in load(F_PROGRAMS, [])}
    extra = load(Path(extra_path), {}) if extra_path else {}
    verified, failures, unverified, rejected, report = [], list(extra.get("failures", [])), [], [], []
    for b in plan.get("batches", []):
        n, ids = b["lote"], [x["id"] for x in b["programas"]]
        f = Path(lotes_dir) / f"lote-{n}.txt"
        kind, data = parse_batch_output(f.read_text(encoding="utf-8")) if f.exists() else ("erro", "subagente sem resposta")
        if kind == "erro":
            failures.append(f"Lote {n} ({b['grupo']}) falhou: {data}")
            unverified += [{"id": i, "motivo": f"lote {n} falhou: {data}"} for i in ids]
            report.append({"lote": n, "estado": "falhou", "motivo": data})
            continue
        changes, failed_ids = {}, {}
        for c in data or []:
            if not isinstance(c, dict):
                rejected.append({"lote": n, "motivo": "entrada não é objeto", "raw": str(c)[:120]})
                continue
            pid = c.get("id")
            if pid not in ids:
                rejected.append({"id": pid, "motivo": f"id fora do lote {n}"})
                continue
            if c.get("falha"):
                failed_ids[pid] = str(c["falha"])[:200]
                continue
            try:
                campo, valor = validate_change(c, programs[pid])
            except ValueError as e:
                rejected.append({"id": pid, "campo": c.get("campo"), "valor": c.get("valor"), "motivo": str(e)})
                continue
            prev = changes.setdefault(pid, {}).get(campo)
            if prev is not None and prev[0] != valor:
                rejected.append({"id": pid, "campo": campo, "motivo": "valores contraditórios no mesmo lote"})
                changes[pid][campo] = ("__conflict__", None)
                continue
            changes[pid][campo] = (valor, c["fonte"])
        for pid in ids:
            if pid in failed_ids:
                unverified.append({"id": pid, "motivo": failed_ids[pid]})
                continue
            ch = {k: v for k, v in changes.get(pid, {}).items() if v[0] != "__conflict__"}
            flat, req = {}, {}
            for campo, (valor, _) in ch.items():
                if campo.startswith("requirements."):
                    req[campo.split(".", 1)[1]] = valor
                else:
                    flat[campo] = valor
            if req:
                flat["requirements"] = req
            srcs = sorted({v[1] for v in ch.values()})
            verified.append({"id": pid, "changed": bool(flat), "changes": flat, "validated": True,
                             "evidence_url": srcs[0] if srcs else None,
                             "evidence_quote": " | ".join(srcs),
                             "summary_pt": "; ".join(f"{k} → {describe(v[0])}" for k, v in ch.items())})
        report.append({"lote": n, "estado": "ok", "alteracoes": sum(len(v) for v in changes.values()),
                       "falhas_programa": len(failed_ids)})
    results = {"verified": verified, "new": extra.get("new", []), "failures": failures,
               "opportunities": extra.get("opportunities", [])}
    save(D_RUNS / f"{TODAY}.results.json", results)
    res = cmd_apply(str(D_RUNS / f"{TODAY}.results.json"))
    run = load(D_RUNS / f"{TODAY}.json", {})
    run.setdefault("unverified", []).extend(unverified)
    run.setdefault("rejected", []).extend(rejected)
    run["batches"] = report
    save(D_RUNS / f"{TODAY}.json", run)
    return {"lotes": report, "por_verificar": [u["id"] for u in unverified],
            "rejeitadas": rejected + res["rejected"], **{k: res[k] for k in ("applied", "new", "to_evaluate")}}


def describe(v) -> str:
    if isinstance(v, bool):
        return "sim" if v else "não"
    if isinstance(v, str) and parse_deadline(v)[0]:
        d, prec = parse_deadline(v)
        return fmt(d, prec)
    if isinstance(v, list):
        return ", ".join(v)[:120]
    return str(v)[:120] if v is not None else "—"


# ---------------------------------------------------------------- apply
def cmd_apply(path: str) -> dict:
    """results.json = {"verified":[...], "new":[...], "failures":[...], "opportunities":[...]}"""
    res = load(Path(path), {})
    programs = load(F_PROGRAMS, [])
    status = load(F_STATUS, {})
    by_id = {p["id"]: p for p in programs}
    applied, rejected, new_added, dupes = [], [], [], []
    checked = set()

    for r in res.get("verified", []):
        pid = r.get("id")
        p = by_id.get(pid)
        if not p:
            rejected.append({"id": pid, "motivo": "id desconhecido"})
            continue
        checked.add(pid)
        p["last_checked"] = TODAY.isoformat()
        if not r.get("changed"):
            continue
        quote = (r.get("evidence_quote") or "").strip()
        url = r.get("evidence_url") or p.get("url")
        accepted = {}
        for field, val in (r.get("changes") or {}).items():
            if field in ("id", "first_seen", "fit", "eligibility", "eligibility_notes"):
                continue  # o avaliador trata destes
            if field in CRITICAL_FIELDS and len(quote) < 8 and not r.get("validated"):
                rejected.append({"id": pid, "campo": field, "valor": val,
                                 "motivo": "sem citação literal da fonte"})
                continue
            if field in DEADLINE_FIELDS and val is not None and parse_deadline(val)[0] is None:
                rejected.append({"id": pid, "campo": field, "valor": val,
                                 "motivo": "data não está em AAAA-MM-DD/AAAA-MM"})
                continue
            if field == "requirements" and isinstance(val, dict):
                old = dict(p.get("requirements") or {})
                old.update(val)
                val = old
            if p.get(field) != val:
                accepted[field] = {"antes": p.get(field), "depois": val}
                p[field] = val
        if accepted:
            p.setdefault("sources", []).append(
                {"date": TODAY.isoformat(), "url": url, "quote": quote[:400],
                 "fields": sorted(accepted)})
            p["sources"] = p["sources"][-8:]
            applied.append({"id": pid, "name": p["name"], "changes": accepted,
                            "evidence_url": url, "summary_pt": r.get("summary_pt", ""),
                            "needs_eval": True})

    for n in res.get("new", []):
        pid = n.get("id")
        name_key = re.sub(r"\W+", "", (n.get("name") or "").lower())[:25]
        dup = pid in by_id or any(
            re.sub(r"\W+", "", p["name"].lower())[:25] == name_key or p.get("url") == n.get("url")
            for p in programs)
        if dup or not pid:
            dupes.append(pid)
            continue
        n.setdefault("fit", 3)
        n.setdefault("eligibility", "atencao")
        n.setdefault("eligibility_notes", "Por avaliar")
        n.setdefault("confidence", "low")
        n["confidence"] = CONF_MAP.get(str(n["confidence"]).lower(), "low")
        n.setdefault("sources", [])
        n.setdefault("portal", None)
        n.setdefault("cycle", "2027/28")
        n["first_seen"] = n["last_checked"] = TODAY.isoformat()
        programs.append(n)
        by_id[pid] = n
        status.setdefault(pid, {"estado": "novo", "notas": ""})
        new_added.append({"id": pid, "name": n.get("name"), "url": n.get("url"), "needs_eval": True})

    save(F_PROGRAMS, programs)
    save(F_STATUS, status)
    run = load(D_RUNS / f"{TODAY}.json", {})
    run.setdefault("applied", []).extend(applied)
    run.setdefault("rejected", []).extend(rejected)
    run.setdefault("new", []).extend(new_added)
    run.setdefault("failures", []).extend(res.get("failures", []))
    run.setdefault("opportunities", []).extend(res.get("opportunities", []))
    run["checked"] = sorted(set(run.get("checked", [])) | checked)
    save(D_RUNS / f"{TODAY}.json", run)
    return {"applied": len(applied), "rejected": rejected, "new": [x["id"] for x in new_added],
            "duplicates_ignored": dupes,
            "to_evaluate": [x["id"] for x in applied + new_added]}


# ---------------------------------------------------------------- commands (respostas por email)
def cmd_commands(path: str) -> dict:
    """cmds.json = [{"type":"estado","id":..,"estado":..,"nota":..} |
                    {"type":"doc","doc":..,"estado":..,"nota":..} |
                    {"type":"nota","id":..,"nota":..}], com "message_id" em cada."""
    cmds = load(Path(path), [])
    status = load(F_STATUS, {})
    docs = load(F_DOCS, {})
    state = load(F_STATE, {})
    done = set(state.get("processed_messages", []))
    ok, bad = [], []
    new_mids = set()
    for c in cmds:
        mid = c.get("message_id")
        if mid and mid in done:
            continue
        if mid:
            new_mids.add(mid)
        t = c.get("type")
        if t in ("estado", "nota"):
            pid = resolve_id(c.get("id", ""), status)
            if not pid:
                bad.append({**c, "motivo": "programa não encontrado"})
                continue
            entry = status.setdefault(pid, {"estado": "novo", "notas": ""})
            if t == "estado":
                e = (c.get("estado") or "").lower().strip()
                if e not in ESTADOS:
                    bad.append({**c, "motivo": f"estado inválido (usa: {', '.join(ESTADOS)})"})
                    continue
                entry["estado"] = e
                entry["atualizado"] = TODAY.isoformat()
            if c.get("nota"):
                entry["notas"] = (entry.get("notas", "") + f" [{TODAY:%d/%m}] " + c["nota"]).strip()
            ok.append({"id": pid, **{k: c[k] for k in ("estado", "nota") if c.get(k)}})
        elif t == "doc":
            key = resolve_doc(c.get("doc", ""))
            e = (c.get("estado") or "").lower().strip()
            if not key or e not in DOC_ESTADOS:
                bad.append({**c, "motivo": f"doc/estado inválido (docs: {', '.join(DOC_CATEGORIES)}; estados: {', '.join(DOC_ESTADOS)})"})
                continue
            docs[key]["estado"] = e
            if c.get("nota"):
                docs[key]["notas"] = c["nota"]
            docs[key]["atualizado"] = TODAY.isoformat()
            ok.append({"doc": key, "estado": e})
        else:
            bad.append({**c, "motivo": "comando desconhecido"})
    done |= new_mids
    state["processed_messages"] = sorted(done)[-500:]
    save(F_STATUS, status)
    save(F_DOCS, docs)
    save(F_STATE, state)
    run = load(D_RUNS / f"{TODAY}.json", {})
    run.setdefault("commands_ok", []).extend(ok)
    run.setdefault("commands_bad", []).extend(bad)
    save(D_RUNS / f"{TODAY}.json", run)
    return {"ok": ok, "bad": bad}


def resolve_id(q: str, status: dict) -> str | None:
    q = q.strip().lower()
    if q in status:
        return q
    cands = [pid for pid in status if pid.startswith(q) or q in pid]
    return cands[0] if len(cands) == 1 else None


def resolve_doc(q: str) -> str | None:
    q = q.strip().lower()
    if q in DOC_CATEGORIES:
        return q
    for key, (label, kws) in DOC_CATEGORIES.items():
        if q in label.lower() or any(q == k for k in kws):
            return key
    return None


# ---------------------------------------------------------------- report
def score(p: dict, estado: str) -> float:
    s = p.get("fit", 3) * 2
    s += {"ok": 2, "atencao": 1, "bloqueio": -10}.get(p.get("eligibility"), 0)
    s += 1.5 if p.get("type") == "erasmus_mundus" else 0
    s += 1 if p.get("type") in ("tuition_free",) else 0
    s += {"high": 0.5, "medium": 0, "low": -0.5}.get(p.get("confidence"), 0)
    s += 1 if estado in ACTIVE_ESTADOS else 0
    return s


def build_report() -> dict:
    programs = load(F_PROGRAMS, [])
    status = load(F_STATUS, {})
    docs = load(F_DOCS, {})
    run = load(D_RUNS / f"{TODAY}.json", {})
    by_id = {p["id"]: p for p in programs}
    live = [p for p in programs if estado_of(status, p["id"]) not in DEAD_ESTADOS]

    rows = []
    for p in live:
        e = estado_of(status, p["id"])
        for d, prec, kind in deadlines(p):
            days = (d - TODAY).days
            rows.append({"p": p, "estado": e, "date": d, "prec": prec, "kind": kind, "days": days})
    rows.sort(key=lambda r: (r["date"], -r["p"]["fit"]))

    urgent, seen_u = [], set()
    for r in rows:  # uma linha por programa: o prazo mais próximo
        if (0 <= r["days"] <= 21 and r["p"]["eligibility"] != "bloqueio"
                and r["estado"] not in ("submetida", "entrevista", "aceite") and r["p"]["id"] not in seen_u):
            seen_u.add(r["p"]["id"])
            others = [x for x in deadlines(r["p"]) if x[0] > r["date"]]
            r = {**r, "other": others[0] if others else None}
            urgent.append(r)
    cal90 = [r for r in rows if 0 <= r["days"] <= 90]
    just_expired = [r for r in rows if -3 <= r["days"] < 0 and r["estado"] not in ("submetida", "entrevista", "aceite")]

    for r in urgent:
        need = doc_categories_for(r["p"])
        r["missing"] = [DOC_CATEGORIES[k][0] for k in sorted(need)
                        if docs.get(k, {}).get("estado") not in ("pronto", "n/a")]
        r["docs_unknown"] = not need

    future = [p for p in live if next_deadline(p) or not deadlines(p)]
    top = sorted((p for p in future if p["eligibility"] != "bloqueio"),
                 key=lambda p: -score(p, estado_of(status, p["id"])))[:5]

    # caminho crítico: para cada documento em falta, data limite = 1.º prazo que o exige - antecedência
    interest = [p for p in live if estado_of(status, p["id"]) in ACTIVE_ESTADOS] or top
    critical = []
    for key, lead in LEAD.items():
        if docs.get(key, {}).get("estado") in ("pronto", "n/a"):
            continue
        need = [(next_deadline(p), p) for p in interest if key in doc_categories_for(p) and next_deadline(p)]
        if not need:
            continue
        (d, prec, _), p = min(need, key=lambda x: x[0][0])
        by = d - dt.timedelta(days=lead)
        critical.append({"doc": DOC_CATEGORIES[key][0], "key": key, "by": by,
                         "days": (by - TODAY).days, "for": p["name"], "deadline": d})
    critical.sort(key=lambda c: c["by"])

    pipeline = {}
    for p in programs:
        e = estado_of(status, p["id"])
        pipeline[e] = pipeline.get(e, 0) + 1

    portals = {}
    for p in live:
        if p.get("portal") and next_deadline(p):
            portals.setdefault(p["portal"], []).append(p)
    portals = {k: v for k, v in portals.items() if len(v) > 1}

    news_n = len(run.get("applied", [])) + len(run.get("new", []))
    nxt = next((r for r in rows if r["days"] >= 0 and r["p"]["eligibility"] != "bloqueio"), None)
    subj = f"🎓 Mestrados UE · {TODAY:%d/%m} · {news_n} novidade{'s' if news_n != 1 else ''}"
    if nxt:
        short = re.split(r"\s[–—-]\s|\s\(", nxt["p"]["name"])[0][:40]
        subj += f" · próximo prazo: {short} ({nxt['days']} dia{'s' if nxt['days'] != 1 else ''})"
    if urgent and urgent[0]["days"] <= 3:
        subj = "⚠️ " + subj
    return dict(programs=programs, status=status, docs=docs, run=run, by_id=by_id, live=live,
                urgent=urgent, cal90=cal90, just_expired=just_expired, top=top,
                critical=critical, pipeline=pipeline, portals=portals, subject=subj,
                news_n=news_n)


# ---- HTML (tabelas simples, estilos inline: o Gmail ignora <style>)
C = {"ink": "#1f2328", "muted": "#59636e", "line": "#d1d9e0", "bg": "#f6f8fa",
     "red": "#b42318", "amber": "#9a6700", "green": "#1a7f37", "blue": "#0969da"}
E = html.escape


def badge(text, color):
    return (f'<span style="display:inline-block;padding:1px 6px;border-radius:10px;'
            f'border:1px solid {color};color:{color};font-size:12px;white-space:nowrap">{E(text)}</span>')


def elig_badge(e):
    return badge({"ok": "elegível", "atencao": "atenção", "bloqueio": "bloqueio"}.get(e, e),
                 {"ok": C["green"], "atencao": C["amber"], "bloqueio": C["red"]}.get(e, C["muted"]))


def days_badge(n):
    col = C["red"] if n <= 7 else C["amber"] if n <= 21 else C["muted"]
    return badge("hoje" if n == 0 else f"{n} d", col)


def link(p, text=None):
    return f'<a href="{E(p.get("url") or "#")}" style="color:{C["blue"]};text-decoration:none">{E(text or p["name"])}</a>'


def section(title, body, note=""):
    n = f'<div style="color:{C["muted"]};font-size:12px;margin:-4px 0 8px">{note}</div>' if note else ""
    return (f'<h2 style="font-size:16px;margin:24px 0 8px;padding-bottom:4px;'
            f'border-bottom:1px solid {C["line"]}">{title}</h2>{n}{body}')


def table(head, rows):
    th = "".join(f'<th style="text-align:left;padding:6px 8px;font-size:12px;color:{C["muted"]};'
                 f'border-bottom:1px solid {C["line"]}">{h}</th>' for h in head)
    tr = "".join("<tr>" + "".join(f'<td style="padding:6px 8px;vertical-align:top;'
                                  f'border-bottom:1px solid {C["line"]}">{c}</td>' for c in r) + "</tr>"
                 for r in rows)
    return (f'<table role="presentation" style="width:100%;border-collapse:collapse;font-size:14px">'
            f'<thead><tr>{th}</tr></thead><tbody>{tr}</tbody></table>')


def date_cell(r):
    conf = r["p"].get("deadline_is_confirmed_2027")
    tag = "" if conf else f' <span style="color:{C["amber"]};font-size:12px">estimado</span>'
    approx = " (dia por confirmar)" if r["prec"] == "mes" else ""
    return f'{fmt(r["date"], r["prec"])}{approx}{tag}'


def render_html(R: dict, extra: dict) -> str:
    run, parts = R["run"], []
    short = (not R["urgent"] and not R["news_n"] and not extra.get("opportunities")
             and TODAY.weekday() != 0)

    # 0. Resumo em 3 linhas (o LLM pode passar um "headline" mais humano)
    if extra.get("headline"):
        parts.append(f'<p style="font-size:15px;margin:0 0 12px">{E(extra["headline"])}</p>')

    # 1. Ação urgente
    if R["urgent"]:
        rows = []
        for r in R["urgent"]:
            miss = ("lista de documentos desconhecida — ver site" if r["docs_unknown"]
                    else ", ".join(r["missing"]) if r["missing"] else "✓ tudo marcado como pronto")
            if r.get("other"):
                miss += f' · depois: {r["other"][2]} a {fmt(r["other"][0], r["other"][1])}' 
            rows.append([days_badge(r["days"]), f'{link(r["p"])}<br><span style="color:{C["muted"]};font-size:12px">'
                         f'{E(r["kind"])} · {date_cell(r)} · estado: {E(r["estado"])}</span>',
                         f'<span style="font-size:13px">{E(miss)}</span>'])
        body = table(["Faltam", "Programa", "Documentos por preparar"], rows)
    else:
        body = f'<p style="color:{C["muted"]}">Nenhum prazo nos próximos 21 dias.</p>'
    parts.append(section("🚨 Ação urgente (21 dias)", body))

    # 1b. Prazos que passaram
    if R["just_expired"]:
        items = "".join(f'<li>{link(r["p"])} — {fmt(r["date"])} ({r["kind"]}). Se te candidataste, responde '
                        f'<code>{E(r["p"]["id"])}: submetida</code>; se não, vai sair do relatório.</li>'
                        for r in R["just_expired"])
        parts.append(section("⌛ Prazos que acabaram de passar", f"<ul>{items}</ul>"))

    # 2. Plano da semana (caminho crítico)
    if R["critical"]:
        rows = []
        for c in R["critical"][:6]:
            when = "JÁ (atrasado)" if c["days"] < 0 else f'até {fmt(c["by"])}'
            col = C["red"] if c["days"] <= 7 else C["amber"] if c["days"] <= 21 else C["ink"]
            rows.append([f'<b style="color:{col}">{E(when)}</b>', E(c["doc"]),
                         f'<span style="font-size:12px;color:{C["muted"]}">para {E(c["for"][:50])} '
                         f'(prazo {fmt(c["deadline"])})</span>'])
        parts.append(section("🗓️ Caminho crítico — o que tens de fazer e até quando",
                             table(["Quando", "Tarefa", "Porquê"], rows),
                             "Calculado a partir dos teus prazos e do estado em docs.json."))

    # 3. Novidades
    news = []
    for a in run.get("applied", []):
        p = R["by_id"].get(a["id"], {"name": a["name"], "url": a["evidence_url"]})
        fields = ", ".join(a["changes"])
        news.append(f'<li>{link(p)} — {E(a.get("summary_pt") or fields)} '
                    f'<a href="{E(a["evidence_url"] or "#")}" style="color:{C["muted"]};font-size:12px">[fonte]</a></li>')
    for n in run.get("new", []):
        p = R["by_id"].get(n["id"], n)
        news.append(f'<li>🆕 {link(p)} — fit {p.get("fit", "?")}/5 · {elig_badge(p.get("eligibility"))} · '
                    f'{E(TYPE_LABEL.get(p.get("type"), ""))}</li>')
    if news:
        parts.append(section("📰 Novidades de hoje", f'<ul style="padding-left:18px">{"".join(news)}</ul>'))

    if not short:
        # 4. Calendário 90 dias
        if R["cal90"]:
            rows = [[fmt(r["date"], r["prec"]) + ("" if r["p"].get("deadline_is_confirmed_2027")
                                                  else f' <span style="color:{C["amber"]};font-size:11px">est.</span>'),
                     link(r["p"], r["p"]["name"][:55]) + f' <span style="font-size:12px;color:{C["muted"]}">({r["kind"]})</span>',
                     E(TYPE_LABEL.get(r["p"]["type"], "")), elig_badge(r["p"]["eligibility"]),
                     f'{r["p"]["fit"]}/5'] for r in R["cal90"]]
            parts.append(section("📅 Calendário — próximos 90 dias",
                                 table(["Data", "Programa", "Tipo", "Elegib.", "Fit"], rows),
                                 "est. = estimado com base em 2026 (não confirmado para 2027)."))
        # 5. Portais agrupados
        if R["portals"]:
            items = "".join(
                f'<li><b>{E(k)}</b>: {", ".join(E(p["name"].split(" – ")[0][:30]) for p in v)} '
                f'— uma única candidatura/conta cobre todos; confirma o n.º máximo de opções.</li>'
                for k, v in R["portals"].items())
            parts.append(section("🧩 Candidaturas agrupadas por portal", f"<ul>{items}</ul>"))
        # 6. Top 5
        rows = []
        for p in R["top"]:
            nd = next_deadline(p)
            rows.append([link(p, p["name"][:60]) + f'<br><span style="font-size:12px;color:{C["muted"]}">'
                         f'{E(p.get("eligibility_notes") or "")[:160]}</span>',
                         f'{p["fit"]}/5', elig_badge(p["eligibility"]),
                         fmt(nd[0], nd[1]) if nd else "por confirmar"])
        parts.append(section("⭐ Top 5 para ti", table(["Programa", "Fit", "Elegib.", "Próx. prazo"], rows)))
        # 7. Checklist pessoal (docs.json)
        rows = []
        for key, d in R["docs"].items():
            col = {"pronto": C["green"], "em curso": C["amber"], "n/a": C["muted"]}.get(d.get("estado"), C["red"])
            rows.append([badge(d.get("estado", "falta"), col), E(d.get("nome", key)),
                         f'<code style="font-size:12px">{E(key)}</code>',
                         f'<span style="font-size:12px;color:{C["muted"]}">{E(d.get("notas", ""))}</span>'])
        parts.append(section("✅ Checklist pessoal", table(["Estado", "Documento", "Código", "Notas"], rows)))

    # 8. Bolsas/eventos + pipeline (segundas) — o LLM passa "opportunities"
    opp = extra.get("opportunities") or run.get("opportunities") or []
    if opp:
        items = "".join(f'<li>{E(o.get("title", ""))}{" — " + E(o["date"]) if o.get("date") else ""} '
                        f'<a href="{E(o.get("url", "#"))}" style="color:{C["blue"]}">[fonte]</a>'
                        f'{"<br><span style=font-size:12px>" + E(o["why"]) + "</span>" if o.get("why") else ""}</li>'
                        for o in opp)
        parts.append(section("💶 Bolsas e eventos", f"<ul>{items}</ul>"))
    if TODAY.weekday() == 0 or extra.get("show_pipeline"):
        pl = " · ".join(f"{E(k)}: <b>{v}</b>" for k, v in sorted(R["pipeline"].items(),
                                                              key=lambda kv: ESTADOS.index(kv[0]) if kv[0] in ESTADOS else 99))
        parts.append(section("📊 Pipeline", f"<p>{pl}</p>"))
    if extra.get("monthly_review"):
        parts.append(section("🧭 Revisão mensal", f'<p>{E(extra["monthly_review"])}</p>'))

    # 9a. O que ficou por verificar (lotes falhados ou programas que o subagente não conseguiu abrir)
    if run.get("unverified"):
        seen_uv, items = set(), []
        for u in run["unverified"]:
            if u["id"] in seen_uv:
                continue
            seen_uv.add(u["id"])
            p = R["by_id"].get(u["id"], {"name": u["id"], "url": "#"})
            items.append(f'<li>{link(p, p["name"][:60])} — {E(u["motivo"])}</li>')
        parts.append(section(f"⚠️ Ficou por verificar hoje ({len(seen_uv)})",
                             f'<ul style="font-size:13px">{"".join(items)}</ul>',
                             "Dados destes programas mantêm-se os da última verificação; nova tentativa amanhã."))

    # 9b. Problemas/transparência
    probs = []
    for f in run.get("failures", []):
        probs.append(f"<li>{E(str(f))}</li>")
    for r in run.get("rejected", []):
        campo = f' a <code>{E(str(r["campo"]))}</code>' if r.get("campo") else ""
        probs.append(f'<li>{E(str(r.get("id") or "lote " + str(r.get("lote", "?"))))}: alteração{campo} '
                     f'ignorada — {E(r["motivo"])}</li>')
    for c in run.get("commands_bad", []):
        probs.append(f'<li>Comando não aplicado: <code>{E(c.get("raw", str(c)))}</code> — {E(c["motivo"])}</li>')
    if probs:
        parts.append(section("🔎 Por verificar / avisos", f'<ul style="font-size:13px">{"".join(probs)}</ul>'))
    if run.get("commands_ok"):
        items = "".join(f'<li>{E(c.get("id") or c.get("doc"))} → {E(c.get("estado") or "nota")}</li>'
                        for c in run["commands_ok"])
        parts.append(section("📥 Atualizações que enviaste", f"<ul>{items}</ul>"))

    # Rodapé + instruções de resposta
    n_live = len(R["live"])
    footer = (f'<div style="margin-top:28px;padding:12px;background:{C["bg"]};border-radius:8px;'
              f'font-size:12px;color:{C["muted"]};line-height:1.6">'
              f'<b>Responde a este email para atualizar</b> (uma linha por comando):<br>'
              f'<code>cybersure: a preparar</code> · <code>kth-cybersecurity: descartado - muito teórico</code><br>'
              f'<code>doc ingles: em curso - IELTS marcado 10/01</code> · <code>nota radboud: falar com prof X</code><br>'
              f'Estados: {", ".join(ESTADOS)}. Docs: {", ".join(DOC_CATEGORIES)}.<br><br>'
              f'{n_live} programas acompanhados ({len(R["programs"])} no total) · '
              f'{len(run.get("checked", []))} verificados hoje · {TODAY:%d/%m/%Y}<br>'
              f'Dados: {E(str(DATA))}</div>')
    body = "".join(parts) + footer
    return (f'<!DOCTYPE html><html><body style="margin:0;padding:0;background:#ffffff">'
            f'<div style="max-width:680px;margin:0 auto;padding:16px;font-family:-apple-system,Segoe UI,'
            f'Roboto,Helvetica,Arial,sans-serif;color:{C["ink"]};line-height:1.45">'
            f'<h1 style="font-size:20px;margin:0 0 4px">🎓 Mestrados UE — {TODAY:%d/%m/%Y}</h1>'
            f'<div style="color:{C["muted"]};font-size:13px;margin-bottom:12px">'
            f'{R["news_n"]} novidades · {len(R["urgent"])} prazos em 21 dias</div>'
            f'{body}</div></body></html>')


def render_text(R: dict) -> str:
    lines = [R["subject"], ""]
    lines.append("AÇÃO URGENTE:" if R["urgent"] else "Sem prazos nos próximos 21 dias.")
    for r in R["urgent"]:
        lines.append(f"- {r['days']}d · {r['p']['name']} · {fmt(r['date'])} ({r['kind']}) · falta: "
                     + ("ver site" if r["docs_unknown"] else ", ".join(r["missing"]) or "nada"))
    for c in R["critical"][:5]:
        lines.append(f"- até {fmt(c['by'])}: {c['doc']}")
    lines.append("\nResponde com 'id: estado' ou 'doc ingles: pronto' para atualizar.")
    return "\n".join(lines)


def cmd_report(args) -> dict:
    extra = {}
    if "--extra" in args:
        extra = load(Path(args[args.index("--extra") + 1]), {})
    outp = Path(args[args.index("--out") + 1]) if "--out" in args else D_RUNS / f"{TODAY}.email.html"
    R = build_report()
    h = render_html(R, extra)
    outp.parent.mkdir(parents=True, exist_ok=True)
    outp.write_text(h, encoding="utf-8")
    return {"subject": R["subject"], "html_path": str(outp), "html_bytes": len(h),
            "text": render_text(R), "urgent": len(R["urgent"]), "news": R["news_n"],
            "to_evaluate": [x["id"] for x in R["run"].get("applied", []) + R["run"].get("new", [])]}


# ---------------------------------------------------------------- calendário
def cmd_calendar_plan() -> dict:
    """Eventos para prazos de programas com estado ativo + lembretes do caminho crítico."""
    programs = load(F_PROGRAMS, [])
    status = load(F_STATUS, {})
    state = load(F_STATE, {})
    known = state.get("calendar", {})
    want = {}
    for p in programs:
        e = estado_of(status, p["id"])
        if e not in ("interesse", "a preparar"):
            continue
        for d, prec, kind in deadlines(p):
            if d < TODAY or prec != "dia":
                continue
            key = f"{p['id']}:{kind}"
            want[key] = {"key": key, "summary": f"🎓 Prazo {kind}: {p['name'][:60]}",
                         "date": d.isoformat(),
                         "description": f"{p.get('url')}\nConfirmado 2027: {p.get('deadline_is_confirmed_2027')}\n"
                                        f"Criado pela app Mestrados UE.",
                         "reminders_days": [14, 3]}
    create = [v for k, v in want.items() if k not in known]
    update = [{**v, "event_id": known[k]["event_id"]} for k, v in want.items()
              if k in known and known[k].get("date") != v["date"]]
    delete = [{"key": k, "event_id": v["event_id"]} for k, v in known.items() if k not in want]
    return {"create": create, "update": update, "delete": delete}


def cmd_calendar_saved(path: str) -> dict:
    m = load(Path(path), {})
    state = load(F_STATE, {})
    cal = state.setdefault("calendar", {})
    plan = {x["key"]: x for x in cmd_calendar_plan()["create"] + cmd_calendar_plan()["update"]}
    for key, eid in m.items():
        if eid is None:
            cal.pop(key, None)
        else:
            cal[key] = {"event_id": eid, "date": plan.get(key, {}).get("date", cal.get(key, {}).get("date"))}
    save(F_STATE, state)
    return {"calendar_events": len(cal)}


# ---------------------------------------------------------------- finish
def cmd_finish(args) -> dict:
    programs = load(F_PROGRAMS, [])
    save(D_HISTORY / f"{TODAY}.json", programs)
    removed = []
    for f in D_HISTORY.glob("*.json"):
        try:
            if (TODAY - dt.date.fromisoformat(f.stem)).days > 60:
                f.unlink()
                removed.append(f.name)
        except ValueError:
            pass
    for f in D_RUNS.glob("*"):
        try:
            if (TODAY - dt.date.fromisoformat(f.name[:10])).days > 30:
                f.unlink()
        except ValueError:
            pass
    state = load(F_STATE, {})
    state["last_run"] = TODAY.isoformat()
    state["last_email_sent"] = "--email-sent" in args
    save(F_STATE, state)
    return {"history": f"{TODAY}.json", "removed": removed}


def main(argv):
    if len(argv) < 2:
        print(__doc__)
        return 1
    c, a = argv[1], argv[2:]
    if c == "validate":
        out(cmd_validate())
    elif c == "plan":
        out(cmd_plan())
    elif c == "apply":
        out(cmd_apply(a[0]))
    elif c == "ingest":
        out(cmd_ingest(a[0], a[a.index("--extra") + 1] if "--extra" in a else None))
    elif c == "commands":
        out(cmd_commands(a[0]))
    elif c == "report":
        out(cmd_report(a))
    elif c == "calendar-plan":
        out(cmd_calendar_plan())
    elif c == "calendar-saved":
        out(cmd_calendar_saved(a[0]))
    elif c == "finish":
        out(cmd_finish(a))
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
