"""Load and model preflight, separate from evaluation."""
import json
import platform
import sys
from dataclasses import asdict
from time import perf_counter
from urllib.request import urlopen

from metagraph_sdk.agents.chat import OllamaModel, ChatMessage
from metagraph_sdk.benchmark.memory import benchmark_memory

MODELS = ("qwen3.5:4b", "qwen3:latest", "qwen3-embedding:0.6b")


def inventory():
    def get(path):
        with urlopen("http://127.0.0.1:11434/api/" + path, timeout=10) as response:
            return json.load(response)
    tags = {m["name"]: m["digest"] for m in get("tags")["models"]}
    return dict(models={k: tags[k] for k in MODELS}, ollama=get("version")["version"],
                python=platform.python_version(), system=platform.system(), machine=platform.machine())


def pilot():
    import resource

    data = inventory()
    data["load"] = []
    with benchmark_memory("C") as store:
        start = perf_counter()
        for i in range(1, 101):
            store.prepare([dict(user="pilot", session="s", task_id="t", agent="planner",
                                text=f"Срок подготовки сводки отдела {i} составляет неделю.",
                                key=str(i), kind="semantic")])
            if i in (10, 50, 100):
                rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                data["load"].append(dict(n=i, seconds=perf_counter()-start,
                                         peak_bytes=rss if sys.platform == "darwin" else rss*1024))
                if data["load"][-1]["peak_bytes"] > 512*1024**2:
                    break
    data["generation"] = {}
    for model in MODELS[:2]:
        llm = OllamaModel(model, temperature=0, seed=42, max_tokens=32, num_ctx=4096, timeout=90)
        result = llm.complete_with_metadata([ChatMessage("user", "Склад закрыт в среду. Когда закрыт склад? Ответь одним словом.")])
        data["generation"][model] = asdict(result)
    print(json.dumps(data, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    pilot()
