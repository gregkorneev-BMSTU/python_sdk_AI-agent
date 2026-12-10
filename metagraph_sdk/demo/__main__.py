"""Run the browser demonstration on the IPv4 loopback interface."""

import argparse
from typing import Optional, Sequence

from metagraph_sdk.mock import StateError

from .server import HOST, OLLAMA_PORT, PORT, make_demo_server


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Локальное веб-демо Metagraph SDK")
    parser.add_argument("--port", type=int, default=PORT, help=f"Порт веб-демо (по умолчанию {PORT})")
    parser.add_argument("--ollama-port", type=int, default=OLLAMA_PORT, help="Порт локальной Ollama")
    parser.add_argument("--no-ollama", action="store_true", help="Только детерминированный режим, без Ollama")
    parser.add_argument("--state-path", help="Файл SQLite для локального Mock")
    args = parser.parse_args(argv)
    try:
        with make_demo_server(
            args.port, ollama_port=None if args.no_ollama else args.ollama_port, state_path=args.state_path,
        ) as server:
            print(f"Демо Metagraph SDK: http://{HOST}:{server.server_port}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
    except (OSError, ValueError, StateError) as error:
        parser.exit(1, f"Не удалось запустить веб-демо: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
