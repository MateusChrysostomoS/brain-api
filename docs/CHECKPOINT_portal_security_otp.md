# Segurança do portal do paciente

TASK-100, correções locais de F4, F7, F16, F17, F21, F22, F26 e F27.

- ~~O chat confirma o registro do e-mail com a mesma resposta para todo endereço.~~
  **Revertido pela TASK-102 (2026-11-29), decisão do dono (S2-04 é risco aceito):** o
  registro do e-mail volta a dizer se o endereço já tem conta (`account_exists` +
  `email_masked`), e a Secretaria manda o código na hora para quem volta, sem pedir o
  nome. Ver [e-mail já cadastrado](CHECKPOINT_portal_email_ja_cadastrado.md).
- Cada código novo é vinculado ao navegador que o pediu ou à visita em que foi
  solicitado. Reenvios no mesmo contexto preservam as tentativas já usadas
  enquanto o desafio anterior está ativo. A conta e as duas rotas de visita
  compartilham os limites persistentes por caixa de entrada, com padrões de
  três envios por minuto, cinco por hora e dez por dia.
- Um pedido feito de outro navegador ou visita não invalida um código já
  entregue. Ainda é possível esgotar o limite de novos envios de uma caixa de
  entrada, pois solicitar o primeiro código começa antes de provar o acesso à
  caixa. Eliminar esse risco exigiria outro meio de comprovação para a
  recuperação do acesso.
- Sair de toda a conta revoga as visitas pendentes vinculadas e os logins em
  uma transação. O cancelamento das visitas acontece primeiro para que uma troca
  simultânea não possa deixar um login novo fora da revogação.
- A leitura das opções libera a conexão do banco antes de aguardar o corpo e
  tem limite de 64 KiB e prazo de 10 segundos. As mensagens de texto e reentradas
  anônimas têm limites por visita e por clínica. O limite adicional de anexos
  pendentes é por endereço de origem e só é consumido por um arquivo validado.

Aplique a migração aditiva `0038_patient_security` antes de publicar a nova
API. (A instrução de a Secretaria ignorar `account_exists`/`email_masked` do
registro de e-mail caiu com a TASK-102: os campos voltaram e a Secretaria os lê.)
Versões antigas da API podem
validar códigos antigos durante a transição, até a expiração. Códigos novos
usam a API atualizada para a validação. O login avulso exige que o pedido e a
digitação do código ocorram no mesmo navegador, em HTTPS, com o cookie
`__Host-patient_otp` enviado pela rota do Portal.

As rotas dependem do endereço de cliente já validado no ASGI. Use uma lista de
proxies confiáveis na configuração de encaminhamento e verifique a separação
entre endereços de origem antes de ativar os limites em produção.
