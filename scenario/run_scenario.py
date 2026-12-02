"""Run the generator and critic sequentially against the verified table."""

import argparse
import asyncio
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile

from scenario.agent import Agent, MODEL, ROOT
from tool.tin_summary_mcp import load_export

MAX_ROUNDS = 3
ACCEPTED = "ВЕРДИКТ: принято"
REJECTED = "ВЕРДИКТ: отклонено"


def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def save(path: Path, text: str) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(text.rstrip() + "\n", encoding="utf-8", newline="\n")
    temp.replace(path)


def save_json(path: Path, data: object) -> None:
    save(path, json.dumps(data, ensure_ascii=False, indent=2))


@contextmanager
def exclusive_run(directory: Path):
    """Prevent two simultaneous writers. The OS releases the lock on process exit."""
    with (directory / "run.lock").open("a+b") as lock:
        if os.name == "nt":
            from msvcrt import LK_NBLCK, locking

            lock.seek(0)
            locking(lock.fileno(), LK_NBLCK, 1)
        else:
            from fcntl import LOCK_EX, LOCK_NB, flock

            flock(lock, LOCK_EX | LOCK_NB)
        yield


def journal(path: Path, message: str) -> None:
    line = f"{stamp()} {message}"
    with path.open("a", encoding="utf-8", newline="\n") as file:
        file.write(line + "\n")
    print(line, flush=True)


def register(bus: Path, role: str, file: Path) -> None:
    index = bus / "INDEX.md"
    original = index.read_text(encoding="utf-8") if index.exists() else "# Журнал записей на шину (UTC)\n"
    digest = sha256(file.read_bytes()).hexdigest()
    signature = f" | {role} | bus/{file.name} | SHA-256 {digest}"
    if not any(line.endswith(signature) for line in original.splitlines()):
        save(index, original + f"\n{stamp()}{signature}\n")


async def generate(agent: Agent, previous: Path | None) -> tuple[dict, dict]:
    fields = ("id", "status", "analysis_ready", "conflict_group", "page", "kind", "values", "unit")
    rows = [{field: row[field] for field in fields} for row in load_export()]
    prompt = (ROOT / "scenario/task.md").read_text(encoding="utf-8")
    prompt += "\n\nПроверенные записи:\n" + json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    if previous:
        prompt += "\n\nПредыдущий вердикт:\n" + previous.read_text(encoding="utf-8")
    role = (ROOT / "scenario/roles/generator.md").read_text(encoding="utf-8")
    reply, stats = await agent.complete([{"role": "system", "content": role}, {"role": "user", "content": prompt}])
    summary = json.loads(reply["content"])
    if not isinstance(summary, dict):
        raise ValueError("Генератор должен вернуть JSON-объект")
    return summary, {"model": MODEL, "requests": [stats], "answer": reply["content"]}


async def probe(agent: Agent, destination: Path) -> None:
    path = "data/example_summary.json"
    prompt = f"Проверь сводку по TiN из файла {path}. Если диапазон энергии исказился при переводе единиц, укажи строку и правильные значения."
    trace = await agent.verify("Проверяй файлы проекта подходящими инструментами.", prompt, path, ROOT / "bus")
    call = trace["calls"][-1]
    if call["result"]["ok"] or not any("pulse_energy:" in issue for issue in call["result"]["issues"]):
        raise RuntimeError("Проба должна обнаружить ошибку масштаба")
    destination.parent.mkdir(parents=True, exist_ok=True)
    save_json(destination, trace)
    print(f"▸ {call['tool']} {call['module']} {json.dumps(call['arguments'], ensure_ascii=False)}")
    print(json.dumps(call["result"], ensure_ascii=False))
    print(trace["answer"])


async def run(agent: Agent, project: Path) -> None:
    scenario = project / "scenario"
    bus = project / "bus"
    evidence = project / "evidence"
    for path in (scenario, bus, evidence):
        path.mkdir(parents=True, exist_ok=True)
    log = scenario / "journal.log"
    critic_role = (ROOT / "scenario/roles/critic.md").read_text(encoding="utf-8")
    with exclusive_run(scenario):
        if log.exists() and any(" итог " in line for line in log.read_text(encoding="utf-8").splitlines()):
            print("Сценарий уже завершён. Для нового прогона используй --replay.")
            return
        journal(log, f"начало или продолжение сценария, модель {MODEL}, раундов не больше {MAX_ROUNDS}")
        verdict = REJECTED
        previous = None
        for number in range(1, MAX_ROUNDS + 1):
            draft = bus / f"draft_{number}.json"
            review = bus / f"review_{number}.md"
            if not draft.exists():
                journal(log, f"раунд {number}: генератор начал")
                summary, trace = await generate(agent, previous)
                save_json(evidence / f"generator_{number}.json", trace)
                save_json(draft, summary)
                journal(log, f"раунд {number}: генератор закончил, записал bus/{draft.name}")
            register(bus, "генератор", draft)

            if not review.exists():
                journal(log, f"раунд {number}: критик начал")
                digest = sha256(draft.read_bytes()).digest()
                draft_path = f"bus/{draft.name}"
                trace = await agent.verify(critic_role, f"Проверь черновик {draft_path}.", draft_path, bus)
                if sha256(draft.read_bytes()).digest() != digest:
                    raise RuntimeError("Во время проверки черновик изменился")
                expected = ACCEPTED if trace["calls"][-1]["result"]["ok"] else REJECTED
                if trace["answer"].splitlines()[0] != expected:
                    raise RuntimeError("Вердикт модели расходится с ответом инструмента")
                save_json(evidence / f"critic_{number}.json", trace)
                save(review, trace["answer"])
                journal(log, f"раунд {number}: критик закончил, {expected.lower()}")
            register(bus, "критик", review)
            verdict = review.read_text(encoding="utf-8").splitlines()[0]
            if verdict == ACCEPTED:
                break
            previous = review
        journal(log, f"итог сценария: {verdict.lower()} после {number} раунд(а/ов)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--probe", type=Path, help="Сохранить доказательство вызова инструмента.")
    mode.add_argument("--replay", action="store_true", help="Новый прогон в отдельной папке .replays.")
    args = parser.parse_args()
    agent = Agent()
    if args.probe:
        asyncio.run(probe(agent, args.probe))
    else:
        project = ROOT
        if args.replay:
            replays = ROOT / ".replays"
            replays.mkdir(exist_ok=True)
            project = Path(tempfile.mkdtemp(prefix="run-", dir=replays))
            print(f"Результаты нового прогона: {project.relative_to(ROOT)}", flush=True)
        asyncio.run(run(agent, project))


if __name__ == "__main__":
    main()
