# IA WPP SDR Inbound

Sistema de atendimento inbound via WhatsApp com IA, desenhado para qualificar leads, aplicar regras de roteamento comercial, integrar com CRM e fechar agendamentos com contexto persistente.

Este repositório foi preparado como portfólio técnico. O pacote público foi sanitizado para remover credenciais, dados operacionais, históricos reais, planilhas internas e arquivos de teste usados em ambiente privado.

## O que o projeto faz

- Recebe mensagens de WhatsApp em tempo real.
- Consolida texto, áudio e contexto por contato.
- Classifica intenção e setor do lead.
- Extrai dados estruturados da conversa.
- Aplica regras de roteamento por setor, região e tipo de demanda.
- Cria ou atualiza leads em CRM.
- Sugere horários e agenda reuniões.
- Dispara notificações operacionais para times internos.
- Persiste estado da conversa para suportar retomada e reinício do serviço.
- Trata fluxos paralelos como pós-venda, compras, vagas e fornecedores.

## Arquitetura

### `main.py`
Orquestrador do projeto. Sobe os serviços e centraliza a inicialização da stack local.

### `ai-service/`
Serviço Python/FastAPI com a lógica principal:

- interpretação de mensagens;
- gestão de contexto;
- extração de dados;
- roteamento;
- integração com Salesforce, Pipedrive, Slack e Google Calendar;
- persistência de estado;
- regras de negócio e guardrails.

### `whatsapp-bot/`
Camada Node.js responsável por:

- conexão com WhatsApp;
- recepção e envio de mensagens;
- fila, consolidação e retransmissão para o `ai-service`;
- endpoints operacionais como `send-message`, `health` e `metrics`.

## Fluxo de ponta a ponta

1. O lead envia uma mensagem no WhatsApp.
2. O bot recebe e normaliza o evento.
3. O `ai-service` interpreta a intenção e consulta o estado anterior do contato.
4. A IA responde, coleta dados e decide o próximo passo.
5. Se necessário, o sistema roteia o atendimento, cria lead no CRM e oferece agenda.
6. O time interno recebe contexto consolidado para continuidade humana.

## Stack

- Python
- FastAPI
- Node.js
- Baileys / WhatsApp Web integration
- Salesforce API
- Pipedrive API
- Slack API
- Google Calendar API

## Estrutura pública incluída

```text
.
├── main.py
├── ai-service/
└── whatsapp-bot/
```

Itens deliberadamente removidos da versão pública:

- `.env` e credenciais;
- sessões/autenticações do WhatsApp;
- históricos de conversa;
- exports, logs e arquivos de runtime;
- testes internos e scripts manuais de operação;
- bases, planilhas e documentação privada.

## Como rodar localmente

### Requisitos

- Python 3.11+
- Node.js 18+
- contas e credenciais próprias para OpenAI, CRM, Slack e Google

### Setup

1. Instale as dependências do backend:

```bash
pip install -r ai-service/requirements.txt
```

2. Instale as dependências do bot:

```bash
cd whatsapp-bot
npm install
```

3. Crie seus arquivos locais a partir dos exemplos:

- `ai-service/.env.example`
- `whatsapp-bot/.env.example`

4. Ajuste `config.json` com valores não sensíveis ou use apenas variáveis de ambiente locais.

5. Inicie pela raiz:

```bash
python main.py
```

## Observações de publicação

- Os arquivos desta versão usam placeholders em emails, telefones, IDs de Slack e regras de owner.
- Alguns fluxos continuam representando integrações reais, mas sem apontar para operadores reais.
- Se você quiser usar o projeto em produção, crie suas próprias configurações privadas fora do Git.

## Objetivo de portfólio

Este projeto demonstra capacidade de construir e operar um sistema full-stack orientado a produto, combinando IA conversacional, integrações externas, automação comercial e observabilidade operacional.
