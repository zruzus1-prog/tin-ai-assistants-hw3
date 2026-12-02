"""Use a Yandex model with one local MCP tool, without shell access."""

import asyncio
import json
import os
from pathlib import Path
import sys

from dotenv import dotenv_values
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent
import requests

ROOT = Path(__file__).resolve().parents[1]
MODEL = os.environ.get("HW3_MODEL", "deepseek-v4-flash/latest")
ENDPOINT = "https://llm.api.cloud.yandex.net/v1/chat/completions"


class Agent:
    def __init__(self) -> None:
        config = dotenv_values(os.environ.get("HW3_ENV_FILE", ROOT / ".env"), interpolate=False)
        key = (os.environ.get("YANDEX_CLOUD_API_KEY") or config.get("YANDEX_CLOUD_API_KEY")
               or config.get("YANDEX_AI_API"))
        folder = os.environ.get("YANDEX_CLOUD_FOLDER") or config.get("YANDEX_CLOUD_FOLDER")
        if not key or not folder:
            raise RuntimeError("Укажи YANDEX_CLOUD_API_KEY и YANDEX_CLOUD_FOLDER либо HW3_ENV_FILE")
        self.headers = {"Authorization": f"Api-Key {key}", "x-folder-id": folder}
        self.model = f"gpt://{folder}/{MODEL}"

    async def complete(self, messages: list[dict], tools: list[dict] | None = None) -> tuple[dict, dict]:
        payload = {"model": self.model, "messages": messages, "max_tokens": 4096}
        if tools:
            payload.update(tools=tools, tool_choice="auto")
        response = await asyncio.to_thread(
            requests.post, ENDPOINT, headers=self.headers, json=payload,
            timeout=(15, 120), allow_redirects=False,
        )
        if response.status_code != 200:
            raise RuntimeError(f"Модель вернула HTTP {response.status_code}")
        data = response.json()
        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            raise RuntimeError("Модель исчерпала лимит токенов ответа")
        usage = data.get("usage") or {}
        return choice["message"], {
            "response_id": data.get("id"),
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
        }

    async def verify(self, system: str, prompt: str, path: str, bus: Path) -> dict:
        """Only the model can request the supplied tool, and only for this run's file."""
        env = {"HW3_BUS_DIR": str(bus), "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        server = StdioServerParameters(
            command=sys.executable,
            args=["-X", "utf8", str(ROOT / "tool/tin_summary_mcp.py")],
            env=env,
            cwd=ROOT,
        )
        messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        trace = {"model": MODEL, "prompt": prompt, "requests": [], "calls": []}
        async with stdio_client(server) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                available = (await session.list_tools()).tools
                if len(available) != 1:
                    raise RuntimeError("Ожидался один инструмент MCP")
                tool = available[0]
                schema = [{"type": "function", "function": {
                    "name": tool.name, "description": tool.description, "parameters": tool.inputSchema,
                }}]
                for _ in range(4):
                    message, stats = await self.complete(messages, schema)
                    trace["requests"].append(stats)
                    calls = message.get("tool_calls") or []
                    if not calls:
                        trace["answer"] = (message.get("content") or "").strip()
                        if not trace["calls"] or not trace["answer"]:
                            raise RuntimeError("От модели нужен вызов MCP и текстовый ответ")
                        return trace
                    messages.append({"role": "assistant", "content": message.get("content"), "tool_calls": calls})
                    for call in calls:
                        function = call["function"]
                        arguments = json.loads(function["arguments"])
                        if function["name"] != tool.name or arguments != {"summary_path": path}:
                            raise RuntimeError("Модель запросила проверку неожиданного файла или инструмента")
                        result = await session.call_tool(tool.name, arguments)
                        if result.isError:
                            raise RuntimeError("Инструмент MCP вернул ошибку выполнения")
                        structured = result.structuredContent
                        if structured is None and len(result.content) == 1 and isinstance(result.content[0], TextContent):
                            structured = json.loads(result.content[0].text)
                        if not isinstance(structured, dict) or type(structured.get("ok")) is not bool:
                            raise RuntimeError("Инструмент вернул некорректный вердикт")
                        trace["calls"].append({
                            "tool": tool.name, "module": "tin-summary", "arguments": arguments,
                            "call_id": call["id"], "result": structured,
                        })
                        messages.append({"role": "tool", "tool_call_id": call["id"],
                                         "content": json.dumps(structured, ensure_ascii=False)})
        raise RuntimeError("Модель не завершила ответ за четыре запроса")
