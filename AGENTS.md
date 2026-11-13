# brain-api — instruções para Codex

TASK-083 (2026-11-13): rota interna `GET /internal/tenants/{id}/professional-accounts` (agenda compartilhada por pessoa na secretarIA; só vínculos aceitos e ativos). LOCAL, sem deploy; ver [checkpoint](docs/CHECKPOINT_agenda_multi_unidades.md) e `secretarIA/docs/CHECKPOINT_agenda_multi_unidades.md`.

Plano preparado (2026-10-08): [avisos ao médico, entrada por lembrete e QA R6](../z_prompts/PROMPT_CORRECAO_EMAIL_MEDICO_ENTRADA_LEMBRETE_R6.md). Participação condicional: preservar contexto do link e identidade final no gateway. Apenas planejamento, sem alteração de contrato nesta rodada.

Leia `CLAUDE.md` como documentação operacional compartilhada, além de `../AGENTS.md`, `../AI_WORKFLOW.md` e `../PRODUCTS.md`. Preserve as regras de autorização e isolamento de tenant da workspace.

## Plano preparado

- [Vínculo PreCheck e estabilidade Brain-Message](../z_prompts/PROMPT_BRAIN_MESSAGE_PRECHECK_VINCULO_E_ESTABILIDADE.md) — TASK-036; 409 confirmado `precheck_account_not_linked`, reparo pontual a validar e limitação de repetição no frontend. PLANEJADO, sem execução/publicação autorizada.
