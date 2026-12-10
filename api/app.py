"""Conselheiro Buffett via API.

Um serviço HTTP que responde a perguntas sobre investimentos com o agente
`agents/conselheiro-buffett.md`, usando a API da Claude com pesquisa na web.

Correr:
    pip install -r api/requirements.txt
    ant auth login            # ou exportar ANTHROPIC_API_KEY
    uvicorn api.app:app --reload
"""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from typing import Any

import anthropic
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

MODEL = os.environ.get("CONSELHEIRO_MODEL", "claude-opus-5-5")
EFFORT = os.environ.get("CONSELHEIRO_EFFORT", "high")
MAX_PAUSE_RESUMES = 5
AGENT_FILE = Path(__file__).resolve().parent.parent / "agents" / "conselheiro-buffett.md"

API_NOTE = """

## Modo API

Estás a responder através de uma API HTTP, não dentro do Claude Code.
- A única ferramenta que tens é a pesquisa na web (`web_search`). Usa-a para todos os números atuais (juros, inflação, yields, avaliações, custos de ETFs) e cita a fonte e a data.
- Não tens acesso a ficheiros, memória local nem Bash: ignora as instruções sobre `~/.claude/investimentos/` e faz as contas no texto, mostrando-as.
- O perfil do investidor vem apenas desta conversa. Se faltar algo essencial, pergunta antes de recomendar.
"""


def load_system_prompt() -> str:
    text = AGENT_FILE.read_text(encoding="utf-8")
    if text.startswith("---"):
        # Remove o frontmatter YAML (entre os dois primeiros "---").
        text = text.split("---", 2)[2]
    return text.strip() + API_NOTE


SYSTEM_PROMPT = load_system_prompt()
TOOLS = [{"type": "web_search_20260318", "name": "web_search", "max_uses": 8}]

client = anthropic.AsyncAnthropic()
app = FastAPI(title="Conselheiro Buffett API", version="1.0.0")


# --- Autenticação opcional da própria API -----------------------------------
# Cada pergunta custa dinheiro na conta Anthropic. Se CONSELHEIRO_API_TOKEN
# estiver definido, os pedidos têm de enviar "Authorization: Bearer <token>".

def require_token(authorization: str | None = Header(default=None)) -> None:
    expected = os.environ.get("CONSELHEIRO_API_TOKEN")
    if expected and authorization != f"Bearer {expected}":
        raise HTTPException(status_code=401, detail="Token inválido ou em falta.")


# --- Conversas em memória ---------------------------------------------------
# O histórico é só de acrescentar (append-only) e guarda os blocos completos
# devolvidos pela API (incluindo thinking e resultados de pesquisa), como a
# API exige para continuar a conversa.

class Conversation:
    def __init__(self) -> None:
        self.id = uuid.uuid4().hex
        self.messages: list[dict[str, Any]] = []
        self.transcript: list[dict[str, Any]] = []
        self.lock = asyncio.Lock()


CONVERSATIONS: dict[str, Conversation] = {}


class AskRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=20_000)


class Source(BaseModel):
    title: str | None = None
    url: str


class AskResponse(BaseModel):
    conversation_id: str
    answer: str
    sources: list[Source]
    stop_reason: str | None
    fallback_used: bool
    usage: dict[str, int]


def extract_answer(content: list[Any]) -> tuple[str, list[Source]]:
    parts: list[str] = []
    sources: dict[str, Source] = {}
    for block in content:
        if getattr(block, "type", None) != "text":
            continue
        parts.append(block.text)
        for cit in getattr(block, "citations", None) or []:
            url = getattr(cit, "url", None)
            if url and url not in sources:
                sources[url] = Source(title=getattr(cit, "title", None), url=url)
    return "".join(parts).strip(), list(sources.values())


