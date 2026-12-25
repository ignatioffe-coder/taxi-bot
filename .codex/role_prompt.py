"""Read one MOVENTA role without contacting a provider or starting an agent."""
import argparse
from pathlib import Path
import tomllib

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / ".codex" / "agents"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    names = sorted(file.stem for file in AGENTS.glob("moventa_*.toml"))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--list", action="store_true")
    mode.add_argument("--role", choices=names)
    parser.add_argument("--task", help="Optional synthetic or approved task text")
    args = parser.parse_args()
    if args.list:
        print("\n".join(names))
        return
    path = AGENTS / f"{args.role}.toml"
    with path.open("rb") as stream:
        profile = tomllib.load(stream)
    if profile["name"] != args.role:
        parser.error("Role name does not match its file")
    print(f"Роль MOVENTA · {profile['name']}\n{profile['description']}\n")
    print(profile["developer_instructions"].rstrip())
    if args.task:
        print(f"\nПоручение:\n{args.task}")


if __name__ == "__main__":
    main()
