# brain-api

Autoridade de identidade da Brain: contas, clínicas, papéis, planos, cobrança Stripe e porta de entrada do Portal. FastAPI + SQLAlchemy + Alembic.

## Comandos
- Instalar: `uv sync`
- Testes: `uv run python -m pytest` (SQLite em memória)
- Lint: `uv run ruff check .`

## Armadilhas
- A migração não roda no deploy: o container só sobe a API. `alembic upgrade head` vem antes do código novo.
- Se o alembic reclamar de um módulo `secretaria`, o build trocou `migrations/env.py` pelo do outro repositório.
- O EasyPanel transforma 502 em página HTML. Recusa permanente sai como 4xx.
- Feche a sessão do banco antes de chamada de rede nas rotas do Portal.
- `STRIPE_PRICE_MAP` com chaves novas sobe no mesmo deploy do código que as aceita.
- `TRUSTED_PROXY_CIDRS` errado quebra os limites por IP.
- `SECRET_KEY` é a mesma do PreCheck: trocá-la derruba as sessões dos dois. `SECRETARIA_API_KEY` e `PRECHECK_API_KEY` são pares separados.

## Decisões
- Entitlement não vai no JWT nem em `/auth/me`. Ler entitlement nunca chama a Stripe; quem escreve cobrança é o webhook (exceção: `add-product` bem-sucedido).
- Todo caminho novo que ativa um produto chama `onboarding_sync.ensure_products_provisioned`.
- Conta do paciente é única por e-mail; clínica nova entra só por convite. `MessagePatient.id` nunca muda: secretarIA e PreCheck o guardam.
- O chat reconhece e-mail com conta (`account_exists`). O risco de enumeração foi aceito; não "corrigir".
- E-mail digitado por quem conversa fica salvo e visível para a clínica, mesmo sem código. Nunca esconder nem apagar.
- Falta de pagamento não bloqueia o Portal; só o PreCheck é recusado.
- `PORTAL_PRECHECK_HANDOFF_ENABLED` fica `false`: os produtos são separados.
- Médico revogado ou removido some para o paciente. Se a secretarIA não responder, a operação falha.
- Não há cascade entre bancos; o PreCheck pode anonimizar em vez de apagar.

## Documentação
`docs/` é a fonte. Atualize depois de validar. `docs/PORTAL_MESSAGING_API.md` é o contrato do canal: mudou rota ou formato, atualize no mesmo trabalho.

Texto anterior deste arquivo: `_arquivo/2026-12-22/CLAUDE-antigo.md` (histórico; não seguir).
