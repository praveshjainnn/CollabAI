import asyncio
import logging

import httpx
from fastapi import APIRouter, Depends, HTTPException, status, Request
from app.core.config import settings
from app.core.deps import get_current_user
from app.models.models import User
from app.schemas.ai import AIErrorResponse

router = APIRouter(prefix="/ai", tags=["AI Commands"])

DEFAULT_GROQ_MODEL = "llama3-8b-8192"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
AI_PROVIDER_TIMEOUT_SECONDS = 30

logger = logging.getLogger(__name__)


class ProviderResponseError(Exception):
    def __init__(self, status_code: int):
        super().__init__()
        self.status_code = status_code


def _is_timeout_error(error: Exception) -> bool:
    return isinstance(error, (httpx.TimeoutException, TimeoutError)) or type(error).__name__ in {
        "DeadlineExceeded",
        "Timeout",
    }


def _provider_http_exception(provider: str, error: Exception) -> HTTPException:
    status_code = (
        status.HTTP_504_GATEWAY_TIMEOUT
        if _is_timeout_error(error)
        else status.HTTP_502_BAD_GATEWAY
    )
    provider_status = (
        error.status_code if isinstance(error, ProviderResponseError) else None
    )
    logger.warning(
        "AI provider request failed: provider=%s failure_type=%s api_status=%s provider_status=%s",
        provider,
        type(error).__name__,
        status_code,
        provider_status,
    )

    if status_code == status.HTTP_504_GATEWAY_TIMEOUT:
        message = "The AI assistant took too long to respond. Please try again."
    else:
        message = "The AI assistant is temporarily unavailable. Please try again later."
    return HTTPException(status_code=status_code, detail=message)

def build_prompt(instruction: str, selectionText: str, documentText: str) -> str:
    return "\n".join([
        "You are an elite collaborative writing assistant and AI consultant.",
        "Your goal is to provide high-quality, professional, and contextually aware text enhancements.",
        "",
        "RULES:",
        "- Return ONLY the final text to be inserted/replaced.",
        "- DO NOT include markdown code blocks (```) or conversational filler.",
        "- Maintain the existing tone and formatting of the document.",
        "- If summarizing, be concise but provide value.",
        "- If refining, improve clarity, grammar, and impact.",
        "- If brainstorming, provide a clear, bulleted list of ideas.",
        "",
        f"INSTRUCTION: {instruction}",
        "",
        "SELECTED TEXT TO OPERATE ON:",
        selectionText or "(none)",
        "",
        "FULL DOCUMENT CONTEXT (for situational awareness):",
        documentText or "(none)",
        "",
        "RESPONSE:",
    ])

def build_autocomplete_prompt(document_text: str) -> str:
    return "\n".join([
        "You are an AI writing assistant providing \"ghost text\" autocomplete.",
        "Given the text below, suggest the next few words or the rest of the current phrase.",
        "",
        "RULES:",
        "- Return ONLY the completion text.",
        "- DO NOT repeat the input text.",
        "- DO NOT use markdown.",
        "- Keep it short (max 15 words).",
        "- Match the style exactly.",
        "",
        "TEXT BEFORE CURSOR:",
        document_text,
        "",
        "COMPLETION:",
    ])

async def call_llm(prompt: str, max_tokens: int = 1024, temperature: float = 0.5) -> str:
    groq_error = None
    if settings.GROQ_API_KEY:
        try:
            model = settings.AI_MODEL or DEFAULT_GROQ_MODEL
            url = "https://api.groq.com/openai/v1/chat/completions"
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {settings.GROQ_API_KEY}"
            }
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": temperature,
                "max_tokens": max_tokens
            }

            async with httpx.AsyncClient(timeout=AI_PROVIDER_TIMEOUT_SECONDS) as client:
                response = await client.post(url, headers=headers, json=payload)
                if response.is_error:
                    raise ProviderResponseError(response.status_code)

                data = response.json()
                return data["choices"][0]["message"]["content"].strip()
        except Exception as error:
            groq_error = _provider_http_exception("groq", error)

    if settings.GEMINI_API_KEY:
        try:
            import google.generativeai as genai
            genai.configure(api_key=settings.GEMINI_API_KEY)
            model_name = settings.GEMINI_MODEL or DEFAULT_GEMINI_MODEL
            model = genai.GenerativeModel(model_name)

            generation_config = genai.types.GenerationConfig(
                temperature=temperature,
                max_output_tokens=max_tokens,
            )

            response = await asyncio.wait_for(
                model.generate_content_async(
                    prompt,
                    generation_config=generation_config,
                ),
                timeout=AI_PROVIDER_TIMEOUT_SECONDS,
            )
            return response.text.strip()
        except Exception as error:
            raise _provider_http_exception("gemini", error) from None

    if groq_error:
        raise groq_error

    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="The AI assistant is not configured. Please contact your administrator."
    )


@router.post(
    "/command",
    responses={
        status.HTTP_502_BAD_GATEWAY: {"model": AIErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": AIErrorResponse},
        status.HTTP_504_GATEWAY_TIMEOUT: {"model": AIErrorResponse},
    },
)
async def ai_command(
    body: dict,
    current_user: User = Depends(get_current_user)
):
    instruction = body.get("instruction", "").strip()[:2000]
    selectionText = body.get("selectionText", "").strip()
    documentText = body.get("documentText", "").strip()[:20000]
    
    if not instruction:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="instruction is required"
        )
        
    prompt = build_prompt(instruction, selectionText, documentText)
    output = await call_llm(prompt, max_tokens=1024, temperature=0.5)
    
    model_used = settings.GEMINI_MODEL if settings.GEMINI_API_KEY else settings.AI_MODEL
    return {"output": output, "model": model_used}


@router.post(
    "/autocomplete",
    responses={
        status.HTTP_502_BAD_GATEWAY: {"model": AIErrorResponse},
        status.HTTP_503_SERVICE_UNAVAILABLE: {"model": AIErrorResponse},
        status.HTTP_504_GATEWAY_TIMEOUT: {"model": AIErrorResponse},
    },
)
async def ai_autocomplete(
    body: dict,
    current_user: User = Depends(get_current_user)
):
    documentText = body.get("documentText", "").strip()[-2000:]
    if not documentText:
        return {"output": ""}
        
    prompt = build_autocomplete_prompt(documentText)
    output = await call_llm(prompt, max_tokens=64, temperature=0.1)
    return {"output": output}
