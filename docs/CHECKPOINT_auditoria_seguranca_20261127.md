# Correções da auditoria de 27/11/2026

TASK-100. Alterações locais nos worktrees de brain-api, secretarIA, Brain Message e brain-frontend. Produção segue sem publicação autorizada.

| Achados | Proteção |
|---|---|
| F1 e F4 | Cadastro comprova acesso ao e-mail antes de consultar a existência de conta (F1, mantido). **F4 foi revertido pela TASK-102 (2026-11-29)** por decisão do dono (S2-04 é risco aceito): o chat volta a dizer "seu e-mail já está no nosso sistema" e manda o código na hora para quem já tem conta ([checkpoint](CHECKPOINT_portal_email_ja_cadastrado.md)). |
| F2, F3 e F8 | Teto de chaves em memória, expiração de baldes ociosos, endereço entregue pelo servidor após validação do proxy e limite de login persistente por e-mail normalizado. |
| F5, F12 e F20 | Só quem tem permissão de cobrança reinicia o teste. Cada clínica pode reiniciar uma vez. A migração inicia o registro na publicação. |
| F6 e F13 | A Meta deve confirmar o vínculo entre o número e a conta do WhatsApp usando o token emitido no onboarding. Os dois serviços suprimem os logs de requisições HTTP que continham as credenciais. |
| F7, F22 e F26 | Desafios independentes por navegador ou visita, tentativas preservadas no reenvio dentro do mesmo desafio e limites persistentes por caixa de entrada. Um código entregue sobrevive aos pedidos de outro contexto. Novos envios ainda podem ser adiados se o limite daquela caixa for atingido antes da primeira confirmação. |
| F9 | A URL de retorno consulta o estado do pagamento. A sessão existente ou o login normal dão acesso ao portal. |
| F10, F18, F19 e F25 | A cota maior só entra após a confirmação da nova fatura. A redução imediata de plano é bloqueada. O histórico de novos testes fica vinculado ao cartão, e-mail e telefone a partir da publicação, e a cota PreCheck do combo só entra após ativação paga. Checkout adicional tem orçamento persistente e idempotência. Eventos antigos deixam de reativar assinaturas canceladas. |
| F11 | Secretárias podem selecionar agendas da sua clínica. Médicos e gestores veem a agenda do próprio vínculo, inclusive nas rotas de consultas e pacientes do portal. Um gestor sem vínculo profissional fica com a agenda vazia. |
| F14 e F24 | Clínica com produto habilitado e em dia pode convidar com limites por equipe e remetente. O texto enviado por usuários é normalizado nos e-mails da Brain. |
| F15 | Orçamento de tentativas por cadastro e cupom novo gerado aleatoriamente. Cupons antigos continuam válidos até expiração ou desativação. |
| F16, F17, F21 e F27 | Logout total revoga sessões e visitas associadas. A leitura das opções limita corpo e tempo fora da conexão com o banco. Mensagens e anexos anônimos têm limites de escopo restrito. |
| F23, F28 e F29 | A troca exige senha atual ou prova de primeiro acesso, e revoga as sessões precedentes. O servidor confirma a origem do valor usado antes de revogar outras sessões por reutilização. |
| F30 e F31 | PreCheck e provisionamento exigem produto habilitado. Clínicas que já tinham secretarIA provisionada podem manter a configuração durante uma interrupção de pagamento. |
| F32 | A auditoria mantém um identificador da solicitação independente da pessoa. A migração substitui os hashes antigos da tabela ativa. |

## Publicação e configuração

