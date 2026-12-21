# CHECKPOINT: histórico de quem usou o demo (TASK-126)

Estado (2026-12-21): LOCAL; sem push, sem deploy. Migração `0051_demo_visits` (aditiva) ANTES do código.

`POST /public/demo-visits` (sem login; `api/public_demo.py`) registra nome, clínica, etapa e clique em comprar.
Nunca a configuração do demo. O id é um UUID v4 do navegador; a etapa só avança. Limite por IP em
`DEMO_VISIT_RATE_LIMIT_PER_MIN`. Admin lista e apaga em `/admin/demo-visits`. Contrato em `CONTRACTS.md`.

Antes do deploy: confirmar que `TRUSTED_PROXY_CIDRS` está configurado, senão todos os visitantes dividem o mesmo
limite. Não há expurgo automático (decisão do dono pendente).
