"""Run a local mock Metagraph Central Storage server."""

import argparse

from . import make_server
from .persistence import StateError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=5080, help="HTTP port (default: 5080)")
    parser.add_argument("--seed", action="store_true", help="Load Task Tracker and agent memory fixtures")
    parser.add_argument("--state-path", help="SQLite file for durable local snapshots (default: memory only)")
    args = parser.parse_args()
    try:
        server = make_server(args.host, args.port, seed=args.seed, state_path=args.state_path)
    except StateError as exc:
        parser.error(str(exc))
    with server:
        print(f"Metagraph mock listening on http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
