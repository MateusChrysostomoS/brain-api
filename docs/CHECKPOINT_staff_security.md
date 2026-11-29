# Autenticação e convites da equipe

TASK-100. Mudanças locais na autenticação da equipe e nos convites.

- `services/staff_rate_limits.py` guarda em banco 10 tentativas de senha por endereço
  normalizado em cinco minutos. Os dois logins e a confirmação de senha atual usam o
  mesmo contador. O endereço entra na chave por HMAC e tentativas são registradas
  antes da verificação da senha.
- `services/team.py::authorize_invitation` exige produto ativo ou em teste, limita a
  clínica a 40 envios a cada 24 horas e a conta do gestor a 20 no mesmo período. O
  limite de 50 acessos pendentes considera os membros cujo acesso ainda não foi
  revogado. A restauração de um membro ativo continua disponível independentemente
  desse limite. `services/mailer.py::render` prepara os nomes usados na mensagem em
  uma linha e substitui rótulos longos ou com caracteres e padrões de links.
- `services/auth.py::set_password` verifica a senha atual das contas estabelecidas,
  invalida as sessões antigas e limpa as provas de recuperação. O convite legado
  entrega uma prova de uso curto e específico. Depois de definir a senha, o navegador
  recebe o cookie da nova sessão e o frontend já sabe renovar o acesso por esse cookie.
- `services/staff_accounts.py::rotate_account_session` reconhece provas assinadas
  ligadas à sessão. Cookies antigos continuam aceitos quando combinam com o hash
  vigente ou anterior. Os cookies assinados preservam a detecção de reutilização
  mesmo depois de duas rotações.

A migração `0040_staff_abuse_guards` cria a tabela compartilhada de limites e
precisa ser aplicada antes da versão da API que a consulta.
