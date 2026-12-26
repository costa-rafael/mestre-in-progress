# mestre (in progress)

Acompanha todos os dias mestrados de cibersegurança com financiamento ou propinas baixas na UE: prazos, requisitos, bolsas e documentos em falta. Envia o resultado por email.

Corre como tarefa agendada do Claude. O Claude faz a pesquisa com subagentes em paralelo; o motor em Python valida os dados, calcula os prazos e gera o email.

## Estrutura

| Ficheiro | Para que serve |
|---|---|
| `SKILL.md` | Instruções da tarefa diária |
| `tools/app.py` | Motor: validação, plano, relatório e calendário (só biblioteca padrão do Python) |
| `.claude/agents/verificador-mestrados.md` | Subagente que confirma dados nas páginas oficiais |
| `data/programs.json` | Base de dados de programas |
| `data/funding_pt.md` | Fontes de financiamento em Portugal |
| `examples/` | Modelos do perfil e da lista de documentos |

## Como usar

1. Copia os modelos e preenche o teu perfil:

   ```bash
   cp examples/*.json data/
   ```

2. Em `SKILL.md`, troca `<PASTA_DO_PROJETO>` e `<O_TEU_EMAIL>`.
3. Valida os dados e gera um relatório:

   ```bash
   python3 tools/app.py validate
   python3 tools/app.py report
   ```

4. Cria uma tarefa agendada no Claude com o conteúdo de `SKILL.md`. Precisa dos conectores Gmail e Google Calendar.

## Notas

- `fit` e `eligibility` vêm com valores neutros: dependem do perfil de cada pessoa.
- Os dados podem estar desatualizados. Confirma sempre os prazos na página oficial.
- Perfil, estado das candidaturas, emails e histórico ficam só no computador (ver `.gitignore`).
