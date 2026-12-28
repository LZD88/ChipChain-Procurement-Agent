"""Local operator CLI for server-owned prompt-candidate pairs and gates."""
import argparse
import asyncio
import json
from agent.mysql_storage import mysql_storage
from agent.prompt_releases.bundles import builtin_bundle
from agent.prompt_releases.repository import ReleaseConflict
from agent.prompt_releases.service import PromptReleaseService
from agent.authorization import PROMPT_MAINTAIN


async def register_context_candidate(service: PromptReleaseService, actor: str) -> dict:
    candidate = builtin_bundle("builtin-v2")
    try:
        stored = await service.create_version(
            candidate.roles, actor, "统一主 Agent 运行准则和偏好读写规则", version=candidate.version,
        )
    except ReleaseConflict as conflict:
        try:
            stored = await service.get_version(candidate.version)
        except ValueError as lookup_error:
            raise ReleaseConflict(f"无法读取 {candidate.version}：{lookup_error}") from lookup_error
        if stored.fingerprint != candidate.fingerprint:
            raise ReleaseConflict("已注册的 builtin-v2 内容不同") from conflict
    return stored.public()


async def run(args):
    from contextlib import AsyncExitStack
    from agent.evaluation.storage import bind_evaluation, settings_for
    await mysql_storage.initialize()
    connections = AsyncExitStack()
    try:
        if args.command != "register-context-candidate":
            await connections.enter_async_context(bind_evaluation(mysql_storage, settings_for("release"), 2))
        if not await mysql_storage.has_capability(args.actor, PROMPT_MAINTAIN):
            raise ValueError("operator requires prompt:maintain")
        service = PromptReleaseService(mysql_storage)
        if args.command == "pair":
            result = await service.pair(args.candidate, args.actor)
        elif args.command == "register-context-candidate":
            result = await register_context_candidate(service, args.actor)
        else:
            result = await service.gate(args.stable_run, args.candidate_run, args.actor)
        print(json.dumps(result, ensure_ascii=False, default=str, indent=2))
        return 0 if result.get("passed", True) else 2
    finally:
        await connections.aclose()
        await mysql_storage.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--actor", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("register-context-candidate")
    pair = sub.add_parser("pair"); pair.add_argument("--candidate", required=True)
    gate = sub.add_parser("gate"); gate.add_argument("--stable-run", required=True); gate.add_argument("--candidate-run", required=True)
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
