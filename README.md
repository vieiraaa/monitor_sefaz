# Monitor SEFAZ → Alerta por e-mail

Script Python que consulta a API pública que alimenta o gráfico do
`https://monitor.tecnospeed.com.br` e envia e-mail quando um serviço fica
**muito lento**, em **timeout** ou com **erro**. Estados "normal" e "lento"
nunca disparam e-mail (lento pode acontecer várias vezes ao dia).

## 0. Arquivos necessários na pasta

Junto com `sefaz_monitor.py` e `config.json`, mantenha também o arquivo
`Assinatura_digital.png` (assinatura "Suporte - T.I. / A.T.I. Brasil") na
mesma pasta — ele é usado como imagem de rodapé nos e-mails.

## 1. Instalar dependências

```
pip install requests
```

(É a única dependência externa; o resto é biblioteca padrão do Python.)

## 2. IMPORTANTE: confirmar o `worker_id` da NFC-e PR

O `.har` que você me enviou capturou apenas a aba **NFe**
(`worker_id=sefaz_nfe_envio_pr`), que já está configurado e pronto no
`config.json`. Mas o seu exemplo de e-mail é da **NFC-e**, e o `worker_id`
dela é diferente — não dá pra adivinhar com segurança.

Para pegar o valor certo (leva 30 segundos):

1. Abra `https://monitor.tecnospeed.com.br/` no Chrome.
2. Aperte `F12` para abrir o DevTools → aba **Network**.
3. No campo de filtro, digite `monitores`.
4. No site, clique na aba **NFCe** e depois no estado **PR**.
5. Vai aparecer uma requisição do tipo:
   `monitores?current=true&worker_id=sefaz_nfce_xxxxx_pr`
6. Copie o valor de `worker_id` e cole no `config.json`, no lugar de
   `SUBSTITUA_PELO_WORKER_ID_CORRETO_DA_NFCE`.

Repita o processo para CT-e ou outros estados/UFs se quiser monitorar mais
de um serviço — basta adicionar mais um bloco em `"monitors"` no
`config.json`.

## 3. Configurar o envio de e-mail

Edite o bloco `"smtp"` do `config.json` com os dados do seu servidor SMTP
(Office 365, Gmail Workspace, relay interno, etc.):

- `use_starttls: true` + porta `587` → mais comum (Office 365, Gmail).
- `use_ssl: true` + porta `465` → SSL direto.
- Se o relay for interno e não pedir autenticação, deixe `"username": null`.

**Segurança:** em vez de colocar a senha direto no `config.json`, você pode
definir a variável de ambiente `SEFAZ_MONITOR_SMTP_PASSWORD` (o script dá
prioridade a ela). Na Tarefa Agendada do Windows, defina a variável de
ambiente do usuário/serviço que vai rodar a tarefa, ou use uma conta de
serviço com senha de aplicativo dedicada.

## 4. Testar manualmente

```
python sefaz_monitor.py
```

Verifique o arquivo `sefaz_monitor.log` (criado automaticamente na mesma
pasta) para ver o resultado da checagem. Para forçar um e-mail de teste,
troque temporariamente os limites em `classify()` no `sefaz_monitor.py`
(ex: `tempo > 2000` para algo bem baixo) e rode de novo — depois desfaça.

## 5. Agendar no Windows (Tarefa Agendada)

1. Abra o **Agendador de Tarefas** → **Criar Tarefa** (não "Tarefa Básica",
   para ter mais controle).
2. Aba **Geral**: marque "Executar estando o usuário conectado ou não" se
   quiser que rode mesmo com a sessão bloqueada.
3. Aba **Disparadores**: novo disparador → "Diariamente", repetir a cada
   **5 minutos** (ou o intervalo que preferir), "durante" 1 dia (indefinido).
4. Aba **Ações**: novo → Programa/script: caminho do seu `python.exe`
   (ex: `C:\Python312\python.exe`); Argumentos: `sefaz_monitor.py`;
   Iniciar em: a pasta onde estão `sefaz_monitor.py` e `config.json`.
5. Salve e rode uma vez manualmente ("Executar") para validar.

O script **não** tem loop interno — cada execução faz uma checagem e
termina. Quem cuida da recorrência é o Agendador de Tarefas.

## Como funciona a lógica de alerta

O gráfico do site usa estas faixas de tempo de resposta, e o script usa as
mesmas:

| Categoria    | Critério                          | Título no e-mail                                  | Envia e-mail? |
|--------------|------------------------------------|-----------------------------------------------------|----------------|
| Normal       | ≤ 2s                                | —                                                     | Não (a menos que seja recuperação, veja abaixo) |
| Lento        | > 2s e ≤ 5s                         | —                                                     | Não (evita spam) |
| Muito lento  | > 5s e < 30s                        | Sistema apresentando Lentidão                        | Sim            |
| Timeout      | ≥ 30s                               | Sistema com Erro de Conexão ou Fora do Ar             | Sim            |
| Erro         | campo `erro` preenchido / falha     | Sistema Sefaz Inoperante                              | Sim            |

**Regra de notificação (evita spam):**

- Quando o serviço cai (entra em Muito lento / Timeout / Erro pela primeira
  vez), o script envia **um** e-mail e marca o monitor como "fora do ar" no
  `state.json`.
- Enquanto continuar fora do ar — mesmo que a severidade mude entre Muito
  lento / Timeout / Erro — **nenhum e-mail novo é enviado**.
- Só quando o serviço voltar a responder normalmente (categoria "Normal") o
  script envia **outro** e-mail, avisando que o sistema foi normalizado
  ("Sistema Normalizado").
- Depois disso, uma próxima queda dispara um novo aviso normalmente.

Ou seja: 1 e-mail na queda, silêncio enquanto durar o problema, 1 e-mail na
volta. "Lento" nunca gera e-mail em nenhuma hipótese.

## Observação sobre a API

O endpoint `monitores?current=true&worker_id=...` é o mesmo que o site usa
publicamente e não exige login (confirmado no `.har` que você enviou — 28
chamadas sem cookie nem token). Documentação da TecnoSpeed menciona que o
**site** pede login após a 3ª consulta manual na mesma sessão de navegador,
mas isso não apareceu como exigência nesse endpoint JSON. Se depois de um
tempo o script começar a falhar com erro 401/403 nos logs, isso indica que
a TecnoSpeed passou a exigir autenticação (LoginAuth de uma TecnoAccount)
para esse endpoint — nesse caso me avisa que ajustamos o script para
autenticar.