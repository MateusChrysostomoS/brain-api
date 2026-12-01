# brain-api — instruções para Codex

TASK-083 (2026-11-13): rota interna `GET /internal/tenants/{id}/professional-accounts` (agenda compartilhada por pessoa na secretarIA; só vínculos aceitos e ativos). LOCAL, sem deploy; ver [checkpoint](docs/CHECKPOINT_agenda_multi_unidades.md) e `secretarIA/docs/CHECKPOINT_agenda_multi_unidades.md`.

Planejamento out-of-MVP (2026-10-21): [ordem e prompts das sessões](../z_prompts/PROMPT_OUT_OF_MVP_ORDEM_SESSOES.md) — sessões 02 e 06; aceite integrado 08. Planejado em 2026-10-21 e hoje EXECUTADO na maior parte (em `main` desde 2026-10-27); o roteiro fica como histórico, sessões sequenciais em worktrees de tarefa. Continuidade central em `../tasks/TASK-066/CONTINUACAO_OUT_OF_MVP.md`.

Plano preparado (2026-10-08): [avisos ao médico, entrada por lembrete e QA R6](../z_prompts/PROMPT_CORRECAO_EMAIL_MEDICO_ENTRADA_LEMBRETE_R6.md). Participação condicional: preservar contexto do link e identidade final no gateway. Apenas planejamento, sem alteração de contrato nesta rodada.

Leia `CLAUDE.md` como documentação operacional compartilhada, além de `../AGENTS.md`, `../AI_WORKFLOW.md` e `../PRODUCTS.md`. Preserve as regras de autorização e isolamento de tenant da workspace.

## Plano preparado

- [Equipe, conta multi-clínica e clínica própria](../z_prompts/ROTEIRO_EQUIPE_CONTA_MULTI_CLINICA.md) — prompts 1 (conta/vínculos), 2 (restauro) e 4 (criação autenticada de clínica); contrato para 3 (login/seletor). Hoje EXECUTADO (TASK-062/065, em `main`); o roteiro fica como histórico. Decisões do dono fechadas em 2026-10-13.

  Revisão pós-TASK-056: preservar recuperação por código e mailer do brain-api; sequência 1 → 2/3 em paralelo com ownership/worktrees separados → aceite integrado → 4. Reset acompanha conta pessoal sem restaurar vínculos revogados.

- [Vínculo PreCheck e estabilidade Brain-Message](../z_prompts/PROMPT_BRAIN_MESSAGE_PRECHECK_VINCULO_E_ESTABILIDADE.md) — TASK-036; 409 confirmado `precheck_account_not_linked`, reparo pontual a validar e limitação de repetição no frontend. PLANEJADO, sem execução/publicação autorizada.