async def run_turn(conv: Conversation, user_text: str) -> AskResponse:
    conv.messages.append({"role": "user", "content": user_text})
    all_content: list[Any] = []
    usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0}
    fallback_used = False

    for _ in range(MAX_PAUSE_RESUMES + 1):
        async with client.beta.messages.stream(
            model=MODEL,
            max_tokens=64000,
            system=SYSTEM_PROMPT,
            messages=conv.messages,
            tools=TOOLS,
            output_config={"effort": EFFORT},
            cache_control={"type": "ephemeral"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        ) as stream:
            response = await stream.get_final_message()

        conv.messages.append({"role": "assistant", "content": response.content})
        all_content.extend(response.content)
        usage["input_tokens"] += response.usage.input_tokens or 0
        usage["output_tokens"] += response.usage.output_tokens or 0
        usage["cache_read_input_tokens"] += response.usage.cache_read_input_tokens or 0
        fallback_used = fallback_used or any(
            getattr(b, "type", None) == "fallback" for b in response.content
        ) or any(
            getattr(it, "type", None) == "fallback_message"
            for it in (getattr(response.usage, "iterations", None) or [])
        )

        if response.stop_reason != "pause_turn":
            break
    else:
        raise HTTPException(status_code=504, detail="A pesquisa não terminou a tempo. Tenta de novo.")

    answer, sources = extract_answer(all_content)
    if response.stop_reason == "refusal":
        details = getattr(response, "stop_details", None)
        reason = getattr(details, "explanation", None) or "pedido recusado"
        answer = answer or f"Não posso responder a este pedido ({reason})."
    elif response.stop_reason == "max_tokens":
        answer += "\n\n[Resposta cortada por limite de tamanho.]"

    conv.transcript.append({"role": "user", "text": user_text})
    conv.transcript.append({"role": "assistant", "text": answer, "sources": [s.model_dump() for s in sources]})
    return AskResponse(
        conversation_id=conv.id,
        answer=answer,
        sources=sources,
        stop_reason=response.stop_reason,
        fallback_used=fallback_used,
        usage=usage,
    )


async def ask(conv: Conversation, text: str) -> AskResponse:
    async with conv.lock:
        checkpoint = len(conv.messages)
        try:
            return await run_turn(conv, text)
        except anthropic.APIError as exc:
            # Se a chamada falhou, desfaz o turno para a conversa continuar válida.
            del conv.messages[checkpoint:]
            raise to_http_error(exc) from exc
        except HTTPException:
            del conv.messages[checkpoint:]
            raise


def to_http_error(exc: anthropic.APIError) -> HTTPException:
    if isinstance(exc, anthropic.AuthenticationError):
        return HTTPException(500, "Credenciais da Anthropic em falta ou inválidas (ant auth login ou ANTHROPIC_API_KEY).")
    if isinstance(exc, anthropic.PermissionDeniedError):
        return HTTPException(500, "A chave da Anthropic não tem permissão para este modelo ou ferramenta.")
    if isinstance(exc, anthropic.RateLimitError):
        return HTTPException(429, "Limite de pedidos da Anthropic atingido. Tenta daqui a pouco.")
    if isinstance(exc, anthropic.BadRequestError):
        return HTTPException(502, f"Pedido rejeitado pela API da Claude: {exc.message}")
    if isinstance(exc, anthropic.APIConnectionError):
        return HTTPException(503, "Não foi possível ligar à API da Claude.")
    if isinstance(exc, anthropic.APIStatusError):
        return HTTPException(502, f"Erro da API da Claude ({exc.status_code}).")
    return HTTPException(502, "Erro inesperado da API da Claude.")


def get_conversation(conversation_id: str) -> Conversation:
    conv = CONVERSATIONS.get(conversation_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversa não encontrada.")
    return conv


# --- Endpoints -------------------------------------------------------------

@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "model": MODEL}


@app.post("/ask", response_model=AskResponse, dependencies=[Depends(require_token)])
async def ask_once(req: AskRequest) -> AskResponse:
    """Pergunta isolada: cria uma conversa nova e responde."""
    conv = Conversation()
    CONVERSATIONS[conv.id] = conv
    return await ask(conv, req.message)


@app.post("/conversations", dependencies=[Depends(require_token)])
async def create_conversation() -> dict[str, str]:
    conv = Conversation()
    CONVERSATIONS[conv.id] = conv
    return {"conversation_id": conv.id}


@app.post("/conversations/{conversation_id}/messages", response_model=AskResponse,
          dependencies=[Depends(require_token)])
async def send_message(conversation_id: str, req: AskRequest) -> AskResponse:
    return await ask(get_conversation(conversation_id), req.message)


@app.get("/conversations/{conversation_id}", dependencies=[Depends(require_token)])
async def read_conversation(conversation_id: str) -> dict[str, Any]:
    conv = get_conversation(conversation_id)
    return {"conversation_id": conv.id, "messages": conv.transcript}


@app.delete("/conversations/{conversation_id}", dependencies=[Depends(require_token)])
async def delete_conversation(conversation_id: str) -> dict[str, str]:
    get_conversation(conversation_id)
    del CONVERSATIONS[conversation_id]
    return {"status": "deleted"}