1. No Easypanel, abra o serviço **brain-api → Environment** e defina `TRUSTED_PROXY_CIDRS`. Use os IPs internos do proxy de entrada (Traefik) e, quando forem saltos confirmados, dos Nginx que encaminham a requisição até a API. Separe os endereços ou redes dedicadas por vírgulas. Use `/32` para um único IPv4 e `/128` para um único IPv6. O Dockerfile desativa o processamento de cabeçalhos no Uvicorn para que a própria API valide a cadeia a partir do endereço da conexão. Se houver um comando de inicialização personalizado, mantenha `--no-proxy-headers` nele. Confira em homologação a separação entre dois clientes. [Serviço App do Easypanel](https://easypanel.io/docs/services/app)
2. Confira o envio de e-mail do brain-api por `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_USE_TLS` e `EMAIL_FROM_ADDRESS`. O cadastro público passa a depender do recebimento do código. Confirme também que os pedidos e a validação do código do paciente passam pela mesma origem HTTPS do Portal.
3. Faça backup e aplique `alembic upgrade head` no banco do brain-api até `0040_staff_abuse_guards`. A cadeia começa em `0037_billing_security`. Ela também encerra as credenciais legadas de retorno do checkout e substitui os hashes da auditoria ativa, sem possibilidade de reconstruí-los na reversão.
4. Publique a API e o worker da secretarIA juntos, para disponibilizar o filtro por profissional e a prova Meta. Em seguida, publique brain-api e brain-frontend na mesma janela. O frontend novo depende da rota que envia o código, e o backend novo exige o código no cadastro. Publique Brain Message após os backends. Durante a troca, recarregue abas antigas do cadastro.
5. No app Meta ligado ao WhatsApp, localize o segredo em **Configurações do app → Básico**. Redefina o segredo e substitua `META_APP_SECRET` no brain-api e nos serviços da secretarIA que usam esse mesmo app, incluindo API e worker se compartilham a variável. Faça a troca na mesma janela. Confirme a entrega do webhook e uma conexão em conta de homologação. [Documentação da Meta](https://developers.facebook.com/docs/graph-api/guides/secure-requests)
6. Restrinja o acesso aos logs históricos com o segredo antigo e trate as cópias conforme a política de retenção. Inclua na revisão os hashes antigos da auditoria que ainda existam em backups ou exportações.
7. Desative os cupons curtos ainda ativos. No ambiente operacional autorizado, use `python scripts/create_courtesy_coupon.py --code <codigo-antigo> --deactivate` para desativar. Para emitir outro, omita `--code` e informe `--max-uses` e `--expires-in-days`, por exemplo `python scripts/create_courtesy_coupon.py --plan precheck_basic --max-uses 1 --expires-in-days 7`. Compartilhe o código gerado apenas com o destinatário.

Antes de liberar cobrança real, valide no modo de teste do Stripe os cenários de cartão novo, cartão já usado, recusa da primeira cobrança, upgrade pago e cancelamento. O upgrade pago inicia um novo ciclo no Stripe e credita o período não usado. O cadastro em retorno por outro navegador pede login.

Veja também [segurança do portal do paciente](CHECKPOINT_portal_security_otp.md) e [segurança de contas de equipe](CHECKPOINT_staff_security.md).

### Como localizar os proxies

No host Docker do Easypanel, use `docker network ls` para localizar as redes do projeto.
Para uma rede candidata, rode:

```sh
docker network inspect --format '{{range .Containers}}{{println .Name .IPv4Address .IPv6Address}}{{end}}' NOME_DA_REDE
```

Localize o Traefik na rede que chega ao brain-api. Inclua o Nginx quando ele encaminhar
cabeçalhos confiáveis em um dos caminhos usados. O IP público do domínio da API identifica o
destino da requisição. O valor da variável vem dos endereços dos remetentes da conexão.
Um endereço Docker como `172.20.0.8/24` deve ser informado como `172.20.0.8/32` quando
só aquele proxy é autorizado. Use a sub-rede inteira apenas quando ela for exclusiva dos
proxies confiáveis. Se os endereços forem dinâmicos, confirme a lista após reimplantar os
proxies ou use uma rede dedicada a eles.
[Documentação do Docker](https://docs.docker.com/reference/cli/docker/network/inspect/)

## Validação local

A suíte do brain-api passou com 1.933 testes e 33 ignorados usando custo reduzido do bcrypt apenas no processo de teste. A rodada focada com custo padrão passou com 41 testes. A cadeia de migrações chegou à revisão 0039 no PostgreSQL 18 local. A rodada com PostgreSQL passou 23 testes e reproduziu uma falha já existente na base do teste de migração de sessões antigas.

Na secretarIA, 408 testes focados passaram e um foi ignorado. Os builds e os testes do Brain Message (4.783) e do brain-frontend (349) passaram. Stripe e Meta foram testados localmente com respostas simuladas. A validação desses serviços em homologação faz parte da publicação.
